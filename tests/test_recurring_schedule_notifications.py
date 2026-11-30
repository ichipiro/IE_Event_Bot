"""Googleの選出中繰返し回だけが日時変更を再通知する。"""

import asyncio
import json
from copy import deepcopy

import pytest

import discord_notion_sync as sync
from discord_retry_state import split_snapshot
from state import StateStore
from tests.conftest import Response
from tests.test_discord_notification_retry import QUEUE, poll, prepare
from tests.test_discord_meeting_visibility import VisibilityAPI


def select_occurrence(env, *, selected_id="google-occurrence", calendar_id=None):
    env.GOOGLE_RECURRING_NEXT_ONLY = "true"
    env.GOOGLE_CALENDAR_ID = "test-calendar"
    state = StateStore(env)
    asyncio.run(state.put_json("sync:google_recurring", {
        "version": 1, "calendar_id": calendar_id or env.GOOGLE_CALENDAR_ID,
        "series": {"google-series": {
            "ical_uid": "series-uid", "selected_id": selected_id,
            "selected_event": None, "advance_at": "2099-01-02T00:00:00+09:00",
        }},
    }))
    asyncio.run(state.set_gcal_discord_map({
        "google-occurrence": "event-0", "next-occurrence": "event-next",
    }))


def prepare_recurring(monkeypatch):
    env, events, calls, failures = prepare(monkeypatch)
    apply = sync._sync_discord_event_upsert

    async def upsert(env, event, token, **kwargs):
        return await apply(env, event, token)

    monkeypatch.setattr(sync, "_sync_discord_event_upsert", upsert)
    events[0].update({
        "name": "定例会", "scheduled_start_time": "2099-01-01T01:00:00Z",
        "scheduled_end_time": "2099-01-01T02:00:00Z",
    })
    select_occurrence(env)
    return env, events, calls, failures


def change_schedule(event, *, day=2):
    event["scheduled_start_time"] = f"2099-01-{day:02}T01:00:00Z"
    event["scheduled_end_time"] = f"2099-01-{day:02}T02:00:00Z"


def test_schedule_change_replies_once_in_original_channel_after_rename(monkeypatch):
    env, events, calls, failures = prepare_recurring(monkeypatch)
    env.REGULAR_MEETING_CHANNEL_ID = "meeting-channel"
    assert poll(env)["ok"]
    events[0]["name"] = "名称変更後の予定"
    assert poll(env)["ok"]
    assert len(calls["post"]) == 1
    change_schedule(events[0])

    assert poll(env)["ok"]
    assert poll(env)["processed_changes"] == 0

    assert len(calls["post"]) == 2
    assert "イベントの日程が変更されました" in calls["post"][1]["content"]
    assert "リアクションで参加表明" in calls["post"][0]["content"]
    assert "リアクションで参加表明" not in calls["post"][1]["content"]
    assert calls["post"][1]["message_reference"] == {
        "message_id": "message-1", "fail_if_not_exists": False,
    }
    assert calls["post_channels"] == ["meeting-channel", "meeting-channel"]
    assert calls["reaction"] == [
        "/channels/meeting-channel/messages/message-1/reactions/%E2%9C%85/@me",
    ]
    assert calls["post"][1]["allowed_mentions"] == {
        "parse": [], "roles": ["role"], "replied_user": False,
    }


def test_change_without_saved_creation_message_still_notifies(monkeypatch):
    env, events, calls, failures = prepare_recurring(monkeypatch)
    assert poll(env)["ok"]
    state = StateStore(env)
    observed, _ = split_snapshot(asyncio.run(state.get_discord_snapshot()))
    asyncio.run(state.set_discord_snapshot(observed))
    change_schedule(events[0])

    assert poll(env)["ok"]

    assert len(calls["post"]) == 2
    assert "イベントの日程が変更されました" in calls["post"][1]["content"]
    assert "message_reference" not in calls["post"][1]
    assert len(calls["reaction"]) == 1


