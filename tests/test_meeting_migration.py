"""旧定例会の移行停止と初回反映を実際のHTTP・Cron・Alarm入口から検証する。"""

import asyncio
import json
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import discord_calendar_registration
import discord_notion_sync
import google_apply_sync
import google_auth
import google_webhook_queue as queue
import jobs
from event_settings import SettingsError, settings_scope
from google_recurring import RECURRING_STATE_KEY
from notion_schedule_store import schedule_baseline_key, schedule_notice_key
from state import StateStore
from sync_lock_do import SyncCoordinator
from tests import test_discord_calendar_interactions as ui
from tests import test_google_recurring_end_to_end as recurring
from tests import test_history_backfill_http as history
from tests.fakes import DurableObjectStub, Request, make_durable_object
from tests.test_event_settings import active, change
from tests.test_notion_schedule_end_to_end import ScheduleScenario


_CHECK = "/admin/meeting-migration/check"
_RESUME = "/admin/meeting-migration/resume"
_STATUS = "/admin/meeting-migration/status"
_RECOVER = "/admin/meeting-migration/recover"
_COMPLETE = "/admin/meeting-migration/complete"
_PRIVATE = "201"
_SERIES = "test-series"
_EVENT = "discord-1"
_SNAPSHOT = "discord:snapshot"
_QUEUE = "sync:discord_notion_queue"
_ADMIN = {"Authorization": "Bearer test-worker"}

# 署名検証・応答編集の代替は既存のDiscord操作テストと共有する。
worker = ui.worker
settings = ui.settings


def _attach(env, *, previous=None):
    stubs = {}
    for name in ("global", queue.queue_name()):
        obj = make_durable_object(SyncCoordinator())
        obj.env = env
        if previous:
            obj.ctx.storage = deepcopy(previous.getByName(name).durable_object.ctx.storage)
        stubs[name] = DurableObjectStub(obj)
    env.SYNC_COORDINATOR = SimpleNamespace(getByName=stubs.__getitem__)
    return stubs[queue.queue_name()].durable_object


def _request(worker, path, *, headers=_ADMIN, method="POST"):
    return asyncio.run(worker.fetch(Request("https://example.test" + path, method=method, headers=headers)))


def _deliver(worker, number="1"):
    return _request(worker, "/gcal/webhook", headers={
        "X-Goog-Channel-Token": "test-webhook", "X-Goog-Channel-ID": "test-watch",
        "X-Goog-Resource-ID": "test-resource", "X-Goog-Resource-State": "exists",
        "X-Goog-Message-Number": number,
    })


def _observed(s):
    return deepcopy((s.worker.env.STATE_KV.data, s.notion, s.instances, s.discord, s.messages, s.deletes,
                     s.schedule_patches, s.global_storage.data.get("sync:last_epoch")))


def _change_json(s, key, edit):
    data = s.worker.env.STATE_KV.data
    obj = json.loads(data[key])
    edit(obj)
    data[key] = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class MigrationScenario(ScheduleScenario):
    def __init__(self, monkeypatch, *, mixed=False):
        super().__init__(monkeypatch)
        env = self.worker.env
        env.DISCORD_GUILD_ID = "100"
        env.DISCORD_APPLICATION_ID = "800"
        env.GOOGLE_API_BEARER_TOKEN = "test-google"
        # 通常同期の認証代替とは分け、点検用JWTの組み立てと交換要求は本体を通す。
        env.GOOGLE_SERVICE_ACCOUNT_JSON = json.dumps({
            "type": "service_account", "client_email": "bot@example.test", "private_key": "placeholder",
        })
        self.oauth = AsyncMock(return_value=recurring.response({
            "access_token": "test-inspection", "token_type": "Bearer", "expires_in": 3600,
        }))
        monkeypatch.setattr(google_auth, "_sign_webcrypto", AsyncMock(return_value=b"test-signature"))

        async def inspect(url, **options):
            if url == "https://oauth2.googleapis.com/token":
                return await self.oauth(url, **options)
            return await self.inspection_fetch(url, options)

        self.inspection_fetch = self.fetch
        monkeypatch.setattr(google_auth, "_runtime_fetch", inspect)
        env.EVENT_CREATE_CHANNEL_ID = env.REGULAR_MEETING_CHANNEL_ID = _PRIVATE
        env.REMINDER_CHANNEL_ID = "302"
        env.REMINDER_ROLE_ID = env.EVENT_CREATE_ROLE_ID = "401"
        env.REMINDER_WINDOW_MINUTES = 15
        env.SYNC_DO_LOCK_ENABLED = env.KV_GCAL_DEDUPE_ENABLED = "true"
        env.GCAL_WEBHOOK_TOKEN = "test-webhook"
        env.GCAL_WEBHOOK_URL = "https://example.test/gcal/webhook"
        self.alarm = _attach(env)
        self.global_storage = env.SYNC_COORDINATOR.getByName("global").durable_object.ctx.storage
        monkeypatch.setattr(recurring, "DISCORD_EVENTS_PATH", "/api/v10/guilds/100/scheduled-events")
        monkeypatch.setattr(jobs, "fetch", self.fetch)
        self.calls = []
        # 旧版と同じ非公開・専用先で投稿済みの1件。新設定、title、projectionは引き継がない。
        change(self, public=False)
        self.run_manual()
        assert not active(self, "public-db") and [post["channel"] for post in self.messages] == [_PRIVATE]
        env.EVENT_CREATE_CHANNEL_ID = "301"
        if mixed:
            self.seed_public()
        self.google_changes = []
        self.global_storage.data = {"sync:last_epoch": json.dumps({"last_epoch": time.time() - 600})}

        def legacy(obj):
            for entry in obj["series"].values():
                for key in ("title", "projection"):
                    entry.pop(key)

        _change_json(self, RECURRING_STATE_KEY, legacy)
        self.original = {"id": "message-1", "channel_id": _PRIVATE, "author": {"id": "800", "bot": True},
                         "content": self.messages[0]["content"]}
        env.MEETING_MIGRATION_START = str(int(time.time()) - 300)
        env.MEETING_MIGRATION_EXPECTED = "2:1" if mixed else "1:1"
        self.calls.clear()
        env.STATE_KV.put_calls.clear()

    def seed_public(self):
        # 移行前に登録済みの通常系列と単発。初回の差分に混入する新規予定とは区別する。
        public = {**self.instances["first"], "id": "public", "summary": "公開講座",
                  "recurringEventId": "course", "iCalUID": "course@example.test"}
        single = {**public, "id": "single", "summary": "単発講座", "iCalUID": "single@example.test"}
        del single["recurringEventId"]
        self.instances.update(public=public, single=single)
        self.google_changes = [public, single]
        self.worker.env.DISCORD_TO_GOOGLE_SYNC_ENABLED = "false"
        self.run_manual()
        self.worker.env.DISCORD_TO_GOOGLE_SYNC_ENABLED = "true"

    def google_api(self, method, path, query, body):
        if path == recurring.CALENDAR_PATH and query.get("iCalUID") == ["course@example.test"]:
            return recurring.response({"items": [self.instances["public"]]})
        return super().google_api(method, path, query, body)

    async def fetch(self, url, options):
        self.calls.append((options.get("method"), url))
        return await super().fetch(url, options)

    def discord_api(self, method, path, body):
        if method == "POST" and path == recurring.DISCORD_EVENTS_PATH:
            body = {**body, "guild_id": "100"}
        if path == "/api/v10/channels/201/messages/message-1" and method == "GET":
            return recurring.response(self.original)
        if path.startswith("/api/v10/channels/301/messages/message-") and method == "GET":
            message = self.messages[int(path.rsplit("-", 1)[1]) - 1]
            return recurring.response({**self.original, "id": path.rsplit("/", 1)[1],
                                       "channel_id": message["channel"], "content": message["content"]})
        return super().discord_api(method, path, body)

    def notion_api(self, method, path, body):
        if path.endswith("/query") and "title" in body.get("filter", {}):
            assert path == "/v1/databases/public-db/query"
            term = body["filter"]
            rows = [page for page in active(self, "public-db")
                    if term["title"]["contains"] in page["properties"][term["property"]]["title"][0]["text"]["content"]]
            return recurring.response({"results": rows[:1], "has_more": len(rows) > 1})
        if path.endswith("/query") and "or" in body.get("filter", {}):
            matching = {}
            for term in body["filter"]["or"]:
                result = super().notion_api(method, path, {"filter": term})
                for page in json.loads(result._body)["results"]:
                    matching[page["id"]] = page
            return recurring.response({"results": list(matching.values()), "has_more": False})
        return super().notion_api(method, path, body)

    def configure(self):
        change(self, public=False)
        change(self, creation_channel=_PRIVATE)
        change(self, reminder_channel=_PRIVATE)

    def check(self):
        before = _observed(self)
        result = _request(self.worker, _CHECK)
        payload = asyncio.run(result.json())
        assert result.status == 200, payload
        assert payload["ok"] and payload["private"] == 1
        assert payload["selected"] == len(json.loads(self.worker.env.STATE_KV.data[RECURRING_STATE_KEY])["series"])
        assert result.headers["cache-control"] == "no-store"
        assert _SERIES not in str(payload) and "運営" not in str(payload) and "message-1" not in str(payload)
        assert _observed(self) == before
        return payload["digest"]

    def resume(self, digest, path=_RESUME):
        return _request(self.worker, path, headers={**_ADMIN, "X-Migration-Digest": digest})

    def phase(self):
        response = _request(self.worker, _STATUS)
        assert response.status == 200 and response.headers["cache-control"] == "no-store"
        body = asyncio.run(response.json())
        assert set(body) == {"ok", "phase", "webhooks"}
        return body["phase"]

    def restart(self):
        env = self.worker.env
        self.alarm = _attach(env, previous=env.SYNC_COORDINATOR)
        self.global_storage = env.SYNC_COORDINATOR.getByName("global").durable_object.ctx.storage


@pytest.fixture
def scenario(monkeypatch):
    return MigrationScenario(monkeypatch)


@pytest.mark.parametrize("path", [
    "/sync/all", "/gcal/sync", "/sync/discord-notion", "/jobs/run-all", "/jobs/qa-check", "/jobs/reminder",
    "/jobs/cleanup", "/admin/gcal/watch/ensure", "/admin/google-token", "/admin/discord/calendar/register",
])
def test_hold_blocks_manual_writers_before_any_side_effect(scenario, path):
    before = _observed(scenario)
    assert _request(scenario.worker, path, headers={}).status == 401
    result = _request(scenario.worker, path)
    assert (result.status, _observed(scenario) == before, scenario.calls) == (503, True, [])
    assert not scenario.worker.env.STATE_KV.put_calls


def test_hold_blocks_history_after_separate_auth_and_before_planning(scenario):
    worker = scenario.worker
    settings = history._worker().env
    worker.env.HISTORY_BACKFILL_AUTH_SHA256 = settings.HISTORY_BACKFILL_AUTH_SHA256
    worker.env.HISTORY_BACKFILL_EXPIRES_AT = settings.HISTORY_BACKFILL_EXPIRES_AT
    assert asyncio.run(worker.fetch(history._request(token=None))).status == 404
    result = asyncio.run(worker.fetch(history._request()))
    assert result.status == 503 and result.headers["cache-control"] == "no-store"
    assert not scenario.calls and not worker.env.STATE_KV.put_calls


def test_hold_parks_authenticated_webhooks_and_skips_cron(scenario):
    worker = scenario.worker
    before = _observed(scenario)
    assert _request(worker, "/health", method="GET", headers={}).status == 200
    assert _request(worker, "/gcal/webhook", headers={}).status == 401
    assert _deliver(worker).status == _deliver(worker).status == 204
    storage = scenario.alarm.ctx.storage
    asyncio.run(scenario.alarm.alarm())
    assert len(asyncio.run(queue.read_queue(storage))) == 1 and storage.alarm_at is not None
    assert asyncio.run(worker.scheduled(None, worker.env, None)) == []
    assert _observed(scenario) == before and not scenario.calls
    assert not any(key.startswith("gcal_msg:") for key in scenario.global_storage.data)
    worker.env.SYNC_COORDINATOR = None
    assert _deliver(worker).status == 503
    assert _request(worker, "/sync/all").status == 503 and not scenario.calls


