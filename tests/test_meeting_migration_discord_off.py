"""旧版で意図的にDiscordから削除した通常系列の引き継ぎ。"""

import asyncio
import json
from copy import deepcopy
from datetime import datetime, timezone

import pytest

import jobs
from event_settings import EventOptions, settings_scope
from google_event_content import google_content_hash
from google_recurring import RECURRING_STATE_KEY
from notion_schedule_store import schedule_baseline_key, schedule_notice_key
from state import StateStore
from tests import test_discord_calendar_interactions as ui
from tests import test_google_recurring_end_to_end as recurring
from tests import test_meeting_migration as migration
from tests.test_meeting_migration_ended import _add_ended
from tests.test_notion_schedule_end_to_end import instant


worker = ui.worker
settings = ui.settings


class RemovedScenario(migration.MigrationScenario):
    def __init__(self, monkeypatch):
        super().__init__(monkeypatch, mixed=True)
        # 旧版の一覧ポーリング後。両対応表とNotionのリンクだけが残る。
        did = json.loads(self.worker.env.STATE_KV.data["map:gcal_discord"])["public"]
        migration._change_json(self, migration._SNAPSHOT, lambda rows: rows.pop(did))
        self.removed = self.discord.pop(did)

    def discord_api(self, method, path, body):
        # 削除後は個別GETでIDを確認できないため、この予定は実際と同じ数値形式で用意する。
        if method == "POST" and path == recurring.DISCORD_EVENTS_PATH and body["name"] == "公開講座":
            did = "100000000000000003"
            self.discord[did] = {**body, "id": did, "guild_id": self.worker.env.DISCORD_GUILD_ID, "status": 1}
            return recurring.response(self.discord[did])
        return super().discord_api(method, path, body)

    def google_api(self, method, path, query, body):
        # 通常系列にも複数回を用意し、定例会とは別の時刻に選出を切り替える。
        if path == recurring.CALENDAR_PATH and query.get("singleEvents") == ["true"]:
            rows = [row for row in self.instances.values() if [row["iCalUID"]] == query["iCalUID"]]
            return recurring.response({"items": sorted(rows, key=lambda row: row["start"]["dateTime"])})
        return super().google_api(method, path, query, body)

    def stop(self):
        asyncio.run(StateStore(self.worker.env).save_series_rule("course", 0, EventOptions(discord=False)))


@pytest.fixture
def stopped(monkeypatch):
    s = RemovedScenario(monkeypatch)
    s.configure()
    s.stop()
    return s


def _rules(s):
    return asyncio.run(StateStore(s.worker.env).get_series_rules())


def _check(s):
    result = migration._request(s.worker, migration._CHECK)
    body = asyncio.run(result.json())
    assert result.status == 200, body
    assert body["selected"] == 2 and body["private"] == body["discord_off"] == 1
    assert not any(value in str(body) for value in ("course", "公開講座", s.removed["id"]))
    return body


def _page(s, kind, gid="public"):
    pages = json.loads(s.worker.env.STATE_KV.data["map:gcal_notion"])
    return s.notion[pages[kind][gid]]


def test_only_confirmed_stop_allows_missing_ordinary_snapshot(worker, settings, monkeypatch):
    s = RemovedScenario(monkeypatch)
    s.configure()
    s.worker.env.DISCORD_APPLICATION_PUBLIC_KEY = worker.env.DISCORD_APPLICATION_PUBLIC_KEY
    worker.env = s.worker.env
    before = migration._observed(s)
    listing = ui._deliver_settings(worker, settings, ui._settings_command())
    choice, = [item for item in ui._controls(listing)[0]["options"] if item["label"] == "(タイトルなし)"]
    view = ui._deliver_settings(worker, settings, ui._settings_click(listing, "select", choice["value"]))
    prompt = ui._deliver_settings(worker, settings, ui._settings_click(view, "stop"))
    assert migration._request(s.worker, migration._CHECK).status == 409
    assert "course" not in _rules(s)
    ui._deliver_settings(worker, settings, ui._settings_click(prompt, "confirm_stop"))
    assert _rules(s)["course"].options == EventOptions(discord=False)
    assert _check(s)["ended"] == 0
    assert migration._observed(s) == before


