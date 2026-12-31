"""旧定例会を登録・通知なしで引き継ぎ、署名付き操作で1系列だけ開始する。"""

import asyncio
import json
import time
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

import historical_calendar
import jobs
from discord_event_settings import settings_view
from event_settings import EventOptions, SettingsError, settings_scope
from google_recurring import RECURRING_STATE_KEY
from state import StateStore
from tests import test_discord_calendar_interactions as ui
from tests import test_google_recurring_end_to_end as recurring
from tests import test_historical_calendar as history
from tests import test_meeting_migration as migration
from tests.test_event_settings import change
from tests.test_meeting_migration_discord_off import RemovedScenario, _rules
from tests.test_notion_schedule_end_to_end import instant


worker = ui.worker
settings = ui.settings
_PREVIEW = "/admin/meeting-migration/check-reset"
_RESET = "/admin/meeting-migration/reset"
_SERIES = migration._SERIES
_DID = "100000000000000001"
_IDLE = "old-series"
_UID = "old@example.test"


class ResetScenario(RemovedScenario):
    def __init__(self, monkeypatch, *, stop_course=True):
        super().__init__(monkeypatch)
        if stop_course:
            self.stop()
        self.worker.env.MEETING_MIGRATION_EXPECTED = "3:1"
        migration._change_json(self, RECURRING_STATE_KEY, lambda obj: obj["series"].update({_IDLE: {
            "ical_uid": _UID, "selected_id": "", "content_hash": "", "schedule": None,
            "advance_at": "2099-04-14T00:00:00Z", "change_hash": "",
        }}))

    def discord_api(self, method, path, body):
        if method == "POST" and path == recurring.DISCORD_EVENTS_PATH and not self.discord:
            self.discord[_DID] = {**body, "id": _DID, "status": 1, "guild_id": "100", "creator_id": "800"}
            return recurring.response(self.discord[_DID])
        return super().discord_api(method, path, body)

    def preview(self):
        before = migration._observed(self), deepcopy(self.global_storage.data)
        response = migration._request(self.worker, _PREVIEW)
        result = asyncio.run(response.json())
        assert response.status == 200, result
        assert result["ok"] and result["action"] == "reset" and result["phase"] == "hold" and result["target"] == "closed"
        assert (result["selected"], result["private"], result["webhooks"]) == (2, 1, 0)
        assert (result["deletions"], result["waiting"], result["discord_off"], result["ended"]) == (1, 2, 1, 0)
        assert all(value not in str(result) for value in (_DID, _UID, _SERIES, "定例会", "message-1"))
        assert response.headers["cache-control"] == "no-store"
        assert (migration._observed(self), self.global_storage.data) == before
        return result["digest"]

    def reset(self):
        result = self.resume(self.preview(), _RESET)
        assert result.status == 200, asyncio.run(result.json())
        assert self.phase() == "closed"

    def normal(self):
        del self.worker.env.MEETING_MIGRATION_START, self.worker.env.MEETING_MIGRATION_EXPECTED
        self.restart()

    def start(self, sid=_SERIES):
        state = StateStore(self.worker.env)
        rule = _rules(self)[sid]
        registry = asyncio.run(state.get_json(RECURRING_STATE_KEY))
        assert registry is not None
        entry = registry["series"][sid]
        asyncio.run(state.save_series_rule(sid, rule.revision, replace(rule.options, discord=True), setup_entry=entry))


@pytest.fixture
def scenario(monkeypatch):
    return ResetScenario(monkeypatch)


