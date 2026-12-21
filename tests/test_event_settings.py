"""シリーズ設定の保存、再選出、Discordだけの取り下げを代替APIで検証する。"""

import asyncio
import json
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest

import discord_notion_sync
import google_apply_sync
from discord_event_settings import settings_view
from event_settings import EventOptions, SettingsError, settings_scope
from google_recurring import RECURRING_STATE_KEY
from state import StateStore
from tests.fakes import MemoryKV, make_sync_coordinator_namespace
from tests.test_google_recurring_end_to_end import DISCORD_EVENTS_PATH, RecurringScenario, response
from tests.test_notion_schedule_end_to_end import REQUESTED_START, ScheduleScenario, instant


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def env():
    return SimpleNamespace(
        GOOGLE_CALENDAR_ID="calendar", DISCORD_GUILD_ID="100", STATE_KV=MemoryKV(),
        SYNC_COORDINATOR=make_sync_coordinator_namespace(), GOOGLE_RECURRING_NEXT_ONLY="true",
        EVENT_SETTINGS_ENABLED="true",
    )


@pytest.mark.parametrize("values", [
    {"public": 0}, {"discord": "false"}, {"creation": None}, {"reminder": 1}, {"same_day": "yes"},
    {"hour": -1}, {"hour": 24}, {"hour": True}, {"hour": 1.5}, {"creation_channel": "news"},
    {"reminder_channel": "0"}, {"creation_channel": "1" * 21},
])
def test_invalid_options_are_rejected(values):
    with pytest.raises(SettingsError):
        EventOptions(**values)


def test_scoped_rule_checks_lock_revision_and_notice_revision(env):
    state = StateStore(env)
    assert run(state.get_series_rules()) == {}
    options = EventOptions(public=False, creation_channel="501")
    run(state.save_series_rule("series", 0, options))
    with pytest.raises(SettingsError, match="conflict"):
        run(state.save_series_rule("series", 0, EventOptions()))
    run(state.save_series_rule("series", 1, replace(options, hour=20, reminder=False)))
    rule = run(state.get_series_rules())["series"]
    assert (rule.revision, rule.notice_revision, rule.projection_revision) == (2, 1, 1)
    stub = env.SYNC_COORDINATOR.stub
    run(stub.sync_state(json.dumps({"action": "acquire", "owner": "sync", "ttl_seconds": 30})))
    with pytest.raises(SettingsError, match="sync_in_progress"):
        run(state.save_series_rule("series", 2, EventOptions()))
    assert run(state.get_series_rules())["series"] == rule
    env.DISCORD_GUILD_ID = "101"
    assert run(state.get_series_rules()) == {}
    env.DISCORD_GUILD_ID = "100"
    env.GOOGLE_CALENDAR_ID = "another"
    assert run(state.get_series_rules()) == {}
    assert not env.STATE_KV.data


def test_settings_require_sync_lock(env):
    env.SYNC_DO_LOCK_ENABLED = "false"
    with pytest.raises(SettingsError, match="unavailable"):
        run(StateStore(env).save_series_rule("series", 0, EventOptions(discord=False)))
    assert not env.SYNC_COORDINATOR.stub.durable_object.ctx.storage.data


@pytest.mark.parametrize("raw", ["{", "[]", '{"series":{"options":{}}}', "jsundefined", "jsnull", 4])
def test_malformed_storage_does_not_fall_back_to_public(env, raw):
    storage = env.SYNC_COORDINATOR.stub.durable_object.ctx.storage
    storage.data[f"event-settings:{settings_scope(env)}"] = raw
    with pytest.raises(SettingsError):
        run(StateStore(env).get_series_rules())


@pytest.mark.parametrize("key", [RECURRING_STATE_KEY, "map:gcal_discord"])
@pytest.mark.parametrize("raw", ["{", "null", "[]", "jsnull", "jsundefined", "", '{"first":123}'])
def test_corrupt_index_prevents_initial_save(env, key, raw):
    env.STATE_KV.data[RECURRING_STATE_KEY] = json.dumps({
        "version": 1, "calendar_id": "calendar", "series": {"series": {"selected_id": "first"}},
    })
    env.STATE_KV.data[key] = raw
    with pytest.raises(SettingsError, match="registry_invalid"):
        run(StateStore(env).save_series_rule("series", 0, EventOptions(discord=False)))
    assert not run(StateStore(env).get_series_rules())