@pytest.mark.parametrize("change", ["description", "equivalent_time", "disabled", "different_calendar", "not_selected"])
def test_non_schedule_or_unmanaged_changes_do_not_notify(monkeypatch, change):
    env, events, calls, failures = prepare_recurring(monkeypatch)
    assert poll(env)["ok"]
    if change == "description":
        events[0]["description"] = "本文だけ変更"
    elif change == "equivalent_time":
        events[0]["scheduled_start_time"] = "2099-01-01T10:00:00+09:00"
        events[0]["scheduled_end_time"] = "2099-01-01T11:00:00+09:00"
    else:
        change_schedule(events[0])
        if change == "disabled":
            env.GOOGLE_RECURRING_NEXT_ONLY = "false"
        elif change == "different_calendar":
            select_occurrence(env, calendar_id="another-calendar")
        else:
            select_occurrence(env, selected_id="next-occurrence")

    assert poll(env)["ok"]
    assert len(calls["post"]) == 1


@pytest.mark.parametrize("stale_snapshot", [False, True])
def test_changed_schedule_delivery_retries_with_same_reply_target(monkeypatch, stale_snapshot):
    env, events, calls, failures = prepare_recurring(monkeypatch)
    assert poll(env)["ok"]
    state = StateStore(env)
    previous, _ = split_snapshot(asyncio.run(state.get_discord_snapshot()))
    change_schedule(events[0])
    failures["post"] = 1

    assert poll(env)["pending_changes"] == 1
    if stale_snapshot:
        asyncio.run(state.set_discord_snapshot(previous))
    assert poll(env)["pending_changes"] == 0
    assert len(calls["post"]) == 3
    assert calls["post"][2] == calls["post"][1]
    assert calls["post"][2]["message_reference"]["message_id"] == "message-1"
    assert len(calls["reaction"]) == 1
    assert poll(env)["processed_changes"] == 0


def test_pending_creation_reaction_keeps_latest_change_as_reply(monkeypatch):
    env, events, calls, failures = prepare_recurring(monkeypatch)
    failures["reaction"] = 3
    assert poll(env)["pending_changes"] == 1
    change_schedule(events[0], day=2)
    assert poll(env)["pending_changes"] == 1
    change_schedule(events[0], day=3)
    assert poll(env)["pending_changes"] == 1
    change_schedule(events[0], day=4)
    assert poll(env)["pending_changes"] == 1
    assert poll(env)["pending_changes"] == 0

    assert len(calls["post"]) == 2
    assert len(set(calls["reaction"])) == 1 and len(calls["reaction"]) == 4
    assert calls["post"][-1]["message_reference"]["message_id"] == "message-1"
    timestamp = sync._discord_unix_timestamp(sync._parse_rfc3339(events[0]["scheduled_start_time"]))
    assert f"<t:{timestamp}:F>" in calls["post"][-1]["content"]
    assert asyncio.run(StateStore(env).get_json(QUEUE)) == []


def test_repeated_google_schedule_restoration_is_not_suppressed(monkeypatch):
    env, events, calls, failures = prepare_recurring(monkeypatch)
    assert poll(env)["ok"]
    change_schedule(events[0], day=2)
    assert poll(env)["ok"]
    change_schedule(events[0], day=1)
    assert poll(env)["ok"]
    assert len(calls["post"]) == 3
    assert [post["message_reference"]["message_id"] for post in calls["post"][1:]] == ["message-1", "message-1"]
    assert len(calls["reaction"]) == 1


def prepare_managed_api(monkeypatch):
    api = VisibilityAPI(monkeypatch)
    select_occurrence(api.env)
    asyncio.run(StateStore(api.env).set_gcal_discord_map({"google-occurrence": "discord-one"}))
    api.google["google-occurrence"] = {
        "id": "google-occurrence", "recurringEventId": "google-series",
    }
    api.seed_page("internal-existing", api.env.NOTION_EVENT_INTERNAL_ID,
                  "discord-one", "google-occurrence")
    api.pages["internal-existing"]["properties"]["日時"] = {
        "date": {"start": "2099-01-01", "end": "2099-01-02"},
    }
    return api


def test_selected_google_occurrence_is_not_written_back_to_google(monkeypatch):
    api = prepare_managed_api(monkeypatch)
    before_pages = deepcopy(api.pages)
    assert api.poll()["ok"]
    change_schedule(api.events[0])
    assert api.poll()["ok"]

    assert not any("googleapis.com" in url for _, url, _ in api.requests)
    internal = next(page for page in api.pages.values()
                    if page["parent"]["database_id"] == api.env.NOTION_EVENT_INTERNAL_ID)
    assert sync._notion_extract_rich_text(internal, "GoogleイベントID") == "google-occurrence"
    assert api.pages == before_pages