def test_reset_requires_separate_preview_and_only_deletes_the_verified_meeting(scenario):
    s = scenario
    kv = s.worker.env.STATE_KV.data
    before = migration._observed(s)
    for path in (_PREVIEW, _RESET):
        assert migration._request(s.worker, path, headers={}).status == 401
        assert migration._request(s.worker, path, method="GET").status == 405
    assert migration._request(s.worker, _RESET).status == 400
    assert migration._request(s.worker, migration._CHECK).status == 409
    approval = s.preview()
    assert s.resume("0" * 64, _RESET).status == 409
    assert s.resume(approval).status == 409
    assert migration._observed(s) == before
    assert s.resume(approval, _RESET).status == 200
    assert s.phase() == "closed" and s.deletes == [_DID]
    assert set(s.discord) == set(before[3]) - {_DID}
    assert (s.notion, s.instances, s.messages, s.schedule_patches) == (before[1], before[2], before[4], [])
    assert [op for op in s.calls if op[0] != "GET" and not op[1].endswith("/query")] == [
        ("DELETE", "https://discord.com" + recurring.DISCORD_EVENTS_PATH + "/" + _DID),
    ]
    assert kv["sync:updated_min"] == before[0]["sync:updated_min"]
    assert _DID not in json.loads(kv[migration._SNAPSHOT]) and "first" not in json.loads(kv["map:gcal_discord"])
    rules = _rules(s)
    for sid in (_SERIES, _IDLE):
        assert rules[sid].setup_pending and rules[sid].meeting
        assert rules[sid].options == EventOptions(public=False, discord=False, creation=False, reminder=False)
        assert not rules[sid].discord_id
    assert rules[_SERIES].withdrawn_id == _DID and ("first", _DID) in rules[_SERIES].retired
    assert not rules["course"].setup_pending and rules["course"].options == EventOptions(discord=False)
    assert rules["course"].withdrawn_id == s.removed["id"]
    assert s.resume(approval, _RESET).status == 409
    assert s.manual()[0] == 503 and s.deletes == [_DID]
    s.normal()
    assert migration._request(s.worker, _PREVIEW).status == 404
    assert s.resume(approval, _RESET).status == 404


@pytest.mark.parametrize("problem", [
    "creator", "missing_creator", "native_series", "status", "google", "message", "notion", "dedicated",
    "alias", "mixed_review", "selection", "sync", "config", "queued", "unconfirmed_stop", "double_link",
])
def test_reset_rechecks_evidence_and_does_not_delete_on_conflict(scenario, problem):
    s = scenario
    approval = s.preview()
    env = s.worker.env
    if problem == "creator":
        s.discord[_DID]["creator_id"] = "900"
    elif problem == "missing_creator":
        del s.discord[_DID]["creator_id"]
    elif problem == "native_series":
        s.discord[_DID]["recurrence_rule"] = {"frequency": 1}
    elif problem == "status":
        s.discord[_DID]["status"] = 2
    elif problem == "google":
        s.instances["first"]["summary"] = "別の定例会"
    elif problem == "message":
        s.original["content"] = "無関係の投稿"
    elif problem == "notion":
        s.page["properties"]["イベント名"]["title"][0]["text"]["content"] = "別の予定"
    elif problem == "dedicated":
        env.REGULAR_MEETING_CHANNEL_ID = "302"
    elif problem == "alias":
        migration._change_json(s, RECURRING_STATE_KEY, lambda obj: obj["series"][_IDLE].update(ical_uid=recurring.SERIES_UID))
    elif problem == "mixed_review":
        env.MEETING_MIGRATION_ENDED = "0" * 64
    elif problem == "selection":
        s.instances["extra"] = {**s.instances["first"], "id": "extra", "recurringEventId": _IDLE, "iCalUID": _UID}
    elif problem == "sync":
        s.global_storage.data["sync:last_epoch"] = json.dumps({"last_epoch": int(env.MEETING_MIGRATION_START) + 1})
    elif problem == "config":
        env.REMINDER_ROLE_ID = "888"
    elif problem == "queued":
        env.STATE_KV.data["sync:google_apply_queue"] = '[{"id":"first"}]'
    elif problem == "unconfirmed_stop":
        del s.global_storage.data["event-settings:" + settings_scope(env)]
    else:
        migration._change_json(s, "map:gcal_discord", lambda items: items.update(other=_DID))
    before = migration._observed(s)
    assert s.resume(approval, _RESET).status in (409, 503)
    assert migration._observed(s) == before and s.phase() == "hold"


@pytest.mark.parametrize("field", ["scope", "series", "occurrence"])
def test_reset_rejects_contradictory_snapshot_selection_even_at_preview(scenario, field):
    s = scenario

    def conflict(rows):
        value = json.loads(rows[_DID])
        value["_selected_occurrence"] = [
            "0" * 64 if field == "scope" else settings_scope(s.worker.env),
            _IDLE if field == "series" else _SERIES, "second" if field == "occurrence" else "first",
        ]
        rows[_DID] = json.dumps(value)

    migration._change_json(s, migration._SNAPSHOT, conflict)
    assert migration._request(s.worker, _PREVIEW).status == 409
    assert not s.deletes and s.phase() == "hold"