@pytest.mark.parametrize("key,raw", [
    (RECURRING_STATE_KEY, "{"), (RECURRING_STATE_KEY, "{}"),
    (RECURRING_STATE_KEY, '{"version":true,"calendar_id":"test-calendar","series":{}}'),
    (RECURRING_STATE_KEY, '{"version":1,"calendar_id":"test-calendar","series":{"test-series":'
                          '{"selected_id":"first","apply_pending":0}}}'),
    ("map:gcal_discord", "{"), ("map:gcal_discord", '{"first":" "}'),
])
def test_corrupt_index_stops_sync_without_overwriting_it(monkeypatch, key, raw):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    change(scenario, public=False, discord=False)
    scenario.google_changes = []
    kv = scenario.worker.env.STATE_KV.data
    cursor = kv["sync:updated_min"]
    kv[key] = raw
    status, result = scenario.manual()
    assert status == 500 and result["discord_notion"]["error"] == "event_settings_registry_invalid"
    assert result["notion_schedule"]["errors"] == ["event_settings_registry_invalid"]
    assert kv[key] == raw and kv["sync:updated_min"] == cursor
    assert not scenario.deletes and len(scenario.messages) == 1
    assert len(active(scenario, "public-db")) == 1


@pytest.mark.parametrize("key", [RECURRING_STATE_KEY, "map:gcal_discord"])
def test_corrupt_index_blocks_changes_to_saved_rule(env, key):
    state = StateStore(env)
    run(state.save_series_rule("series", 0, EventOptions(public=False)))
    original = run(state.get_series_rules())
    env.STATE_KV.data[key] = "null"
    with pytest.raises(SettingsError, match="registry_invalid"):
        run(state.save_series_rule("series", 1, EventOptions()))
    assert run(state.get_series_rules()) == original


@pytest.mark.parametrize("value", ["jsnull", "jsundefined"])
def test_real_js_absence_allows_initial_save(env, value):
    class Missing:
        def __str__(self):
            return value

    env.STATE_KV.data.update({RECURRING_STATE_KEY: Missing(), "map:gcal_discord": Missing()})
    state = StateStore(env)
    run(state.save_series_rule("series", 0, EventOptions(public=False)))
    assert not run(state.get_series_rules())["series"].options.public


def test_disabled_settings_preserve_previous_kv_fallback(env):
    env.EVENT_SETTINGS_ENABLED = "false"
    env.STATE_KV.data.update({RECURRING_STATE_KEY: "{", "map:gcal_discord": "[]"})
    state = StateStore(env)
    assert run(state.get_json(RECURRING_STATE_KEY)) is None
    assert run(state.get_gcal_discord_map()) == {}


def test_valid_change_of_calendar_still_rebuilds_the_registry(monkeypatch):
    scenario = RecurringScenario(monkeypatch)
    env = scenario.worker.env
    env.STATE_KV.data[RECURRING_STATE_KEY] = json.dumps({"version": 1, "calendar_id": "old", "series": {}})
    env.STATE_KV.data["sync:updated_min"] = "2100-01-01T00:00:00Z"
    scenario.run_manual()
    assert json.loads(env.STATE_KV.data[RECURRING_STATE_KEY])["calendar_id"] == env.GOOGLE_CALENDAR_ID
    assert env.STATE_KV.data["sync:updated_min"] == "2099-04-10T12:00:00Z"
    assert scenario.notion_google_ids() == ["first"]


def test_settings_are_required_before_applying_or_advancing(monkeypatch):
    scenario = ScheduleScenario(monkeypatch)
    env = scenario.worker.env
    env.SYNC_COORDINATOR.stub.durable_object.ctx.storage.data[f"event-settings:{settings_scope(env)}"] = "{"
    status, result = scenario.manual()
    assert status == 500 and not result["ok"]
    assert not scenario.discord and not scenario.notion and not scenario.messages
    assert RECURRING_STATE_KEY not in env.STATE_KV.data
    assert "sync:updated_min" not in env.STATE_KV.data