def _legacy_pending(s, location, kind="following"):
    notice = {"channel_id": _PRIVATE, "kind": "rescheduled", "reply_to": "message-1",
              "schedule": ["2099-04-13T01:00:00Z", "2099-04-13T02:00:00Z"]}
    delivery: dict = {"channel_id": _PRIVATE}
    if kind == "change":
        delivery = notice
    if kind in ("reaction", "following"):
        delivery["message_id"] = "message-1"
    if kind == "following":
        delivery["following"] = [notice]
    op = {"op": "notify", "id": _EVENT, "notification": delivery}
    if location in ("queue", "both"):
        s.worker.env.STATE_KV.data[_QUEUE] = json.dumps([op])
    if location in ("snapshot", "both"):
        def add(snapshot):
            snapshot[_EVENT] = json.dumps({**json.loads(snapshot[_EVENT]), "_pending_sync": op})
        _change_json(s, _SNAPSHOT, add)


@pytest.mark.parametrize("location", ["queue", "snapshot", "both"])
@pytest.mark.parametrize("kind", ["create", "change", "reaction", "following"])
def test_hold_keeps_legacy_delivery_without_advancing(scenario, location, kind):
    scenario.configure()
    _legacy_pending(scenario, location, kind)
    before = _observed(scenario)
    result = _request(scenario.worker, "/sync/discord-notion")
    data = scenario.worker.env.STATE_KV.data
    assert all(data[key] == before[0][key] for key in (_QUEUE, _SNAPSHOT))
    assert (_observed(scenario) == before, result.status) == (True, 503)
    assert _request(scenario.worker, _CHECK).status == 409
    assert _observed(scenario) == before and not scenario.calls


@pytest.mark.parametrize("path", [_CHECK, _RESUME, _STATUS, _RECOVER, _COMPLETE])
def test_control_is_opt_in_authenticated_and_post_only(scenario, path):
    worker = scenario.worker
    assert _request(worker, path, headers={}).status == 401
    assert _request(worker, path, method="GET").status == 405
    if path in (_RESUME, _RECOVER, _COMPLETE):
        assert _request(worker, path).status == 400
    del worker.env.MEETING_MIGRATION_START
    assert _request(worker, "/sync/all").status == 503
    del worker.env.MEETING_MIGRATION_EXPECTED
    assert _request(worker, path).status == 404
    assert not scenario.calls


@pytest.mark.parametrize("step", range(6))
def test_cron_cannot_publish_or_notify_during_discord_setup(worker, settings, monkeypatch, step):
    # UI用の固定時計が有効になってから旧同期時刻と停止開始を生成する。
    s = MigrationScenario(monkeypatch)
    edits = settings
    env = s.worker.env
    env.DISCORD_APPLICATION_PUBLIC_KEY = worker.env.DISCORD_APPLICATION_PUBLIC_KEY
    worker.env = env

    async def registration(method, path, headers, payload):
        assert method == "POST" and payload["name"] == "event-settings"
        assert payload["default_member_permissions"] == "8"
        return 201, {"name": payload["name"], "id": "900", "guild_id": "100", "application_id": "800"}
    monkeypatch.setattr(discord_calendar_registration, "discord_json", registration)
    before = _observed(s)
    if step:
        assert _request(worker, "/admin/discord/event-settings/register").status == 200
        view = ui._deliver_settings(worker, edits, ui._settings_command())
        [choice] = ui._controls(view)[0]["options"]
        view = ui._deliver_settings(worker, edits, ui._settings_click(view, "select", choice["value"]))
        for action in ["hide", "confirm_hide", "creation_channel", "reminder_channel"][:step - 1]:
            value = _PRIVATE if action.endswith("channel") else None
            view = ui._deliver_settings(worker, edits, ui._settings_click(view, action, value))
    result = asyncio.run(worker.scheduled(None, env, None))
    assert not active(s, "public-db")
    assert _observed(s) == before and not s.calls and result == []
    if step == 5:
        assert asyncio.run(StateStore(env).get_series_rules())[_SERIES].revision == 3
        s.check()
    else:
        assert _request(worker, _CHECK).status == 409


def test_legacy_settings_identify_same_time_series_without_writing_titles(worker, settings, monkeypatch):
    s = MigrationScenario(monkeypatch, mixed=True)
    s.worker.env.DISCORD_APPLICATION_PUBLIC_KEY = worker.env.DISCORD_APPLICATION_PUBLIC_KEY
    worker.env = s.worker.env
    before = _observed(s)
    listing = ui._deliver_settings(worker, settings, ui._settings_command())
    choices = ui._controls(listing)[0]["options"]
    assert {item["label"] for item in choices} == {"運営定例会", "公開講座"}
    choice = next(item for item in choices if item["label"] == "運営定例会")
    detail = ui._deliver_settings(worker, settings, ui._settings_click(listing, "select", choice["value"]))
    assert "運営定例会" in detail["content"] and _SERIES not in str(detail)
    assert _observed(s) == before and not worker.env.STATE_KV.put_calls and not s.calls
    del worker.env.MEETING_MIGRATION_START, worker.env.MEETING_MIGRATION_EXPECTED
    normal = ui._deliver_settings(worker, settings, ui._settings_command())
    assert {item["label"] for item in ui._controls(normal)[0]["options"]} == {"(タイトルなし)"}


def test_recheck_before_first_sync_then_alarm_rollover_and_reply(scenario):
    s = scenario
    s.configure()
    assert _deliver(s.worker).status == 204
    digest = s.check()
    assert s.resume(digest).status == 200
    assert _request(s.worker, "/jobs/reminder").status == 503
    s.restart()
    asyncio.run(s.alarm.alarm())
    assert not asyncio.run(queue.read_queue(s.alarm.ctx.storage))
    assert not active(s, "public-db") and len(s.messages) == 1
    s.run_cron()
    s.edit_date()
    s.run_cron()
    assert len(s.schedule_patches) == 1
    assert s.messages[-1]["message_reference"]["message_id"] == "message-1"
    s.discord[_EVENT]["status"] = 3
    s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")
    s.google_changes = []
    s.run_cron()
    assert [post["channel"] for post in s.messages] == [_PRIVATE] * 3
    assert not active(s, "public-db") and len(s.notion) == 2 and len(s.discord) == 2


@pytest.mark.parametrize("location", ["snapshot", "queue", "both"])
@pytest.mark.parametrize("first_run", [False, True])
def test_late_pending_survives_stale_clean_reads(scenario, location, first_run):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    if first_run:
        s.run_cron()
        s.run_cron()
    _legacy_pending(s, location)
    before = _observed(s)
    assert s.manual()[0] == 503
    assert _request(s.worker, "/sync/discord-notion").status == 503
    assert _request(s.worker, "/jobs/reminder").status == 503
    assert _observed(s) == before


@pytest.mark.parametrize("problem", [
    "publish", "creation", "reminder", "timing", "discord", "wrong_channel", "wrong_count", "wrong_calendar",
    "missing_rule_binding", "ambiguous_mapping", "missing_baseline", "google_pending", "apply_pending",
    "wrong_original", "other_bot", "no_link", "removed", "moved", "completed", "wrong_guild",
    "notion_edit", "different_page", "external_row", "duplicate_page", "changed_google", "other_series",
    "wrong_uid", "cancelled", "missing_title", "unknown_series", "busy", "recent_sync", "short_hold", "long_hold",
])
def test_resume_rejects_changes_since_check(scenario, problem):
    s = scenario
    env = s.worker.env
    s.configure()
    approval = s.check()
    data = env.STATE_KV.data
    if problem in ("publish", "creation", "reminder", "timing", "discord", "wrong_channel"):
        options = {"publish": {"public": True}, "creation": {"creation": False}, "reminder": {"reminder": False},
                   "timing": {"same_day": True}, "discord": {"discord": False}, "wrong_channel": {"creation_channel": "301"}}
        change(s, **options[problem])
    elif problem == "wrong_count":
        env.MEETING_MIGRATION_EXPECTED = "2:1"
    elif problem == "wrong_calendar":
        env.GOOGLE_CALENDAR_ID = "other"
    elif problem == "missing_rule_binding":
        key = "event-settings:" + settings_scope(env)
        rules = json.loads(s.global_storage.data[key])
        rules[_SERIES].update(discord_id="", binding_pending=True)
        s.global_storage.data[key] = json.dumps(rules)
    elif problem == "ambiguous_mapping":
        _change_json(s, "map:gcal_discord", lambda obj: obj.update(another=_EVENT))
    elif problem == "missing_baseline":
        del data[schedule_baseline_key("page-1")]
    elif problem == "google_pending":
        data["sync:google_apply_queue"] = json.dumps([s.instances["first"]])
    elif problem == "apply_pending":
        _change_json(s, RECURRING_STATE_KEY, lambda obj: obj["series"][_SERIES].update(apply_pending=True))
    elif problem == "wrong_original":
        s.original["id"] = "message-2"
    elif problem == "other_bot":
        s.original["author"]["id"] = "900"
    elif problem == "no_link":
        s.original["content"] = "other message"
    elif problem == "removed":
        del s.discord[_EVENT]
    elif problem == "moved":
        s.discord[_EVENT]["scheduled_start_time"] = "2099-04-13T01:15:00Z"
    elif problem == "completed":
        s.discord[_EVENT]["status"] = 3
    elif problem == "wrong_guild":
        s.discord[_EVENT]["guild_id"] = "101"
    elif problem == "notion_edit":
        s.edit_date()
    elif problem == "different_page":
        _change_json(s, "map:gcal_notion", lambda obj: obj["internal"].update(first="wrong"))
    elif problem in ("external_row", "duplicate_page"):
        page = deepcopy(s.page)
        page["id"] = "page-2"
        if problem == "external_row":
            page["parent"]["database_id"] = "public-db"
        s.notion["page-2"] = page
    elif problem == "changed_google":
        s.instances["first"]["start"]["dateTime"] = "2099-04-13T01:15:00Z"
    elif problem == "other_series":
        s.instances["first"]["recurringEventId"] = "other"
    elif problem == "wrong_uid":
        s.instances["first"]["iCalUID"] = "other"
    elif problem == "cancelled":
        s.instances["first"]["status"] = "cancelled"
    elif problem == "missing_title":
        del s.instances["first"]["summary"]
    elif problem == "unknown_series":
        _change_json(s, RECURRING_STATE_KEY, lambda obj: obj["series"].update(
            other={**obj["series"][_SERIES], "selected_id": "other"}))
    elif problem == "busy":
        s.global_storage.data["lock"] = json.dumps({"owner": "other", "expires_at": time.time() + 60})
    elif problem == "recent_sync":
        s.global_storage.data["sync:last_epoch"] = json.dumps({"last_epoch": time.time() - 1})
    elif problem in ("short_hold", "long_hold"):
        env.MEETING_MIGRATION_START = str(int(time.time()) - (10 if problem == "short_hold" else 3601))
        s.global_storage.data["sync:last_epoch"] = json.dumps({"last_epoch": time.time() - 4000})
    else:
        pytest.fail(problem)
    before = _observed(s)
    response = s.resume(approval)
    assert response.status in (409, 503)
    assert _SERIES not in asyncio.run(response.text()) and response.headers["cache-control"] == "no-store"
    assert _request(s.worker, "/sync/all").status == 503
    assert _observed(s) == before
    assert all(method == "GET" or url.endswith("/query") for method, url in s.calls)
    if problem == "busy":
        assert json.loads(s.global_storage.data["lock"])["owner"] == "other"


def test_check_does_not_write_token_cache_or_accept_unverified_reads(scenario):
    s = scenario
    s.configure()
    env = s.worker.env
    del env.GOOGLE_API_BEARER_TOKEN
    digest = s.check()
    assert s.oauth.await_count == 1 and not env.STATE_KV.put_calls
    assert s.resume("0" * 64).status == 409
    change(s, public=False)  # 設定内容が同じでも版が変わっていれば、再点検が必要。
    assert s.resume(digest).status == 409
    digest = s.check()
    assert _deliver(s.worker).status == 204
    assert s.resume(digest).status == 409
    assert s.resume(s.check()).status == 200
    with pytest.raises(SettingsError):
        change(s, public=True)
    assert _request(s.worker, _CHECK).status == 409
    assert s.resume(digest).status == 409


