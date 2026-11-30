"""単発Notion日程申請だけがDiscord変更通知を追加する。"""

import asyncio
import json
from copy import deepcopy

import pytest

from state import StateStore
import notion_schedule_store as notion
from tests.conftest import Response
from tests.test_discord_notification_retry import QUEUE, poll, prepare


PAGE_ID = "12345678-1234-1234-1234-123456789abc"
DATABASE_ID = "11111111-1111-1111-1111-111111111111"
RECEIPT_KEY = "sync:notion_schedule_request:" + PAGE_ID.replace("-", "").lower()
BASELINE = {"start": {"dateTime": "2099-01-01T01:00:00Z"}, "end": {"dateTime": "2099-01-01T02:00:00Z"}}
DESIRED = {"start": {"dateTime": "2099-01-02T01:00:00Z"}, "end": {"dateTime": "2099-01-02T02:00:00Z"}}


def prepare_request(monkeypatch, *, limit=5):
    env, events, calls, failures = prepare(monkeypatch, limit=limit)
    env.NOTION_SCHEDULE_REQUESTS_ENABLED = "true"
    env.GOOGLE_RECURRING_NEXT_ONLY = "false"
    env.GOOGLE_CALENDAR_ID = "test-calendar"
    env.NOTION_EVENT_INTERNAL_ID = DATABASE_ID
    env.NOTION_TOKEN = "test-notion"
    events[0].update({
        "scheduled_start_time": BASELINE["start"]["dateTime"],
        "scheduled_end_time": BASELINE["end"]["dateTime"],
    })
    state = StateStore(env)
    asyncio.run(state.set_gcal_discord_map({"google-single": "event-0"}))
    asyncio.run(state.set_gcal_notion_map({"internal": {"google-single": PAGE_ID}, "external": {}}))
    receipt = {"calendar_id": env.GOOGLE_CALENDAR_ID, "series_id": None,
               "event_id": "google-single", "baseline": deepcopy(BASELINE), "desired": deepcopy(DESIRED)}
    asyncio.run(state.put_json(RECEIPT_KEY, receipt))
    page = {
        "id": PAGE_ID, "parent": {"database_id": DATABASE_ID}, "archived": False,
        "properties": {
            notion.REQUEST_STATUS: {"status": {"name": notion.IN_PROGRESS}},
            notion.REQUEST_DATE: {"date": {"start": "2099-01-02T10:00:00+09:00", "end": "2099-01-02T11:00:00+09:00"}},
        },
    }
    reads = []
    read_status = [200]

    async def fetch(url, options=None):
        assert url == f"https://api.notion.com/v1/pages/{PAGE_ID}"
        assert options is not None
        assert options["method"] == "GET"
        reads.append(url)
        return Response(json.dumps(page), status=read_status[0])

    monkeypatch.setattr(notion, "fetch", fetch)
    assert poll(env)["ok"]
    assert reads == []
    events[0]["scheduled_start_time"] = DESIRED["start"]["dateTime"]
    events[0]["scheduled_end_time"] = DESIRED["end"]["dateTime"]
    return env, events, calls, failures, page, receipt, reads, read_status


def test_notion_single_request_notifies_once_without_reverse_upsert(monkeypatch):
    env, events, calls, failures, page, receipt, reads, read_status = prepare_request(monkeypatch)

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
    assert len(reads) == 1


@pytest.mark.parametrize("case", ["disabled", "normal_google_edit", "different_calendar", "different_event", "series", "archived", "different_desired", "body_only", "unchanged_time"])
def test_unrelated_changes_do_not_become_notion_request_notifications(monkeypatch, case):
    env, events, calls, failures, page, receipt, reads, read_status = prepare_request(monkeypatch)
    if case == "disabled":
        env.NOTION_SCHEDULE_REQUESTS_ENABLED = "false"
    elif case == "normal_google_edit":
        page["properties"][notion.REQUEST_STATUS]["status"]["name"] = notion.DONE
    elif case in ("different_calendar", "different_event", "series"):
        key, value = {"different_calendar": ("calendar_id", "other-calendar"),
                      "different_event": ("event_id", "another-event"), "series": ("series_id", "series-id")}[case]
        receipt[key] = value
        asyncio.run(StateStore(env).put_json(RECEIPT_KEY, receipt))
    elif case == "archived":
        page["archived"] = True
    elif case == "different_desired":
        events[0]["scheduled_start_time"] = "2099-01-03T01:00:00Z"
        events[0]["scheduled_end_time"] = "2099-01-03T02:00:00Z"
    else:
        events[0]["scheduled_start_time"] = BASELINE["start"]["dateTime"]
        events[0]["scheduled_end_time"] = BASELINE["end"]["dateTime"]
        if case == "body_only":
            events[0]["description"] = "本文のみの変更"

    assert poll(env)["ok"]
    assert len(calls["post"]) == 1


