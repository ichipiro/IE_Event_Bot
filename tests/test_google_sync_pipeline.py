"""通常Google同期を取得から適用・状態保存まで接続する。外部APIは代替する。"""

import asyncio
import json
from copy import deepcopy
from urllib.parse import parse_qs, urlparse

import pytest

import google_apply_sync as apply
import google_calendar_sync as calendar
from entry import Default
from state import StateStore
from tests.conftest import Response
from tests.test_e2e_sync_lock_probe import environment

CURSOR = "sync:updated_min"
QUEUE = "sync:google_apply_queue"


def event(event_id, *, updated="2099-01-01T12:00:00Z", **changes):
    return {
        "id": event_id, "summary": event_id, "updated": updated,
        "start": {"dateTime": "2099-02-01T12:00:00Z"},
        "end": {"dateTime": "2099-02-01T13:00:00Z"}, **changes,
    }


class Pipeline:
    def __init__(self, monkeypatch):
        self.worker = Default()
        self.worker.env = environment()
        env = self.worker.env
        env.SYNC_ALL_INCLUDE_DISCORD_NOTION = "false"
        env.GOOGLE_CALENDAR_ID = "test-calendar"
        env.NOTION_TOKEN = "test-token"
        env.NOTION_EVENT_INTERNAL_ID = "test-database"
        env.DISCORD_TOKEN = "test-token"
        env.DISCORD_GUILD_ID = "test-guild"
        env.GOOGLE_APPLY_MAX_EVENTS_PER_RUN = "1"
        self.pages = {}
        self.discord = {}
        self.requests = []
        self.responses = []
        self.fail_query = False
        self.discord_calls = []

        async def token(*args):
            return "test-token"

        async def fetch(url, options):
            self.requests.append(parse_qs(urlparse(url).query))
            status, data = self.responses.pop(0)
            return Response(json.dumps(data), status=status)

        async def query(_env, database, target):
            if self.fail_query:
                self.fail_query = False
                raise RuntimeError("injected_query_failure")
            return next((deepcopy(page) for page in self.pages.values()
                         if page["google_event_id"] == target and not page.get("archived")), None)

        async def get_page(_env, page_id):
            return deepcopy(self.pages[page_id])

        async def create(_env, database, **fields):
            page_id = "page-" + fields["google_event_id"]
            assert page_id not in self.pages
            self.pages[page_id] = {"id": page_id, "properties": {}, **fields}
            return page_id

        async def update(_env, page_id, **fields):
            self.pages[page_id].update(fields)
            return True

        async def archive(_env, page):
            self.pages[page["id"]]["archived"] = True
            return True

        async def discord_api(_env, method, path, payload=None):
            self.discord_calls.append((method, path))
            if method == "POST":
                assert isinstance(payload, dict)
                discord_id = "discord-" + payload["name"]
                assert discord_id not in self.discord
                self.discord[discord_id] = deepcopy(payload)
                return {"id": discord_id}
            discord_id = path.rsplit("/", 1)[-1]
            assert discord_id in self.discord
            if method == "PATCH":
                self.discord[discord_id] = deepcopy(payload)
                return {"id": discord_id}
            assert method == "DELETE"
            del self.discord[discord_id]
            return {}

        monkeypatch.setattr(calendar, "get_google_access_token", token)
        monkeypatch.setattr(calendar, "fetch", fetch)
        for name, fn in {
            "_notion_query_by_google_event_id": query, "_notion_get_page": get_page,
            "_notion_create_event": create, "_notion_update_event": update,
            "_notion_archive_page": archive, "_discord_api_request": discord_api,
        }.items():
            monkeypatch.setattr(apply, name, fn)

    @property
    def kv(self):
        return self.worker.env.STATE_KV

    def run(self, *responses):
        self.responses = list(responses)

        async def invoke():
            # 本番の取得・適用をそのまま使い、呼出しごとにStateStoreを作り直す。
            response = await self.worker._run_sync_dispatch(
                None, StateStore(self.worker.env), "manual",
            )
            return response.status, json.loads(await response.text())

        result = asyncio.run(invoke())
        assert not self.responses
        return result


