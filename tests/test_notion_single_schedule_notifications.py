"""内部DBの単発予定の日程変更通知と、同期の書き戻しを検証する。"""

import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest

import discord_notion_sync as sync
import notion_schedule_store as notion
from google_event_content import DISCORD_CONTENT_HASH, google_content_hash
from state import StateStore
from tests.fakes import MemoryKV
from tests.test_discord_notification_retry import QUEUE, poll, prepare


PAGE_ID = "12345678-1234-1234-1234-123456789abc"
DATABASE_ID = "11111111-1111-1111-1111-111111111111"
NOTICE_KEY = notion.schedule_notice_key(PAGE_ID)
BASELINE = {"start": {"dateTime": "2099-01-01T01:00:00Z"}, "end": {"dateTime": "2099-01-01T02:00:00Z"}}
DESIRED = {"start": {"dateTime": "2099-01-02T01:00:00Z"}, "end": {"dateTime": "2099-01-02T02:00:00Z"}}


def set_event_date(event, schedule):
    event["scheduled_start_time"] = schedule["start"]["dateTime"]
    event["scheduled_end_time"] = schedule["end"]["dateTime"]


def prepare_edit(monkeypatch, *, limit=5):
    env, events, calls, failures = prepare(monkeypatch, limit=limit)
    env.NOTION_SCHEDULE_REQUESTS_ENABLED = "true"
    env.GOOGLE_RECURRING_NEXT_ONLY = "false"
    env.GOOGLE_CALENDAR_ID = "test-calendar"
    set_event_date(events[0], BASELINE)
    state = StateStore(env)
    asyncio.run(state.set_gcal_discord_map({"google-single": "event-0"}))
    asyncio.run(state.set_gcal_notion_map({"internal": {"google-single": PAGE_ID}, "external": {}}))
    assert poll(env)["ok"]

    notice = {"calendar_id": env.GOOGLE_CALENDAR_ID, "event_id": "google-single", "schedule": deepcopy(DESIRED)}
    asyncio.run(state.put_json(NOTICE_KEY, notice))
    set_event_date(events[0], DESIRED)
    return env, events, calls, failures, notice


def test_notion_single_date_edit_notifies_once_without_reverse_upsert(monkeypatch):
    env, _, calls, _, _ = prepare_edit(monkeypatch)

    assert poll(env)["ok"]
    assert poll(env)["processed_changes"] == 0

    assert calls["upsert"] == ["event-0"]
    assert len(calls["post"]) == 2
    assert "イベントの日程が変更されました" in calls["post"][-1]["content"]
    assert "リアクションで参加表明" not in calls["post"][-1]["content"]
    assert calls["post"][-1]["message_reference"] == {
        "message_id": "message-1", "fail_if_not_exists": False,
    }
    assert calls["post_channels"] == ["channel", "channel"]
    assert len(calls["reaction"]) == 1
    assert asyncio.run(StateStore(env).get_json(NOTICE_KEY)) is None


@pytest.mark.parametrize("case", [
    "disabled", "no_notion_edit", "different_calendar", "different_event", "not_mapped",
    "different_date", "malformed_date", "body_only", "unchanged_time",
])
def test_unrelated_changes_do_not_become_notion_date_notifications(monkeypatch, case):
    env, events, calls, _, notice = prepare_edit(monkeypatch)
    state = StateStore(env)
    if case == "disabled":
        env.NOTION_SCHEDULE_REQUESTS_ENABLED = "false"
    elif case == "no_notion_edit":
        asyncio.run(state.put_json(NOTICE_KEY, None))
    elif case in ("different_calendar", "different_event"):
        key = {"different_calendar": "calendar_id", "different_event": "event_id"}[case]
        notice[key] = "other-id"
        asyncio.run(state.put_json(NOTICE_KEY, notice))
    elif case == "not_mapped":
        asyncio.run(state.set_gcal_notion_map({"internal": {}, "external": {}}))
    elif case == "different_date":
        events[0]["scheduled_start_time"] = "2099-01-03T01:00:00Z"
        events[0]["scheduled_end_time"] = "2099-01-03T02:00:00Z"
    elif case == "malformed_date":
        notice["schedule"] = {"start": {"dateTime": "invalid"}}
        asyncio.run(state.put_json(NOTICE_KEY, notice))
    else:
        set_event_date(events[0], BASELINE)
        if case == "body_only":
            events[0]["description"] = "本文のみの変更"

    assert poll(env)["ok"]
    assert len(calls["post"]) == 1


def test_failed_queue_save_leaves_notion_notice_marker_for_retry(monkeypatch):
    env, _, calls, failures, notice = prepare_edit(monkeypatch)
    original_put = env.STATE_KV.put
    missing = True

    async def put(key, value, **kwargs):
        nonlocal missing
        if key == QUEUE and missing:
            missing = False
            raise RuntimeError("queue_write_failed")
        return await original_put(key, value, **kwargs)

    monkeypatch.setattr(env.STATE_KV, "put", put)
    failures["post"] = 1
    with pytest.raises(RuntimeError, match="queue_write_failed"):
        poll(env)

    assert asyncio.run(StateStore(env).get_json(NOTICE_KEY)) == notice
    assert poll(env)["ok"]
    assert calls["upsert"] == ["event-0"]
    assert len(calls["post"]) == 3
    assert calls["post"][1] == calls["post"][2]


