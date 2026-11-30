"""選出中の繰返し回の日程変更を、競合と再試行を含めて検証する。"""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from workers import Response

import google_schedule_update as schedule
from tests.test_google_recurring_fetch import RecurringFetch


def test_legacy_selected_occurrence_backfills_schedule_without_reapplying(monkeypatch):
    test = RecurringFetch(monkeypatch)
    initial = test.run()
    initial["recurring_state"]["series"]["series"].pop("schedule", None)
    test.save(initial)
    test.delta = []
    test.calls.clear()

    result = test.run()

    assert result["items"] == []
    assert result["recurring_state"]["series"]["series"]["schedule"] == {
        "start": {"dateTime": "2026-11-27T01:00:00Z"},
        "end": {"dateTime": "2026-11-27T02:00:00Z"},
    }
    assert len(test.calls) == 2


BASELINE = {
    "start": {"dateTime": "2026-11-27T01:00:00Z"},
    "end": {"dateTime": "2026-11-27T02:00:00Z"},
}
DESIRED = {
    "start": {"dateTime": "2026-11-27T04:00:00Z"},
    "end": {"dateTime": "2026-11-27T05:00:00Z"},
}


@pytest.mark.parametrize("notion_date,exclusive,expected", [
    ({"start": "2026-11-27", "end": None}, False,
     {"start": {"date": "2026-11-27"}, "end": {"date": "2026-11-28"}}),
    ({"start": "2026-11-27", "end": "2026-11-29"}, False,
     {"start": {"date": "2026-11-27"}, "end": {"date": "2026-11-30"}}),
    ({"start": "2026-11-27", "end": "2026-11-29"}, True,
     {"start": {"date": "2026-11-27"}, "end": {"date": "2026-11-29"}}),
    ({"start": "2026-11-27T10:00:00+09:00", "end": "2026-11-27T11:00:00+09:00"}, False, BASELINE),
    ({"start": "2026-11-27T10:00:00", "end": "2026-11-27T11:00:00", "time_zone": "Asia/Tokyo"}, False, BASELINE),
    ({"start": "2026-11-27T01:00:00", "end": "2026-11-27T02:00:00", "time_zone": "UTC"}, False, BASELINE),
    ({"start": "2026-11-27T10:00:00+09:00", "end": "2026-11-27T11:00:00+09:00", "time_zone": "Other/Zone"}, False, BASELINE),
])
def test_requested_schedule_normalizes_dates_and_offsets(notion_date, exclusive, expected):
    assert schedule.requested_schedule(notion_date, end_exclusive=exclusive) == expected


@pytest.mark.parametrize("notion_date", [
    None, {}, {"start": "2026-11-27T10:00:00+09:00"},
    {"start": "2026-11-27T10:00:00", "end": "2026-11-27T11:00:00"},
    {"start": "2026-11-27T10:00:00+09:00", "end": "2026-11-27T09:00:00+09:00"},
    {"start": "2026-11-27", "end": "2026-11-26"},
    {"start": "2026-02-30", "end": "2026-03-01"},
    {"start": "2026-11-27", "end": "2026-11-28T10:00:00+09:00"},
    {"start": "2026-11-27T10:00:00-00:00", "end": "2026-11-27T11:00:00Z"},
    {"start": "2026-11-27T10:00:00", "end": "2026-11-27T11:00:00", "time_zone": "Other/Zone"},
])
def test_invalid_notion_dates_raise_fixed_value_error(notion_date):
    with pytest.raises(schedule.ScheduleValueError, match="^google_schedule_invalid$"):
        schedule.requested_schedule(notion_date)


def test_google_schedule_preserves_fraction_precision_and_drops_other_fields():
    source = {
        "start": {"dateTime": "2026-11-27T10:00:00.100000001+09:00", "timeZone": "Asia/Tokyo"},
        "end": {"dateTime": "2026-11-27T10:00:00.100000002+09:00"},
        "summary": "変更しないタイトル",
    }
    assert schedule.google_schedule(source) == {
        "start": {"dateTime": "2026-11-27T01:00:00.100000001Z"},
        "end": {"dateTime": "2026-11-27T01:00:00.100000002Z"},
    }


def test_google_all_day_end_is_already_exclusive():
    source = {"start": {"date": "2026-11-27"}, "end": {"date": "2026-11-29"}}
    assert schedule.google_schedule(source) == source
    with pytest.raises(schedule.ScheduleValueError):
        schedule.requested_schedule({"start": "2026-11-27", "end": "2026-11-27"}, end_exclusive=True)


class ScheduleAPI:
    def __init__(self, monkeypatch):
        self.env = SimpleNamespace(GOOGLE_CALENDAR_ID="calendar/name@example.test")
        self.current = {"id": "instance/id", "recurringEventId": "series", "etag": '"revision-1"', **deepcopy(BASELINE)}
        self.get_status = 200
        self.patch_status = 200
        self.bad_patch_body = False
        self.fail_after_patch = False
        self.patch_changes = {}
        self.calls = []

        async def fetch(url, options):
            self.calls.append((url, deepcopy(options)))
            if options["method"] == "GET":
                return Response(json.dumps(self.current), status=self.get_status)
            if self.patch_status == 412:
                return Response("{}", status=412)
            self.current.update(json.loads(options["body"]))
            self.current.update(self.patch_changes)
            if self.fail_after_patch:
                raise RuntimeError("private transport details")
            return Response("{}" if self.bad_patch_body else json.dumps(self.current), status=self.patch_status)

        monkeypatch.setattr(schedule, "fetch", fetch)

    def run(self, *, before_write=None, series_id: str | None = "series"):
        return asyncio.run(schedule.set_google_occurrence_schedule(
            self.env, "test-token", "instance/id", series_id, BASELINE, DESIRED,
            before_write=before_write,
        ))


