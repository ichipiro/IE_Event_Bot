"""移行の点検・再点検は通常同期のGoogle認証に依存しない。"""

import asyncio
import base64
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

import google_auth
import google_calendar_sync
import meeting_migration
from tests import test_meeting_migration as migration
from tests.test_google_recurring_end_to_end import CALENDAR_PATH, response
from tests.test_meeting_migration_ended import _add_ended
from tests.test_meeting_reset import ResetScenario, _RESET


_READ_SCOPE = "https://www.googleapis.com/auth/calendar.events.readonly"


def _observe_inspection(s, monkeypatch):
    env = s.worker.env
    env.GOOGLE_TOKEN_BROKER_URL = "https://broker.test/token"
    env.STATE_KV.data.update({"google:access_token": "test-cached", "google:expires_at": "9999999999"})
    get = env.STATE_KV.get
    keys = []
    reads = []

    async def read_key(key):
        keys.append(key)
        return await get(key)

    async def exchange(url, *, method, headers, body, redirect):
        assert url == "https://oauth2.googleapis.com/token" and method == "POST" and redirect == "manual"
        form = parse_qs(body)
        assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
        payload = form["assertion"][0].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        assert claims["scope"] == _READ_SCOPE and claims["aud"] == url
        assert 0 < claims["exp"] - claims["iat"] <= 600
        return response({"access_token": f"inspection-{s.oauth.await_count}", "token_type": "Bearer",
                         "scope": _READ_SCOPE, "expires_in": 3600})

    async def inspect(url, options):
        target = urlsplit(url)
        reads.append((target.path, parse_qs(target.query).get("singleEvents")))
        assert target.hostname == "www.googleapis.com" and options["method"] == "GET"
        assert options["headers"]["Authorization"] == f"Bearer inspection-{s.oauth.await_count}"
        assert options["redirect"] == "manual"
        return await s.fetch(url, options)

    s.oauth.side_effect = exchange
    monkeypatch.setattr(env.STATE_KV, "get", read_key)
    monkeypatch.setattr(s, "inspection_fetch", inspect)
    # 親fixtureの通常同期用スタブで差分側の認証解決を隠さない。
    monkeypatch.setattr(google_calendar_sync, "get_google_access_token", google_auth.get_google_access_token)
    return keys, reads


def test_reset_uses_one_private_read_grant_per_request(monkeypatch):
    s = ResetScenario(monkeypatch)
    keys, reads = _observe_inspection(s, monkeypatch)
    assert s.phase() == "hold" and not s.oauth.await_count
    approval = s.preview()
    assert s.oauth.await_count == 1 and not s.worker.env.STATE_KV.put_calls
    assert reads.count((CALENDAR_PATH, ["false"])) == 1
    assert reads.count((CALENDAR_PATH, ["true"])) == 3
    assert {path for path, query in reads if query is None} == {CALENDAR_PATH + "/first", CALENDAR_PATH + "/public"}
    preview = list(reads)
    reads.clear()
    assert s.resume(approval, _RESET).status == 200
    assert s.oauth.await_count == 2 and reads == preview
    assert not {"google:access_token", "google:expires_at"}.intersection(keys)
    assert all(not key.startswith("google:") and "inspection-" not in value for key, value in s.worker.env.STATE_KV.put_calls)
    assert "inspection-" not in str(s.global_storage.data)


def test_ended_proof_and_initial_delta_share_only_the_current_requests_grant(monkeypatch):
    s = migration.MigrationScenario(monkeypatch)
    _add_ended(s, monkeypatch)
    keys, reads = _observe_inspection(s, monkeypatch)
    check = migration._request(s.worker, migration._CHECK)
    assert check.status == 200 and s.oauth.await_count == 1
    assert s.resume(asyncio.run(check.json())["digest"]).status == 200 and s.oauth.await_count == 2
    reads.clear()
    s.run_manual()
    assert s.phase() == "running" and s.oauth.await_count == 3
    assert sum(path.endswith("/instances") for path, _ in reads) == 2
    assert (CALENDAR_PATH, ["false"]) in reads and (CALENDAR_PATH, ["true"]) in reads
    assert not {"google:access_token", "google:expires_at"}.intersection(keys)


@pytest.mark.parametrize("failure", [
    "no_account", "signing", "redirect", "http", "transport", "malformed", "error", "token", "type", "scope", "ttl", "expired",
])
def test_ambiguous_inspection_grant_stops_reset_without_retry_or_fallback(monkeypatch, failure):
    s = ResetScenario(monkeypatch)
    approval = s.preview()
    s.oauth.reset_mock()
    keys, reads = _observe_inspection(s, monkeypatch)
    env = s.worker.env
    if failure == "no_account":
        del env.GOOGLE_SERVICE_ACCOUNT_JSON
    elif failure == "signing":
        signer = AsyncMock(return_value=None)
        monkeypatch.setattr(google_auth, "_sign_webcrypto", signer)
    elif failure == "expired":
        clock = SimpleNamespace(now=1000)
        monkeypatch.setattr(google_auth, "time", SimpleNamespace(time=lambda: clock.now))
        google = s.google_api

        def delay(*args):
            clock.now += 600
            return google(*args)

        monkeypatch.setattr(s, "google_api", delay)
    else:
        s.oauth.side_effect = TypeError("private-sentinel") if failure == "transport" else None
        data = {"access_token": "private-sentinel", "token_type": "Bearer", "expires_in": 3600}
        data.update({"error": {"error": "invalid_grant"}, "token": {"access_token": 1},
                     "type": {"token_type": "other"}, "scope": {"scope": _READ_SCOPE + " extra"},
                     "ttl": {"expires_in": 0}}.get(failure, {}))
        s.oauth.return_value = response([] if failure == "malformed" else data, {"redirect": 302, "http": 403}.get(failure, 200))
    before = migration._observed(s), deepcopy(s.global_storage.data)
    result = s.resume(approval, _RESET)
    assert result.status in (409, 503) and s.phase() == "hold"
    assert "private-sentinel" not in asyncio.run(result.text())
    assert "private-sentinel" not in str(google_auth._last_service_account_error)
    assert s.oauth.await_count == (0 if failure in ("no_account", "signing") else 1)
    if failure == "signing":
        signer.assert_awaited_once()
    assert len(reads) == (1 if failure == "expired" else 0)
    assert not {"google:access_token", "google:expires_at"}.intersection(keys)
    assert (migration._observed(s), s.global_storage.data) == before and not env.STATE_KV.put_calls