@pytest.mark.parametrize("failure", ["discord", "notion", "google", "pagination", "lost_owner"])
def test_failed_check_hides_private_details_and_never_resumes(scenario, monkeypatch, failure):
    s = scenario
    s.configure()
    digest = s.check()
    before = _observed(s)
    fetch = s.fetch

    async def fail(url, options):
        if failure == "lost_owner":
            s.global_storage.data["lock"] = json.dumps({"owner": "other", "expires_at": time.time() + 30})
        if failure == "pagination" and url.endswith("/query"):
            return recurring.response({"has_more": True, "results": [s.page]})
        if failure in ("discord", "notion", "google") and failure in url:
            return recurring.response({"private": "sentinel"}, 503)
        return await fetch(url, options)

    import discord_notion_sync
    import google_apply_sync

    monkeypatch.setattr(s, "inspection_fetch", fail)
    for module in (discord_notion_sync, google_apply_sync):
        monkeypatch.setattr(module, "fetch", fail)
    result = s.resume(digest)
    assert result.status in (409, 503) and "sentinel" not in asyncio.run(result.text())
    assert _observed(s) == before and _request(s.worker, "/sync/all").status == 503
    if failure == "lost_owner":
        assert json.loads(s.global_storage.data["lock"])["owner"] == "other"


@pytest.mark.parametrize("after_deadline", [-300, 1])
def test_rejects_active_or_missed_reminder_window(scenario, monkeypatch, after_deadline):
    s = scenario
    s.configure()
    deadline = datetime(2099, 4, 12, 1, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(time, "time", lambda: deadline + after_deadline)
    s.worker.env.MEETING_MIGRATION_START = str(int(deadline) - 1200)
    result = _request(s.worker, _CHECK)
    assert result.status == 409 and asyncio.run(result.json())["error"] == "meeting_reminder_window"
    assert len(s.messages) == 1 and not s.worker.env.STATE_KV.put_calls


@pytest.mark.parametrize("already_sent", [False, True])
def test_meeting_keeps_private_reminders_and_old_cache(scenario, monkeypatch, already_sent):
    s = scenario
    s.configure()
    env = s.worker.env
    if already_sent:
        env.STATE_KV.data["reminder_cache"] = json.dumps({_EVENT: "old"})
    assert s.resume(s.check()).status == 200
    s.run_manual()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            deadline = datetime(2099, 4, 12, 1, tzinfo=timezone.utc)
            return (deadline - timedelta(minutes=5)).astimezone(tz)

    monkeypatch.setattr(jobs, "datetime", Clock)
    for _ in range(2):
        assert _request(s.worker, "/jobs/reminder").status == 200
    assert [item["channel"] for item in s.messages] == [_PRIVATE] * (1 if already_sent else 2)
    assert not active(s, "public-db")


@pytest.mark.parametrize("problem", ["lost_lock", "unmapped", "stale_cache"])
def test_reminder_rechecks_ownership_and_state_before_posting(scenario, monkeypatch, problem):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    discord = s.discord_api

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2099, 4, 12, 0, 55, tzinfo=timezone.utc).astimezone(tz)

    def changed(method, path, body):
        if method == "GET" and path == recurring.DISCORD_EVENTS_PATH:
            if problem == "lost_lock":
                s.global_storage.data["lock"] = json.dumps({"owner": "other", "expires_at": time.time() + 60})
            if problem == "unmapped":
                return recurring.response([{**s.discord[_EVENT], "id": "unmapped"}])
            if problem == "stale_cache":
                s.worker.env.STATE_KV.data["reminder_cache"] = json.dumps({_EVENT: "sent"})
        return discord(method, path, body)

    monkeypatch.setattr(jobs, "datetime", Clock)
    monkeypatch.setattr(s, "discord_api", changed)
    result = _request(s.worker, "/jobs/reminder")
    assert result.status == 503 and len(s.messages) == 1
    if problem == "stale_cache":
        assert json.loads(s.worker.env.STATE_KV.data["reminder_cache"]) == {_EVENT: "sent"}


def test_initial_handover_only_writes_ledger_and_cursor(monkeypatch):
    s = MigrationScenario(monkeypatch, mixed=True)
    s.configure()
    assert s.resume(s.check()).status == 200
    s.calls.clear()
    kv = s.worker.env.STATE_KV
    kv.put_calls.clear()
    s.run_manual()
    assert s.phase() == "running"
    assert all(method == "GET" or url.endswith("/query") for method, url in s.calls)
    assert [key for key, _ in kv.put_calls] == [RECURRING_STATE_KEY, "sync:updated_min"]


def test_initial_handover_does_not_overwrite_edit_after_discord_get(scenario, monkeypatch):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    discord = s.discord_api
    edited = "2099-04-13T01:30:00Z"

    def edit_after_read(method, path, body):
        result = discord(method, path, body)
        if method == "GET" and path.endswith("/" + _EVENT):
            s.discord[_EVENT]["scheduled_start_time"] = edited
        return result

    monkeypatch.setattr(s, "discord_api", edit_after_read)
    assert s.manual()[0] == 503
    assert s.discord[_EVENT]["scheduled_start_time"] == edited
    assert not s.worker.env.STATE_KV.put_calls and len(s.messages) == 1


@pytest.mark.parametrize("status", [404, 503])
def test_failed_first_read_preserves_snapshot_and_cursor(scenario, monkeypatch, status):
    s = scenario
    s.configure()
    assert _deliver(s.worker).status == 204 and s.resume(s.check()).status == 200
    before = _observed(s)
    discord = s.discord_api

    def fail_read(method, path, body):
        if method == "GET" and path.endswith("/" + _EVENT):
            if status == 404:
                s.discord.pop(_EVENT)
            return recurring.response({}, status)
        return discord(method, path, body)

    monkeypatch.setattr(s, "discord_api", fail_read)
    asyncio.run(s.alarm.alarm())
    assert len(asyncio.run(queue.read_queue(s.alarm.ctx.storage))) == 1
    data = s.worker.env.STATE_KV.data
    for key in (_SNAPSHOT, _QUEUE, RECURRING_STATE_KEY, "sync:updated_min"):
        assert data[key] == before[0][key]
    assert data["sync:google_apply_queue"] == before[0]["sync:google_apply_queue"]
    assert s.global_storage.data["sync:last_epoch"] == before[-1]
    assert s.manual()[0] == 503 and len(s.messages) == 1 and not s.deletes


def test_rejects_lost_settings_even_after_initial_sync(scenario):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    del s.global_storage.data["event-settings:" + settings_scope(s.worker.env)]
    before = _observed(s)
    assert s.manual()[0] == 503 and _observed(s) == before


def test_capacity_exhaustion_never_acknowledges_overflow_or_drops_pending(scenario):
    s = scenario
    s.configure()
    for number in range(queue.MAX_PENDING):
        assert _deliver(s.worker, str(number)).status == 204
    assert _deliver(s.worker, "1").status == 204
    assert _deliver(s.worker, "overflow").status == 503
    assert _request(s.worker, _CHECK).status == 409
    assert len(asyncio.run(queue.read_queue(s.alarm.ctx.storage))) == queue.MAX_PENDING


def test_old_worker_cannot_acquire_or_release_another_lock(scenario):
    env = scenario.worker.env
    stub = env.SYNC_COORDINATOR.getByName("global")
    payload = {"owner": "legacy", "ttl_seconds": 30}
    result = asyncio.run(StateStore._sync_do_rpc(stub, "acquire", payload))
    assert result and result.get("ok") is False and "lock" not in scenario.global_storage.data


@pytest.mark.parametrize("problem", ["new", "changed", "wrong_scope", "rollover"])
def test_delta_is_checked_before_freezing_settings(monkeypatch, problem):
    s = MigrationScenario(monkeypatch, mixed=True)
    s.configure()
    digest = s.check()
    single = s.instances["single"]
    if problem == "rollover":
        del s.instances["first"]["originalStartTime"]
        s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")
    elif problem == "wrong_scope":
        _change_json(s, "sync:google_applied", lambda obj: obj.update(scope="other"))
        s.google_changes = [single]
    else:
        s.google_changes = [{**single, "id": "new"} if problem == "new" else {**single, "summary": "変更あり"}]
    before = _observed(s)
    assert _request(s.worker, _CHECK).status == 409
    assert s.resume(digest).status == 409 and s.phase() == "hold"
    assert _observed(s) == before and not s.worker.env.STATE_KV.put_calls
    change(s, public=False)


def test_identical_applied_single_in_overlap_is_not_replayed(monkeypatch):
    s = MigrationScenario(monkeypatch, mixed=True)
    s.configure()
    s.google_changes = [s.instances["single"]]
    before = deepcopy(s.worker.env.STATE_KV.data["sync:google_applied"])
    assert s.resume(s.check()).status == 200
    s.calls.clear()
    assert s.manual()[0] == 200 and s.phase() == "running"
    assert not any(method == "PATCH" and url.endswith(("/discord-2", "/page-2", "/page-3")) for method, url in s.calls)
    assert len(s.messages) == 3 and s.worker.env.STATE_KV.data["sync:google_applied"] == before


@pytest.mark.parametrize("problem", ["cancel", "rollover", "unrelated", "new_meeting", "uid", "fallback", "late_pending"])
def test_unapproved_first_delta_stops_before_writes(scenario, monkeypatch, problem):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    original = s.google_api

    def change_on_read(method, path, query, body):
        if path == recurring.CALENDAR_PATH:
            if problem == "fallback" and "updatedMin" in query:
                return recurring.response({}, 410)
            if problem == "late_pending":
                _legacy_pending(s, "both")
            if query.get("singleEvents") == ["true"]:
                if problem == "uid":
                    return recurring.response({"items": [{**s.instances["first"], "iCalUID": "other"}]})
                if problem == "rollover":
                    return recurring.response({"items": [s.instances["second"]]})
        return original(method, path, query, body)

    if problem == "cancel":
        s.google_changes = [{"id": _SERIES, "status": "cancelled"}]
    if problem in ("unrelated", "new_meeting"):
        single = {**s.instances["first"], "id": "single", "summary": "定例会" if problem == "new_meeting" else "通常"}
        del single["recurringEventId"]
        s.google_changes = [single]
    monkeypatch.setattr(s, "google_api", change_on_read)
    before = _observed(s)
    s.calls.clear()
    status, _ = s.manual()
    assert status == 503
    assert all(method == "GET" or url.endswith("/query") for method, url in s.calls)
    assert not s.worker.env.STATE_KV.put_calls
    if problem == "late_pending":
        assert json.loads(s.worker.env.STATE_KV.data[_QUEUE])
    else:
        assert _observed(s) == before


@pytest.mark.parametrize("problem", ["missing", "changed", "unavailable"])
def test_initial_poll_cannot_consume_a_concurrent_change(scenario, monkeypatch, problem):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    original = s.discord_api
    lists = 0

    def change_on_poll(method, path, body):
        nonlocal lists
        if method == "GET" and path == recurring.DISCORD_EVENTS_PATH:
            lists += 1
            if lists == 2:
                if problem == "missing":
                    return recurring.response([])
                if problem == "changed":
                    return recurring.response([{**s.discord[_EVENT], "scheduled_start_time": "2099-04-13T01:30:00Z"}])
                return recurring.response({}, 503)
        return original(method, path, body)

    monkeypatch.setattr(s, "discord_api", change_on_poll)
    before = _observed(s)
    assert s.manual()[0] == 503 and lists == 2
    for key in (_SNAPSHOT, _QUEUE, RECURRING_STATE_KEY, "sync:updated_min"):
        assert s.worker.env.STATE_KV.data[key] == before[0][key]
    assert len(s.messages) == 1 and s.global_storage.data["sync:last_epoch"] == before[-1]


@pytest.mark.parametrize("stage", ["arm", "begin", "finish"])
def test_uncertain_transition_never_reports_success_or_continues(scenario, monkeypatch, stage):
    s = scenario
    s.configure()
    digest = s.check()
    stub = s.worker.env.SYNC_COORDINATOR.getByName("global")
    rpc = stub.sync_state

    async def incomplete(raw):
        if json.loads(raw).get("transition") == stage:
            return json.dumps({"ok": True})
        return await rpc(raw)

    monkeypatch.setattr(stub, "sync_state", incomplete)
    if stage == "arm":
        assert s.resume(digest).status == 503
    else:
        assert s.resume(digest).status == 200
        assert s.manual()[0] == 503
    if stage != "finish":
        assert not s.worker.env.STATE_KV.put_calls
    assert _request(s.worker, "/jobs/reminder").status == 503