def change(scenario, **changes):
    state = StateStore(scenario.worker.env)
    rule = run(state.get_series_rules()).get("test-series")
    options = replace(rule.options if rule else EventOptions(), **changes)
    run(state.save_series_rule("test-series", rule.revision if rule else 0, options))


def active(scenario, database):
    return [page for page in scenario.notion.values()
            if page["parent"]["database_id"] == database and not page.get("archived")]


def test_visibility_and_discord_are_independent_without_google_changes(monkeypatch):
    scenario = RecurringScenario(monkeypatch)
    env = scenario.worker.env
    scenario.run_manual()
    scenario.google_changes = []
    change(scenario, public=False)
    scenario.run_cron()
    assert not active(scenario, "public-db") and len(active(scenario, "internal-db")) == 1
    assert list(scenario.discord) == ["discord-1"] and len(scenario.messages) == 1
    change(scenario, public=True, discord=False, creation_channel="567")
    old_snapshot = env.STATE_KV.data["discord:snapshot"]
    scenario.run_manual()
    assert not scenario.discord and scenario.deletes == ["discord-1"]
    assert not run(StateStore(env).get_gcal_discord_map())
    for database in ("internal-db", "public-db"):
        [page] = active(scenario, database)
        assert google_apply_sync._notion_extract_rich_text(page, "メッセージID") == "first"
    # 古いsnapshot・削除キューが再び読めてもGoogleや両Notionページへ波及しない。
    env.STATE_KV.data["discord:snapshot"] = old_snapshot
    env.STATE_KV.data["sync:discord_notion_queue"] = json.dumps([{"op": "delete", "id": "discord-1"}])
    scenario.run_manual()
    assert len(scenario.messages) == 1 and scenario.notion_google_ids() == ["first"]
    assert scenario.deletes == ["discord-1"]
    change(scenario, discord=True)
    scenario.run_cron()
    scenario.run_cron()
    assert list(scenario.discord) == ["discord-2"]
    assert scenario.notion_google_ids() == ["first"]
    assert [msg["channel"] for msg in scenario.messages] == ["default-channel", "567"]
    assert run(StateStore(env).get_gcal_discord_map()) == {"first": "discord-2"}


def test_first_save_suppresses_reverse_sync_even_if_mapping_is_not_visible(monkeypatch):
    scenario = RecurringScenario(monkeypatch)
    scenario.run_manual()
    env = scenario.worker.env
    change(scenario, discord=False, public=False)
    env.STATE_KV.data.pop("map:gcal_discord")
    env.STATE_KV.data.pop("discord:snapshot")
    result = run(discord_notion_sync.run_discord_notion_poll_sync(env, StateStore(env)))
    assert result["ok"] and not result["processed_changes"]
    assert len(scenario.messages) == 1 and not scenario.deletes
    scenario.google_changes = []
    scenario.run_cron()
    assert scenario.deletes == ["discord-1"] and not active(scenario, "public-db")
    assert len(active(scenario, "internal-db")) == 1


def test_missing_mapping_at_first_save_pauses_reverse_sync_until_it_arrives(monkeypatch):
    scenario = RecurringScenario(monkeypatch)
    scenario.run_manual()
    env = scenario.worker.env
    mapping = env.STATE_KV.data.pop("map:gcal_discord")
    env.STATE_KV.data.pop("discord:snapshot")
    change(scenario, public=False, discord=False)
    applied = []

    async def upsert(_env, event, _token):
        applied.append(event["id"])
        return True

    result = run(discord_notion_sync.run_discord_notion_poll_sync(env, StateStore(env), upsert_runner=upsert))
    assert not result["ok"] and result["processed_changes"] == 0
    assert not applied and len(scenario.messages) == 1
    assert "discord:snapshot" not in env.STATE_KV.data
    env.STATE_KV.data["map:gcal_discord"] = mapping
    scenario.google_changes = []
    scenario.run_manual()
    scenario.run_manual()
    assert scenario.deletes == ["discord-1"] and len(scenario.messages) == 1
    assert len(active(scenario, "internal-db")) == 1 and not active(scenario, "public-db")