@pytest.mark.parametrize("change_at_delete", ["webhook", "lock", "snapshot", "creator", "sync", "marker"])
def test_reset_rechecks_before_irreversible_request(scenario, monkeypatch, change_at_delete):
    s = scenario
    approval = s.preview()
    previous = s.discord_api
    marker = "meeting-migration:" + s.worker.env.MEETING_MIGRATION_START

    def changed(method, path, body):
        if method == "GET" and path == recurring.DISCORD_EVENTS_PATH + "/" + _DID and marker in s.global_storage.data:
            if change_at_delete == "webhook":
                s.alarm.ctx.storage.data[migration.queue.QUEUE_KEY] = '{"pending":{}}'
            elif change_at_delete == "lock":
                s.global_storage.data["lock"] = json.dumps({"owner": "other", "expires_at": time.time() + 60})
            elif change_at_delete == "snapshot":
                s.worker.env.STATE_KV.data[migration._SNAPSHOT] = "{}"
            elif change_at_delete == "sync":
                s.global_storage.data["sync:last_epoch"] = json.dumps({"last_epoch": time.time()})
            elif change_at_delete == "marker":
                record = json.loads(s.global_storage.data[marker])
                s.global_storage.data[marker] = json.dumps({**record, "owner": "other"})
            else:
                s.discord[_DID]["creator_id"] = "900"
        return previous(method, path, body)

    monkeypatch.setattr(s, "discord_api", changed)
    assert s.resume(approval, _RESET).status in (409, 503)
    assert s.phase() == "resetting" and not s.deletes
    assert s.resume(approval, _RESET).status == 409


def _before_window_closes(s, window):
    env = s.worker.env
    if window == "hold":
        return int(env.MEETING_MIGRATION_START) + 3599
    start = datetime.fromisoformat(s.discord[_DID]["scheduled_start_time"].replace("Z", "+00:00"))
    now = start.timestamp() - 86400 - int(env.REMINDER_WINDOW_MINUTES) * 60 - 601
    env.MEETING_MIGRATION_START = str(int(now) - 300)
    return now


@pytest.mark.parametrize("stage", ["preview", "recheck", "before_delete"])
@pytest.mark.parametrize("window", ["hold", "reminder"])
def test_reset_stops_if_window_closes_during_lookup(scenario, monkeypatch, stage, window):
    s = scenario
    env = s.worker.env
    now = _before_window_closes(s, window)
    monkeypatch.setattr(time, "time", lambda: now)
    approval = s.preview() if stage != "preview" else None
    before = migration._observed(s)
    marker = "meeting-migration:" + env.MEETING_MIGRATION_START
    lookup = "discord_api" if stage == "before_delete" else "google_api"
    original = getattr(s, lookup)

    def delayed(method, path, *args):
        nonlocal now
        if (stage == "before_delete" and marker in s.global_storage.data and method == "GET"
                or stage != "before_delete" and path == recurring.CALENDAR_PATH):
            now += 2  # 同期ロックは有効なまま、停止上限または通知窓の余裕だけを超える。
        return original(method, path, *args)

    monkeypatch.setattr(s, lookup, delayed)
    result = s.resume(approval, _RESET) if approval else migration._request(s.worker, _PREVIEW)
    assert result.status == 409 and asyncio.run(result.json())["error"] == f"meeting_{window}_window"
    assert s.phase() == ("resetting" if stage == "before_delete" else "hold")
    assert migration._observed(s) == before
    assert not any(method == "DELETE" for method, _ in s.calls)


@pytest.mark.parametrize("window", ["hold", "reminder"])
def test_reset_rechecks_original_window_after_saving(scenario, monkeypatch, window):
    s = scenario
    kv = s.worker.env.STATE_KV
    # 同時刻の単発予定は通知済み。削除した予定だけが点検時の通知期限を決める。
    kv.data["reminder_cache"] = json.dumps({did: "sent" for did in s.discord if did != _DID})
    now = _before_window_closes(s, window)
    monkeypatch.setattr(time, "time", lambda: now)
    approval = s.preview()
    put = kv.put

    async def delayed(key, value):
        nonlocal now
        await put(key, value)
        if key == RECURRING_STATE_KEY:
            now += 2

    monkeypatch.setattr(kv, "put", delayed)
    result = s.resume(approval, _RESET)
    assert result.status == 409 and asyncio.run(result.json())["error"] == f"meeting_{window}_window"
    assert _DID not in json.loads(kv.data[migration._SNAPSHOT])
    s.restart()
    assert s.phase() == "resetting" and s.resume(approval, _RESET).status == 409
    assert s.deletes == [_DID]