def test_webhook_arriving_when_armed_can_be_drained_without_self_rpc(scenario, monkeypatch):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    assert _deliver(s.worker).status == 204
    stub = s.worker.env.SYNC_COORDINATOR.getByName(queue.queue_name())

    async def reject_loop(_payload):
        raise AssertionError("Alarm内から同じDOへRPCしない")

    monkeypatch.setattr(stub, "sync_state", reject_loop)
    asyncio.run(s.alarm.alarm())
    assert not asyncio.run(queue.read_queue(s.alarm.ctx.storage))
    assert not active(s, "public-db") and len(s.messages) == 1


def test_public_calendar_is_unavailable_until_checked(scenario):
    s = scenario
    s.configure()
    for stage in ("hold", "ready"):
        if stage == "ready":
            assert s.resume(s.check()).status == 200
        s.calls.clear()
        response = _request(s.worker, "/calendar", method="GET", headers={})
        assert response.status == 503 and response.headers["cache-control"] == "no-store"
        assert not s.calls


def test_pending_notion_notice_is_not_a_clean_legacy_state(scenario):
    s = scenario
    s.configure()
    s.worker.env.STATE_KV.data[schedule_notice_key("page-1")] = json.dumps({"event_id": "first"})
    assert _request(s.worker, _CHECK).status == 409
    assert not s.worker.env.STATE_KV.put_calls


@pytest.mark.parametrize("projected", [False, True])
def test_old_unlinked_public_title_blocks_approval(scenario, projected):
    s = scenario
    s.configure()
    if projected:
        assert s.resume(s.check()).status == 200
        s.run_manual()
    # 旧公開画面では名前だけで除外していた。ID検索で見つからない行も自動公開しない。
    s.notion["old"] = {"id": "old", "parent": {"database_id": "public-db"}, "properties": {
        "イベント名": {"title": [{"text": {"content": "旧定例会"}}]},
    }}
    before = _observed(s)
    assert _request(s.worker, _CHECK).status == 409
    assert _observed(s) == before


@pytest.mark.parametrize("key", [schedule_notice_key("page-1"), schedule_baseline_key("page-1"), "sync:google_applied"])
@pytest.mark.parametrize("when", ["during_fetch", "after_sync"])
def test_late_schedule_or_applied_state_suspends_writes(scenario, monkeypatch, key, when):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    data = s.worker.env.STATE_KV.data
    if when == "during_fetch":
        google_api = s.google_api

        def delayed(method, path, query, body):
            if path == recurring.CALENDAR_PATH:
                data[key] = "{}"
            return google_api(method, path, query, body)

        monkeypatch.setattr(s, "google_api", delayed)
    else:
        s.run_manual()
        data[key] = "{}"
    s.calls.clear()
    s.worker.env.STATE_KV.put_calls.clear()
    assert s.manual()[0] == 503
    assert data[key] == "{}" and not s.worker.env.STATE_KV.put_calls
    assert all(method == "GET" or url.endswith("/query") for method, url in s.calls)


@pytest.mark.parametrize("problem", [
    "location", "description", "scheduled_end_time", "channel_alias", "invalid_window", "unexpected_role",
])
def test_mismatched_projection_is_not_safe_to_apply(scenario, problem):
    s = scenario
    s.configure()
    env = s.worker.env
    if problem == "channel_alias":
        env.REMINDER_CHANNEL_ID = f" {_PRIVATE} "
    elif problem == "invalid_window":
        env.REMINDER_WINDOW_MINUTES = 0
    elif problem == "unexpected_role":
        env.REMINDER_ROLE_ID = "not-an-id"
    else:
        def change_both(snapshot):
            row = json.loads(snapshot[_EVENT])
            row[problem] = "unrelated"
            snapshot[_EVENT] = json.dumps(row)
        _change_json(s, _SNAPSHOT, change_both)
        if problem == "location":
            s.discord[_EVENT]["entity_metadata"]["location"] = "unrelated"
        else:
            s.discord[_EVENT][problem] = "unrelated"
    before = _observed(s)
    assert _request(s.worker, _CHECK).status in (409, 503)
    assert _observed(s) == before


def test_mixed_series_and_single_keep_their_channels_and_visibility(monkeypatch):
    s = MigrationScenario(monkeypatch, mixed=True)
    s.configure()
    assert [post["channel"] for post in s.messages] == [_PRIVATE, "301", "301"]
    assert s.resume(s.check()).status == 200
    s.run_manual()
    assert len(s.messages) == 3
    for gid in ("first", "public"):
        s.instances[gid].update(start={"dateTime": "2099-04-13T12:00:00+09:00"},
                                end={"dateTime": "2099-04-13T13:00:00+09:00"}, updated="2099-04-13T00:10:00Z")
    s.google_changes = [s.instances["first"], s.instances["public"]]
    s.run_cron()
    s.run_cron()
    assert [(item["channel"], item["message_reference"]["message_id"]) for item in s.messages[3:]] == [
        (_PRIVATE, "message-1"), ("301", "message-3"),
    ]
    assert [item["message_reference"]["fail_if_not_exists"] for item in s.messages[3:]] == [True, False]
    assert len(s.discord) == 3 and len(s.notion) == 5
    assert {page["properties"]["GoogleイベントID"]["rich_text"][0]["text"]["content"]
            for page in active(s, "public-db")} == {"public", "single"}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2099, 4, 12, 2, 55, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(jobs, "datetime", Clock)
    for _ in range(2):
        assert _request(s.worker, "/jobs/reminder").status == 200
    assert [item["channel"] for item in s.messages[5:]] == [_PRIVATE, "302"]
    assert "公開講座" in s.messages[-1]["content"] and "運営" not in s.messages[-1]["content"]


def test_ordinary_series_with_old_private_notice_blocks_migration(monkeypatch):
    s = MigrationScenario(monkeypatch, mixed=True)
    s.configure()
    mapping = json.loads(s.worker.env.STATE_KV.data["map:gcal_discord"])

    def wrong_channel(snapshot):
        row = json.loads(snapshot[mapping["public"]])
        row["_creation_notice"]["channel_id"] = _PRIVATE
        snapshot[mapping["public"]] = json.dumps(row)

    _change_json(s, _SNAPSHOT, wrong_channel)
    assert _request(s.worker, _CHECK).status == 409 and not s.calls


@pytest.mark.parametrize("column", ["GoogleイベントID", "メッセージID"])
def test_notion_link_must_match_the_whole_field(scenario, column):
    s = scenario
    s.configure()
    s.page["properties"][column]["rich_text"].append({"text": {"content": "-other"}})
    assert _request(s.worker, _CHECK).status == 409
    assert s.phase() == "hold" and not s.worker.env.STATE_KV.put_calls


def test_wrong_public_reply_target_is_not_accepted(monkeypatch):
    s = MigrationScenario(monkeypatch, mixed=True)
    s.configure()
    s.messages[2]["content"] = s.messages[1]["content"]
    assert _request(s.worker, _CHECK).status == 409


@pytest.mark.parametrize("status,body", [(204, {}), (200, {}), (200, {"items": [], "nextPageToken": False}), (400, {})])
def test_unverified_first_page_cannot_advance_cursor_or_cache_auth(scenario, monkeypatch, status, body):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    google_api = s.google_api

    def fail(method, path, query, payload):
        if query.get("singleEvents") == ["false"]:
            return recurring.response(body, status)
        return google_api(method, path, query, payload)

    s.oauth.reset_mock()
    monkeypatch.setattr(s, "google_api", fail)
    before = _observed(s)
    assert s.manual()[0] == 503 and s.phase() == "ready"
    assert s.oauth.await_count == 1 and not s.worker.env.STATE_KV.put_calls and _observed(s) == before


@pytest.mark.parametrize("problem", [
    "duplicate", "missing_id", "invalid_time", "changed_selected", "future_cursor", "future_update",
])
def test_unverified_raw_delta_is_not_consumed_by_reselection(scenario, problem):
    s = scenario
    s.configure()
    item = deepcopy(s.instances["first"])
    if problem == "missing_id":
        del item["id"]
    elif problem == "invalid_time":
        item["updated"] = "invalid"
    elif problem == "changed_selected":
        item["summary"] = "変更された定例会"
    elif problem == "future_cursor":
        s.worker.env.STATE_KV.data["sync:updated_min"] = "2099-04-14T00:00:00Z"
    elif problem == "future_update":
        item["updated"] = "2099-04-14T00:00:00Z"
    s.google_changes = [item, item] if problem == "duplicate" else [item]
    assert _request(s.worker, _CHECK).status == 409
    assert not s.worker.env.STATE_KV.put_calls and s.phase() == "hold"


@pytest.mark.parametrize("problem", ["missing", "changed_id", "changed_date", "external", "unlinked", "lost_lock"])
def test_initial_apply_cannot_replace_or_overwrite_unverified_notion_page(scenario, monkeypatch, problem):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    notion = s.notion_api
    s.calls.clear()

    def change_on_apply(method, path, body):
        if method == "GET" and path == "/v1/pages/page-1":
            if problem == "missing":
                del s.notion["page-1"]
                return recurring.response({}, 404)
            if problem == "changed_id":
                return recurring.response({**s.page, "id": "unverified"})
            if problem == "changed_date":
                s.edit_date()
            if problem == "external":
                s.notion["late"] = {**deepcopy(s.page), "id": "late", "parent": {"database_id": "public-db"}}
            if problem == "unlinked":
                s.notion["late"] = {"id": "late", "parent": {"database_id": "public-db"}, "properties": {
                    "イベント名": {"title": [{"text": {"content": "旧定例会"}}]},
                }}
            if problem == "lost_lock":
                s.global_storage.data["lock"] = json.dumps({"owner": "other", "expires_at": time.time() + 30})
        return notion(method, path, body)

    monkeypatch.setattr(s, "notion_api", change_on_apply)
    old = deepcopy(s.worker.env.STATE_KV.data)
    assert s.manual()[0] in (409, 503) and s.phase() == "busy"
    assert all(method == "GET" or path.endswith("/query") for method, path in s.calls)
    for key in ("map:gcal_notion", RECURRING_STATE_KEY, "sync:updated_min", _SNAPSHOT):
        assert s.worker.env.STATE_KV.data[key] == old[key]


@pytest.mark.parametrize("failure", ["before_begin", "begin_ack", "before_ledger", "before_cursor", "cursor_ack", "finish_ack"])
def test_restart_does_not_replay_uncertain_writes(scenario, monkeypatch, failure):
    s = scenario
    s.configure()
    approval = s.check()
    assert s.resume(approval).status == 200
    kv = s.worker.env.STATE_KV
    stub = s.worker.env.SYNC_COORDINATOR.getByName("global")
    put, rpc = kv.put, stub.sync_state
    interrupted = []

    async def fail_put(key, value):
        if (failure, key) in (("before_ledger", RECURRING_STATE_KEY), ("before_cursor", "sync:updated_min")):
            interrupted.append(key)
            raise RuntimeError("write refused")
        await put(key, value)
        if failure == "cursor_ack" and key == "sync:updated_min":
            interrupted.append(key)
            raise RuntimeError("ack lost")

    async def fail_rpc(raw):
        action = json.loads(raw).get("transition")
        if action == "begin" and failure == "before_begin":
            interrupted.append(action)
            raise RuntimeError("unavailable")
        result = await rpc(raw)
        if action and failure == f"{action}_ack":
            interrupted.append(action)
            raise RuntimeError("ack lost")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(kv, "put", fail_put)
        patch.setattr(stub, "sync_state", fail_rpc)
        assert s.manual()[0] == 503 and len(interrupted) == 1
    s.restart()
    s.calls.clear()
    if failure == "before_begin":
        assert s.phase() == "ready"
    elif failure == "finish_ack":
        assert s.phase() == "running"
    else:
        assert s.phase() == ("busy" if failure == "begin_ack" else "saving")
        assert s.manual()[0] == 503
        assert s.resume(approval, _RECOVER).status == 409
        recovery = s.check()
        assert s.resume(recovery, _RECOVER).status == 200
        assert s.resume(recovery, _RECOVER).status == 409
    assert all(method == "GET" or path.endswith("/query") for method, path in s.calls)
    if failure in ("before_begin", "begin_ack"):
        assert s.phase() == "ready"
        s.run_manual()
    assert s.phase() == "running"
    assert not active(s, "public-db") and len(s.messages) == 1
    assert json.loads(kv.data[RECURRING_STATE_KEY])["series"][_SERIES]["projection"][0] is False
    assert kv.data["sync:updated_min"] == "2099-04-13T00:00:00Z"