def test_paginated_fetch_queue_drain_update_and_delete(monkeypatch):
    pipeline = Pipeline(monkeypatch)
    first, second = event("first"), event("second", updated="2099-01-01T12:01:00Z")
    status, result = pipeline.run(
        (200, {"items": [first], "nextPageToken": "page-two"}),
        (200, {"items": [second]}),
    )
    assert status == 200 and result["google_apply"]["pending_events"] == 1
    assert "updatedMin" not in pipeline.requests[0]
    assert pipeline.requests[1]["pageToken"] == ["page-two"]
    assert pipeline.kv.data[CURSOR] == second["updated"]
    assert json.loads(pipeline.kv.data[QUEUE]) == [second]
    assert set(pipeline.pages) == {"page-first"}

    # 2分の重複範囲を再取得しても、既存残件を先に処理する。
    status, result = pipeline.run((200, {"items": [second]}))
    assert status == 200 and result["google_apply"]["pending_events"] == 0
    assert pipeline.requests[-1]["updatedMin"] == ["2099-01-01T11:59:00Z"]
    assert json.loads(pipeline.kv.data["map:gcal_discord"]) == {
        "first": "discord-first", "second": "discord-second",
    }
    assert json.loads(pipeline.kv.data["map:gcal_notion"])["internal"] == {
        "first": "page-first", "second": "page-second",
    }
    changed = event("first", summary="changed", updated="2099-01-01T12:02:00Z")
    assert pipeline.run((200, {"items": [changed]}))[0] == 200
    assert pipeline.pages["page-first"]["name"] == "changed"
    assert pipeline.discord["discord-first"]["name"] == "changed"
    cancelled = event("first", status="cancelled", updated="2099-01-01T12:03:00Z")
    assert pipeline.run((200, {"items": [cancelled]}))[0] == 200
    assert pipeline.pages["page-first"]["archived"]
    assert set(pipeline.discord) == {"discord-second"}
    assert "first" not in json.loads(pipeline.kv.data["map:gcal_discord"])
    assert "first" not in json.loads(pipeline.kv.data["map:gcal_notion"])["internal"]
    assert [method for method, _ in pipeline.discord_calls] == ["POST", "POST", "PATCH", "DELETE"]
    assert pipeline.kv.data[CURSOR] == cancelled["updated"]


@pytest.mark.parametrize("change", ["rename", "cancel", "id_only_cancel"])
def test_new_delta_supersedes_pending_event_before_cursor_advances(monkeypatch, change):
    pipeline = Pipeline(monkeypatch)
    pipeline.worker.env.GOOGLE_RECURRING_NEXT_ONLY = "true"
    pipeline.worker.env.GOOGLE_APPLY_MAX_EVENTS_PER_RUN = "5"
    original = event("pending", updated="2099-01-01T11:55:00Z")
    assert pipeline.run((200, {"items": [original]}))[0] == 200
    batch = [event(str(index)) for index in range(5)] + [event("pending", summary="旧予定")]
    assert pipeline.run((200, {"items": batch}))[0] == 200
    assert json.loads(pipeline.kv.data[QUEUE]) == [batch[-1]]

    changed = event("pending", summary="変更後", updated="2099-01-01T12:03:00Z")
    if change != "rename":
        changed = {"id": "pending", "status": "cancelled"}
        if change == "cancel":
            changed["updated"] = "2099-01-01T12:03:00Z"
    later = event("later", updated="2099-01-01T12:08:00Z")
    assert pipeline.run((200, {"items": [changed, later]}))[0] == 200
    assert pipeline.kv.data[CURSOR] == later["updated"]
    assert pipeline.run((200, {"items": [later]}))[0] == 200
    assert pipeline.requests[-1]["updatedMin"] == ["2099-01-01T12:06:00Z"]
    if change == "rename":
        assert pipeline.pages["page-pending"]["name"] == pipeline.discord["discord-pending"]["name"] == "変更後"
    else:
        assert pipeline.pages["page-pending"]["archived"] is True
        assert "discord-pending" not in pipeline.discord