def test_off_does_not_classify_an_unselected_series(monkeypatch):
    s = RemovedScenario(monkeypatch)
    mock = _add_ended(s, monkeypatch)
    s.stop()
    review = mock.env.MEETING_MIGRATION_ENDED
    del mock.env.MEETING_MIGRATION_ENDED
    before = migration._observed(s)
    result = migration._request(s.worker, migration._CHECK)
    assert result.status == 409 and asyncio.run(result.json())["error"] == "meeting_unclassified_series"
    mock.env.MEETING_MIGRATION_ENDED = review
    mock.page_status = 503
    assert migration._request(s.worker, migration._CHECK).status in (409, 503)
    assert migration._observed(s) == before and s.phase() == "hold"
    mock.page_status = 200
    approved = _check(s)
    assert approved["ended"] == 1 and s.resume(approved["digest"]).status == 200
    s.calls.clear()
    s.run_manual()
    assert s.phase() == "running" and migration._observed(s)[1:-1] == before[1:-1]
    assert [key for key, _ in mock.env.STATE_KV.put_calls] == [RECURRING_STATE_KEY, "sync:updated_min"]
    assert len(s.calls) < 50 and all(method == "GET" or url.endswith("/query") for method, url in s.calls)
    assert json.loads(mock.env.STATE_KV.data[RECURRING_STATE_KEY])["series"]["course"]["projection"] == [True, False, 1]
    s.restart()
    s.run_cron()
    assert migration._request(s.worker, "/sync/discord-notion").status == 200
    assert s.resume(_check(s)["digest"], migration._COMPLETE).status == 200
    rules = _rules(s)
    assert rules[migration._SERIES].meeting and rules["course"].meeting is None
    assert rules["course"].withdrawn_id == s.removed["id"] and not rules["course"].discord_id
    assert rules["course"].options == EventOptions(discord=False) and not rules["course"].retired
    assert migration._observed(s)[1:-1] == before[1:-1]


@pytest.mark.parametrize("problem", [
    "missing_meeting", "wrong_count", "missing_link", "duplicate_link", "wrong_rule", "pending", "hidden",
    "dedicated_channel", "remaining_snapshot", "still_listed", "private_google", "meeting_title", "wrong_uid",
    "wrong_internal", "wrong_external", "missing_external", "wrong_title", "legacy_title", "origin_link",
    "no_baseline", "pending_notice",
])
def test_off_requires_unambiguous_public_selection(stopped, problem):
    s = stopped
    env = s.worker.env
    did = s.removed["id"]
    if problem == "missing_meeting":
        del s.discord[migration._EVENT]
        migration._change_json(s, migration._SNAPSHOT, lambda rows: rows.pop(migration._EVENT))
    elif problem == "wrong_count":
        env.MEETING_MIGRATION_EXPECTED = "2:2"
    elif problem == "missing_link":
        migration._change_json(s, "map:gcal_discord", lambda rows: rows.pop("public"))
    elif problem == "duplicate_link":
        migration._change_json(s, "map:gcal_discord", lambda rows: rows.update(other=did))
    elif problem in ("wrong_rule", "pending", "hidden", "dedicated_channel"):
        key = "event-settings:" + settings_scope(env)
        rules = json.loads(s.global_storage.data[key])
        rule = rules["course"]
        if problem == "wrong_rule":
            rule["discord_id"] = "other"
        elif problem == "pending":
            rule.update(discord_id="", binding_pending=True)
        elif problem == "hidden":
            rule["options"]["public"] = False
        else:
            rule["options"]["creation_channel"] = migration._PRIVATE
        s.global_storage.data[key] = json.dumps(rules)
    elif problem == "remaining_snapshot":
        migration._change_json(s, migration._SNAPSHOT, lambda rows: rows.update({did: json.dumps(s.removed)}))
    elif problem == "still_listed":
        s.discord[did] = s.removed
    elif problem == "private_google":
        s.instances["public"]["visibility"] = "private"
    elif problem == "meeting_title":
        s.instances["public"]["summary"] = "別の定例会"
        migration._change_json(s, RECURRING_STATE_KEY, lambda data: data["series"]["course"].update(
            content_hash=google_content_hash(s.instances["public"]),
        ))
    elif problem == "wrong_uid":
        s.instances["public"]["iCalUID"] = recurring.SERIES_UID
    elif problem in ("wrong_internal", "wrong_external"):
        page = _page(s, problem.split("_")[1])
        page["properties"]["メッセージID"]["rich_text"][0]["text"]["content"] = migration._EVENT
    elif problem == "missing_external":
        _page(s, "external")["archived"] = True
    elif problem == "wrong_title":
        _page(s, "internal")["properties"]["イベント名"]["title"][0]["text"]["content"] = "別の講座"
    elif problem == "legacy_title":
        migration._change_json(s, RECURRING_STATE_KEY, lambda data: data["series"]["course"].update(title="旧定例会"))
    elif problem == "origin_link":
        s.instances["public"]["extendedProperties"] = {"private": {"ie_discord_event_id": migration._EVENT}}
    elif problem == "no_baseline":
        del env.STATE_KV.data[schedule_baseline_key(_page(s, "internal")["id"])]
    else:
        env.STATE_KV.data[schedule_notice_key(_page(s, "internal")["id"])] = "{}"
    before = migration._observed(s)
    assert migration._request(s.worker, migration._CHECK).status in (409, 503)
    assert s.phase() == "hold" and migration._observed(s) == before