def test_stale_pre_save_reads_do_not_discard_the_recovery_plan(scenario, monkeypatch):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    kv = s.worker.env.STATE_KV
    old = deepcopy(kv.data)
    put = kv.put

    async def lose_ack(key, value):
        await put(key, value)
        if key == "sync:updated_min":
            raise RuntimeError("ack lost")

    with monkeypatch.context() as patch:
        patch.setattr(kv, "put", lose_ack)
        assert s.manual()[0] == 503
    saved = deepcopy(kv.data)
    s.restart()
    s.now += timedelta(minutes=10)
    s.calls.clear()

    async def stale(key):
        return old.get(key)

    # 台帳とcursorの両方が古く見えても、当初の確定値を再構成できるときだけ補完する。
    with monkeypatch.context() as patch:
        patch.setattr(kv, "get", stale)
        assert s.phase() == "saving"
        assert s.resume(s.check(), _RECOVER).status == 200
    assert s.phase() == "running" and kv.data == saved
    assert all(method == "GET" or url.endswith("/query") for method, url in s.calls)
    s.check()


@pytest.mark.parametrize("problem", ["other", "missing"])
def test_wrong_discord_read_cannot_rebind_the_meeting(scenario, monkeypatch, problem):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    original = s.discord_api

    def discord(method, path, body):
        if method == "GET" and path.endswith("/" + _EVENT):
            return recurring.response({"id": "other"} if problem == "other" else {})
        return original(method, path, body)

    monkeypatch.setattr(s, "discord_api", discord)
    before = _observed(s)
    assert s.manual()[0] == 503 and s.phase() == "busy"
    for key in (RECURRING_STATE_KEY, "map:gcal_discord", _SNAPSHOT, "sync:updated_min"):
        assert s.worker.env.STATE_KV.data[key] == before[0][key]
    assert asyncio.run(StateStore(s.worker.env).get_series_rules())[_SERIES].discord_id == _EVENT
    assert len(s.messages) == 1 and not active(s, "public-db")


def test_lock_loss_during_last_kv_read_prevents_cursor_write(scenario, monkeypatch):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    kv = s.worker.env.STATE_KV
    old = kv.data["sync:updated_min"]
    get = kv.get

    async def lose(key):
        if key == "sync:updated_min" and RECURRING_STATE_KEY in [k for k, _ in kv.put_calls]:
            s.global_storage.data["lock"] = json.dumps({"owner": "other", "expires_at": time.time() + 30})
        return await get(key)

    monkeypatch.setattr(kv, "get", lose)
    assert s.manual()[0] in (409, 503)
    assert s.phase() == "saving" and kv.data["sync:updated_min"] == old
    assert json.loads(s.global_storage.data["lock"])["owner"] == "other"


def test_lost_owner_before_cursor_blocks_until_rechecked(scenario, monkeypatch):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    kv = s.worker.env.STATE_KV
    old = kv.data["sync:updated_min"]
    put = kv.put

    async def lose(key, value):
        await put(key, value)
        if key == RECURRING_STATE_KEY:
            s.global_storage.data["lock"] = json.dumps({"owner": "other", "expires_at": time.time() + 30})

    monkeypatch.setattr(kv, "put", lose)
    assert s.manual()[0] in (409, 503)
    assert kv.data["sync:updated_min"] == old and s.phase() == "saving"
    assert _request(s.worker, _CHECK).status == 409
    assert json.loads(s.global_storage.data["lock"])["owner"] == "other"
    del s.global_storage.data["lock"]
    recovery = s.check()
    _legacy_pending(s, "queue")
    assert s.resume(recovery, _RECOVER).status == 409
    assert kv.data["sync:updated_min"] == old and s.phase() == "saving"


@pytest.mark.parametrize("origin", ["discord", "google", "detached", "same_uid", "same_discord"])
def test_unclassified_meeting_during_drain_does_not_use_public_defaults(scenario, origin):
    s = scenario
    s.worker.env.DISCORD_TO_GOOGLE_SYNC_ENABLED = "false"
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    if origin == "discord":
        s.discord["another"] = {**s.discord[_EVENT], "id": "another"}
    else:
        single = {**s.instances["first"], "id": "another"}
        del single["recurringEventId"]
        if origin == "detached":
            single.update(id="first", summary="改名済み", iCalUID="another@example.test")
        elif origin == "same_uid":
            single["summary"] = "改名済み"
        elif origin == "same_discord":
            single.update(summary="改名済み", iCalUID="another@example.test", extendedProperties={
                "private": {"ie_origin": "discord", "ie_discord_event_id": _EVENT},
            })
        else:
            single["iCalUID"] = "another@example.test"
        s.google_changes = [single]
    before = _observed(s)
    status, _ = s.manual()
    assert not active(s, "public-db") and len(s.messages) == 1
    assert status == 503 and s.phase() == "busy"
    assert _observed(s) == before


@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("link", ["internal_discord", "external_google", "valid"])
def test_google_change_checks_both_notion_links_before_applying(monkeypatch, cancelled, link):
    s = MigrationScenario(monkeypatch, mixed=True)
    s.worker.env.DISCORD_TO_GOOGLE_SYNC_ENABLED = "false"
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    kv = s.worker.env.STATE_KV.data
    pages = json.loads(kv["map:gcal_notion"])
    did = json.loads(kv["map:gcal_discord"])["single"]
    if link == "internal_discord":
        page = s.notion[pages["internal"]["single"]]
        page["properties"]["メッセージID"]["rich_text"][0]["text"]["content"] = _EVENT
    elif link == "external_google":
        page = s.notion[pages["external"]["single"]]
        page["properties"]["GoogleイベントID"]["rich_text"][0]["text"]["content"] = "first"
    item = {**s.instances["single"], "summary": "通常予定の変更", "updated": "2099-04-13T00:00:00Z"}
    if cancelled:
        item["status"] = "cancelled"
    s.google_changes = [item]
    before = deepcopy((s.discord, s.notion))
    status, _ = s.manual()
    if link == "valid":
        assert status == 200 and s.phase() == "running"
        assert s.discord[_EVENT] == before[0][_EVENT] and s.page == before[1]["page-1"]
        if cancelled:
            assert s.deletes == [did] and did not in s.discord
        else:
            assert s.discord[did]["name"] == item["summary"]
    else:
        assert (s.discord, s.notion) == before and not s.deletes
        assert status == 503 and s.phase() == "busy" and len(s.messages) == 3


@pytest.mark.parametrize("cancelled", [False, True])
def test_google_lookup_cannot_reassign_an_existing_private_page(scenario, cancelled):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    # 新しい単発予定のIDが手入力され、Discordのリンクも失われた旧定例会のページ。
    item = {**s.instances["first"], "id": "single", "summary": "単発講座", "iCalUID": "single@example.test"}
    del item["recurringEventId"]
    if cancelled:
        item["status"] = "cancelled"
    s.google_changes = [item]
    s.page["properties"]["GoogleイベントID"]["rich_text"][0]["text"]["content"] = "single"
    s.page["properties"]["メッセージID"]["rich_text"] = []
    before = deepcopy((s.notion, s.discord, s.messages))
    status, _ = s.manual()
    assert (s.notion, s.discord, s.messages) == before
    assert status == 503 and s.phase() == "busy"
    assert "single" not in json.loads(s.worker.env.STATE_KV.data["map:gcal_notion"])["internal"]


@pytest.mark.parametrize("change", [
    "wrong_google", "wrong_page", "delete", "external_delete", "ordinary", "ordinary_delete",
])
def test_discord_poll_cannot_follow_a_notion_link_into_a_private_meeting(monkeypatch, change):
    s = MigrationScenario(monkeypatch, mixed=True)
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    kv = s.worker.env.STATE_KV.data
    did = json.loads(kv["map:gcal_discord"])["single"]
    pages = json.loads(kv["map:gcal_notion"])
    page = s.notion[pages["internal"]["single"]]
    if change == "external_delete":
        external = s.notion[pages["external"]["single"]]
        external["properties"]["GoogleイベントID"]["rich_text"][0]["text"]["content"] = "first"
    elif change == "wrong_google":
        page["properties"]["GoogleイベントID"]["rich_text"][0]["text"]["content"] = "first"
    elif change in ("wrong_page", "delete"):
        # 検索に先に現れる定例会の行。両リンクを通常予定と同じにされてもページ自体が異なる。
        for key in ("メッセージID", "GoogleイベントID"):
            s.page["properties"][key] = deepcopy(page["properties"][key])
    if change.endswith("delete"):
        del s.discord[did]
    else:
        s.discord[did]["name"] = "通常予定の編集"
    writes = []

    async def reverse_fetch(url, options):
        # ScheduleScenario の日時だけを変更する PATCH とは別の、Discord 逆同期の経路。
        if url.startswith("https://www.googleapis.com/") and options["method"] in ("PATCH", "DELETE"):
            writes.append((options["method"], url.removeprefix("https://www.googleapis.com")))
            return recurring.response({})
        return await s.fetch(url, options)

    monkeypatch.setattr(recurring.discord_notion_sync, "fetch", reverse_fetch)
    before = deepcopy(s.notion)
    result = _request(s.worker, "/sync/discord-notion")
    if change in ("ordinary", "ordinary_delete"):
        method = "DELETE" if change == "ordinary_delete" else "PATCH"
        assert result.status == 200 and writes == [(method, recurring.CALENDAR_PATH + "/single")]
        assert s.page == before["page-1"]
        if method == "DELETE":
            assert all(s.notion[pages[kind]["single"]]["archived"] for kind in ("internal", "external"))
    else:
        assert not writes and s.notion == before
        assert result.status == 503 and s.phase() == "busy" and len(s.messages) == 3


def test_private_rollover_cannot_patch_an_event_linked_only_by_notion(scenario):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    s.discord[_EVENT]["status"] = 3
    before = deepcopy(s.discord)
    # 次の回の検索で見つかるが、編集可能な列に旧回の Discord ID が入っている。
    page = deepcopy(s.page)
    page["id"] = "page-2"
    page["properties"]["GoogleイベントID"]["rich_text"][0]["text"]["content"] = "second"
    s.notion["page-2"] = page
    s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")
    assert s.manual()[0] == 503 and s.phase() == "busy"
    assert s.discord == before and not active(s, "public-db") and len(s.messages) == 1


@pytest.mark.parametrize("problem", ["lost", "wrong_id", "wrong_projection"])
def test_bad_discord_create_ack_does_not_publish_private_rollover(scenario, monkeypatch, problem):
    s = scenario
    s.worker.env.DISCORD_TO_GOOGLE_SYNC_ENABLED = "false"
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    s.discord[_EVENT]["status"] = 3
    s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")
    discord = s.discord_api
    snapshot = s.worker.env.STATE_KV.data[_SNAPSHOT]

    def lost_ack(method, path, body):
        result = discord(method, path, body)
        if method == "POST" and path == recurring.DISCORD_EVENTS_PATH:
            if problem == "wrong_id":
                return recurring.response({"id": "other"})
            if problem == "wrong_projection":
                s.discord["discord-2"]["name"] = "別の予定"
            else:
                return recurring.response({}, 503)
        return result

    monkeypatch.setattr(s, "discord_api", lost_ack)
    assert s.manual()[0] == 503 and s.phase() == "busy" and len(s.discord) == 2
    assert not active(s, "public-db") and len(s.messages) == 1
    assert asyncio.run(StateStore(s.worker.env).get_series_rules())[_SERIES].discord_id == _EVENT
    assert "second" not in json.loads(s.worker.env.STATE_KV.data["map:gcal_discord"])
    assert s.worker.env.STATE_KV.data[_SNAPSHOT] == snapshot
    assert json.loads(s.worker.env.STATE_KV.data["sync:google_apply_queue"])[0]["id"] == "second"
    assert _request(s.worker, "/sync/discord-notion").status == 503