@pytest.mark.parametrize("discord", [True, False])
@pytest.mark.parametrize("stale", [None, "{}", '{"other":"discord-2"}'])
def test_first_save_waits_for_missing_map_even_without_notion_links(monkeypatch, discord, stale):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.google_changes = []
    env = scenario.worker.env
    kv = env.STATE_KV.data
    mapping = kv.pop("map:gcal_discord")
    if stale is not None:
        kv["map:gcal_discord"] = stale
    for page in scenario.notion.values():
        page["properties"].pop("メッセージID")
    change(scenario, public=False, discord=discord)
    cursor = kv["sync:updated_min"]
    for _ in range(2):
        status, result = scenario.manual()
        assert status == 500 and result["google_apply"]["error"] == "event_settings_binding_pending"
        assert kv.get("map:gcal_discord") == stale and kv["sync:updated_min"] == cursor
        assert list(scenario.discord) == ["discord-1"] and not scenario.deletes
        assert run(StateStore(env).get_series_rules())["test-series"].binding_pending
        assert len(active(scenario, "public-db")) == 1
    kv["map:gcal_discord"] = mapping
    scenario.run_manual()
    assert list(scenario.discord) == (["discord-1"] if discord else [])
    assert not run(StateStore(env).get_series_rules())["test-series"].binding_pending
    assert len(scenario.messages) == 1 and not active(scenario, "public-db")


def test_pending_binding_defers_notion_edits_until_recovery(monkeypatch):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    kv = scenario.worker.env.STATE_KV.data
    mapping = kv.pop("map:gcal_discord")
    change(scenario, discord=False)
    scenario.edit_date()
    status, result = scenario.manual()
    assert status == 500 and result["notion_schedule"]["errors"] == ["event_settings_binding_pending"]
    assert not scenario.schedule_patches and not scenario.deletes
    kv["map:gcal_discord"] = mapping
    scenario.run_manual()
    assert len(scenario.schedule_patches) == 1 and scenario.deletes == ["discord-1"]
    assert instant(scenario.instances["first"]["start"]["dateTime"]) == instant(REQUESTED_START)


def test_initial_save_can_register_a_genuinely_unregistered_occurrence(monkeypatch):
    scenario = RecurringScenario(monkeypatch)
    env = scenario.worker.env
    env.DISCORD_SYNC_ENABLED = "false"
    scenario.run_manual()
    assert not scenario.discord and json.loads(env.STATE_KV.data["map:gcal_discord"]) == {}
    change(scenario, creation_channel="987")
    assert not run(StateStore(env).get_series_rules())["test-series"].binding_pending
    env.DISCORD_SYNC_ENABLED = "true"
    scenario.google_changes = []
    scenario.run_manual()
    assert list(scenario.discord) == ["discord-1"]
    assert [message["channel"] for message in scenario.messages] == ["987"]
    assert not run(StateStore(env).get_series_rules())["test-series"].binding_pending


@pytest.mark.parametrize("queue_view", ["current", None, "[]", '[{"id":"other","status":"cancelled"}]'])
def test_initial_save_does_not_block_a_queued_first_registration(monkeypatch, queue_view):
    scenario = ScheduleScenario(monkeypatch)
    env = scenario.worker.env
    env.GOOGLE_APPLY_MAX_EVENTS_PER_RUN = "1"
    scenario.google_changes.append({"id": "earlier", "status": "cancelled"})
    scenario.run_manual()
    assert not scenario.discord
    kv = env.STATE_KV.data
    queue = kv["sync:google_apply_queue"]
    assert json.loads(queue)[0]["id"] == "first"
    scenario.google_changes = []
    if queue_view != "current":
        # 台帳だけが先に反映され、次の同期からもまだ残件が見えない。
        kv.pop("sync:google_apply_queue")
        if queue_view is not None:
            kv["sync:google_apply_queue"] = queue_view
        cursor = kv["sync:updated_min"]
        status, result = scenario.manual()
        assert kv.get("sync:google_apply_queue") == queue_view
        assert kv["sync:updated_min"] == cursor
        assert status == 500 and result["google_apply"]["error"] == "google_recurring_queue_pending"
        assert not scenario.discord and not scenario.messages
    with pytest.raises(SettingsError, match="binding_pending"):
        change(scenario, discord=False)
    assert not run(StateStore(env).get_series_rules())
    kv["sync:google_apply_queue"] = queue
    scenario.run_manual()
    assert list(scenario.discord) == ["discord-1"]
    change(scenario, discord=False)
    scenario.run_manual()
    assert scenario.deletes == ["discord-1"] and not scenario.discord