@pytest.mark.parametrize("did", ["public", "invalid-id", "0", "1" * 21])
def test_off_rejects_placeholder_or_invalid_id_before_lookup(monkeypatch, did):
    s = RemovedScenario(monkeypatch)
    s.configure()
    migration._change_json(s, "map:gcal_discord", lambda rows: rows.update(public=did))
    for kind in ("internal", "external"):
        _page(s, kind)["properties"]["メッセージID"]["rich_text"][0]["text"]["content"] = did
    s.stop()
    before = migration._observed(s)
    assert migration._request(s.worker, migration._CHECK).status == 409
    assert migration._observed(s) == before and s.phase() == "hold" and not s.calls


@pytest.mark.parametrize("stage", ["check", "resume", "initial", "complete"])
@pytest.mark.parametrize("status", [200, 403, 503])
def test_off_rechecks_individual_absence_not_just_list(stopped, monkeypatch, stage, status):
    s = stopped
    if stage != "check":
        approval = s.check()
        if stage != "resume":
            assert s.resume(approval).status == 200
        if stage == "complete":
            s.run_manual()
            approval = s.check()
    discord = s.discord_api
    reads = []

    def changed(method, path, body):
        if method == "GET" and path == recurring.DISCORD_EVENTS_PATH + "/" + s.removed["id"]:
            reads.append(path)
            if stage != "initial" or len(reads) > 1:
                return recurring.response(s.removed, status)
        return discord(method, path, body)

    monkeypatch.setattr(s, "discord_api", changed)
    before = migration._observed(s)
    if stage == "check":
        result = migration._request(s.worker, migration._CHECK)
    elif stage == "initial":
        result = migration._request(s.worker, "/sync/all")
    else:
        result = s.resume(approval, migration._COMPLETE if stage == "complete" else migration._RESUME)
    assert result.status in (409, 503) and len(reads) == (2 if stage == "initial" else 1)
    assert migration._observed(s) == before and not _rules(s)[migration._SERIES].meeting


def test_off_recovery_rechecks_absence_before_writing_cursor(stopped, monkeypatch):
    s = stopped
    assert s.resume(s.check()).status == 200
    kv = s.worker.env.STATE_KV
    put = kv.put

    async def interrupt(key, value):
        if key == "sync:updated_min":
            raise RuntimeError("interrupted")
        await put(key, value)

    with monkeypatch.context() as patch:
        patch.setattr(kv, "put", interrupt)
        assert s.manual()[0] == 503 and s.phase() == "saving"
    s.restart()
    approval = _check(s)
    assert (approval["action"], approval["target"]) == ("recover", "running")
    before = migration._observed(s)
    discord = s.discord_api

    def reappeared(method, path, body):
        if path == recurring.DISCORD_EVENTS_PATH + "/" + s.removed["id"]:
            return recurring.response(s.removed)
        return discord(method, path, body)

    with monkeypatch.context() as patch:
        patch.setattr(s, "discord_api", reappeared)
        assert s.resume(approval["digest"], migration._RECOVER).status == 409
    assert migration._observed(s) == before and s.phase() == "saving"
    assert s.resume(_check(s)["digest"], migration._RECOVER).status == 200
    assert [key for key, _ in kv.put_calls] == [RECURRING_STATE_KEY, "sync:updated_min"]
    assert migration._observed(s)[1:-1] == before[1:-1] and s.phase() == "running"