@pytest.mark.parametrize("completed", [False, True])
def test_old_meeting_cannot_remind_the_public_after_rollover(scenario, monkeypatch, completed):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    # Discordだけ後日に延期済み。Googleの次回選出時にはsnapshotとの差分がない。
    s.discord[_EVENT].update(scheduled_start_time="2099-04-15T04:05:00Z", scheduled_end_time="2099-04-15T05:05:00Z")
    assert _request(s.worker, "/sync/discord-notion").status == 200
    if completed:
        s.discord[_EVENT]["status"] = 3
    s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return s.now.astimezone(tz)

    monkeypatch.setattr(jobs, "datetime", Clock)
    status, _ = s.manual()
    before = deepcopy(s.messages)
    reminder = _request(s.worker, "/jobs/reminder")
    assert s.messages == before and all(post["channel"] == _PRIVATE for post in s.messages)
    if completed:
        assert status == 200 and reminder.status == 200 and s.phase() == "running"
    else:
        assert status == 503 and reminder.status == 503 and s.phase() == "busy"


@pytest.mark.parametrize("already_delayed", [False, True])
def test_running_stops_before_notifying_unselected_last_meeting(scenario, monkeypatch, already_delayed):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    s.instances = {"first": s.instances["first"]}
    s.discord[_EVENT].update(scheduled_start_time="2099-04-15T04:05:00Z", scheduled_end_time="2099-04-15T05:05:00Z")
    if already_delayed:
        assert _request(s.worker, "/sync/discord-notion").status == 200
    s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return s.now.astimezone(tz)

    monkeypatch.setattr(jobs, "datetime", Clock)
    kv = s.worker.env.STATE_KV.data
    snapshot, count = kv[_SNAPSHOT], len(s.messages)
    status, _ = s.manual()
    assert not json.loads(kv[RECURRING_STATE_KEY])["series"][_SERIES]["selected_id"]
    changed = len(s.messages) - count
    reminder = _request(s.worker, "/jobs/reminder")
    assert (changed, len(s.messages) - count - changed) == (0, 0)
    assert status == reminder.status == 503 and s.phase() == "busy"
    assert kv[_SNAPSHOT] == snapshot and "reminder_cache" not in kv


def test_edited_previous_meeting_is_not_public_on_rollover(scenario):
    s = scenario
    s.worker.env.DISCORD_TO_GOOGLE_SYNC_ENABLED = "false"
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    s.discord[_EVENT].update(status=3, name="改名済み")
    s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")
    status, _ = s.manual()
    assert not active(s, "public-db") and len(s.messages) == 1
    assert status == 503 and s.phase() == "busy"


@pytest.mark.parametrize("path", ["/sync/all", "/sync/discord-notion"])
def test_missing_selected_meeting_does_not_erase_reply_target(scenario, path):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    snapshot = s.worker.env.STATE_KV.data[_SNAPSHOT]
    s.discord.clear()
    result = _request(s.worker, path)
    assert s.worker.env.STATE_KV.data[_SNAPSHOT] == snapshot
    assert result.status == 503 and s.phase() == "busy" and len(s.messages) == 1


def test_missing_ordinary_selection_also_stops_migration_poll(monkeypatch):
    s = MigrationScenario(monkeypatch, mixed=True)
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    kv = s.worker.env.STATE_KV.data
    before = kv[_SNAPSHOT]
    del s.discord[json.loads(kv["map:gcal_discord"])["public"]]
    assert _request(s.worker, "/sync/discord-notion").status == 503
    assert s.phase() == "busy" and kv[_SNAPSHOT] == before


@pytest.mark.parametrize(("lag", "link"), [
    ("map:gcal_discord", None), (RECURRING_STATE_KEY, None), ("both", None), ("all", None),
    ("all", "empty"), ("all", "other"), ("all", "external_only"),
    ("all", "internal_empty"), ("all", "internal_other"),
    ("unselected", None), ("unselected", "internal_other"), ("unselected", "internal_empty"),
    ("stale_selection", None), ("unidentified", "internal_empty"),
    ("unidentified", "internal_other"), ("unidentified", "no_pages"),
])
@pytest.mark.parametrize("legacy", [False, True])
def test_first_gap_with_partial_index_keeps_ordinary_pages_and_original(monkeypatch, lag, link, legacy):
    s = MigrationScenario(monkeypatch, mixed=True)
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    assert s.resume(s.check(), _COMPLETE).status == 200
    env = s.worker.env
    del env.MEETING_MIGRATION_START, env.MEETING_MIGRATION_EXPECTED
    kv = env.STATE_KV
    did = json.loads(kv.data["map:gcal_discord"])["public"]
    row = json.loads(json.loads(kv.data[_SNAPSHOT])[did])
    if legacy:
        # 旧版の指紋と元投稿しかない場合を再現する。
        row.pop("_selected_occurrence", None)
        _change_json(s, _SNAPSHOT, lambda obj: obj.update({did: json.dumps(row, sort_keys=True, ensure_ascii=False)}))
    else:
        assert row["_selected_occurrence"] == [settings_scope(env), "course", "public"]
    if link:
        pages = json.loads(kv.data["map:gcal_notion"])
        page = s.notion[pages["internal"]["public"]]
        if link.startswith("internal_") or link == "no_pages":
            s.notion[pages["external"]["public"]]["archived"] = True
        if link in ("external_only", "no_pages"):
            page["archived"] = True
        else:
            page["properties"]["GoogleイベントID"]["rich_text"][0]["text"]["content"] = "single" if link.endswith("other") else ""
        env.DISCORD_TO_GOOGLE_SYNC_ENABLED = "true" if link.endswith("other") else "false"
    snapshot, pending = kv.data[_SNAPSHOT], kv.data[_QUEUE]
    before = deepcopy(s.notion)
    count = len(s.messages)
    get, discord = kv.get, s.discord_api
    s.calls.clear()

    async def lagging_index(key):
        value = await get(key)
        if lag == "unidentified" and key == schedule_baseline_key(page["id"]):
            return None
        if key == "map:gcal_notion" and lag in ("all", "unselected", "unidentified"):
            return json.dumps({"internal": {}, "external": {}})
        if key == RECURRING_STATE_KEY:
            if lag == "map:gcal_discord":
                return value
            data = json.loads(value)
            if lag in ("unselected", "stale_selection"):
                data["series"]["course"].update(selected_id="", schedule=None, content_hash="")
            else:
                del data["series"]["course"]
            return json.dumps(data)
        if key == "map:gcal_discord" and lag not in (RECURRING_STATE_KEY, "stale_selection"):
            data = json.loads(value)
            del data["public"]
            if lag == "unidentified":
                del data["single"]
            return json.dumps(data)
        return value

    def lagging_list(method, path, body):
        if lag == "unidentified" and link == "internal_other" and path == recurring.DISCORD_EVENTS_PATH + "/" + did:
            # 予定そのものが消えても、別の単発の削除は許さない。
            return recurring.response({}, 404)
        if method == "GET" and path == recurring.DISCORD_EVENTS_PATH:
            return recurring.response([event for key, event in s.discord.items() if key != did])
        return discord(method, path, body)

    with monkeypatch.context() as patch:
        patch.setattr(kv, "get", lagging_index)
        patch.setattr(s, "discord_api", lagging_list)
        failed = _request(s.worker, "/sync/discord-notion")
        assert not any(method == "DELETE" for method, _ in s.calls)
        assert s.notion == before and not s.deletes
        assert failed.status == 500 and asyncio.run(failed.json())["error"] == "event_settings_registry_invalid"
        assert (kv.data[_SNAPSHOT], kv.data[_QUEUE]) == (snapshot, pending)
    returned = _request(s.worker, "/sync/discord-notion")
    assert returned.status == 200 and asyncio.run(returned.json())["created"] == 0
    assert s.notion == before and len(s.messages) == count


def test_unselected_single_deletion_still_works_with_google_writes_off(monkeypatch):
    s = MigrationScenario(monkeypatch, mixed=True)
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    assert s.resume(s.check(), _COMPLETE).status == 200
    env = s.worker.env
    del env.MEETING_MIGRATION_START, env.MEETING_MIGRATION_EXPECTED
    env.DISCORD_TO_GOOGLE_SYNC_ENABLED = "false"
    kv = env.STATE_KV.data
    did = json.loads(kv["map:gcal_discord"])["single"]
    s.discord.pop(did)
    s.calls.clear()
    assert _request(s.worker, "/sync/discord-notion").status == 200
    assert did not in json.loads(kv[_SNAPSHOT])
    archived = [page for page in s.notion.values() if page.get("archived")]
    assert len(archived) == 2 and all(google_apply_sync._notion_extract_rich_text(page, "GoogleイベントID") == "single"
                                      for page in archived)
    assert not any(method != "GET" and "googleapis.com" in url for method, url in s.calls)


@pytest.fixture
def migrated(scenario):
    s = scenario
    env = s.worker.env
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    assert s.resume(s.check(), _COMPLETE).status == 200
    del env.MEETING_MIGRATION_EXPECTED, env.MEETING_MIGRATION_START
    return s


@pytest.mark.parametrize("lag", ["registry", "both", "all"])
def test_missing_parent_does_not_discard_legacy_meeting_notice(migrated, lag):
    s = migrated
    kv = s.worker.env.STATE_KV.data
    row = json.loads(json.loads(kv[_SNAPSHOT])[_EVENT])
    row.pop("_selected_occurrence", None)
    _change_json(s, _SNAPSHOT, lambda obj: obj.update({_EVENT: json.dumps(row, sort_keys=True, ensure_ascii=False)}))
    snapshot = kv[_SNAPSHOT]
    s.discord.clear()
    _change_json(s, RECURRING_STATE_KEY, lambda obj: obj["series"].pop(_SERIES))
    if lag != "registry":
        kv["map:gcal_discord"] = "{}"
    if lag == "all":
        kv["map:gcal_notion"] = "{}"
    result = _request(s.worker, "/sync/discord-notion")
    assert kv[_SNAPSHOT] == snapshot and result.status == 500
    assert len(s.messages) == 1 and not s.page.get("archived")


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("lag", ["removed", "unselected", "stale_selection"])
def test_first_gap_does_not_retire_migrated_binding_on_stale_indexes(migrated, monkeypatch, legacy, lag):
    s = migrated
    kv = s.worker.env.STATE_KV.data
    if legacy:
        row = json.loads(json.loads(kv[_SNAPSHOT])[_EVENT])
        row.pop("_selected_occurrence")
        _change_json(s, _SNAPSHOT, lambda obj: obj.update({_EVENT: json.dumps(row, sort_keys=True, ensure_ascii=False)}))
    snapshot, pending = kv[_SNAPSHOT], kv[_QUEUE]
    discord = s.discord_api

    def lagging_list(method, path, body):
        if method == "GET" and path == recurring.DISCORD_EVENTS_PATH:
            return recurring.response([])
        return discord(method, path, body)

    with monkeypatch.context() as patch:
        patch.setattr(s, "discord_api", lagging_list)
        registry = json.loads(kv[RECURRING_STATE_KEY])
        if lag == "removed":
            del registry["series"][_SERIES]
        else:
            registry["series"][_SERIES].update(selected_id="", schedule=None, content_hash="")
        patch.setitem(kv, RECURRING_STATE_KEY, json.dumps(registry))
        if lag != "stale_selection":
            patch.setitem(kv, "map:gcal_discord", "{}")
            patch.setitem(kv, "map:gcal_notion", "{}")
            patch.setitem(s.page, "archived", True)
        result = _request(s.worker, "/sync/discord-notion")
        assert (kv[_SNAPSHOT], kv[_QUEUE]) == (snapshot, pending)
        assert result.status == 500 and asyncio.run(result.json())["error"] == "event_settings_registry_invalid"
    assert _request(s.worker, "/sync/discord-notion").status == 200
    assert len(s.messages) == 1 and not s.deletes and not s.page.get("archived")


def test_last_meeting_can_leave_snapshot_after_normal_rollover(migrated, monkeypatch):
    s = migrated
    s.instances = {"first": s.instances["first"]}
    s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")
    monkeypatch.setattr(discord_notion_sync, "datetime", recurring.google_calendar_sync.datetime)
    s.discord.clear()
    s.run_manual()
    kv = s.worker.env.STATE_KV.data
    assert not json.loads(kv[RECURRING_STATE_KEY])["series"][_SERIES]["selected_id"]
    assert not json.loads(kv[_SNAPSHOT]) and not s.page.get("archived")
    assert len(s.messages) == 1 and not s.deletes


