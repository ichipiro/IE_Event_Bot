"""実サービス用シナリオの認証とKV隔離を代替APIで確認する。"""

import asyncio
import json
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import google_auth
from e2e import e2e_schedule_features as features
from e2e.e2e_entry import Default
from e2e.e2e_schedule_features import ScheduleCheckError, _RunKV
from e2e.e2e_schedule_notion import edit_notion_schedule
from e2e.e2e_schedule_stage import calendar_token
from tests.fakes import MemoryKV, Request, make_sync_coordinator_namespace


RUN = "E2E-20261201T120000Z-1234abcd"
PREVIOUS = "E2E-20261130T120000Z-1234abcd"
CONTROL = "e2e:schedule-features-control"


class DeletableKV(MemoryKV):
    async def delete(self, key):
        self.data.pop(key, None)


@pytest.fixture
def worker(monkeypatch):
    previous = {"kind": "schedule_features", "version": 1, "dirty": False,
                "last_run_id": PREVIOUS, "stage": "cleanup", "outcome": "passed"}
    stubs = {
        CONTROL: make_sync_coordinator_namespace().stub,
        "global": make_sync_coordinator_namespace({"schedule_features": previous}).stub,
    }
    app = Default()
    app.env = SimpleNamespace(
        SYNC_COORDINATOR=SimpleNamespace(getByName=stubs.__getitem__), STATE_KV=DeletableKV(),
        E2E_SCHEDULE_FEATURES_ENABLED="true", INTERNAL_API_TOKEN="test-token",
        CF_VERSION_METADATA={"id": "test-version", "tag": RUN}, GOOGLE_CALENDAR_ID="calendar",
        DISCORD_GUILD_ID="1", NOTION_EVENT_INTERNAL_ID="a" * 32,
        EVENT_CREATE_CHANNEL_ID="2", REMINDER_CHANNEL_ID="3",
    )

    async def forbidden(*args):
        pytest.fail("所有確認前にテスト資源を作成・削除してはならない")

    for name in ("prepare_notion", "seed_calendar", "cleanup_discord", "cleanup_calendar", "cleanup_notion"):
        monkeypatch.setattr(features, name, forbidden)
    monkeypatch.setattr(features._RunKV, "cleanup", forbidden)
    monkeypatch.setattr(features, "owned_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(features, "calendar_token", AsyncMock(return_value="test"))
    return app


def post(worker, phase, run_id=RUN):
    headers = {"Authorization": "Bearer test-token", "X-E2E-Run-ID": run_id}
    if phase != "cleanup":
        headers.update({"X-E2E-Version-Tag": run_id, "X-E2E-Version-ID-SHA256": sha256(b"test-version").hexdigest()})
    request = Request(f"https://bot.test/admin/e2e/schedule-features/{phase}", method="POST", headers=headers)
    response = asyncio.run(worker.fetch(request))
    return response.status, asyncio.run(response.json())


def actions(stub):
    return [json.loads(call["payload_json"])["action"] for call in stub.calls]


@pytest.mark.parametrize("step", ["control_stub", "control_acquire"])
def test_prepare_before_lock_preserves_previous_run_on_both_cleanups(worker, monkeypatch, capsys, step):
    namespace = worker.env.SYNC_COORDINATOR
    control, manifests = namespace.getByName(CONTROL), namespace.getByName("global")
    previous = dict(manifests.durable_object.ctx.storage.data)
    with monkeypatch.context() as fault:
        error = ConnectionError("private connection details")
        if step == "control_stub":
            failing = Mock(side_effect=error)
            fault.setattr(namespace, "getByName", failing)
        else:
            failing = AsyncMock(side_effect=error)
            fault.setattr(control, "sync_state", failing)
        status, body = post(worker, "prepare")
        failing.assert_called_once()
    code = f"schedule_features_{step}_failed"
    assert status == 409 and body == {"ok": False, "error": code, "stage": "prepare", "run_id": RUN, "dirty": True}
    assert json.loads(capsys.readouterr().out) == {"event": code, "exception": "connection_error"}
    assert not control.calls and not manifests.calls
    for _ in range(2):
        status, body = post(worker, "cleanup")
        assert status == 409 and body["error"] == "schedule_features_cleanup_owner_mismatch"
    assert actions(control) == ["acquire", "release"] * 2
    assert actions(manifests) == ["get_e2e_manifest"] * 2
    assert manifests.durable_object.ctx.storage.data == previous


def test_lost_acquire_reply_never_releases_uncertain_lock(worker, monkeypatch, capsys):
    control = worker.env.SYNC_COORDINATOR.getByName(CONTROL)
    rpc = control.sync_state

    async def lost_reply(payload):
        await rpc(payload)
        raise TimeoutError("private owner")

    with monkeypatch.context() as fault:
        fault.setattr(control, "sync_state", lost_reply)
        assert post(worker, "prepare")[1]["error"] == "schedule_features_control_acquire_failed"
    assert json.loads(capsys.readouterr().out)["exception"] == "timeout"
    assert post(worker, "cleanup")[1]["error"] == "schedule_features_busy"
    assert actions(control) == ["acquire", "acquire"]
    assert not worker.env.SYNC_COORDINATOR.getByName("global").calls


@pytest.mark.parametrize("action,step", [("get_e2e_manifest", "manifest_read"), ("put_e2e_manifest", "manifest_write")])
def test_manifest_failure_is_fixed_and_releases_only_own_lock(worker, monkeypatch, capsys, action, step):
    control = worker.env.SYNC_COORDINATOR.getByName(CONTROL)
    manifests = worker.env.SYNC_COORDINATOR.getByName("global")
    rpc = manifests.sync_state
    previous = dict(manifests.durable_object.ctx.storage.data)

    async def fail(payload):
        if json.loads(payload)["action"] == action:
            raise RuntimeError("schedule_features_private_details")
        return await rpc(payload)

    monkeypatch.setattr(manifests, "sync_state", fail)
    status, body = post(worker, "prepare")
    code = f"schedule_features_{step}_failed"
    assert status == 409 and body["error"] == code and body["dirty"] is True
    assert json.loads(capsys.readouterr().out) == {"event": code, "exception": "runtime_error"}
    assert actions(control) == ["acquire", "release"]
    acquire, release = [json.loads(call["payload_json"]) for call in control.calls]
    assert release["owner"] == acquire["owner"] and release["owner"]
    assert manifests.durable_object.ctx.storage.data == previous


def test_lost_manifest_write_reply_preserves_preparing_owner(worker, monkeypatch):
    manifests = worker.env.SYNC_COORDINATOR.getByName("global")
    rpc = manifests.sync_state

    async def lost_reply(payload):
        response = await rpc(payload)
        if json.loads(payload)["action"] == "put_e2e_manifest":
            raise TimeoutError("private manifest")
        return response

    with monkeypatch.context() as fault:
        fault.setattr(manifests, "sync_state", lost_reply)
        status, body = post(worker, "prepare")
    assert status == 409 and body["error"] == "schedule_features_manifest_write_failed"
    owner = json.loads(manifests.durable_object.ctx.storage.data["e2e:manifest:schedule_features"])
    assert owner["run_id"] == RUN and owner["dirty"] is True and owner["stage"] == "preparing"
    assert post(worker, "prepare")[1]["error"] == "schedule_features_environment_dirty"
    assert actions(manifests) == ["get_e2e_manifest", "put_e2e_manifest", "get_e2e_manifest"]


@pytest.mark.parametrize("run_id,expected", [(PREVIOUS, "control_release_failed"), (RUN, "cleanup_owner_mismatch")])
def test_release_failure_cannot_pass_or_hide_ownership_error(worker, monkeypatch, capsys, run_id, expected):
    control = worker.env.SYNC_COORDINATOR.getByName(CONTROL)
    rpc = control.sync_state

    async def fail_release(payload):
        if json.loads(payload)["action"] == "release":
            raise ValueError("private release details")
        return await rpc(payload)

    monkeypatch.setattr(control, "sync_state", fail_release)
    status, body = post(worker, "cleanup", run_id)
    assert status == 409 and body["error"] == f"schedule_features_{expected}" and body["dirty"] is True
    assert json.loads(capsys.readouterr().out) == {"event": "schedule_features_control_release_failed", "exception": "other"}


@pytest.mark.parametrize("action,reply", [
    ("acquire", "not-json"),
    ("acquire", json.dumps({"ok": True, "owner": "private-other-owner"})),
    ("release", "not-json"),
])
def test_invalid_control_reply_is_not_contention_or_success(worker, monkeypatch, capsys, action, reply):
    control = worker.env.SYNC_COORDINATOR.getByName(CONTROL)
    rpc = control.sync_state

    async def invalid_reply(payload):
        if json.loads(payload)["action"] == action:
            return reply
        return await rpc(payload)

    monkeypatch.setattr(control, "sync_state", invalid_reply)
    status, body = post(worker, "cleanup", PREVIOUS)
    code = f"schedule_features_control_{action}_failed"
    assert status == 409 and body["error"] == code and body["dirty"] is True
    assert json.loads(capsys.readouterr().out) == {"event": code, "exception": "invalid_response"}
    if action == "acquire":
        assert not control.calls and not worker.env.SYNC_COORDINATOR.getByName("global").calls


def test_prepare_allows_cleanup_only_with_matching_run_and_targets(worker, monkeypatch):
    async def prepare(env, run_id, save_anchor):
        await save_anchor("b" * 32)
        return "c" * 32, "d" * 32

    monkeypatch.setattr(features, "prepare_notion", prepare)
    monkeypatch.setattr(features, "seed_calendar", AsyncMock(return_value={}))
    assert post(worker, "prepare") == (200, {"ok": True, "stage": "prepare", "run_id": RUN, "dirty": True})
    manifests = worker.env.SYNC_COORDINATOR.getByName("global")
    prepared = dict(manifests.durable_object.ctx.storage.data)
    assert post(worker, "cleanup", PREVIOUS)[1]["error"] == "schedule_features_cleanup_owner_mismatch"
    with monkeypatch.context() as changed:
        changed.setattr(worker.env, "REMINDER_CHANNEL_ID", "4")
        assert post(worker, "cleanup")[1]["error"] == "schedule_features_cleanup_owner_mismatch"
    assert manifests.durable_object.ctx.storage.data == prepared

    for name in ("cleanup_calendar", "cleanup_discord", "cleanup_notion"):
        monkeypatch.setattr(features, name, AsyncMock())
    monkeypatch.setattr(features._RunKV, "cleanup", AsyncMock())
    assert post(worker, "cleanup") == (200, {"ok": True, "stage": "cleanup", "run_id": RUN, "dirty": False})
    clean = json.loads(manifests.durable_object.ctx.storage.data["e2e:manifest:schedule_features"])
    assert clean["last_run_id"] == RUN and not clean["dirty"] and clean["outcome"] == "failed_clean"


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