def test_off_reappearance_stops_migration_before_reverse_sync(stopped):
    s = stopped
    assert s.resume(s.check()).status == 200
    s.run_manual()
    s.discord[s.removed["id"]] = s.removed
    before = migration._observed(s)
    assert migration._request(s.worker, "/sync/discord-notion").status == 503
    assert migration._observed(s) == before and s.phase() == "busy"


def test_off_internal_date_edits_keep_both_pages_in_sync(stopped, monkeypatch):
    import google_schedule_update

    s = stopped
    assert s.resume(s.check()).status == 200
    s.run_manual()
    s.calls.clear()
    course = s.instances["public"]

    async def update_schedule(url, options):
        if options["method"] != "PATCH":
            return await s.fetch(url, options)
        assert url.endswith(recurring.CALENDAR_PATH + "/public")
        assert options["headers"]["If-Match"] == course["etag"]
        await s.assert_lock_held()
        body = json.loads(options["body"])
        assert set(body) == {"start", "end"}
        s.schedule_patches.append(body)
        course.update(body, etag=f'"edit-{len(s.schedule_patches)}"')
        s.google_changes = [course]
        return recurring.response(course)

    monkeypatch.setattr(google_schedule_update, "fetch", update_schedule)
    # 初回は旧Discord ID、その次は検索用Google IDで紐付けを検証する。
    for hour in (12, 13):
        start = f"2099-04-13T{hour}:00:00+09:00"
        _page(s, "internal")["properties"]["日時"]["date"] = {
            "start": start, "end": f"2099-04-13T{hour + 1}:00:00+09:00",
        }
        s.run_manual()
        assert instant(course["start"]["dateTime"]) == instant(start)
        assert instant(_page(s, "external")["properties"]["日時"]["date"]["start"]) == instant(start)
    assert len(s.schedule_patches) == 2 and len(s.messages) == 3
    assert all(method == "GET" for method, url in s.calls if "discord.com/" in url)
    s.google_changes = []
    assert s.resume(s.check(), migration._COMPLETE).status == 200


@pytest.mark.parametrize("complete_first", [False, True])
def test_off_google_cancellation_does_not_repeat_discord_delete(stopped, complete_first):
    s = stopped
    assert s.resume(s.check()).status == 200
    s.run_manual()
    if complete_first:
        assert s.resume(s.check(), migration._COMPLETE).status == 200
        del s.worker.env.MEETING_MIGRATION_START, s.worker.env.MEETING_MIGRATION_EXPECTED
    pages = [_page(s, kind) for kind in ("internal", "external")]
    s.calls.clear()
    s.google_changes = [{**s.instances.pop("public"), "status": "cancelled"}]
    s.run_manual()
    assert all(page["archived"] for page in pages) and not s.page.get("archived")
    assert not s.deletes and len(s.messages) == 3
    assert all(method == "GET" for method, url in s.calls if "discord.com/" in url)
    if not complete_first:
        # 取消で選出回がなくなっても、終了を確認した系列には変えない。
        s.google_changes = []
        assert migration._request(s.worker, migration._CHECK).status == 409