@pytest.mark.parametrize("failure", ["list", "partial_list", "message", "detail", "absence", "delete"])
def test_reset_stops_at_first_discord_failure(scenario, monkeypatch, failure):
    s = scenario
    approval = s.preview()
    previous = s.discord_api
    path = recurring.DISCORD_EVENTS_PATH
    target = {
        "list": path, "partial_list": path, "message": "/api/v10/channels/201/messages/message-1",
        "detail": path + "/" + _DID, "absence": path + "/" + s.removed["id"], "delete": path + "/" + _DID,
    }[failure]
    calls = []

    def fail_once(method, url, body):
        if url == target and method == ("DELETE" if failure == "delete" else "GET"):
            calls.append(method)
            if len(calls) == 1:
                if failure == "partial_list":
                    return recurring.response(list(s.discord.values()), 206)
                return recurring.response({"retry_after": 0}, 429)
        return previous(method, url, body)

    monkeypatch.setattr(s, "discord_api", fail_once)
    assert s.resume(approval, _RESET).status in (409, 503)
    assert len(calls) == 1 and not s.deletes
    assert s.phase() == ("resetting" if failure == "delete" else "hold")


@pytest.mark.parametrize("failure", ["lost", "403", "404", "remaining", "detail", "kv", "webhook"])
def test_interrupted_reset_cannot_replay_or_enable_delivery(scenario, monkeypatch, failure):
    s = scenario
    approval = s.preview()
    previous = s.discord_api
    deletes = []

    def interrupted(method, path, body):
        if path == recurring.DISCORD_EVENTS_PATH + "/" + _DID:
            if method == "DELETE":
                deletes.append(path)
                if failure in ("403", "404"):
                    return recurring.response({}, int(failure))
                if failure == "remaining":
                    return recurring.response({}, 204)
                if failure == "webhook":
                    s.alarm.ctx.storage.data[migration.queue.QUEUE_KEY] = '{"pending":{}}'
                if failure == "lost":
                    previous(method, path, body)
                    raise RuntimeError("response lost")
            elif deletes and failure == "detail":
                return recurring.response({}, 503)
        return previous(method, path, body)

    async def fail_put(key, value):
        raise RuntimeError("interrupted")

    monkeypatch.setattr(s, "discord_api", interrupted)
    if failure == "kv":
        monkeypatch.setattr(s.worker.env.STATE_KV, "put", fail_put)
    assert s.resume(approval, _RESET).status in (409, 503)
    s.restart()
    assert s.phase() == "resetting" and _rules(s)[_SERIES].setup_pending
    assert s.resume(approval, _RESET).status == 409
    for path in (_PREVIEW, migration._CHECK, "/sync/all", "/sync/discord-notion", "/jobs/reminder"):
        assert migration._request(s.worker, path).status in (409, 503)
    assert len(deletes) == 1 and len(s.messages) == 3 and not s.schedule_patches


@pytest.mark.parametrize("key", [migration._SNAPSHOT, RECURRING_STATE_KEY])
def test_reset_does_not_repeat_delete_after_partial_kv_save(scenario, monkeypatch, key):
    s = scenario
    approval = s.preview()
    kv = s.worker.env.STATE_KV
    put = kv.put

    async def fail_after_write(name, text):
        await put(name, text)
        if name == key:
            raise RuntimeError("response lost")

    monkeypatch.setattr(kv, "put", fail_after_write)
    assert s.resume(approval, _RESET).status == 503
    s.restart()
    assert "first" not in json.loads(kv.data["map:gcal_discord"])
    assert s.phase() == "resetting" and _rules(s)[_SERIES].setup_pending
    for path in (_RESET, migration._RESUME, migration._RECOVER, migration._COMPLETE):
        assert s.resume(approval, path).status == 409
    assert s.deletes == [_DID] and len(s.messages) == 3


@pytest.mark.parametrize("sid", [_SERIES, _IDLE])
def test_pending_parent_cancellation_can_repeat_and_return_without_registration(scenario, sid):
    s = scenario
    s.reset()
    s.normal()
    before = migration._observed(s)[1:-1]
    s.google_changes = [{"id": sid, "status": "cancelled"}]
    for _ in range(2):
        s.run_manual()
        s.restart()
        assert sid not in json.loads(s.worker.env.STATE_KV.data[RECURRING_STATE_KEY])["series"]
    instance = s.instances["first"]
    if sid == _IDLE:
        instance = s.instances["extra"] = {**instance, "id": "extra", "recurringEventId": sid, "iCalUID": _UID}
        before = migration._observed(s)[1:-1]
    s.google_changes = [instance]
    s.run_cron()
    assert _rules(s)[sid].setup_pending and migration._observed(s)[1:-1] == before
    assert json.loads(s.worker.env.STATE_KV.data[RECURRING_STATE_KEY])["series"][sid]["selected_id"] == instance["id"]