@pytest.mark.parametrize("cancelled", [False, True])
def test_delayed_queue_does_not_block_the_end_of_selection(monkeypatch, cancelled):
    scenario = RecurringScenario(monkeypatch)
    env = scenario.worker.env
    env.GOOGLE_APPLY_MAX_EVENTS_PER_RUN = "1"
    scenario.google_changes.append({"id": "earlier", "status": "cancelled"})
    scenario.run_manual()
    kv = env.STATE_KV.data
    assert json.loads(kv[RECURRING_STATE_KEY])["series"]["test-series"]["apply_pending"]
    kv.pop("sync:google_apply_queue")
    scenario.google_changes = [{"id": "test-series", "status": "cancelled"}] if cancelled else []
    scenario.now = datetime.fromisoformat("2099-04-14T10:00:00+09:00")
    scenario.run_manual()
    entries = json.loads(kv[RECURRING_STATE_KEY])["series"]
    if cancelled:
        assert not entries and not scenario.discord
    else:
        assert entries["test-series"]["selected_id"] == "second"
        assert "apply_pending" not in entries["test-series"]
        assert run(StateStore(env).get_gcal_discord_map()) == {"second": "discord-1"}


def test_failed_first_registration_waits_for_retry_even_if_queue_is_missing(monkeypatch):
    scenario = ScheduleScenario(monkeypatch)
    env = scenario.worker.env
    original = scenario.discord_api

    def fail_creation(method, path, body):
        if method == "POST" and path == DISCORD_EVENTS_PATH:
            return response({}, 503)
        return original(method, path, body)

    monkeypatch.setattr(scenario, "discord_api", fail_creation)
    status, result = scenario.manual()
    assert status == 500 and result["google_apply"]["pending_events"] == 1
    kv = env.STATE_KV.data
    queue = kv.pop("sync:google_apply_queue")
    with pytest.raises(SettingsError, match="binding_pending"):
        change(scenario, public=False)
    assert not run(StateStore(env).get_series_rules())
    kv["sync:google_apply_queue"] = queue
    scenario.google_changes = []
    monkeypatch.setattr(scenario, "discord_api", original)
    scenario.run_manual()
    assert list(scenario.discord) == ["discord-1"]
    # 該当回の成功でのみ初回反映待ちを解消。以後の対応表遅延は保存後の照合待ち。
    kv.pop("map:gcal_discord")
    change(scenario, public=False)
    assert run(StateStore(env).get_series_rules())["test-series"].binding_pending


def test_pending_binding_keeps_verified_id_while_discord_sync_is_disabled(monkeypatch):
    scenario = RecurringScenario(monkeypatch)
    scenario.run_manual()
    env = scenario.worker.env
    mapping = env.STATE_KV.data.pop("map:gcal_discord")
    change(scenario, reminder=False)
    env.STATE_KV.data["map:gcal_discord"] = mapping
    env.DISCORD_SYNC_ENABLED = "false"
    scenario.google_changes = []
    scenario.run_manual()
    rule = run(StateStore(env).get_series_rules())["test-series"]
    assert not rule.binding_pending and rule.discord_id == "discord-1"
    assert len(scenario.messages) == 1