def test_notion_notification_retry_uses_existing_queue_after_marker_is_cleared(monkeypatch):
    env, _, calls, failures, _ = prepare_edit(monkeypatch)
    failures["post"] = 1
    assert poll(env)["pending_changes"] == 1
    assert asyncio.run(StateStore(env).get_json(NOTICE_KEY)) is None

    assert poll(env)["pending_changes"] == 0

    assert calls["upsert"] == ["event-0"]
    assert len(calls["post"]) == 3
    assert calls["post"][2] == calls["post"][1]
    assert calls["post"][2]["message_reference"]["message_id"] == "message-1"
    assert len(calls["reaction"]) == 1


def test_deferred_notion_notice_keeps_notify_operation_without_reverse_upsert(monkeypatch):
    env, _, calls, _, _ = prepare_edit(monkeypatch, limit=1)
    state = StateStore(env)
    asyncio.run(state.put_json(QUEUE, [{"op": "delete", "id": "older-event"}]))

    assert poll(env)["pending_changes"] == 1
    pending = asyncio.run(state.get_json(QUEUE))
    assert isinstance(pending, list)
    assert pending[0]["op"] == "notify"
    assert asyncio.run(state.get_json(NOTICE_KEY)) is None
    assert poll(env)["pending_changes"] == 0
    assert calls["upsert"] == ["event-0"]
    assert len(calls["post"]) == 2


def test_all_day_edit_matches_existing_discord_projection(monkeypatch):
    env, events, calls, _, notice = prepare_edit(monkeypatch)
    notice["schedule"] = {"start": {"date": "2099-01-02"}, "end": {"date": "2099-01-03"}}
    asyncio.run(StateStore(env).put_json(NOTICE_KEY, notice))
    events[0]["scheduled_start_time"] = "2099-01-02T00:00:00Z"
    events[0]["scheduled_end_time"] = "2099-01-02T16:00:00Z"

    assert poll(env)["ok"]
    assert len(calls["post"]) == 2
    assert calls["upsert"] == ["event-0"]


def test_edit_without_notification_channel_does_not_reverse_upsert(monkeypatch):
    env, _, calls, _, _ = prepare_edit(monkeypatch)
    env.EVENT_CREATE_CHANNEL_ID = ""

    assert poll(env)["ok"]
    assert poll(env)["processed_changes"] == 0
    assert calls["upsert"] == ["event-0"]
    assert len(calls["post"]) == 1


@pytest.mark.parametrize("case", ["metadata_only", "discord_date_changed", "not_mapped"])
def test_discord_metadata_only_update_preserves_pending_notion_date(monkeypatch, case):
    env = SimpleNamespace(
        STATE_KV=MemoryKV(), NOTION_SCHEDULE_REQUESTS_ENABLED="true",
        GOOGLE_CALENDAR_ID="test-calendar", NOTION_EVENT_INTERNAL_ID=DATABASE_ID,
        NOTION_EVENT_ID="external-database",
    )
    state = StateStore(env)
    if case != "not_mapped":
        asyncio.run(state.set_gcal_notion_map({"internal": {"google-single": PAGE_ID}, "external": {}}))
    asyncio.run(notion.save_schedule_baseline(env, state, PAGE_ID, "google-single", BASELINE))
    page = {
        "id": PAGE_ID,
        "properties": {
            "日時": {"date": {"start": "2099-01-02T10:00:00+09:00", "end": "2099-01-02T11:00:00+09:00"}},
            "GoogleイベントID": {"rich_text": [{"plain_text": "google-single"}]},
        },
    }
    google_writes, notion_writes = [], []

    async def query(_env, database_id, *_):
        return page if database_id == DATABASE_ID else {"id": "external-page"}

    async def update_google(_env, _token, event_id, payload):
        assert event_id == "google-single"
        google_writes.append(payload)
        return True

    async def update_notion(_env, page_id, **values):
        notion_writes.append((page_id, values))
        return True

    monkeypatch.setattr(sync, "_notion_query_by_message_id", query)
    monkeypatch.setattr(sync, "_google_update_event", update_google)
    monkeypatch.setattr(sync, "_notion_update_event", update_notion)

    event = {"id": "event-0", "name": "Edited name", "description": "Edited description"}
    discord_schedule = DESIRED if case == "discord_date_changed" else BASELINE
    set_event_date(event, discord_schedule)
    assert asyncio.run(sync._sync_discord_event_upsert(env, event, "test-token"))

    [payload] = google_writes
    assert payload["summary"] == "Edited name"
    assert [item[0] for item in notion_writes] == [PAGE_ID, "external-page"]
    assert [item[1]["name"] for item in notion_writes] == ["Edited name", "Edited name"]
    assert all(values.get("page_uuid") is None for _, values in notion_writes)
    if case == "metadata_only":
        assert "start" not in payload and "end" not in payload
        assert payload["extendedProperties"]["private"][DISCORD_CONTENT_HASH] == google_content_hash(
            {**payload, **BASELINE},
        )
        assert [item[1]["date_prop"] for item in notion_writes] == [None, None]
    else:
        assert "start" in payload and "end" in payload
        assert all(item[1]["date_prop"] for item in notion_writes)