def test_selected_google_occurrence_missing_from_discord_does_not_delete_google(monkeypatch):
    api = prepare_managed_api(monkeypatch)
    before_pages = deepcopy(api.pages)
    assert api.poll()["ok"]
    api.events.clear()
    assert api.poll()["ok"]

    assert "google-occurrence" in api.google
    assert api.pages == before_pages
    assert not any(method == "DELETE" and "googleapis.com" in url
                   for method, url, _ in api.requests)


def test_end_time_only_change_is_visible_in_schedule_notice(monkeypatch):
    env, events, calls, failures = prepare_recurring(monkeypatch)
    env.EVENT_CREATE_ROLE_ID = ""
    assert poll(env)["ok"]
    events[0]["scheduled_end_time"] = "2099-01-01T03:00:00Z"

    assert poll(env)["ok"]

    timestamp = sync._discord_unix_timestamp(sync._parse_rfc3339(events[0]["scheduled_end_time"]))
    assert f"終了日時: <t:{timestamp}:F>" in calls["post"][-1]["content"]
    assert "終了日時:" not in calls["post"][0]["content"]
    assert calls["post"][-1]["allowed_mentions"]["replied_user"] is False


@pytest.mark.parametrize("stale_key", [QUEUE, "discord:snapshot"])
def test_stale_previous_notice_does_not_replace_new_pending_revision(monkeypatch, stale_key):
    env, events, calls, failures = prepare_recurring(monkeypatch)
    assert poll(env)["ok"]
    change_schedule(events[0], day=2)
    failures["post"] = 1
    assert poll(env)["pending_changes"] == 1
    stale_value = env.STATE_KV.data[stale_key]
    change_schedule(events[0], day=3)
    failures["post"] = 1
    assert poll(env)["pending_changes"] == 1
    original_get = env.STATE_KV.get

    async def get(key):
        return stale_value if key == stale_key else await original_get(key)

    monkeypatch.setattr(env.STATE_KV, "get", get)
    assert poll(env)["pending_changes"] == 0
    assert len(calls["post"]) == 4
    assert calls["post"][3] == calls["post"][2]
    assert calls["post"][3]["message_reference"]["message_id"] == "message-1"
    assert len(calls["reaction"]) == 1


def test_previously_posted_change_does_not_retry_legacy_reaction(monkeypatch):
    env, events, calls, failures = prepare_recurring(monkeypatch)
    assert poll(env)["ok"]
    change_schedule(events[0])
    failures["post"] = 1
    assert poll(env)["pending_changes"] == 1
    state = StateStore(env)
    pending = asyncio.run(state.get_json(QUEUE))
    assert isinstance(pending, list)
    pending[0]["notification"]["message_id"] = "legacy-change-post"
    asyncio.run(state.put_json(QUEUE, pending))

    assert poll(env)["pending_changes"] == 0

    assert len(calls["post"]) == 2
    assert len(calls["reaction"]) == 1


@pytest.mark.parametrize("status,recurring", [(200, True), (404, False), (410, False), (503, False)])
def test_retired_google_occurrence_is_checked_before_deleting_google(monkeypatch, status, recurring):
    api = prepare_managed_api(monkeypatch)
    assert api.poll()["ok"]
    api.events.clear()
    state = StateStore(api.env)
    recurring_state = asyncio.run(state.get_json("sync:google_recurring"))
    assert isinstance(recurring_state, dict)
    recurring_state["series"]["google-series"]["selected_id"] = "next-occurrence"
    asyncio.run(state.put_json("sync:google_recurring", recurring_state))
    google_gets = []

    async def fetch(url, options=None):
        if "googleapis.com" in url and (options or {}).get("method") == "GET":
            google_gets.append(url)
            return Response(json.dumps({"id": "google-occurrence", **(
                {"recurringEventId": "google-series"} if recurring else {}
            )}), status=status)
        return await api.fetch(url, options)

    monkeypatch.setattr(sync, "fetch", fetch)
    result = api.poll()

    assert len(google_gets) == 1
    assert result["ok"] is (status != 503)
    assert "google-occurrence" in api.google
    assert not any(method == "DELETE" and "googleapis.com" in url
                   for method, url, _ in api.requests)
