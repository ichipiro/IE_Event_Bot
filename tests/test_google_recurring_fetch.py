"""繰返し予定の次回選出・翌日昇格をGoogle API代替で検証する。"""

import asyncio
import json
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from workers import Response

import google_calendar_sync as calendar
from google_event_content import google_content_hash
from state import StateStore
from tests.fakes import MemoryKV


KEY = "sync:google_recurring"


def occurrence(event_id, start="2026-11-27T10:00:00+09:00", end="2026-11-27T11:00:00+09:00", **changes):
    return {
        "id": event_id, "recurringEventId": "series", "iCalUID": "series@example.test",
        "summary": "定例会", "updated": "2026-11-26T00:00:00Z",
        "start": {"dateTime": start}, "end": {"dateTime": end}, **changes,
    }


def parent(**changes):
    return {
        "id": "series", "iCalUID": "series@example.test", "recurrence": ["RRULE:FREQ=WEEKLY"],
        "updated": "2026-11-26T00:00:00Z", **changes,
    }


class RecurringFetch:
    def __init__(self, monkeypatch):
        self.env = SimpleNamespace(
            STATE_KV=MemoryKV(), GOOGLE_CALENDAR_ID="calendar",
            GOOGLE_RECURRING_NEXT_ONLY="true",
        )
        self.now = datetime(2026, 11, 27, 0, 0, tzinfo=timezone.utc)
        self.delta = [parent()]
        self.pages = [[occurrence("first"), occurrence("next", "2026-12-04T10:00:00+09:00", "2026-12-04T11:00:00+09:00")]]
        self.calls = []
        self.instance_status = 200

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return self.now

        async def token(_env, _state):
            return "test-token"

        async def fetch(url, options=None):
            query = parse_qs(urlparse(url).query)
            self.calls.append(query)
            if "iCalUID" not in query:
                return Response(json.dumps({"items": deepcopy(self.delta)}))
            if self.instance_status != 200:
                return Response("{}", status=self.instance_status)
            page = int(query.get("pageToken", ["0"])[0])
            result: dict = {"items": deepcopy(self.pages[page])}
            if page + 1 < len(self.pages):
                result["nextPageToken"] = str(page + 1)
            return Response(json.dumps(result))

        monkeypatch.setattr(calendar, "datetime", FixedDateTime)
        monkeypatch.setattr(calendar, "get_google_access_token", token)
        monkeypatch.setattr(calendar, "fetch", fetch)

    def run(self, *, commit=False):
        return asyncio.run(calendar.run_google_delta_fetch(self.env, StateStore(self.env), commit_cursor=commit))

    def save(self, result):
        self.env.STATE_KV.data[KEY] = json.dumps(result["recurring_state"])
        self.env.STATE_KV.data["sync:updated_min"] = result["next_updated_min"]


def test_bootstrap_selects_one_occurrence_and_does_not_commit_before_apply(monkeypatch):
    test = RecurringFetch(monkeypatch)
    test.env.STATE_KV.data["sync:updated_min"] = "2026-11-26T23:00:00Z"
    result = test.run()

    assert result["ok"] is True
    assert [e["id"] for e in result["items"]] == ["first"]
    assert result["recurring_selected_ids"] == ["first"]
    assert test.calls[0]["singleEvents"] == ["false"]
    assert "updatedMin" not in test.calls[0]
    assert test.calls[1]["orderBy"] == ["startTime"]
    assert test.calls[1]["timeMin"] == ["2026-11-26T15:00:00Z"]
    assert KEY not in test.env.STATE_KV.data
    saved = result["recurring_state"]["series"]["series"]
    assert saved["selected_id"] == "first"
    assert saved["content_hash"] == google_content_hash(occurrence("first"))
    assert saved["advance_at"] == "2026-11-28T01:00:00Z"
    assert "selected_event" not in saved