def test_off_rollover_with_old_links_keeps_public_history(stopped, monkeypatch):
    from tests import test_notion_calendar_data as calendar

    s = stopped
    assert s.resume(s.check()).status == 200
    s.run_manual()
    assert s.resume(s.check(), migration._COMPLETE).status == 200
    env = s.worker.env
    del env.MEETING_MIGRATION_START, env.MEETING_MIGRATION_EXPECTED
    # 旧回を一度も変更せず、両系列が同時に次回へ切り替わる。
    s.instances["next"] = {**s.instances["second"], "id": "next", "recurringEventId": "course",
                           "summary": "公開講座", "iCalUID": s.instances["public"]["iCalUID"]}
    s.discord[migration._EVENT]["status"] = 3
    s.now = datetime.fromisoformat("2099-04-14T10:00:00+09:00")
    s.run_manual()
    s.restart()
    assert [post["channel"] for post in s.messages[3:]] == [migration._PRIVATE]
    assert json.loads(env.STATE_KV.data["map:gcal_discord"])["public"] == s.removed["id"]
    assert _rules(s)["course"].withdrawn_id == s.removed["id"] and not s.deletes
    assert not _page(s, "external", "next").get("archived")

    env.NOTION_EVENT_ID, env.NOTION_EVENT_INTERNAL_ID = calendar._PUBLIC_DB, calendar._INTERNAL_DB
    rows = [calendar._page(1, "公開講座", "2099-04-13"), calendar._page(2, "旧定例会", "2099-04-13")]
    for row, did in zip(rows, (s.removed["id"], migration._EVENT)):
        row["properties"]["メッセージID"] = {"rich_text": [{"plain_text": did}]}
    calendar._mock_pages(monkeypatch, {"results": rows, "has_more": False})
    assert [event.title for event in calendar._read(env, 2099, 4)[13]] == ["公開講座"]


@pytest.mark.parametrize("complete_first", [False, True])
def test_off_reschedule_and_rollover_keep_both_pages_without_discord(stopped, monkeypatch, complete_first):
    s = stopped
    assert s.resume(s.check()).status == 200
    s.run_manual()
    env = s.worker.env
    if complete_first:
        assert s.resume(s.check(), migration._COMPLETE).status == 200
        del env.MEETING_MIGRATION_START, env.MEETING_MIGRATION_EXPECTED
    before = deepcopy((s.discord, s.messages, s.instances["first"]))
    s.calls.clear()
    s.now = datetime.fromisoformat("2099-04-13T09:30:00+09:00")
    course = s.instances["public"]
    course.update(start={"dateTime": "2099-04-13T09:45:00+09:00"}, end={"dateTime": "2099-04-13T10:45:00+09:00"},
                  updated="2099-04-13T00:10:00Z")
    s.google_changes = [course]
    s.run_cron()
    for kind in ("internal", "external"):
        page = _page(s, kind)
        assert not page.get("archived") and "09:45" in page["properties"]["日時"]["date"]["start"]
        assert page["properties"]["メッセージID"]["rich_text"][0]["text"]["content"] == "public"
    s.google_changes = []
    if not complete_first:
        _check(s)
    # 差分がなくても翌日の開始時刻に通常系列だけが進み、終了した旧回は削除されない。
    next_start = {"dateTime": "2099-04-20T10:00:00+09:00"}
    s.instances["next"] = {**course, "id": "next", "start": next_start, "originalStartTime": next_start,
                           "end": {"dateTime": "2099-04-20T11:00:00+09:00"}}
    s.now = datetime.fromisoformat("2099-04-14T09:45:00+09:00")
    s.run_manual()
    for gid in ("public", "next"):
        assert all(not _page(s, kind, gid).get("archived") for kind in ("internal", "external"))
    assert "next" not in json.loads(env.STATE_KV.data["map:gcal_discord"])
    assert _rules(s)["course"].google_id == "next" and not _rules(s)["course"].retired
    assert (s.discord, s.messages, s.instances["first"]) == before and not s.deletes
    assert all(method == "GET" for method, url in s.calls if "discord.com/" in url)
    if not complete_first:
        assert s.resume(s.check(), migration._COMPLETE).status == 200
        del env.MEETING_MIGRATION_START, env.MEETING_MIGRATION_EXPECTED

    # 通常運転では、旧IDが一覧に戻っても逆同期・作成通知・前日通知を行わない。
    s.discord[s.removed["id"]] = s.removed
    previous = migration._observed(s)
    assert migration._request(s.worker, "/sync/discord-notion").status == 200
    assert migration._observed(s)[1:-1] == previous[1:-1]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2099, 4, 12, 0, 55, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(jobs, "datetime", Clock)
    assert migration._request(s.worker, "/jobs/reminder").status == 200
    assert [post["channel"] for post in s.messages[3:]] == [migration._PRIVATE, "302"]
    assert all("公開講座" not in post["content"] for post in s.messages[3:])
