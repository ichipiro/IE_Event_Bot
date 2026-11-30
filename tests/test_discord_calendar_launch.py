"""Discord Activity の初期表示月をチャンネル単位で引き継ぐ。"""

import asyncio
from types import SimpleNamespace

import sync_lock_do
from discord_calendar_launch import load_activity_month, save_activity_month
from sync_lock_do import SyncCoordinator
from tests.fakes import DurableObjectStub, make_durable_object


def _namespace():
    stubs = {}

    def get_stub(name):
        if name not in stubs:
            stubs[name] = DurableObjectStub(make_durable_object(SyncCoordinator()))
        return stubs[name]

    return SimpleNamespace(SYNC_COORDINATOR=SimpleNamespace(getByName=get_stub)), stubs


def test_activity_month_is_scoped_to_the_channel():
    env, stubs = _namespace()

    async def check():
        assert await save_activity_month(env, "123", 2026, 12)
        assert await save_activity_month(env, "567", 2030, 2)
        assert await save_activity_month(env, "123", 2027, 1)
        assert await load_activity_month(env, "123") == (2027, 1)
        assert await load_activity_month(env, "567") == (2030, 2)

    asyncio.run(check())
    assert set(stubs) == {"calendar-activity:123", "calendar-activity:567"}


def test_activity_month_expires(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(sync_lock_do.time, "time", lambda: clock[0])
    env, stubs = _namespace()

    async def check():
        assert await save_activity_month(env, "123", 2026, 12)
        clock[0] += 89
        assert await load_activity_month(env, "123") == (2026, 12)
        clock[0] += 1
        assert await load_activity_month(env, "123") is None

    asyncio.run(check())
    assert not stubs["calendar-activity:123"].durable_object.ctx.storage.data


def test_invalid_activity_month_does_not_use_the_coordinator():
    env, stubs = _namespace()

    assert not asyncio.run(save_activity_month(env, "123", 2026, 13))
    assert not asyncio.run(save_activity_month(env, "123", True, 12))
    assert not asyncio.run(save_activity_month(env, "global", 2026, 12))
    assert asyncio.run(load_activity_month(env, "global")) is None
    assert not stubs


def test_unavailable_coordinator_leaves_activity_month_unset():
    def unavailable(name):
        raise RuntimeError("coordinator unavailable")

    env = SimpleNamespace(SYNC_COORDINATOR=SimpleNamespace(getByName=unavailable))

    assert not asyncio.run(save_activity_month(SimpleNamespace(), "123", 2026, 12))
    assert not asyncio.run(save_activity_month(env, "123", 2026, 12))
    assert asyncio.run(load_activity_month(env, "123")) is None