@pytest.mark.parametrize("saved_legacy_midnight", [False, True])
def test_waits_until_start_time_on_next_day(monkeypatch, saved_legacy_midnight):
    test = RecurringFetch(monkeypatch)
    result = test.run()
    if saved_legacy_midnight:
        result["recurring_state"]["series"]["series"]["advance_at"] = "2026-11-27T15:00:00Z"
    test.save(result)
    test.delta = []
    test.calls.clear()
    test.now = datetime(2026, 11, 28, 0, 59, 59, tzinfo=timezone.utc)
    test.pages = [[occurrence("next", "2026-12-04T10:00:00+09:00", "2026-12-04T11:00:00+09:00")]]

    held = test.run()
    assert held["ok"] is True and held["items"] == []
    assert held["recurring_selected_ids"] == ["first"]
    assert held["recurring_state"]["series"]["series"]["advance_at"] == "2026-11-28T01:00:00Z"
    assert not any("iCalUID" in call for call in test.calls)
    assert test.calls[0]["updatedMin"] == ["2026-11-25T23:58:00Z"]
    test.save(held)

    test.now = datetime(2026, 11, 28, 1, 0, tzinfo=timezone.utc)
    promoted = test.run()
    assert [e["id"] for e in promoted["items"]] == ["next"]
    assert promoted["recurring_selected_ids"] == ["next"]


def test_overlap_of_same_parent_does_not_repeat_expansion(monkeypatch):
    test = RecurringFetch(monkeypatch)
    test.save(test.run())
    test.calls.clear()

    result = test.run()

    assert result["items"] == []
    assert len(test.calls) == 1


def test_bootstrap_uses_old_cursor_only_to_filter_standalone_events(monkeypatch):
    test = RecurringFetch(monkeypatch)
    test.env.STATE_KV.data["sync:updated_min"] = "2026-11-26T23:00:00Z"
    old = occurrence("old-single", recurringEventId=None)
    fresh = occurrence("fresh-single", recurringEventId=None, updated="2026-11-26T23:01:00Z")
    test.delta.extend([old, fresh])

    result = test.run()

    assert [value["id"] for value in result["items"]] == ["fresh-single", "first"]
    assert result["next_updated_min"] == "2026-11-26T23:01:00Z"


def test_calendar_change_bootstraps_with_new_scope_without_old_cursor(monkeypatch):
    test = RecurringFetch(monkeypatch)
    test.save(test.run())
    test.env.GOOGLE_CALENDAR_ID = "other-calendar"
    test.env.STATE_KV.data["sync:updated_min"] = "2026-11-26T23:00:00Z"
    test.delta.append(occurrence("old-single", recurringEventId=None))
    test.calls.clear()

    result = test.run()

    assert [value["id"] for value in result["items"]] == ["old-single", "first"]
    assert result["recurring_state"]["calendar_id"] == "other-calendar"
    assert "updatedMin" not in test.calls[0]


def test_manual_time_edit_returns_same_occurrence_with_new_schedule(monkeypatch):
    test = RecurringFetch(monkeypatch)
    test.save(test.run())
    changed = occurrence("first", "2026-11-27T13:00:00+09:00", "2026-11-27T14:00:00+09:00")
    test.delta = [changed]
    test.pages = [[changed]]

    result = test.run()

    assert result["items"] == [changed]
    assert result["recurring_state"]["series"]["series"]["content_hash"] == google_content_hash(changed)
    assert result["recurring_state"]["series"]["series"]["advance_at"] == "2026-11-28T04:00:00Z"


@pytest.mark.parametrize("cancel_parent", [True, False])
def test_cancellation_removes_only_current_projection(monkeypatch, cancel_parent):
    test = RecurringFetch(monkeypatch)
    test.save(test.run())
    test.delta = [{"id": "series", "status": "cancelled"}] if cancel_parent else [
        {"id": "first", "recurringEventId": "series", "status": "cancelled"},
    ]
    test.pages = [[]]

    result = test.run()

    assert result["ok"] is True
    assert [e["id"] for e in result["items"]] == ["first"]
    assert result["items"][0]["status"] == "cancelled"
    assert result["recurring_selected_ids"] == []


@pytest.mark.parametrize("parent_first", [True, False])
def test_parent_deletion_with_exception_tombstone_is_order_independent(monkeypatch, parent_first):
    test = RecurringFetch(monkeypatch)
    test.save(test.run())
    deletion = {"id": "series", "status": "cancelled"}
    exception = {"id": "first", "recurringEventId": "series", "status": "cancelled"}
    test.delta = [deletion, exception] if parent_first else [exception, deletion]
    test.calls.clear()

    result = test.run()

    assert result["items"] == [{"id": "first", "status": "cancelled", "recurringEventId": "series"}]
    assert result["recurring_selected_ids"] == []
    assert len(test.calls) == 1