@pytest.mark.parametrize("next_only", ["true", "false"])
def test_overlap_drains_once_and_still_accepts_late_changes(monkeypatch, next_only):
    pipeline = Pipeline(monkeypatch)
    pipeline.worker.env.GOOGLE_RECURRING_NEXT_ONLY = next_only
    pipeline.worker.env.GOOGLE_APPLY_MAX_EVENTS_PER_RUN = "5"
    batch = [event(str(index)) for index in range(6)]
    remaining = []
    for _ in range(6):
        status, result = pipeline.run((200, {"items": batch}))
        assert status == 200
        remaining.append(result["google_apply"]["pending_events"])
    assert remaining == [1, 0, 0, 0, 0, 0]
    assert [method for method, _ in pipeline.discord_calls] == ["POST"] * 6
    assert len(pipeline.pages) == len(pipeline.discord) == 6

    late = event("late", updated="2099-01-01T11:59:00Z")
    changed = {**batch[0], "summary": "同時刻の編集"}
    status, result = pipeline.run((200, {"items": [changed, *batch[1:], late]}))
    assert status == 200 and result["google_apply"]["processed"] == 2
    assert pipeline.discord["discord-0"]["name"] == "同時刻の編集"
    assert "discord-late" in pipeline.discord
    assert pipeline.run((200, {"items": [late]}))[0] == 200
    assert pipeline.kv.data[CURSOR] == batch[0]["updated"]
    assert len(pipeline.discord_calls) == 8


def test_older_delta_does_not_replace_newer_queued_event(monkeypatch):
    pipeline = Pipeline(monkeypatch)
    pending = event("pending", summary="新版", updated="2099-01-01T12:03:00Z")
    pipeline.kv.data[QUEUE] = json.dumps([pending])
    assert pipeline.run((200, {"items": [event("pending", status="cancelled")]}))[0] == 200
    assert pipeline.pages["page-pending"]["name"] == "新版"


def test_overlap_records_only_successes_and_expires_after_cursor_moves(monkeypatch):
    pipeline = Pipeline(monkeypatch)
    pipeline.worker.env.GOOGLE_APPLY_MAX_EVENTS_PER_RUN = "2"
    pipeline.fail_query = True
    batch = [event("failed"), event("success"), event("pending")]
    assert pipeline.run((200, {"items": batch}))[0] == 500
    assert CURSOR not in pipeline.kv.data
    assert set(json.loads(pipeline.kv.data["sync:google_applied"])["events"]) == {"success"}
    status, result = pipeline.run((200, {"items": batch}))
    assert status == 200 and result["google_apply"]["pending_events"] == 0
    assert [method for method, _ in pipeline.discord_calls] == ["POST"] * 3
    assert pipeline.run((200, {"items": [event("later", updated="2099-01-01T12:06:00Z")]}))[0] == 200
    assert set(json.loads(pipeline.kv.data["sync:google_applied"])["events"]) == {"later"}


def test_applied_cache_write_failure_does_not_commit_cursor_or_lose_pending(monkeypatch):
    pipeline = Pipeline(monkeypatch)
    batch = [event("success"), event("pending")]
    original = pipeline.kv.put

    async def fail_cache(key, value, **options):
        if key == "sync:google_applied":
            raise RuntimeError("injected_cache_write_failure")
        await original(key, value, **options)

    monkeypatch.setattr(pipeline.kv, "put", fail_cache)
    with pytest.raises(RuntimeError, match="injected_cache_write_failure"):
        pipeline.run((200, {"items": batch}))
    assert CURSOR not in pipeline.kv.data
    assert json.loads(pipeline.kv.data[QUEUE]) == batch[1:]
    monkeypatch.setattr(pipeline.kv, "put", original)
    assert pipeline.run((200, {"items": batch}))[0] == 200
    assert pipeline.run((200, {"items": batch}))[1]["google_apply"]["pending_events"] == 0
    assert len(pipeline.pages) == len(pipeline.discord) == 2