def test_a_later_registration_invalidates_earlier_absence(monkeypatch):
    scenario = ScheduleScenario(monkeypatch)
    env = scenario.worker.env
    env.NOTION_SCHEDULE_REQUESTS_ENABLED = env.DISCORD_SYNC_ENABLED = "false"
    scenario.run_manual()
    stale = dict(env.STATE_KV.data)
    env.DISCORD_SYNC_ENABLED = "true"
    first = scenario.instances["first"]
    first.update(summary="登録を再開", updated="2099-04-13T00:15:00Z")
    scenario.google_changes = [first]
    scenario.run_manual()
    assert list(scenario.discord) == ["discord-1"]
    env.STATE_KV.data.update(stale)
    for page in scenario.notion.values():
        page["properties"].pop("メッセージID")
    change(scenario, creation_channel="987")
    status, result = scenario.manual()
    assert status == 500 and result["google_apply"]["error"] == "event_settings_binding_pending"
    assert list(scenario.discord) == ["discord-1"] and len(scenario.messages) == 1


def test_missing_mapping_at_first_save_cannot_promote_an_edited_notion_link(monkeypatch):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    env = scenario.worker.env
    mapping = env.STATE_KV.data["map:gcal_discord"]
    env.STATE_KV.data["map:gcal_discord"] = "{}"
    change(scenario, reminder=False)
    scenario.google_changes = []
    prop = scenario.page["properties"].pop("メッセージID")
    scenario.page["properties"]["メッセージID"] = {"rich_text": [{"plain_text": "unrelated"}]}
    scenario.discord["unrelated"] = {"id": "unrelated", "name": "別の予定", "status": 1}
    status, result = scenario.manual()
    assert status == 500 and result["google_apply"]["error"] == "event_settings_binding_pending"
    assert scenario.discord["unrelated"]["name"] == "別の予定"
    assert not run(StateStore(env).get_series_rules())["test-series"].discord_id
    scenario.discord.pop("unrelated")
    env.STATE_KV.data["map:gcal_discord"] = mapping
    # 対応表が届いても、未検証のNotionリンクと矛盾する間は更新しない。
    status, result = scenario.manual()
    assert status == 500 and result["google_apply"]["pending_events"] == 1
    assert not run(StateStore(env).get_series_rules())["test-series"].discord_id
    scenario.page["properties"]["メッセージID"] = prop
    scenario.run_manual()
    assert run(StateStore(env).get_series_rules())["test-series"].discord_id == "discord-1"
    assert len(scenario.messages) == 1


def test_registered_id_prevents_duplicate_when_both_kv_and_writeback_are_missing(monkeypatch):
    scenario = RecurringScenario(monkeypatch)
    scenario.run_manual()
    scenario.google_changes = []
    change(scenario, reminder=False)
    scenario.worker.env.STATE_KV.data.pop("map:gcal_discord")
    for page in scenario.notion.values():
        page["properties"].pop("メッセージID")
    scenario.run_manual()
    assert list(scenario.discord) == ["discord-1"] and len(scenario.messages) == 1
    assert run(StateStore(scenario.worker.env).get_gcal_discord_map()) == {"first": "discord-1"}


def test_edited_notion_link_cannot_rebind_series_before_withdrawal(monkeypatch):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.google_changes = []
    change(scenario, reminder=False)
    scenario.page["properties"]["メッセージID"] = {"rich_text": [{"plain_text": "unrelated"}]}
    scenario.discord["unrelated"] = {"id": "unrelated", "name": "別の予定", "status": 1}
    status, result = scenario.manual()
    assert status == 500 and result["google_apply"]["pending_events"] == 1
    assert scenario.discord["unrelated"]["name"] == "別の予定"
    state = StateStore(scenario.worker.env)
    assert run(state.get_series_rules())["test-series"].discord_id == "discord-1"
    assert run(state.get_gcal_discord_map()) == {"first": "discord-1"}


def test_conflicting_kv_does_not_route_another_events_notification(monkeypatch):
    scenario = RecurringScenario(monkeypatch)
    scenario.run_manual()
    change(scenario, creation_channel="987")
    env = scenario.worker.env
    run(StateStore(env).set_gcal_discord_map({"first": "other"}))
    scenario.discord["other"] = {**scenario.discord["discord-1"], "id": "other"}
    result = run(discord_notion_sync.run_discord_notion_poll_sync(env, StateStore(env)))
    assert not result["ok"] and result["processed_changes"] == 0
    assert len(scenario.messages) == 1