def test_missing_legacy_snapshot_is_not_first_registration(migrated):
    s = migrated
    env = s.worker.env
    env.STATE_KV.data[_SNAPSHOT] = "{}"
    assert _request(s.worker, "/sync/discord-notion").status == 500
    assert len(s.messages) == 1 and env.STATE_KV.data[_SNAPSHOT] == "{}"


@pytest.mark.parametrize("status", [404, 503])
def test_missing_event_patch_failure_does_not_recreate_or_lose_reply(migrated, monkeypatch, status):
    s = migrated
    event = s.discord.pop(_EVENT)
    s.edit_date()
    discord = s.discord_api
    attempts = []

    def fail_patch(method, path, body):
        if method == "PATCH" and path == recurring.DISCORD_EVENTS_PATH + "/" + _EVENT:
            attempts.append(path)
            return recurring.response({}, status)
        return discord(method, path, body)

    with monkeypatch.context() as patch:
        patch.setattr(s, "discord_api", fail_patch)
        code, detail = s.manual()
        assert code == 500 and detail["google_apply"]["pending_events"] == 1
        assert detail["discord_notion"]["missing_selected"] == 1
        assert len(attempts) == 1 and not s.discord and len(s.messages) == 1
    s.discord[_EVENT] = event
    s.run_manual()
    assert list(s.discord) == [_EVENT] and len(s.messages) == 2
    assert s.messages[-1]["channel"] == _PRIVATE
    assert s.messages[-1]["message_reference"] == {"message_id": "message-1", "fail_if_not_exists": True}


@pytest.mark.parametrize("cancelled", [True, False])
def test_google_cancellation_or_registration_off_retires_a_gap(migrated, cancelled):
    s = migrated
    s.discord.clear()
    assert _request(s.worker, "/sync/discord-notion").status == 200
    if cancelled:
        s.google_changes = [{"id": _SERIES, "status": "cancelled"}]
    else:
        change(s, discord=False)
    s.run_manual()
    assert not json.loads(s.worker.env.STATE_KV.data[_SNAPSHOT])
    assert len(s.messages) == 1 and s.deletes == [_EVENT]
    if not cancelled:
        change(s, discord=True)
        s.run_manual()
        s.run_manual()
        assert list(s.discord) == ["discord-2"]
        assert [message["channel"] for message in s.messages] == [_PRIVATE, _PRIVATE]
        assert "message_reference" not in s.messages[-1]


def test_confirmed_change_is_not_queued_again_when_snapshot_lags(migrated):
    s = migrated
    kv = s.worker.env.STATE_KV.data
    old = kv[_SNAPSHOT]
    s.discord[_EVENT]["scheduled_start_time"] = "2099-04-13T01:15:00Z"
    assert _request(s.worker, "/sync/discord-notion").status == 200
    current = kv[_SNAPSHOT]
    s.restart()
    kv[_SNAPSHOT] = old
    assert _request(s.worker, "/sync/discord-notion").status == 200
    assert kv[_SNAPSHOT] == current and not json.loads(kv[_QUEUE]) and len(s.messages) == 2


@pytest.mark.parametrize("status", [3, 4])
def test_inactive_meeting_does_not_start_a_reminder(migrated, status):
    s = migrated
    env = s.worker.env
    state = StateStore(env)
    event = {**s.discord[_EVENT], "status": status}
    now = datetime(2099, 4, 12, 0, 55, tzinfo=timezone.utc)
    assert asyncio.run(jobs._run_reminder_events(env, state, [event], now_utc=now))
    assert len(s.messages) == 1 and "reminder_cache" not in env.STATE_KV.data
    meeting = asyncio.run(state.get_series_rules())[_SERIES].meeting
    assert meeting is not None and not meeting.reminder_started


def test_reminder_cannot_bypass_missing_legacy_snapshot(migrated):
    s = migrated
    env = s.worker.env
    env.STATE_KV.data[_SNAPSHOT] = "{}"
    now = datetime(2099, 4, 12, 0, 55, tzinfo=timezone.utc)
    result = asyncio.run(jobs._run_reminder_events(
        env, StateStore(env), list(s.discord.values()), now_utc=now, return_detail=True,
    ))
    assert isinstance(result, dict) and not result["ok"]
    assert len(s.messages) == 1 and "reminder_cache" not in env.STATE_KV.data


@pytest.mark.parametrize("problem", ["lost", "wrong_id", "wrong_projection"])
def test_unconfirmed_registration_cannot_be_published_after_migration(migrated, monkeypatch, problem):
    s = migrated
    s.discord[_EVENT]["status"] = 3
    s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")
    discord = s.discord_api
    snapshot = s.worker.env.STATE_KV.data[_SNAPSHOT]

    def lost_ack(method, path, body):
        result = discord(method, path, body)
        if method == "POST" and path == recurring.DISCORD_EVENTS_PATH:
            if problem == "wrong_id":
                return recurring.response({"id": "other"})
            if problem == "wrong_projection":
                s.discord["discord-2"]["name"] = "別の予定"
            else:
                return recurring.response({}, 503)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(s, "discord_api", lost_ack)
        status, _ = s.manual()
    assert len(s.messages) == 1 and not active(s, "public-db") and status == 500
    s.restart()
    assert _request(s.worker, "/sync/discord-notion").status == 500
    assert _request(s.worker, "/jobs/reminder").status == 500
    assert s.manual()[0] == 500
    assert s.discord_serial == 2 and len(s.messages) == 1 and not active(s, "public-db")
    assert s.worker.env.STATE_KV.data[_SNAPSHOT] == snapshot


@pytest.mark.parametrize("during_migration", [False, True])
def test_retired_meeting_returning_after_a_gap_cannot_use_public_defaults(scenario, monkeypatch, during_migration):
    s = scenario
    env = s.worker.env
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    if not during_migration:
        assert s.resume(s.check(), _COMPLETE).status == 200
        del env.MEETING_MIGRATION_EXPECTED, env.MEETING_MIGRATION_START
        event = s.discord.pop(_EVENT)
        assert _request(s.worker, "/sync/discord-notion").status == 200
    else:
        s.discord[_EVENT]["status"] = 3
    s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")
    s.run_manual()
    if during_migration:
        event = s.discord.pop(_EVENT)
        assert _request(s.worker, "/sync/discord-notion").status == 200
        api = s.discord_api

        def with_new_original(method, path, body):
            if method == "GET" and path == "/api/v10/channels/201/messages/message-2":
                return recurring.response({**s.original, "id": "message-2", "content": s.messages[-1]["content"]})
            return api(method, path, body)

        monkeypatch.setattr(s, "discord_api", with_new_original)
        s.restart()
        assert s.resume(s.check(), _COMPLETE).status == 200
        del env.MEETING_MIGRATION_EXPECTED, env.MEETING_MIGRATION_START
    assert [post["channel"] for post in s.messages] == [_PRIVATE, _PRIVATE]
    s.discord[_EVENT] = {**event, "status": 1, "name": "改名済み", "scheduled_start_time": "2099-04-15T04:05:00Z",
                         "scheduled_end_time": "2099-04-15T05:05:00Z"}
    s.restart()
    assert _request(s.worker, "/sync/discord-notion").status == 200
    env = s.worker.env
    assert asyncio.run(jobs._run_reminder_events(env, StateStore(env), list(s.discord.values()), now_utc=s.now))
    assert [post["channel"] for post in s.messages] == [_PRIVATE, _PRIVATE]
    assert not active(s, "public-db") and "reminder_cache" not in env.STATE_KV.data


def test_unselected_last_meeting_cannot_notify_after_discord_delay(migrated):
    s = migrated
    env = s.worker.env
    s.instances = {"first": s.instances["first"]}
    s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")
    s.discord[_EVENT].update(scheduled_start_time="2099-04-15T04:05:00Z", scheduled_end_time="2099-04-15T05:05:00Z")
    s.run_manual()
    assert not json.loads(env.STATE_KV.data[RECURRING_STATE_KEY])["series"][_SERIES]["selected_id"]
    assert asyncio.run(jobs._run_reminder_events(env, StateStore(env), list(s.discord.values()), now_utc=s.now))
    assert len(s.messages) == 1 and "reminder_cache" not in env.STATE_KV.data


@pytest.mark.parametrize("empty_selection", [False, True])
def test_stale_indexes_after_rollover_cannot_consume_first_listing(migrated, monkeypatch, empty_selection):
    s = migrated
    env = s.worker.env
    kv = env.STATE_KV.data
    keys = (RECURRING_STATE_KEY, "map:gcal_discord")
    previous = {key: kv[key] for key in keys}
    s.discord[_EVENT]["status"] = 3
    s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")
    discord = s.discord_api

    def lagging_list(method, path, body):
        if method == "GET" and path == recurring.DISCORD_EVENTS_PATH:
            return recurring.response([s.discord[_EVENT]])
        return discord(method, path, body)

    with monkeypatch.context() as patch:
        patch.setattr(s, "discord_api", lagging_list)
        s.run_manual()
    current = {key: kv[key] for key in keys}
    assert s.discord_serial == 2 and len(s.messages) == 1
    kv.update(previous)
    if empty_selection:
        _change_json(s, RECURRING_STATE_KEY, lambda row: row["series"][_SERIES].update(
            selected_id="", schedule=None, content_hash="",
        ))
    s.restart()
    assert _request(s.worker, "/sync/discord-notion").status == (200 if empty_selection else 500)
    assert "discord-2" not in json.loads(kv[_SNAPSHOT]) and len(s.messages) == 1
    kv.update(current)
    assert _request(s.worker, "/sync/discord-notion").status == 200
    assert [message["channel"] for message in s.messages] == [_PRIVATE, _PRIVATE]


def test_retired_meeting_cannot_be_edited_as_a_single_from_notion(migrated):
    s = migrated
    s.discord[_EVENT]["status"] = 3
    s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")
    s.run_manual()
    s.edit_date()
    del s.instances["first"]["recurringEventId"]
    s.google_changes = [s.instances["first"]]
    assert s.manual()[0] == 500
    assert not s.schedule_patches and not active(s, "public-db")
    assert schedule_notice_key("page-1") not in s.worker.env.STATE_KV.data


def test_public_calendar_hides_retired_meeting_by_either_link(migrated, monkeypatch):
    from tests.test_notion_calendar_data import _INTERNAL_DB, _PUBLIC_DB, _mock_pages, _page, _read

    s = migrated
    s.discord[_EVENT]["status"] = 3
    s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")
    s.run_manual()
    s.restart()
    env = s.worker.env
    env.NOTION_EVENT_ID, env.NOTION_EVENT_INTERNAL_ID = _PUBLIC_DB, _INTERNAL_DB
    rows = [_page(n, title, "2099-04-13") for n, title in enumerate(("改名済み", "旧形式", "公開講座"), 1)]
    rows[0]["properties"]["GoogleイベントID"] = {"rich_text": [{"plain_text": "first"}]}
    rows[1]["properties"]["メッセージID"] = {"rich_text": [{"plain_text": _EVENT}]}
    _mock_pages(monkeypatch, {"results": rows, "has_more": False})
    assert [item.title for item in _read(env, 2099, 4)[13]] == ["公開講座"]


@pytest.mark.parametrize("kind", ["single", "split", "queue"])
def test_migrated_series_cannot_become_an_unclassified_public_event(migrated, kind):
    s = migrated
    env = s.worker.env
    event = {**s.instances["first"], "summary": "改名後の講座"}
    if kind == "split":
        event.update(id="split", recurringEventId="other")
    else:
        del event["recurringEventId"]
        if kind == "single":
            event["id"] = _SERIES
    if kind == "queue":
        env.STATE_KV.data["sync:google_apply_queue"] = json.dumps([event])
    else:
        s.google_changes = [event]
    before = _observed(s)
    assert s.manual()[0] == 500
    assert not active(s, "public-db") and _observed(s)[1:] == before[1:]
    for key in (RECURRING_STATE_KEY, "sync:updated_min", "sync:google_apply_queue"):
        assert env.STATE_KV.data[key] == before[0][key]