@pytest.mark.parametrize("cancel", [True, False])
def test_pending_ignores_old_queues_and_cancelled_occurrence(scenario, cancel):
    s = scenario
    kv = s.worker.env.STATE_KV.data
    old_snapshot = json.loads(kv[migration._SNAPSHOT])
    s.reset()
    s.normal()
    old_event = s.instances["first"]
    kv["sync:google_apply_queue"] = json.dumps([old_event])
    op = {"id": _DID, "op": "notify", "notification": {"channel_id": "201"}}
    kv[migration._QUEUE] = json.dumps([op])
    old_snapshot[_DID] = json.dumps({**json.loads(old_snapshot[_DID]), "_pending_sync": op})
    kv[migration._SNAPSHOT] = json.dumps(old_snapshot)
    if cancel:
        s.google_changes = [{**old_event, "status": "cancelled"}]
    before = migration._observed(s)[1:-1]
    s.run_manual()
    s.restart()
    s.run_cron()
    assert migration._observed(s)[1:-1] == before
    assert json.loads(kv[migration._QUEUE]) == json.loads(kv["sync:google_apply_queue"]) == []
    assert _DID not in json.loads(kv[migration._SNAPSHOT])
    entry = json.loads(kv[RECURRING_STATE_KEY])["series"][_SERIES]
    assert entry["selected_id"] == ("second" if cancel else "first")


@pytest.mark.parametrize("source", ["delta", "queue"])
def test_new_pending_selection_cannot_be_reinterpreted_as_single(scenario, source):
    s = scenario
    s.reset()
    s.normal()
    s.now = datetime.fromisoformat("2099-04-14T11:00:00+09:00")
    s.run_cron()
    event = {**s.instances["second"], "iCalUID": "other@example.test", "summary": "変更後"}
    del event["recurringEventId"]
    if source == "delta":
        s.google_changes = [event]
    else:
        s.worker.env.STATE_KV.data["sync:google_apply_queue"] = json.dumps([event])
    before = migration._observed(s)
    assert s.manual()[0] == 500
    assert migration._observed(s)[1:] == before[1:]
    for key in ("sync:updated_min", "sync:google_apply_queue", RECURRING_STATE_KEY):
        assert s.worker.env.STATE_KV.data[key] == before[0][key]


def test_setup_pending_is_silent_across_edits_rollover_and_unknown_return(scenario):
    s = scenario
    old = deepcopy(s.discord[_DID])
    s.reset()
    s.normal()
    s.edit_date()
    before = deepcopy((s.instances, s.notion, s.discord, s.messages))
    s.run_cron()
    assert (s.instances, s.notion, s.discord, s.messages) == before and not s.schedule_patches
    s.instances["extra"] = {**s.instances["second"], "id": "extra", "recurringEventId": _IDLE, "iCalUID": _UID}
    s.google_changes = [s.instances["extra"]]
    s.now = datetime.fromisoformat("2099-04-14T11:00:00+09:00")
    s.run_manual()
    series = json.loads(s.worker.env.STATE_KV.data[RECURRING_STATE_KEY])["series"]
    assert series[_SERIES]["selected_id"] == "second" and series[_IDLE]["selected_id"] == "extra"
    assert all(series[sid]["projection"] == [False, False, 1] for sid in (_SERIES, _IDLE))
    assert (s.notion, s.discord, s.messages) == before[1:]
    s.restart()
    s.discord[_DID] = old
    assert migration._request(s.worker, "/sync/discord-notion").status == 200
    assert asyncio.run(jobs._run_reminder_events(s.worker.env, StateStore(s.worker.env), [old],
                       now_utc=datetime(2099, 4, 12, 0, 55, tzinfo=timezone.utc)))
    assert s.notion == before[1] and s.messages == before[-1] and s.deletes == [_DID]


def _show(worker, edits, title):
    listing = ui._deliver_settings(worker, edits, ui._settings_command())
    choice, = [row for row in ui._controls(listing)[0]["options"] if row["label"] == title]
    return ui._deliver_settings(worker, edits, ui._settings_click(listing, "select", choice["value"]))