def test_reenable_ignores_stale_links_to_deleted_event_and_archived_page(monkeypatch):
    scenario = RecurringScenario(monkeypatch)
    scenario.run_manual()
    scenario.google_changes = []
    kv = scenario.worker.env.STATE_KV.data
    stale = {key: kv[key] for key in ("map:gcal_discord", "map:gcal_notion", "discord:snapshot")}
    change(scenario, discord=False, public=False)
    scenario.run_manual()
    assert not scenario.discord and not active(scenario, "public-db")
    kv.update(stale)
    change(scenario, discord=True, public=True)
    scenario.run_manual()
    assert scenario.notion_google_ids() == ["first"]
    assert list(scenario.discord) == ["discord-2"] and len(scenario.messages) == 2
    assert scenario.deletes == ["discord-1"]


@pytest.mark.parametrize("delete_completed", [False, True])
def test_reenable_reconciles_uncertain_delete_and_restores_notifications(monkeypatch, delete_completed):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.google_changes = []
    change(scenario, discord=False)
    scenario.delete_status = 503
    assert scenario.manual()[0] == 500
    if delete_completed:
        # サーバーで削除済みだが、成功応答を受け取れなかった場合。
        scenario.discord.clear()
    change(scenario, discord=True, creation_channel="987")
    scenario.run_manual()
    assert list(scenario.discord) == (["discord-2"] if delete_completed else ["discord-1"])
    assert len(scenario.messages) == (2 if delete_completed else 1)
    scenario.edit_date()
    scenario.run_manual()
    assert scenario.messages[-1]["channel"] == "987" and "日程が変更" in scenario.messages[-1]["content"]


@pytest.mark.parametrize("status,body", [
    (403, {}), (503, {}), (200, {"id": "other"}), (200, {"not_found": True}),
    (200, {"id": "discord-1", "guild_id": "other"}),
])
def test_reenable_waits_for_verified_discord_event(monkeypatch, status, body):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.google_changes = []
    change(scenario, discord=False)
    scenario.delete_status = 503
    assert scenario.manual()[0] == 500
    change(scenario, discord=True)
    discord_api = scenario.discord_api
    requests = []

    def fail_read(method, path, payload):
        if path == DISCORD_EVENTS_PATH + "/discord-1" or method != "GET":
            requests.append((method, path))
            return response(body, status)
        return discord_api(method, path, payload)

    monkeypatch.setattr(scenario, "discord_api", fail_read)
    result_status, result = scenario.manual()
    assert result_status == 500 and result["google_apply"]["pending_events"] == 1
    assert requests == [("GET", DISCORD_EVENTS_PATH + "/discord-1")]
    assert len(scenario.messages) == 1
    monkeypatch.setattr(scenario, "discord_api", discord_api)
    scenario.run_manual()
    assert list(scenario.discord) == ["discord-1"] and len(scenario.messages) == 1


def test_cancel_after_withdrawal_does_not_delete_unrelated_event(monkeypatch):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.google_changes = []
    change(scenario, discord=False)
    scenario.run_manual()
    scenario.page["properties"]["メッセージID"] = {"rich_text": [{"plain_text": "unrelated"}]}
    scenario.google_changes = [{"id": "test-series", "status": "cancelled"}]
    status, result = scenario.manual()
    assert scenario.deletes == ["discord-1"]
    assert status == 500 and result["google_apply"]["pending_events"] == 1
    assert not scenario.page.get("archived")


@pytest.mark.parametrize("problem", ["external", "duplicate"])
def test_conflicting_discord_link_blocks_withdrawal(monkeypatch, problem):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.google_changes = []
    change(scenario, discord=False, public=False)
    if problem == "external":
        [external] = active(scenario, scenario.worker.env.NOTION_EVENT_ID)
        external["properties"]["メッセージID"] = {"rich_text": [{"plain_text": "unrelated"}]}
    else:
        run(StateStore(scenario.worker.env).set_gcal_discord_map({"first": "discord-1", "other": "discord-1"}))
    status, result = scenario.manual()
    assert status == 500 and result["google_apply"]["pending_events"] == 1
    assert not scenario.deletes and not scenario.page.get("archived")
    assert len(active(scenario, scenario.worker.env.NOTION_EVENT_ID)) == 1