def test_exception_without_ical_uid_can_precede_parent_at_bootstrap(monkeypatch):
    test = RecurringFetch(monkeypatch)
    test.delta.insert(0, {"id": "cancelled", "recurringEventId": "series", "status": "cancelled"})

    result = test.run()

    assert result["ok"] is True and result["recurring_selected_ids"] == ["first"]


def test_unknown_cancelled_exception_without_parent_has_no_projection(monkeypatch):
    test = RecurringFetch(monkeypatch)
    test.delta = [{"id": "cancelled", "recurringEventId": "missing-series", "status": "cancelled"}]

    result = test.run()

    assert result["ok"] is True and result["items"] == []
    assert result["recurring_state"]["series"] == {}


def test_explicit_cancellation_overrides_stale_live_expansion(monkeypatch):
    test = RecurringFetch(monkeypatch)
    test.save(test.run())
    test.delta = [{"id": "first", "recurringEventId": "series", "status": "cancelled"}]

    result = test.run()

    assert [(value["id"], value.get("status")) for value in result["items"]] == [("first", "cancelled"), ("next", None)]
    assert result["recurring_selected_ids"] == ["next"]


def test_foreign_parent_and_cancelled_instances_are_skipped_with_pagination(monkeypatch):
    test = RecurringFetch(monkeypatch)
    test.pages = [[occurrence("foreign", recurringEventId="other-series"), occurrence("cancelled", status="cancelled")], [occurrence("first")], [occurrence("unused")]]

    result = test.run()

    assert [e["id"] for e in result["items"]] == ["first"]
    assert len(test.calls) == 3


@pytest.mark.parametrize("start,end,expected", [
    ({"date": "2026-11-27"}, {"date": "2026-11-29"}, "2026-11-28T15:00:00Z"),
    ({"dateTime": "2026-11-27T13:30:00Z"}, {"dateTime": "2026-11-28T00:00:00+09:00"}, "2026-11-28T13:30:00Z"),
    ({"dateTime": "2026-11-27T22:30:00+09:00"}, {"dateTime": "2026-11-28T01:30:00+09:00"}, "2026-11-29T13:30:00Z"),
])
def test_exclusive_end_controls_next_registration_day(monkeypatch, start, end, expected):
    test = RecurringFetch(monkeypatch)
    test.pages = [[{**occurrence("first"), "start": start, "end": end}]]

    result = test.run()

    assert result["recurring_state"]["series"]["series"]["advance_at"] == expected


def test_expansion_failure_does_not_commit_index_or_cursor(monkeypatch):
    test = RecurringFetch(monkeypatch)
    test.instance_status = 503
    previous = dict(test.env.STATE_KV.data)

    result = test.run(commit=True)

    assert result["ok"] is False
    assert test.env.STATE_KV.data == previous


def test_missing_parent_uid_fails_without_advancing_cursor(monkeypatch):
    test = RecurringFetch(monkeypatch)
    test.delta = [parent(iCalUID=None)]

    result = test.run(commit=True)

    assert result["ok"] is False and result["error"] == "google_recurring_ical_uid_missing"
    assert not test.env.STATE_KV.put_calls


def test_direct_commit_saves_index_before_cursor(monkeypatch):
    test = RecurringFetch(monkeypatch)

    result = test.run(commit=True)

    assert result["ok"] is True
    assert [key for key, _ in test.env.STATE_KV.put_calls] == [KEY, "sync:updated_min"]


def test_default_mode_keeps_existing_expanded_fetch(monkeypatch):
    test = RecurringFetch(monkeypatch)
    test.env.GOOGLE_RECURRING_NEXT_ONLY = "false"
    test.delta = [occurrence("first"), occurrence("next")]

    result = test.run()

    assert [e["id"] for e in result["items"]] == ["first", "next"]
    assert test.calls[0]["singleEvents"] == ["true"]
    assert "recurring_state" not in result