def test_manual_start_is_explicit_and_does_not_repost_the_same_occurrence(worker, settings, monkeypatch):
    s = ResetScenario(monkeypatch)
    s.worker.env.DISCORD_APPLICATION_PUBLIC_KEY = worker.env.DISCORD_APPLICATION_PUBLIC_KEY
    worker.env = s.worker.env
    s.reset()
    s.normal()
    detail = _show(worker, settings, "運営定例会")
    assert "設定待ち" in detail["content"] and "未指定" in detail["content"]
    assert "外部公開にする" not in str(detail) and "初期化" not in str(detail)
    for action, value in [("creation", None), ("reminder", None), ("creation_channel", "201"), ("reminder_channel", "202")]:
        detail = ui._deliver_settings(worker, settings, ui._settings_click(detail, action, value))
        s.run_cron()
        assert _rules(s)[_SERIES].setup_pending and _DID not in s.discord and len(s.messages) == 3
    assert "設定を確定して開始" in str(detail)
    activate = ui._settings_click(detail, "confirm_setup")
    started = ui._deliver_settings(worker, settings, activate)
    assert "Discord登録：ON" in started["content"] and "設定待ち" not in started["content"]
    assert "既に変更" in ui._deliver_settings(worker, settings, activate)["content"]
    s.run_manual()
    s.restart()
    s.run_cron()
    rule = _rules(s)[_SERIES]
    assert not rule.setup_pending and rule.options == EventOptions(public=False, creation_channel="201", reminder_channel="202")
    assert rule.discord_id not in ("", _DID) and rule.discord_id in s.discord
    assert _rules(s)[_IDLE].setup_pending and len(s.messages) == 3 and s.deletes == [_DID]
    s.edit_date()
    s.run_manual()
    assert s.messages[-1]["message_reference"]["message_id"] == "message-1" and s.messages[-1]["channel"] == "201"
    s.discord[rule.discord_id]["status"] = 3
    s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")
    s.google_changes = []
    s.run_cron()
    s.run_manual()
    assert [msg["channel"] for msg in s.messages[3:]] == ["201", "201"]
    assert not any(page["parent"]["database_id"] == "public-db" and "定例会" in str(page) for page in s.notion.values())


def test_no_retroactive_edits_and_original_restored_when_notifications_enabled_later(scenario):
    s = scenario
    s.reset()
    s.normal()
    s.edit_date()
    s.start()
    s.run_cron()
    assert not s.schedule_patches and len(s.messages) == 3
    assert instant(s.page["properties"]["日時"]["date"]["start"]) == instant(s.instances["first"]["start"]["dateTime"])
    change(s, creation=True, creation_channel="203")
    s.edit_date()
    s.run_manual()
    assert len(s.messages) == 3 and len(s.schedule_patches) == 1
    change(s, creation_channel="201")
    s.edit_date("2099-04-13T15:00:00+09:00", "2099-04-13T16:00:00+09:00")
    s.run_manual()
    assert len(s.messages) == 4 and s.messages[-1]["message_reference"]["message_id"] == "message-1"


@pytest.mark.parametrize("already_sent", [True, False])
def test_reminder_uses_new_id_but_preserves_confirmed_old_send(scenario, already_sent):
    s = scenario
    env = s.worker.env
    if already_sent:
        env.STATE_KV.data["reminder_cache"] = json.dumps({_DID: "old"})
    s.reset()
    s.normal()
    change(s, reminder=True, reminder_channel="202")
    s.start()
    s.run_manual()
    for _ in range(2):
        s.restart()
        event = s.discord[_rules(s)[_SERIES].discord_id]
        assert asyncio.run(jobs._run_reminder_events(env, StateStore(env), [event],
                           now_utc=datetime(2099, 4, 12, 0, 55, tzinfo=timezone.utc)))
    assert [m["channel"] for m in s.messages[3:]] == ([] if already_sent else ["202"])


def test_unconfirmed_reminder_is_not_treated_as_a_previous_confirmed_send(scenario, monkeypatch):
    s = scenario
    s.reset()
    s.normal()
    change(s, reminder=True, reminder_channel="202")
    s.start()
    s.run_manual()
    previous = s.discord_api

    def ambiguous(method, path, body):
        result = previous(method, path, body)
        if method == "POST" and path.endswith("/messages"):
            return recurring.response({}, 503)
        return result

    monkeypatch.setattr(s, "discord_api", ambiguous)
    for _ in range(2):
        s.restart()
        event = s.discord[_rules(s)[_SERIES].discord_id]
        assert not asyncio.run(jobs._run_reminder_events(s.worker.env, StateStore(s.worker.env), [event],
                               now_utc=datetime(2099, 4, 12, 0, 55, tzinfo=timezone.utc)))
    assert [m["channel"] for m in s.messages[3:]] == ["202"]


