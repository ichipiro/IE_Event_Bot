"""実サービス用シナリオの認証とKV隔離を代替APIで確認する。"""

import asyncio
from types import SimpleNamespace

import pytest

import google_auth
from e2e.e2e_schedule_features import ScheduleCheckError, _RunKV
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
    owner = _RunKV(kv, "scope-a", ["first-page"])
    another = _RunKV(kv, "scope-b", ["first-page"])

    async def verify():
        key = "sync:notion_schedule_request:firstpage"
        await owner.put(key, "owned")
        await another.put(key, "another")
        with pytest.raises(ScheduleCheckError, match="unexpected_state_key"):
            await owner.put("sync:notion_schedule_request:otherpage", "unexpected")
        await owner.cleanup()
        assert await another.get(key) == "another"
        assert kv.data["map:gcal_notion"] == "unchanged"
        assert not any(name.startswith(owner.prefix) for name in kv.data)

    asyncio.run(verify())