def test_inspection_restricts_requests_to_the_target_calendar(monkeypatch):
    s = ResetScenario(monkeypatch)
    grant = asyncio.run(google_auth.request_google_inspection(s.worker.env))
    assert grant is not None
    transport = AsyncMock()
    monkeypatch.setattr(google_auth, "_runtime_fetch", transport)
    for method, path, token in [
        ("GET", CALENDAR_PATH.replace("test-calendar", "other"), grant.token),
        ("GET", CALENDAR_PATH.removesuffix("/events"), grant.token),
        ("GET", CALENDAR_PATH + "/../acl", grant.token),
        ("GET", CALENDAR_PATH, "other"),
        ("PATCH", CALENDAR_PATH + "/first", grant.token),
    ]:
        with pytest.raises(RuntimeError, match="google_inspection_request_invalid"):
            asyncio.run(grant.fetch("https://www.googleapis.com" + path, {
                "method": method, "headers": {"Authorization": f"Bearer {token}"},
            }))
    transport.assert_not_awaited()


def test_strict_delta_rejects_missing_grant_or_mixed_paths(monkeypatch):
    s = ResetScenario(monkeypatch)
    env = s.worker.env
    grant = asyncio.run(google_auth.request_google_inspection(env))
    assert grant is not None
    normal = AsyncMock(return_value="ordinary")
    monkeypatch.setattr(google_calendar_sync, "get_google_access_token", normal)
    for options in [
        {"strict_delta": True, "commit_cursor": False},
        {"inspection": grant, "commit_cursor": False},
        {"strict_delta": True, "inspection": grant},
        {"strict_delta": True, "inspection": grant, "commit_cursor": False, "fetch_impl": s.fetch},
    ]:
        result = asyncio.run(google_calendar_sync.run_google_delta_fetch(env, None, **options))
        assert not result["ok"] and result["error"] == "google_inspection_required"
    normal.assert_not_awaited()
    assert not s.calls and not env.STATE_KV.put_calls


def _short_grant(s, monkeypatch):
    s.oauth.reset_mock()
    s.oauth.return_value = response({"access_token": "test-inspection", "token_type": "Bearer", "expires_in": 5})
    clock = SimpleNamespace(now=1000)
    monkeypatch.setattr(google_auth, "time", SimpleNamespace(time=lambda: clock.now))
    return clock


@pytest.mark.parametrize("stage", ["before_delete", "after_first_write"])
def test_expired_reset_stops_without_replaying_delete(monkeypatch, stage):
    s = ResetScenario(monkeypatch)
    approval = s.preview()
    clock = _short_grant(s, monkeypatch)
    check = s.worker._require_sync_owner
    marker = "meeting-migration:" + s.worker.env.MEETING_MIGRATION_START
    writes = s.worker.env.STATE_KV.put_calls

    async def delayed(owner):
        await check(owner)
        reached = marker in s.global_storage.data if stage == "before_delete" else bool(writes)
        if reached:
            clock.now += 5

    monkeypatch.setattr(s.worker, "_require_sync_owner", delayed)
    result = s.resume(approval, _RESET)
    assert result.status == 503 and s.phase() == "resetting"
    s.restart()
    assert s.resume(approval, _RESET).status == 409 and s.oauth.await_count == 1
    if stage == "before_delete":
        assert not s.deletes and not writes
    else:
        assert len(s.deletes) == 1 and [key for key, _ in writes] == ["map:gcal_discord"]


@pytest.mark.parametrize("stage", ["check", "resume"])
def test_expiry_during_last_queue_check_keeps_hold(monkeypatch, stage):
    s = migration.MigrationScenario(monkeypatch)
    s.configure()
    approval = s.check() if stage == "resume" else None
    clock = _short_grant(s, monkeypatch)
    queue_size = meeting_migration.queue_size
    reads = 0

    async def delayed(state, **kwargs):
        nonlocal reads
        count = await queue_size(state, **kwargs)
        reads += 1
        if reads == (2 if approval else 1):
            clock.now += 5
        return count

    monkeypatch.setattr(meeting_migration, "queue_size", delayed)
    result = s.resume(approval) if approval else migration._request(s.worker, migration._CHECK)
    assert result.status == 503 and "digest" not in asyncio.run(result.json())
    assert s.phase() == "hold" and not s.worker.env.STATE_KV.put_calls and s.oauth.await_count == 1
