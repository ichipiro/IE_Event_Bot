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
@pytest.mark.parametrize("first_gap", [False, True])
def test_gap_is_not_a_deletion_when_index_is_unavailable(monkeypatch, key, first_gap):
    env, events, calls, _ = prepare_recurring(monkeypatch)
    assert poll(env)["ok"]
    event = events.pop()
    if not first_gap:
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


@pytest.mark.parametrize("key", ["sync:google_recurring", "map:gcal_discord", "different_parent"])
def test_first_gap_with_partial_index_preserves_pending_reply(monkeypatch, key):
    env, events, calls, failures = prepare_recurring(monkeypatch)
    assert poll(env)["ok"]
    change_schedule(events[0])
    failures["post"] = 1
    assert poll(env)["pending_changes"] == 1
    event = events.pop()
    kv = env.STATE_KV.data
    different_parent = key == "different_parent"
    if different_parent:
        key = "sync:google_recurring"
    snapshot, pending, index = kv["discord:snapshot"], kv[QUEUE], kv[key]
    data = json.loads(index)
    if different_parent:
        data["series"]["other"] = {"selected_id": "google-occurrence"}
        data["series"]["google-series"]["selected_id"] = ""
    elif key == "sync:google_recurring":
        del data["series"]["google-series"]
    else:
        del data["google-occurrence"]
    kv[key] = json.dumps(data)
    assert not poll(env)["ok"]
    assert not calls["delete"] and (kv["discord:snapshot"], kv[QUEUE]) == (snapshot, pending)
    kv[key] = index
    assert poll(env)["missing_selected"] == 1
    events.append(event)
    assert poll(env)["pending_changes"] == 0
    assert len(calls["post"]) == 3 and calls["post"][-1] == calls["post"][-2]
    assert calls["post"][-1]["message_reference"]["message_id"] == "message-1"


def test_wrong_calendar_registry_cannot_turn_first_gap_into_delete(monkeypatch):
    env, events, calls, _ = prepare_recurring(monkeypatch)
    assert poll(env)["ok"]
    event = events.pop()
    previous = env.STATE_KV.data["discord:snapshot"]
    select_occurrence(env, calendar_id="different-calendar")
    assert not poll(env)["ok"]
    assert not calls["delete"] and env.STATE_KV.data["discord:snapshot"] == previous
    select_occurrence(env)
    events.append(event)
    assert poll(env)["created"] == 0 and len(calls["post"]) == 1


@pytest.mark.parametrize("scope_key", ["GOOGLE_CALENDAR_ID", "DISCORD_GUILD_ID"])
def test_new_scope_does_not_compare_selection_with_old_parent(monkeypatch, scope_key):
    env, events, calls, _ = prepare_recurring(monkeypatch)
    assert poll(env)["ok"]
    setattr(env, scope_key, "new-scope")
    state = StateStore(env)
    asyncio.run(state.put_json("sync:google_recurring", {
        "version": 1, "calendar_id": env.GOOGLE_CALENDAR_ID,
        "series": {"new-series": {"selected_id": "google-occurrence"}},
    }))
    assert poll(env)["ok"] and len(calls["post"]) == 1
    saved = json.loads(asyncio.run(state.get_discord_snapshot())[events[0]["id"]])
    assert saved["_selected_occurrence"][1:] == ["new-series", "google-occurrence"]


def test_legacy_gap_keeps_original_until_delete_budget_is_available(monkeypatch):
    env, events, calls, _ = prepare_recurring(monkeypatch)
    env.DISCORD_NOTION_MAX_CHANGES_PER_RUN = "1"
    assert poll(env)["ok"]
    state = StateStore(env)
    event = events.pop()
    snapshot = asyncio.run(state.get_discord_snapshot())
    row = json.loads(snapshot[event["id"]])
    del row["_selected_occurrence"]
    asyncio.run(state.set_discord_snapshot({event["id"]: json.dumps(row, sort_keys=True, ensure_ascii=False)}))
    asyncio.run(state.put_json("sync:google_recurring", {"version": 1, "calendar_id": env.GOOGLE_CALENDAR_ID, "series": {}}))
    events.append({"id": "single", "name": "交流会", "status": 1})
    reads = []

    async def token(*_args):
        reads.append(True)
        return None

    monkeypatch.setattr(sync, "get_google_access_token", token)
    result = poll(env)
    assert result["ok"] and result["pending_changes"] == 1 and calls["upsert"] == ["single"]
    assert not reads and not calls["delete"]
    saved = asyncio.run(state.get_discord_snapshot())
    assert json.loads(saved[event["id"]]) == row
    select_occurrence(env)
    events.append(event)
    assert poll(env)["created"] == 0 and len(calls["post"]) == 2