def test_overlap_rejects_older_version_but_accepts_newer_or_another_scope(monkeypatch):
    pipeline = Pipeline(monkeypatch)
    source = event("first")
    assert pipeline.run((200, {"items": [source]}))[0] == 200
    older = event("first", summary="過去の名前", updated="2099-01-01T11:59:00Z")
    assert pipeline.run((200, {"items": [older]}))[1]["google_apply"]["processed"] == 0
    assert pipeline.discord["discord-first"]["name"] == "first"
    newer = event("first", updated="2099-01-01T12:01:00Z")
    assert pipeline.run((200, {"items": [newer]}))[1]["google_apply"]["processed"] == 1
    pipeline.worker.env.GOOGLE_CALENDAR_ID = "another-calendar"
    assert pipeline.run((200, {"items": [newer]}))[1]["google_apply"]["processed"] == 1


def test_invalid_applied_record_cannot_hide_a_change(monkeypatch):
    pipeline = Pipeline(monkeypatch)
    assert pipeline.run((200, {"items": [event("first")]}))[0] == 200
    saved = json.loads(pipeline.kv.data["sync:google_applied"])
    saved["events"]["first"] = {"updated": "2099-01-02T00:00:00Z"}
    pipeline.kv.data["sync:google_applied"] = json.dumps(saved)
    changed = event("first", summary="変更後", updated="2099-01-01T12:01:00Z")
    assert pipeline.run((200, {"items": [changed]}))[0] == 200
    assert pipeline.pages["page-first"]["name"] == "変更後"
    assert pipeline.run((200, {"items": [changed]}))[1]["google_apply"]["processed"] == 0


def test_apply_exception_keeps_cursor_and_allows_remainder_to_progress(monkeypatch):
    pipeline = Pipeline(monkeypatch)
    pipeline.kv.data[CURSOR] = "2099-01-01T11:00:00Z"
    first, second = event("first"), event("second")
    blocked = True
    original_query = apply._notion_query_by_google_event_id

    async def fail_first(env, database, event_id):
        if blocked and event_id == first["id"]:
            raise RuntimeError("injected_query_failure")
        return await original_query(env, database, event_id)

    monkeypatch.setattr(apply, "_notion_query_by_google_event_id", fail_first)
    status, result = pipeline.run((200, {"items": [first, second]}))
    assert status == 500 and result["google_apply"]["pending_events"] == 2
    assert pipeline.kv.data[CURSOR] == "2099-01-01T11:00:00Z"
    assert json.loads(pipeline.kv.data[QUEUE]) == [second, first]
    assert not pipeline.pages and not pipeline.discord

    status, result = pipeline.run((200, {"items": [first, second]}))
    assert status == 200 and result["google_apply"]["pending_events"] == 1
    assert set(pipeline.pages) == {"page-second"}
    assert json.loads(pipeline.kv.data[QUEUE]) == [first]
    assert pipeline.kv.data[CURSOR] == second["updated"]

    status, result = pipeline.run((200, {"items": []}))
    assert status == 500 and result["google_apply"]["pending_events"] == 1
    assert json.loads(pipeline.kv.data[QUEUE]) == [first]

    blocked = False
    status, result = pipeline.run((200, {"items": []}))
    assert status == 200 and result["google_apply"]["pending_events"] == 0
    assert set(pipeline.pages) == {"page-first", "page-second"}
    assert set(pipeline.discord) == {"discord-first", "discord-second"}