def test_write_uses_current_etag_and_changes_only_occurrence_times(monkeypatch):
    api = ScheduleAPI(monkeypatch)
    callbacks = []

    async def before_write():
        callbacks.append("owner-checked")
        assert [options["method"] for _, options in api.calls] == ["GET"]

    assert api.run(before_write=before_write) == api.current
    assert callbacks == ["owner-checked"]
    assert api.calls[0][0] == api.calls[1][0] == (
        "https://www.googleapis.com/calendar/v3/calendars/calendar%2Fname%40example.test/events/instance%2Fid"
    )
    assert api.calls[1][1]["headers"]["If-Match"] == '"revision-1"'
    assert json.loads(api.calls[1][1]["body"]) == DESIRED


def test_already_desired_schedule_needs_no_etag_or_write(monkeypatch):
    api = ScheduleAPI(monkeypatch)
    api.current.update(deepcopy(DESIRED))
    del api.current["etag"]
    assert api.run() == api.current
    assert len(api.calls) == 1


def test_changed_baseline_returns_conflict_without_write(monkeypatch):
    api = ScheduleAPI(monkeypatch)
    api.current["end"] = {"dateTime": "2026-11-27T03:00:00Z"}
    assert api.run() is None
    assert len(api.calls) == 1


@pytest.mark.parametrize("change", [
    {"id": "different-instance"}, {"recurringEventId": "different-series"}, {"status": "cancelled"},
])
def test_wrong_target_or_cancelled_occurrence_is_not_written(monkeypatch, change):
    api = ScheduleAPI(monkeypatch)
    api.current.update(change)
    assert api.run() is None
    assert len(api.calls) == 1


@pytest.mark.parametrize("status", [404, 410])
def test_deleted_occurrence_returns_conflict(monkeypatch, status):
    api = ScheduleAPI(monkeypatch)
    api.get_status = status
    assert api.run() is None
    assert len(api.calls) == 1


def test_etag_conflict_is_not_retried_or_overwritten(monkeypatch):
    api = ScheduleAPI(monkeypatch)
    api.patch_status = 412
    assert api.run() is None
    assert api.current["start"] == BASELINE["start"]
    assert len(api.calls) == 2


def test_missing_etag_rejects_write(monkeypatch):
    api = ScheduleAPI(monkeypatch)
    del api.current["etag"]
    with pytest.raises(schedule.GoogleScheduleError, match="^google_schedule_etag_missing$"):
        api.run()
    assert len(api.calls) == 1


@pytest.mark.parametrize("failure", ["http", "transport", "response"])
def test_response_loss_after_apply_recovers_by_reading_same_desired_schedule(monkeypatch, failure):
    api = ScheduleAPI(monkeypatch)
    api.patch_status = 503 if failure == "http" else 200
    api.fail_after_patch = failure == "transport"
    api.bad_patch_body = failure == "response"

    with pytest.raises(schedule.GoogleScheduleError) as captured:
        api.run()
    assert "private" not in str(captured.value)
    assert api.run() == api.current
    assert [options["method"] for _, options in api.calls] == ["GET", "PATCH", "GET"]


def test_owner_check_failure_propagates_and_prevents_patch(monkeypatch):
    api = ScheduleAPI(monkeypatch)

    async def lost_owner():
        raise LookupError("lock-owner-changed")

    with pytest.raises(LookupError, match="lock-owner-changed"):
        api.run(before_write=lost_owner)
    assert len(api.calls) == 1


def test_read_failure_is_fixed_error_without_write(monkeypatch):
    api = ScheduleAPI(monkeypatch)
    api.get_status = 503
    with pytest.raises(schedule.GoogleScheduleError, match="^google_schedule_read_failed$"):
        api.run()
    assert len(api.calls) == 1


def test_google_single_event_updates_only_times_with_if_match(monkeypatch):
    api = ScheduleAPI(monkeypatch)
    del api.current["recurringEventId"]

    assert api.run(series_id=None) == api.current
    assert api.calls[1][1]["headers"]["If-Match"] == '"revision-1"'
    assert json.loads(api.calls[1][1]["body"]) == DESIRED


@pytest.mark.parametrize("change", [
    {"recurrence": ["RRULE:FREQ=WEEKLY"]}, {"recurrence": []},
    {"recurringEventId": "series"}, {"recurringEventId": None},
    {"extendedProperties": {"private": {"ie_origin": "discord"}}},
    {"extendedProperties": {"private": {"ie_origin": " Discord "}}},
    {"extendedProperties": []}, {"extendedProperties": {"private": []}},
])
def test_single_event_rejects_parent_instance_and_discord_origin(monkeypatch, change):
    api = ScheduleAPI(monkeypatch)
    del api.current["recurringEventId"]
    api.current.update(change)

    assert api.run(series_id=None) is None
    assert len(api.calls) == 1


def test_single_event_etag_conflict_does_not_retry(monkeypatch):
    api = ScheduleAPI(monkeypatch)
    del api.current["recurringEventId"]
    api.patch_status = 412

    assert api.run(series_id=None) is None
    assert len(api.calls) == 2
    assert api.current["start"] == BASELINE["start"]


@pytest.mark.parametrize("change", [
    {"recurrence": ["RRULE:FREQ=DAILY"]}, {"recurringEventId": "series"},
    {"extendedProperties": {"private": {"ie_origin": "discord"}}},
])
def test_single_event_scope_is_checked_again_in_patch_response(monkeypatch, change):
    api = ScheduleAPI(monkeypatch)
    del api.current["recurringEventId"]
    api.patch_changes = change

    with pytest.raises(schedule.GoogleScheduleError, match="^google_schedule_response_invalid$"):
        api.run(series_id=None)