@pytest.mark.parametrize("unregistered", [False, True])
def test_single_deletion_checks_google_and_internal_page_only_once(monkeypatch, unregistered):
    api = VisibilityAPI(monkeypatch)
    api.env.GOOGLE_RECURRING_NEXT_ONLY = "true"
    if unregistered:
        # 開始済みでDiscordに登録しなかった別系列。単発はGoogle作成時の由来情報で確認できる。
        select_occurrence(api.env)
        asyncio.run(StateStore(api.env).set_gcal_discord_map({}))
    assert api.poll()["ok"]
    api.requests.clear()
    api.events.clear()
    reads = []

    async def fetch(url, options):
        if "googleapis.com" in url and options["method"] == "GET":
            reads.append(url)
            return Response(json.dumps({**api.google["google-1"], "status": "confirmed"}))
        return await api.fetch(url, options)

    monkeypatch.setattr(sync, "fetch", fetch)
    assert api.poll()["ok"] and not api.google and not api.public_pages()
    queries = [url for _, url, _ in api.requests if url.endswith("/query") and api.env.NOTION_EVENT_INTERNAL_ID in url]
    assert len(queries) == len(reads) == 1


@pytest.mark.parametrize("origin", [None, "another-discord-event"])
def test_unmapped_page_links_alone_do_not_authorize_google_delete(monkeypatch, origin):
    api = VisibilityAPI(monkeypatch)
    api.env.GOOGLE_RECURRING_NEXT_ONLY = "true"
    assert api.poll()["ok"]
    api.events.clear()
    snapshot = asyncio.run(StateStore(api.env).get_discord_snapshot())
    pages = deepcopy(api.pages)
    api.writes.clear()

    async def fetch(url, options):
        if "googleapis.com" in url and options["method"] == "GET":
            event: dict = {"id": "google-1", "status": "confirmed"}
            if origin:
                event["extendedProperties"] = {"private": {"ie_origin": "discord", "ie_discord_event_id": origin}}
            return Response(json.dumps(event))
        return await api.fetch(url, options)

    monkeypatch.setattr(sync, "fetch", fetch)
    result = api.poll()
    assert not api.writes and api.pages == pages
    assert not result["ok"] and result["processed_changes"] == 0
    assert asyncio.run(StateStore(api.env).get_discord_snapshot()) == snapshot


@pytest.mark.parametrize("google_writes", [True, False])
def test_unmapped_discord_single_can_be_deleted_with_only_internal_page(monkeypatch, google_writes):
    api = VisibilityAPI(monkeypatch)
    api.env.GOOGLE_RECURRING_NEXT_ONLY = "true"
    api.env.NOTION_EVENT_ID = ""
    api.env.DISCORD_TOKEN = "test-discord"
    api.env.DISCORD_TO_GOOGLE_SYNC_ENABLED = str(google_writes)
    assert api.poll()["ok"]
    api.events.clear()

    async def fetch(url, options):
        if options["method"] == "GET":
            if "googleapis.com" in url:
                return Response(json.dumps(api.google["google-1"]))
            if url.endswith("/scheduled-events/discord-one"):
                return Response("{}", status=404)
        return await api.fetch(url, options)

    monkeypatch.setattr(sync, "fetch", fetch)
    assert api.poll()["ok"]
    assert api.pages["page-1"]["archived"] and not api.google
    assert not asyncio.run(StateStore(api.env).get_discord_snapshot())


def test_registration_off_does_not_block_unrelated_single_deletion(monkeypatch):
    env, events, calls, _ = prepare_recurring(monkeypatch)
    env.EVENT_SETTINGS_ENABLED = "true"
    env.SYNC_COORDINATOR = make_sync_coordinator_namespace()
    state = StateStore(env)
    asyncio.run(state.save_series_rule("google-series", 0, EventOptions(discord=False)))
    asyncio.run(state.set_gcal_discord_map({}))
    events[:] = [{"id": "single", "name": "交流会", "status": 1}]
    assert poll(env)["ok"]
    events.clear()
    assert poll(env)["ok"] and calls["delete"] == ["single"]


