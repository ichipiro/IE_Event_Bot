"""Googleの選出中繰返し回だけが日時変更を再通知する。"""

import asyncio
import json
from copy import deepcopy

import pytest

import discord_notion_sync as sync
import jobs
from discord_retry_state import split_snapshot
from event_settings import EventOptions
from tests.fakes import make_sync_coordinator_namespace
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
    env.EVENT_CREATE_CHANNEL_ID = "channel"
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
    assert calls["post_channels"] == ["channel", "channel"]
    assert calls["reaction"] == [
        "/channels/channel/messages/message-1/reactions/%E2%9C%85/@me",
    ]
    assert calls["post"][1]["allowed_mentions"] == {
        "parse": [], "roles": ["role"], "replied_user": False,
    }


@pytest.mark.parametrize("with_original", [True, False])
def test_private_series_without_migration_keeps_normal_reply_policy(monkeypatch, with_original):
    env, events, calls, _ = prepare_recurring(monkeypatch)
    env.EVENT_SETTINGS_ENABLED = "true"
    env.SYNC_COORDINATOR = make_sync_coordinator_namespace()
    state = StateStore(env)
    asyncio.run(state.save_series_rule("google-series", 0, EventOptions(public=False, creation_channel="321")))
    assert poll(env)["ok"]
    if not with_original:
        observed, _ = split_snapshot(asyncio.run(state.get_discord_snapshot()))
        asyncio.run(state.set_discord_snapshot(observed))
    change_schedule(events[0])
    assert poll(env)["ok"]
    assert calls["post_channels"] == ["321", "321"]
    expected = {"message_id": "message-1", "fail_if_not_exists": False} if with_original else None
    assert calls["post"][-1].get("message_reference") == expected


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


@pytest.mark.parametrize("rescheduled", [False, True])
def test_reappearing_selection_keeps_original_without_reposting(monkeypatch, rescheduled):
    env, events, calls, _ = prepare_recurring(monkeypatch)
    assert poll(env)["ok"]
    event = events.pop()
    for _ in range(2):
        result = poll(env)
        assert result["deleted"] == result["processed_changes"] == 0
        assert result["missing_selected"] == 1
        saved = asyncio.run(StateStore(env).get_discord_snapshot())
        assert json.loads(saved[event["id"]])["_creation_notice"]["message_id"] == "message-1"
    if rescheduled:
        change_schedule(event)
    events.append(event)
    assert poll(env)["created"] == 0
    assert poll(env)["processed_changes"] == 0
    assert not calls["delete"] and len(calls["reaction"]) == 1
    assert len(calls["post"]) == (2 if rescheduled else 1)
    if rescheduled:
        assert calls["post"][-1]["message_reference"]["message_id"] == "message-1"


@pytest.mark.parametrize("failure", ["post", "reaction", "change", "following"])
@pytest.mark.parametrize("lost", [None, QUEUE, "discord:snapshot"])
def test_selected_gap_preserves_pending_without_using_change_budget(monkeypatch, failure, lost):
    env, events, calls, failures = prepare_recurring(monkeypatch)
    env.DISCORD_NOTION_MAX_CHANGES_PER_RUN = "1"
    if failure == "change":
        assert poll(env)["ok"]
        change_schedule(events[0])
        failures["post"] = 1
    elif failure == "following":
        failures["reaction"] = 2
        assert poll(env)["pending_changes"] == 1
        change_schedule(events[0])
    else:
        failures[failure] = 1
    assert poll(env)["pending_changes"] == 1
    saved = json.loads(env.STATE_KV.data[QUEUE])
    if lost:
        del env.STATE_KV.data[lost]
    event = events.pop()
    events.append({"id": "single", "name": "交流会", "status": 1})
    gap = poll(env)
    assert calls["upsert"] == ["single"] and not calls["delete"]
    assert gap["pending_changes"] == 1 and gap["deleted"] == 0
    assert json.loads(env.STATE_KV.data[QUEUE]) == saved
    assert split_snapshot(asyncio.run(StateStore(env).get_discord_snapshot()))[1] == saved
    before = deepcopy(calls)
    assert poll(env)["processed_changes"] == 0 and calls == before
    events.append(event)
    assert poll(env)["pending_changes"] == int(failure == "following")
    assert poll(env)["pending_changes"] == 0
    if failure in ("change", "following"):
        assert calls["post"][-1]["message_reference"]["message_id"] == "message-1"
    if failure == "reaction":
        assert calls["post"] == before["post"]