def test_start_button_expires_on_google_change_and_needs_explicit_destination(worker, settings, monkeypatch):
    s = ResetScenario(monkeypatch)
    s.worker.env.DISCORD_APPLICATION_PUBLIC_KEY = worker.env.DISCORD_APPLICATION_PUBLIC_KEY
    worker.env = s.worker.env
    s.reset()
    s.normal()
    detail = _show(worker, settings, "運営定例会")
    detail = ui._deliver_settings(worker, settings, ui._settings_click(detail, "creation"))
    assert "設定を確定して開始" not in str(detail)
    with pytest.raises(SettingsError):
        s.start()
    detail = ui._deliver_settings(worker, settings, ui._settings_click(detail, "creation_channel", "201"))
    stale = ui._settings_click(detail, "confirm_setup")
    s.instances["first"].update(start={"dateTime": "2099-04-13T15:00:00+09:00"},
                                end={"dateTime": "2099-04-13T16:00:00+09:00"})
    s.google_changes = [s.instances["first"]]
    s.run_cron()
    assert "既に変更" in ui._deliver_settings(worker, settings, stale)["content"]
    assert _rules(s)[_SERIES].setup_pending and len(s.messages) == 3 and not s.schedule_patches
    assert "15:00" in _show(worker, settings, "運営定例会")["content"]


def test_returning_unselected_series_only_registers_after_its_own_confirmation(scenario):
    s = scenario
    s.reset()
    s.normal()
    s.instances["extra"] = {**s.instances["second"], "id": "extra", "recurringEventId": _IDLE, "iCalUID": _UID}
    s.google_changes = [s.instances["extra"]]
    s.run_manual()
    assert _rules(s)[_IDLE].setup_pending and "extra" not in json.loads(s.worker.env.STATE_KV.data["map:gcal_discord"])
    s.start(_IDLE)
    s.run_manual()
    s.run_cron()
    assert _rules(s)[_IDLE].discord_id in s.discord and _rules(s)[_SERIES].setup_pending
    pages = json.loads(s.worker.env.STATE_KV.data["map:gcal_notion"])
    assert "extra" in pages["internal"] and "extra" not in pages["external"] and len(s.messages) == 3


@pytest.mark.parametrize("problem", ["selected", "older", "invalid_queue", "missing_map", "wrong_projection"])
def test_setup_needs_current_stopped_projection_and_no_remaining_work(scenario, problem):
    s = scenario
    s.reset()
    s.normal()
    kv = s.worker.env.STATE_KV.data
    if problem == "missing_map":
        del kv["map:gcal_discord"]
    elif problem == "wrong_projection":
        migration._change_json(s, RECURRING_STATE_KEY, lambda obj: obj["series"][_SERIES].update(projection=[False, False, 0]))
    elif problem == "invalid_queue":
        kv["sync:google_apply_queue"] = "[null]"
    else:
        event = s.instances["first"] if problem == "selected" else {
            "id": "older", "recurringEventId": _SERIES, "status": "cancelled",
        }
        kv["sync:google_apply_queue"] = json.dumps([event])
    with pytest.raises(SettingsError):
        s.start()
    assert _rules(s)[_SERIES].setup_pending


def test_pending_public_view_hides_old_links_and_new_selection(scenario, monkeypatch):
    from tests.test_notion_calendar_data import _INTERNAL_DB, _PUBLIC_DB, _mock_pages, _page, _read

    s = scenario
    s.reset()
    s.normal()
    s.now = datetime.fromisoformat("2099-04-14T11:00:00+09:00")
    s.run_cron()
    env = s.worker.env
    env.NOTION_EVENT_ID, env.NOTION_EVENT_INTERNAL_ID = _PUBLIC_DB, _INTERNAL_DB
    rows = [_page(n, str(n), "2099-04-13") for n in range(1, 5)]
    for row, (prop, value) in zip(rows, [("GoogleイベントID", "first"), ("メッセージID", _DID),
                                      ("GoogleイベントID", "second"), ("GoogleイベントID", "public")], strict=True):
        row["properties"][prop] = {"rich_text": [{"plain_text": value}]}
    _mock_pages(monkeypatch, {"results": rows, "has_more": False})
    assert [item.title for item in _read(env, 2099, 4)[13]] == ["4"]