def test_off_before_first_sync_survives_rename_and_rollover(monkeypatch):
    scenario = RecurringScenario(monkeypatch)
    change(scenario, discord=False, public=False, creation=False)
    scenario.run_manual()
    first = scenario.instances["first"]
    first.update(summary="改名後", updated="2099-04-13T00:15:00Z")
    scenario.google_changes = [first]
    scenario.run_manual()
    assert next(iter(scenario.notion.values()))["properties"]["イベント名"]["title"][0]["text"]["content"] == "改名後"
    scenario.google_changes = []
    scenario.now = datetime.fromisoformat("2099-04-14T10:00:00+09:00")
    scenario.run_cron()
    assert not scenario.discord and not scenario.messages and not active(scenario, "public-db")
    assert len(active(scenario, "internal-db")) == 2
    change(scenario, discord=True)
    scenario.run_cron()
    assert len(scenario.discord) == 1 and not scenario.messages
    assert run(StateStore(scenario.worker.env).get_gcal_discord_map()) == {"second": "discord-1"}


def test_failed_discord_delete_retries_without_reverse_sync_or_notifications(monkeypatch):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.google_changes = []
    change(scenario, discord=False)
    scenario.delete_status = 503
    status, result = scenario.manual()
    assert status == 500 and result["google_apply"]["pending_events"] == 1
    assert list(scenario.discord) == ["discord-1"] and not scenario.page.get("archived")
    scenario.delete_status = 404
    scenario.run_cron()
    assert scenario.deletes == ["discord-1", "discord-1"] and not scenario.discord
    assert not scenario.page.get("archived") and len(scenario.messages) == 1
    scenario.edit_date()
    scenario.run_manual()
    assert instant(scenario.instances["first"]["start"]["dateTime"]) == instant(REQUESTED_START)
    assert len(scenario.schedule_patches) == 1 and not scenario.discord and len(scenario.messages) == 1


def test_unverified_notion_message_id_cannot_delete_another_event(monkeypatch):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.google_changes = []
    scenario.page["properties"]["メッセージID"] = {"rich_text": [{"plain_text": "unrelated"}]}
    change(scenario, discord=False)
    status, result = scenario.manual()
    assert status == 500 and result["google_apply"]["pending_events"] == 1
    assert not scenario.deletes and not scenario.page.get("archived")


def test_notice_change_does_not_repost_or_reply_across_channels(monkeypatch):
    scenario = RecurringScenario(monkeypatch)
    scenario.run_manual()
    scenario.google_changes = []
    change(scenario, creation_channel="123", reminder=False)
    scenario.run_cron()
    assert len(scenario.messages) == 1
    first = scenario.instances["first"]
    for hour, creation in [(12, True), (14, False)]:
        if not creation:
            change(scenario, creation=False)
        first.update(start={"dateTime": f"2099-04-13T{hour}:00:00+09:00"},
                     end={"dateTime": f"2099-04-13T{hour+1}:00:00+09:00"}, updated=f"2099-04-13T00:{hour}:00Z")
        scenario.google_changes = [first]
        scenario.run_manual()
    assert [msg["channel"] for msg in scenario.messages] == ["default-channel", "123"]
    assert "message_reference" not in scenario.messages[-1]
    assert len(scenario.discord) == 1


def test_series_menu_paginates_without_exposing_ids(env):
    entries = {f"series-{number}": {"title": f"予定{number:02d}", "selected_id": ""} for number in range(26)}
    run(StateStore(env).put_json(RECURRING_STATE_KEY, {"version": 1, "calendar_id": "calendar", "series": entries}))
    listing = run(settings_view(env, "123", {}))
    assert "series-" not in json.dumps(listing)
    assert len(listing["components"][0]["components"][0]["options"]) == 25
    next_id = listing["components"][1]["components"][0]["custom_id"]
    second = run(settings_view(env, "123", {"component_type": 2, "custom_id": next_id}))
    assert len(second["components"][0]["components"][0]["options"]) == 1