def test_stale_delete_cannot_discard_pending_reply_during_gap(monkeypatch):
    env, events, calls, failures = prepare_recurring(monkeypatch)
    assert poll(env)["ok"]
    change_schedule(events[0])
    failures["post"] = 1
    assert poll(env)["pending_changes"] == 1
    event = events.pop()
    kv = env.STATE_KV.data
    pending = json.loads(kv[QUEUE])
    kv[QUEUE] = json.dumps([{"id": event["id"], "op": "delete"}])

    assert poll(env)["processed_changes"] == 0
    assert json.loads(kv[QUEUE]) == pending
    events.append(event)
    assert poll(env)["pending_changes"] == 0
    assert len(calls["post"]) == 3 and calls["post"][-1] == calls["post"][-2]


@pytest.mark.parametrize("rescheduled", [False, True])
def test_stale_creation_retry_cannot_repost_after_gap(monkeypatch, rescheduled):
    env, events, calls, failures = prepare_recurring(monkeypatch)
    failures["post"] = 1
    assert poll(env)["pending_changes"] == 1
    kv = env.STATE_KV.data
    stale = kv[QUEUE]
    assert poll(env)["pending_changes"] == 0
    event = events.pop()
    kv[QUEUE] = stale
    assert poll(env)["missing_selected"] == 1
    if rescheduled:
        change_schedule(event)
    events.append(event)

    assert poll(env)["pending_changes"] == 0
    assert len(calls["post"]) == 2 + int(rescheduled) and len(calls["reaction"]) == 1
    if rescheduled:
        assert calls["post"][-1]["message_reference"]["message_id"] == "message-2"


@pytest.mark.parametrize("key", ["sync:google_recurring", "map:gcal_discord"])
def test_gap_is_not_a_deletion_when_index_is_unavailable(monkeypatch, key):
    env, events, calls, _ = prepare_recurring(monkeypatch)
    assert poll(env)["ok"]
    event = events.pop()
    assert poll(env)["missing_selected"] == 1
    kv = env.STATE_KV.data
    snapshot = kv["discord:snapshot"]
    index = kv.pop(key)
    assert not poll(env)["ok"]
    change_schedule(event)
    events.append(event)
    assert not poll(env)["ok"]
    assert not calls["delete"] and not calls["upsert"] and kv["discord:snapshot"] == snapshot
    kv[key] = index
    assert poll(env)["ok"] and len(calls["post"]) == 2
    assert calls["post"][-1]["message_reference"]["message_id"] == "message-1"


def test_first_listing_after_registration_still_creates_once(monkeypatch):
    env, events, calls, _ = prepare_recurring(monkeypatch)
    event = events.pop()
    assert poll(env)["ok"] and not asyncio.run(StateStore(env).get_discord_snapshot())
    events.append(event)
    assert poll(env)["created"] == 1 and poll(env)["created"] == 0
    assert len(calls["post"]) == 1


def test_gap_ends_on_completion_or_selection_change(monkeypatch):
    env, events, calls, _ = prepare_recurring(monkeypatch)
    assert poll(env)["ok"]
    event = events.pop()
    assert poll(env)["deleted"] == 0
    events.append({**event, "status": 3})
    assert poll(env)["ok"]
    events.clear()
    assert poll(env)["deleted"] == 0 and not calls["delete"]
    assert not asyncio.run(StateStore(env).get_discord_snapshot())
    events.append(event)
    assert poll(env)["ok"]
    events.clear()
    assert poll(env)["deleted"] == 0
    select_occurrence(env, selected_id="next-occurrence")
    assert poll(env)["deleted"] == 1 and calls["delete"] == [event["id"]]


def test_reminder_waits_for_poll_to_reconcile_reappearing_event(monkeypatch):
    from datetime import datetime, timedelta

    env, events, _, _ = prepare_recurring(monkeypatch)
    env.EVENT_SETTINGS_ENABLED = "true"
    env.SYNC_COORDINATOR = make_sync_coordinator_namespace()
    env.REMINDER_CHANNEL_ID, env.REMINDER_ROLE_ID = "301", "401"
    asyncio.run(StateStore(env).save_series_rule("google-series", 0, EventOptions(reminder_channel="201")))
    assert poll(env)["ok"]
    event = events.pop()
    assert poll(env)["ok"]
    events.append(event)
    sent = []

    async def send(_env, channel, *_args, **_kwargs):
        sent.append(channel)
        return True

    def remind():
        now = datetime.fromisoformat(event["scheduled_start_time"]) - timedelta(days=1)
        return asyncio.run(jobs._run_reminder_events(env, StateStore(env), events, now_utc=now, send_message=send))

    assert remind() and not sent and "reminder_cache" not in env.STATE_KV.data
    assert poll(env)["ok"] and remind() and remind() and sent == ["201"]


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
