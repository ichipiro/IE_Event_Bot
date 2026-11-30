"""実サービス用シナリオの認証とKV隔離を代替APIで確認する。"""

import asyncio
from types import SimpleNamespace

import pytest

import google_auth
from e2e.e2e_schedule_features import ScheduleCheckError, _RunKV
from e2e.e2e_schedule_notion import edit_notion_schedule
from e2e.e2e_schedule_stage import calendar_token
from tests.fakes import MemoryKV


class DeletableKV(MemoryKV):
    async def delete(self, key):
        self.data.pop(key, None)


def test_schedule_stage_oauth_uses_disabled_state_store(monkeypatch):
    env = SimpleNamespace(E2E_STATE_SCOPE="test-scope", STATE_KV=MemoryKV())

    async def exchange(candidate, state):
        assert candidate is env
        assert not state.enabled()
        return "test-access-token"

    monkeypatch.setattr(google_auth, "_fetch_token_from_service_account", exchange)
    assert asyncio.run(calendar_token(env)) == "test-access-token"
    assert not env.STATE_KV.data


def test_schedule_stage_cleanup_only_removes_owned_keys():
    kv = DeletableKV()
    kv.data["map:gcal_notion"] = "unchanged"
    page_id = "a" * 32
    owner = _RunKV(kv, "scope-a", [page_id])
    another = _RunKV(kv, "scope-b", [page_id])

    async def verify():
        key = f"sync:notion_schedule_baseline:{page_id}"
        await owner.put(key, "owned")
        await another.put(key, "another")
        with pytest.raises(ScheduleCheckError, match="unexpected_state_key"):
            await owner.put(f"sync:notion_schedule_baseline:{'b' * 32}", "unexpected")
        await owner.cleanup()
        assert await another.get(key) == "another"
        assert kv.data["map:gcal_notion"] == "unchanged"
        assert not any(name.startswith(owner.prefix) for name in kv.data)

    asyncio.run(verify())


def test_schedule_stage_records_new_page_before_writing_baseline():
    kv = DeletableKV()
    page_id = "a" * 32
    baseline = f"sync:notion_schedule_baseline:{page_id}"
    notice = f"sync:notion_schedule_notice:{page_id}"
    recorded = []

    async def record_page(new_page_id):
        assert not kv.data
        recorded.append(new_page_id)

    owner = _RunKV(kv, "scope-a", [], record_page=record_page)

    async def verify():
        assert await owner.get(baseline) is None
        await owner.put(baseline, "baseline")
        await owner.put(notice, "notification")
        assert recorded == [page_id]
        restored = _RunKV(kv, "scope-a", recorded)
        await restored.cleanup()
        assert not kv.data

    asyncio.run(verify())


def test_schedule_stage_edits_only_existing_date_property(monkeypatch):
    page_id = "a" * 32
    internal_db = "b" * 32
    env = SimpleNamespace(NOTION_EVENT_INTERNAL_ID="c" * 32, NOTION_PROP_DATE="開催日時")
    dates = {"start": "2026-12-01T18:00:00+09:00", "end": "2026-12-01T19:00:00+09:00"}
    page = {"id": page_id, "object": "page", "parent": {"type": "database_id", "database_id": internal_db}}
    calls = []

    async def notion_request(candidate, method, path, payload=None):
        assert candidate is env
        calls.append((method, path, payload))
        properties = (payload or {}).get("properties", {})
        return 200, {**page, "properties": properties}, 0

    monkeypatch.setattr("e2e.e2e_schedule_notion._notion_request", notion_request)
    asyncio.run(edit_notion_schedule(env, internal_db, page_id, dates["start"], dates["end"]))
    assert calls == [
        ("GET", f"/pages/{page_id}", None),
        ("PATCH", f"/pages/{page_id}", {"properties": {"開催日時": {"date": dates}}}),
    ]