def test_second_page_error_does_not_apply_or_advance_cursor(monkeypatch):
    pipeline = Pipeline(monkeypatch)
    pipeline.kv.data[CURSOR] = "2099-01-01T11:00:00Z"
    previous = dict(pipeline.kv.data)
    status, result = pipeline.run(
        (200, {"items": [event("first")], "nextPageToken": "page-two"}),
        (503, {"error": "injected_failure"}),
    )
    assert status == 500 and result["google"]["error"] == "google_list_failed"
    assert result["google_apply"]["skipped"]
    assert not pipeline.pages and not pipeline.discord
    assert pipeline.kv.data[CURSOR] == previous[CURSOR]
    assert QUEUE not in pipeline.kv.data and "map:gcal_notion" not in pipeline.kv.data


def test_discord_create_failure_keeps_partial_notion_and_retries(monkeypatch):
    pipeline = Pipeline(monkeypatch)
    original = apply._discord_api_request

    async def failed(*args, **kwargs):
        return None

    monkeypatch.setattr(apply, "_discord_api_request", failed)
    source = event("first")
    pipeline.kv.data[CURSOR] = "2099-01-01T11:00:00Z"
    status, result = pipeline.run((200, {"items": [source]}))
    assert status == 500 and result["google_apply"]["pending_events"] == 1
    assert pipeline.kv.data[CURSOR] == "2099-01-01T11:00:00Z"
    assert set(pipeline.pages) == {"page-first"} and not pipeline.discord
    assert json.loads(pipeline.kv.data[QUEUE]) == [source]
    assert json.loads(pipeline.kv.data["result:sync_all"])["payload"]["google_apply_ok"] is False
    monkeypatch.setattr(apply, "_discord_api_request", original)
    assert pipeline.run((200, {"items": []}))[0] == 200
    assert set(pipeline.pages) == {"page-first"}
    assert set(pipeline.discord) == {"discord-first"}
    assert json.loads(pipeline.kv.data[QUEUE]) == []


def test_discord_update_failure_preserves_cursor_and_last_success(monkeypatch):
    pipeline = Pipeline(monkeypatch)
    source = event("first", description="before")
    assert pipeline.run((200, {"items": [source]}))[0] == 200
    before = dict(pipeline.kv.data)
    last_epoch = asyncio.run(StateStore(pipeline.worker.env).get_sync_last_epoch())
    original = apply._discord_api_request

    async def failed(*args, **kwargs):
        return None

    monkeypatch.setattr(apply, "_discord_api_request", failed)
    changed = event("first", description="after", updated="2099-01-01T12:05:00Z")
    status, result = pipeline.run((200, {"items": [changed]}))
    assert status == 500 and result["google_apply"]["pending_events"] == 1
    assert pipeline.kv.data[CURSOR] == before[CURSOR]
    assert asyncio.run(StateStore(pipeline.worker.env).get_sync_last_epoch()) == last_epoch
    assert pipeline.pages["page-first"]["content"] == "after"
    assert "after" not in pipeline.discord["discord-first"]["description"]
    assert json.loads(pipeline.kv.data[QUEUE]) == [changed]
    monkeypatch.setattr(apply, "_discord_api_request", original)
    assert pipeline.run((200, {"items": []}))[0] == 200
    assert "after" in pipeline.discord["discord-first"]["description"]
    assert len(pipeline.pages) == len(pipeline.discord) == 1
    assert json.loads(pipeline.kv.data[QUEUE]) == []


def test_disabled_discord_sync_remains_successful(monkeypatch):
    pipeline = Pipeline(monkeypatch)
    pipeline.worker.env.DISCORD_SYNC_ENABLED = "false"
    status, result = pipeline.run((200, {"items": [event("first")]}))
    assert status == 200 and result["google_apply"]["pending_events"] == 0
    assert set(pipeline.pages) == {"page-first"}
    assert not pipeline.discord_calls