def test_history_skips_pending_series_without_suppressing_unrelated_titles(scenario, monkeypatch):
    s = scenario
    s.reset()
    s.normal()
    events = [history._event("past", recurringEventId=_SERIES, iCalUID=recurring.SERIES_UID),
              history._event("idle", 13, recurringEventId=_IDLE), history._event("split", 14, iCalUID=_UID),
              history._event("first", 15), history._event("source", 16, discord_id=_DID),
              history._event("ordinary", 17, recurringEventId="course")]
    monkeypatch.setattr(historical_calendar, "read_google_history", AsyncMock(return_value=events))
    notion = AsyncMock()
    notion.read_pages.return_value = []
    monkeypatch.setattr(historical_calendar, "HistoricalNotion", lambda env: notion)
    plan = asyncio.run(historical_calendar.plan_history(s.worker.env, history._FIRST, history._FOLLOWING))
    assert [row["google_event_id"] for row in plan.preview()["items"]] == ["ordinary"]
    assert asyncio.run(plan.apply()) == {"ok": True, "created": 1}
    notion.create.assert_awaited_once_with(events[-1], discord_id="", before_write=None)


def test_history_does_not_register_when_settings_are_unavailable(scenario, monkeypatch):
    s = scenario
    s.reset()
    s.normal()
    s.worker.env.SYNC_COORDINATOR = None
    monkeypatch.setattr(historical_calendar, "read_google_history", AsyncMock(return_value=[]))
    with pytest.raises(historical_calendar.HistoryReadError, match="history_settings_unavailable"):
        asyncio.run(historical_calendar.plan_history(s.worker.env, history._FIRST, history._FOLLOWING))


@pytest.mark.parametrize("clear_links", [False, True])
def test_cleanup_leaves_the_pending_internal_page_intact(scenario, clear_links):
    s = scenario
    s.reset()
    s.normal()
    env = s.worker.env
    env.CRON_ENABLE_AUTO_CLEAN = "true"
    pages = json.loads(env.STATE_KV.data["map:gcal_notion"])["internal"]
    if clear_links:
        for column in ("GoogleイベントID", "メッセージID"):
            s.page["properties"][column]["rich_text"] = []
    archive = AsyncMock(return_value=True)
    assert asyncio.run(jobs._run_auto_clean_pages(
        env, StateStore(env), [s.page, s.notion[pages["public"]]], archive_page=archive,
        now_utc=datetime(2099, 5, 1, tzinfo=timezone.utc),
    ))
    archive.assert_awaited_once_with(env, pages["public"])


@pytest.mark.parametrize("mapping", [None, '{"internal":{}}'])
def test_cleanup_stops_if_the_pending_page_mapping_is_unavailable(scenario, mapping):
    s = scenario
    s.reset()
    s.normal()
    env = s.worker.env
    kv = env.STATE_KV.data
    if mapping is None:
        del kv["map:gcal_notion"]
    else:
        kv["map:gcal_notion"] = mapping
    archive = AsyncMock(return_value=True)
    assert not asyncio.run(jobs._run_auto_clean_pages(
        env, StateStore(env), [s.page], archive_page=archive,
        now_utc=datetime(2099, 5, 1, tzinfo=timezone.utc),
    ))
    archive.assert_not_awaited()
    assert "cleanup:last_epoch" not in kv


def test_pending_cannot_be_released_by_normal_save_or_unselected_series(scenario):
    s = scenario
    s.reset()
    s.normal()
    state = StateStore(s.worker.env)
    for sid in (_SERIES, _IDLE):
        with pytest.raises(SettingsError):
            asyncio.run(state.save_series_rule(sid, 1, EventOptions()))
        assert _rules(s)[sid].setup_pending
    view = asyncio.run(settings_view(s.worker.env, "12", {}))
    item, = [row for row in ui._controls(view)[0]["options"] if "次回未定" in row["description"]]
    detail = asyncio.run(settings_view(s.worker.env, "12", {
        "custom_id": "ieevt:12:select:-:0", "component_type": 3, "values": [item["value"]],
    }))
    assert "設定待ち" in detail["content"] and "設定を確定して開始" not in str(detail)
    assert "確定するまで" in detail["content"]