@pytest.mark.parametrize("failure", ["read", "missing_receipt", "stale_receipt"])
def test_unreadable_request_or_delayed_receipt_keeps_snapshot_for_retry(monkeypatch, failure):
    env, events, calls, failures, page, receipt, reads, read_status = prepare_request(monkeypatch)
    before = deepcopy(env.STATE_KV.data)
    if failure == "read":
        read_status[0] = 503
    elif failure == "missing_receipt":
        env.STATE_KV.data.pop(RECEIPT_KEY)
    else:
        receipt["desired"] = deepcopy(BASELINE)
        asyncio.run(StateStore(env).put_json(RECEIPT_KEY, receipt))

    failed = poll(env)

    assert failed["ok"] is False
    assert env.STATE_KV.data["discord:snapshot"] == before["discord:snapshot"]
    assert env.STATE_KV.data[QUEUE] == before[QUEUE]
    assert len(calls["post"]) == 1
    assert calls["upsert"] == ["event-0"]
    receipt["desired"] = deepcopy(DESIRED)
    asyncio.run(StateStore(env).put_json(RECEIPT_KEY, receipt))
    read_status[0] = 200
    assert poll(env)["ok"]
    assert len(calls["post"]) == 2


def test_notion_notification_retry_uses_existing_queue_without_new_notion_read(monkeypatch):
    env, events, calls, failures, page, receipt, reads, read_status = prepare_request(monkeypatch)
    failures["post"] = 1
    assert poll(env)["pending_changes"] == 1
    page["properties"][notion.REQUEST_STATUS]["status"]["name"] = notion.DONE
    read_status[0] = 503

    assert poll(env)["pending_changes"] == 0

    assert calls["upsert"] == ["event-0"]
    assert len(reads) == 1
    assert len(calls["post"]) == 3
    assert calls["post"][2] == calls["post"][1]
    assert calls["post"][2]["message_reference"]["message_id"] == "message-1"
    assert len(calls["reaction"]) == 1


def test_deferred_notion_notice_keeps_notify_operation_without_reverse_upsert(monkeypatch):
    env, events, calls, failures, page, receipt, reads, read_status = prepare_request(monkeypatch, limit=1)
    asyncio.run(StateStore(env).put_json(QUEUE, [{"op": "delete", "id": "older-event"}]))

    assert poll(env)["pending_changes"] == 1
    pending = asyncio.run(StateStore(env).get_json(QUEUE))
    assert isinstance(pending, list)
    assert pending[0]["op"] == "notify"
    page["properties"][notion.REQUEST_STATUS]["status"]["name"] = notion.DONE
    assert poll(env)["pending_changes"] == 0
    assert calls["upsert"] == ["event-0"]
    assert len(calls["post"]) == 2


def test_all_day_request_matches_existing_discord_projection(monkeypatch):
    env, events, calls, failures, page, receipt, reads, read_status = prepare_request(monkeypatch)
    receipt["desired"] = {"start": {"date": "2099-01-02"}, "end": {"date": "2099-01-03"}}
    asyncio.run(StateStore(env).put_json(RECEIPT_KEY, receipt))
    page["properties"][notion.REQUEST_DATE]["date"] = {"start": "2099-01-02", "end": None}
    events[0]["scheduled_start_time"] = "2099-01-02T00:00:00Z"
    events[0]["scheduled_end_time"] = "2099-01-02T16:00:00Z"

    assert poll(env)["ok"]
    assert len(calls["post"]) == 2
    assert calls["upsert"] == ["event-0"]


def test_request_without_notification_channel_does_not_reverse_upsert(monkeypatch):
    env, events, calls, failures, page, receipt, reads, read_status = prepare_request(monkeypatch)
    env.EVENT_CREATE_CHANNEL_ID = ""

    assert poll(env)["ok"]
    assert poll(env)["processed_changes"] == 0
    assert calls["upsert"] == ["event-0"]
    assert len(calls["post"]) == 1