def test_delayed_indexes_do_not_erase_deferred_selection(monkeypatch):
    env, events, calls, _ = prepare_recurring(monkeypatch)
    env.DISCORD_NOTION_MAX_CHANGES_PER_RUN = "1"
    assert poll(env)["ok"]
    event = events.pop()
    kv = env.STATE_KV.data
    before = json.loads(kv["discord:snapshot"])[event["id"]]
    state = StateStore(env)
    asyncio.run(state.set_gcal_discord_map({}))
    asyncio.run(state.put_json("sync:google_recurring", {"version": 1, "calendar_id": env.GOOGLE_CALENDAR_ID, "series": {}}))
    events.append({"id": "single", "name": "交流会", "status": 1})
    result = poll(env)
    assert result["ok"] and result["pending_changes"] == 1 and not calls["delete"]
    assert json.loads(kv["discord:snapshot"])[event["id"]] == before
    select_occurrence(env)
    assert poll(env)["missing_selected"] == 1
    events.append(event)
    assert poll(env)["created"] == 0 and len(calls["post"]) == 2


@pytest.mark.parametrize("link", ["", "single"])
def test_missing_parent_with_live_page_is_not_a_cancellation(monkeypatch, link):
    api = prepare_managed_api(monkeypatch)
    api.env.DISCORD_TO_GOOGLE_SYNC_ENABLED = "false"
    assert api.poll()["ok"]
    api.events.clear()
    state = StateStore(api.env)
    snapshot = asyncio.run(state.get_discord_snapshot())
    asyncio.run(state.set_gcal_discord_map({}))
    asyncio.run(state.put_json("sync:google_recurring", {"version": 1, "calendar_id": api.env.GOOGLE_CALENDAR_ID, "series": {}}))
    # 外部ページがなく、内部リンクも壊れていても、前回選出とページの存在が取消と矛盾する。
    api.seed_page("internal-existing", api.env.NOTION_EVENT_INTERNAL_ID, "discord-one", link)

    async def fetch(url, options):
        if "googleapis.com" in url and options["method"] == "GET":
            return Response(json.dumps({"id": "single", "status": "confirmed"}))
        return await api.fetch(url, options)

    monkeypatch.setattr(sync, "fetch", fetch)
    result = api.poll()
    assert not api.pages["internal-existing"].get("archived")
    assert not result["ok"] and result["processed_changes"] == 0
    assert asyncio.run(state.get_discord_snapshot()) == snapshot


def test_parent_cancellation_retires_unconfigured_selection(monkeypatch):
    env, events, calls, _ = prepare_recurring(monkeypatch)
    assert poll(env)["ok"]
    events.clear()
    assert poll(env)["missing_selected"] == 1
    state = StateStore(env)
    asyncio.run(state.set_gcal_discord_map({}))
    asyncio.run(state.put_json("sync:google_recurring", {"version": 1, "calendar_id": env.GOOGLE_CALENDAR_ID, "series": {}}))
    assert poll(env)["ok"] and not asyncio.run(state.get_discord_snapshot())
    assert calls["delete"] == ["event-0"] and len(calls["post"]) == 1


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


@pytest.mark.parametrize("schedule", [
    {},
    {"start": {"dateTime": "2001-01-01T01:00:00Z"}},
    {"start": {"date": "2099-01-01"}, "end": {"date": "2099-01-02"}},
])
def test_unselected_row_alone_cannot_retire_occurrence(monkeypatch, schedule):
    api = prepare_managed_api(monkeypatch)
    assert api.poll()["ok"]
    state = StateStore(api.env)
    snapshot = asyncio.run(state.get_discord_snapshot())
    registry = asyncio.run(state.get_json("sync:google_recurring"))
    assert isinstance(registry, dict)
    registry["series"]["google-series"]["selected_id"] = ""
    asyncio.run(state.put_json("sync:google_recurring", registry))
    api.events.clear()
    api.writes.clear()

    async def fetch(url, options):
        if "googleapis.com" in url and options["method"] == "GET":
            return Response(json.dumps({**api.google["google-occurrence"], "status": "confirmed", **schedule}))
        return await api.fetch(url, options)

    monkeypatch.setattr(sync, "fetch", fetch)
    result = api.poll()
    assert not api.writes and not result["ok"] and result["processed_changes"] == 0
    assert asyncio.run(state.get_discord_snapshot()) == snapshot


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
                {"recurringEventId": "google-series", "status": "confirmed",
                 "start": {"date": "2001-01-01"}, "end": {"date": "2001-01-02"}} if recurring else {}
            )}), status=status)
        return await api.fetch(url, options)

    monkeypatch.setattr(sync, "fetch", fetch)
    result = api.poll()

    assert len(google_gets) == 1
    assert result["ok"] is (status != 503)
    assert "google-occurrence" in api.google
    assert not any(method == "DELETE" and "googleapis.com" in url
                   for method, url, _ in api.requests)