def test_migrated_discord_update_cannot_rebind_to_a_different_id(migrated, monkeypatch):
    s = migrated
    s.edit_date()
    api = s.discord_api

    def wrong_target(method, path, body):
        if method == "PATCH" and path == recurring.DISCORD_EVENTS_PATH + "/" + _EVENT:
            return recurring.response({"id": "other"})
        return api(method, path, body)

    monkeypatch.setattr(s, "discord_api", wrong_target)
    assert s.manual()[0] == 500
    state = StateStore(s.worker.env)
    assert asyncio.run(state.get_series_rules())[_SERIES].discord_id == _EVENT
    assert asyncio.run(state.get_gcal_discord_map()) == {"first": _EVENT}
    assert len(s.messages) == 1 and not active(s, "public-db")


@pytest.mark.parametrize("module", [jobs, discord_notion_sync, google_apply_sync])
def test_transport_error_after_discord_post_does_not_repeat_request(monkeypatch, module):
    attempts = []

    async def lost_response(*args, **kwargs):
        attempts.append(1)
        raise TypeError("response lost")

    monkeypatch.setattr(module, "_runtime_fetch", lost_response)
    with pytest.raises(TypeError, match="response lost"):
        asyncio.run(module.fetch("https://discord.com/api/v10/channels/201/messages", {"method": "POST"}))
    assert len(attempts) == 1


@pytest.mark.parametrize("kind", ["creation", "reminder", "change"])
def test_unconfirmed_post_after_migration_survives_loss_of_both_kv_records(migrated, monkeypatch, kind):
    s = migrated
    env = s.worker.env
    discord = s.discord_api
    previous = {key: env.STATE_KV.data[key] for key in (_SNAPSHOT, _QUEUE)}
    path = "/sync/discord-notion"
    if kind == "reminder":
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2099, 4, 12, 0, 55, tzinfo=timezone.utc).astimezone(tz)

        monkeypatch.setattr(jobs, "datetime", Clock)
        path = "/jobs/reminder"
    elif kind == "creation":
        s.discord[_EVENT]["status"] = 3
        s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")
        path = "/sync/all"
    else:
        s.discord[_EVENT]["scheduled_start_time"] = "2099-04-13T01:15:00Z"

    def ambiguous(method, target, body):
        result = discord(method, target, body)
        if method == "POST" and target.endswith("/messages"):
            return recurring.response({}, 503)
        return result

    monkeypatch.setattr(s, "discord_api", ambiguous)
    assert _request(s.worker, path).status == 500 and len(s.messages) == 2
    s.restart()
    env.STATE_KV.data.update(previous)
    assert _request(s.worker, path).status == 500
    assert len(s.messages) == 2 and "reminder_cache" not in env.STATE_KV.data


def test_confirmed_private_replies_release_guard_only_after_snapshot_saved(migrated, monkeypatch):
    s = migrated
    event = s.discord[_EVENT]
    for minute in (10, 15):
        event["scheduled_start_time"] = f"2099-04-13T01:{minute}:00Z"
        assert _request(s.worker, "/sync/discord-notion").status == 200
    assert len(s.messages) == 3
    kv = s.worker.env.STATE_KV
    put = kv.put

    async def fail(key, value):
        if key == _SNAPSHOT:
            raise RuntimeError("lost snapshot")
        await put(key, value)

    event["scheduled_start_time"] = "2099-04-13T01:20:00Z"
    with monkeypatch.context() as patch:
        patch.setattr(kv, "put", fail)
        with pytest.raises(RuntimeError, match="lost snapshot"):
            _request(s.worker, "/sync/discord-notion")
    s.restart()
    assert _request(s.worker, "/sync/discord-notion").status == 500
    assert len(s.messages) == 4


@pytest.mark.parametrize("failure", ["missing", "deleted", "ack", "unavailable", "ok"])
def test_private_reply_is_still_protected_after_migration(migrated, monkeypatch, failure):
    s = migrated
    env = s.worker.env
    if failure == "missing":
        def remove_original(snapshot):
            event = json.loads(snapshot[_EVENT])
            del event["_creation_notice"]
            snapshot[_EVENT] = json.dumps(event, ensure_ascii=False, sort_keys=True)

        _change_json(s, _SNAPSHOT, remove_original)
    event = s.discord.pop(_EVENT)
    assert _request(s.worker, "/sync/discord-notion").status == 200
    event["scheduled_start_time"] = "2099-04-13T01:15:00Z"
    s.discord[_EVENT] = event
    attempts = []
    api = s.discord_api

    def discord(method, path, body):
        if method == "POST" and path.endswith("/messages"):
            attempts.append(body)
            if failure == "deleted":
                return recurring.response({}, 400)
            if failure in ("ack", "unavailable"):
                api(method, path, body)
                return recurring.response({}, 200 if failure == "ack" else 503)
        return api(method, path, body)

    monkeypatch.setattr(s, "discord_api", discord)
    result = _request(s.worker, "/sync/discord-notion")
    assert result.status == (200 if failure == "ok" else 500)
    if failure == "missing":
        assert not attempts
    else:
        assert attempts[0]["message_reference"] == {"message_id": "message-1", "fail_if_not_exists": True}
    if failure != "ok":
        pending = json.loads(env.STATE_KV.data[_QUEUE])[0]["notification"]
        assert pending["kind"] == "rescheduled" and pending["channel_id"] == _PRIVATE
    if failure in ("ack", "unavailable"):
        s.restart()
        assert _request(s.worker, "/sync/discord-notion").status == 500
        assert len(attempts) == 1
    assert all(message["channel"] == _PRIVATE for message in s.messages)


@pytest.mark.parametrize("path", ["/sync/all", "/sync/discord-notion"])
@pytest.mark.parametrize("problem", ["lock", "pending", "settings"])
def test_poll_rechecks_before_change_notification(scenario, monkeypatch, path, problem):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    s.discord[_EVENT]["scheduled_start_time"] = "2099-04-13T01:15:00Z"
    discord = s.discord_api

    def change_during_list(method, url, body):
        if method == "GET" and url == recurring.DISCORD_EVENTS_PATH:
            if problem == "lock":
                s.global_storage.data["lock"] = json.dumps({"owner": "other", "expires_at": time.time() + 60})
            elif problem == "pending":
                _legacy_pending(s, "queue", "change")
            else:
                del s.global_storage.data["event-settings:" + settings_scope(s.worker.env)]
        return discord(method, url, body)

    monkeypatch.setattr(s, "discord_api", change_during_list)
    assert _request(s.worker, path).status in (409, 503)
    assert len(s.messages) == 1 and s.phase() == "busy"
    if problem == "pending":
        assert json.loads(s.worker.env.STATE_KV.data[_QUEUE])[0]["notification"]["reply_to"] == "message-1"


@pytest.mark.parametrize("status", [200, 204])
def test_reminder_missing_message_id_does_not_confirm_or_retry(scenario, monkeypatch, status):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    discord = s.discord_api

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2099, 4, 12, 0, 55, tzinfo=timezone.utc).astimezone(tz)

    def uncertain(method, path, body):
        result = discord(method, path, body)
        if method == "POST" and path.endswith("/messages"):
            return recurring.response({}, status)
        return result

    monkeypatch.setattr(jobs, "datetime", Clock)
    monkeypatch.setattr(s, "discord_api", uncertain)
    assert _request(s.worker, "/jobs/reminder").status == 503
    s.restart()
    assert s.phase() == "busy" and _request(s.worker, "/jobs/reminder").status == 503
    assert len(s.messages) == 2 and "reminder_cache" not in s.worker.env.STATE_KV.data


def test_missing_private_reply_target_does_not_fall_back_to_a_plain_post(scenario, monkeypatch):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    s.edit_date()
    discord = s.discord_api

    def original_deleted(method, path, body):
        if method == "POST" and path.endswith("/messages"):
            # 点検後、送信までに元投稿が削除された場合の Discord の挙動。
            if body.get("message_reference", {}).get("fail_if_not_exists") is True:
                return recurring.response({}, 400)
        return discord(method, path, body)

    monkeypatch.setattr(s, "discord_api", original_deleted)
    status, _ = s.manual()
    assert len(s.messages) == 1 and status == 503 and s.phase() == "busy"
    pending = json.loads(s.worker.env.STATE_KV.data[_QUEUE])[0]
    assert pending["op"] == "notify" and pending["notification"]["reply_to"] == "message-1"


def test_uncertain_notification_after_initial_sync_is_not_replayed(scenario, monkeypatch):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    s.edit_date()
    send = s.discord_api

    def lose(method, path, body):
        response = send(method, path, body)
        if method == "POST" and path.endswith("/messages"):
            return recurring.response({}, 503)
        return response

    monkeypatch.setattr(s, "discord_api", lose)
    assert s.manual()[0] >= 500 and len(s.messages) == 2
    s.restart()
    assert s.manual()[0] == 503 and len(s.messages) == 2
    assert s.phase() == "busy" and _request(s.worker, _CHECK).status == 409
    assert json.loads(s.worker.env.STATE_KV.data[_QUEUE])[0]["op"] == "notify"


@pytest.mark.parametrize("problem", ["single", "rollover", "unavailable"])
def test_completion_rechecks_google_even_without_webhooks(scenario, monkeypatch, problem):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    digest = s.check()
    if problem == "single":
        single = {**s.instances["first"], "id": "another", "iCalUID": "another@example.test"}
        del single["recurringEventId"]
        s.google_changes = [single]
    elif problem == "rollover":
        s.now = datetime.fromisoformat("2099-04-14T13:00:00+09:00")
    else:
        original = s.google_api

        def unavailable(method, path, query, body):
            if path == recurring.CALENDAR_PATH:
                return recurring.response({}, 410)
            return original(method, path, query, body)

        monkeypatch.setattr(s, "google_api", unavailable)
    before = _observed(s)
    assert s.resume(digest, _COMPLETE).status == 409
    assert _request(s.worker, _CHECK).status == 409 and s.phase() == "running"
    assert _observed(s) == before


def test_completion_rechecks_webhook_count_after_final_state_reads(scenario, monkeypatch):
    s = scenario
    s.configure()
    assert s.resume(s.check()).status == 200
    s.run_manual()
    digest = s.check()
    stub = s.worker.env.SYNC_COORDINATOR.getByName(queue.queue_name())
    rpc = stub.sync_state
    injected = False

    async def arriving(raw):
        nonlocal injected
        result = await rpc(raw)
        if not injected and json.loads(raw)["action"] == "google_webhook_capacity":
            injected = True
            assert (await s.worker.fetch(Request("https://example.test/gcal/webhook", method="POST", headers={
                "X-Goog-Channel-Token": "test-webhook", "X-Goog-Channel-ID": "test-watch",
                "X-Goog-Message-Number": "2",
            }))).status == 204
        return result

    monkeypatch.setattr(stub, "sync_state", arriving)
    assert s.resume(digest, _COMPLETE).status == 409 and injected
    assert s.phase() == "running" and len(asyncio.run(queue.read_queue(s.alarm.ctx.storage))) == 1


def test_completion_rechecks_drains_and_keeps_writers_frozen_until_config_removed(scenario):
    s = scenario
    s.configure()
    first = s.check()
    assert s.resume(first, _COMPLETE).status == 409
    assert s.resume(first).status == 200
    status, body = s.manual()
    assert status == 200 and "運営" not in str(body) and _SERIES not in str(body)
    digest = s.check()
    assert s.resume(first, _COMPLETE).status == 409
    assert _deliver(s.worker).status == 204
    assert s.resume(digest, _COMPLETE).status == 409
    asyncio.run(s.alarm.alarm())
    digest = s.check()
    s.original["channel_id"] = "301"
    assert s.resume(digest, _COMPLETE).status == 409
    s.original["channel_id"] = _PRIVATE
    assert s.resume(s.check(), _COMPLETE).status == 200
    s.restart()
    assert s.phase() == "closed"
    with pytest.raises(SettingsError):
        change(s, public=True)
    assert s.manual()[0] == 503 and s.resume(digest, _COMPLETE).status == 409
    assert _deliver(s.worker, "2").status == 204
    asyncio.run(s.alarm.alarm())
    assert len(asyncio.run(queue.read_queue(s.alarm.ctx.storage))) == 1
    del s.worker.env.MEETING_MIGRATION_EXPECTED
    assert s.manual()[0] == 503
    del s.worker.env.MEETING_MIGRATION_START
    assert _request(s.worker, _STATUS).status == 404
    asyncio.run(s.alarm.alarm())
    assert not asyncio.run(queue.read_queue(s.alarm.ctx.storage))
    change(s, public=False)
    s.run_manual()
    assert len(s.messages) == 1 and not active(s, "public-db")
