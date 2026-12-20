"""単発の履歴取り込みを Worker の HTTP 入口から検証する。"""

import asyncio
import json
import time
from datetime import date
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import historical_calendar
import history_backfill_http
from entry import Default
from tests.fakes import Request, make_sync_coordinator_namespace


_URL = "https://bot.test/admin/history-backfill"
_TOKEN = "local-test-history-token-with-32-characters"
_DIGEST = "a" * 64
_OTHER_DIGEST = "b" * 64
_RANGE = {"start_date": "2025-10-01", "end_date": "2025-12-01"}


def _worker(**overrides):
    settings = {
        "HISTORY_BACKFILL_AUTH_SHA256": sha256(_TOKEN.encode()).hexdigest(),
        "HISTORY_BACKFILL_EXPIRES_AT": str(int(time.time()) + 600),
        "CRON_ENABLE_AUTO_CLEAN": "false",
        "GOOGLE_CALENDAR_ID": "history-test@example.test",
        "NOTION_EVENT_INTERNAL_ID": "456789abcdef0123456789abcdef0123",
        "NOTION_TOKEN": "notion-test-token",
    }
    settings.update(overrides)
    worker = Default()
    worker.env = SimpleNamespace(**settings)
    return worker


def _request(*, method: str = "POST", token: str | None = _TOKEN, body: str | None = None):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if body is None:
        body = json.dumps(_RANGE)
    return Request(_URL, method=method, headers=headers, body=body)


def _json_response(response):
    headers = {key.lower(): value for key, value in response.headers.items()}
    assert headers["content-type"].startswith("application/json")
    assert "no-store" in headers["cache-control"]
    return asyncio.run(response.json())


@pytest.fixture
def mock_plan(monkeypatch):
    calls = SimpleNamespace(reads=[], writes=[])

    class Plan:
        digest = _DIGEST

        def preview(self):
            return {"ok": True, "apply_digest": self.digest, "counts": {"create": 1}}

        async def apply(self, before_write=None, max_writes=None):
            assert before_write is not None
            assert max_writes == 5
            try:
                await before_write()
            except historical_calendar.HistoryWriteBlocked as exc:
                return {"ok": False, "created": 0, "error": str(exc)}
            calls.writes.append("create")
            return {"ok": True, "created": 1}

    async def plan_history(env, first, following, *, mapped_pages):
        assert mapped_pages == {}
        calls.reads.append((first, following))
        return Plan()

    async def get_google_access_token(env, state):
        return "google-test-token"

    monkeypatch.setattr(history_backfill_http, "plan_history", plan_history)
    monkeypatch.setattr(history_backfill_http, "get_google_access_token", get_google_access_token)
    return calls


@pytest.mark.parametrize(
    ("token", "overrides"),
    [
        (None, {}),
        ("different-test-token-with-32-characters", {}),
        (sha256(_TOKEN.encode()).hexdigest(), {}),
        (_TOKEN, {"HISTORY_BACKFILL_AUTH_SHA256": ""}),
        (_TOKEN, {"HISTORY_BACKFILL_AUTH_SHA256": "x" * 64}),
        (_TOKEN, {"HISTORY_BACKFILL_EXPIRES_AT": ""}),
        (_TOKEN, {"HISTORY_BACKFILL_EXPIRES_AT": "1"}),
        (_TOKEN, {"HISTORY_BACKFILL_EXPIRES_AT": "nan"}),
        (_TOKEN, {"HISTORY_BACKFILL_EXPIRES_AT": "inf"}),
        (_TOKEN, {"HISTORY_BACKFILL_EXPIRES_AT": "9999999999"}),
    ],
)
def test_history_route_hides_unavailable_authorization(mock_plan, token, overrides):
    response = asyncio.run(_worker(**overrides).fetch(_request(token=token)))

    assert response.status == 404
    assert mock_plan.reads == mock_plan.writes == []


def test_history_route_allows_only_post_after_authorization(mock_plan):
    worker = _worker()

    response = asyncio.run(worker.fetch(_request(method="GET")))
    hidden = asyncio.run(worker.fetch(_request(method="GET", token=None)))

    assert response.status == 405
    assert hidden.status == 404
    assert mock_plan.reads == mock_plan.writes == []


@pytest.mark.parametrize(
    "body",
    [
        "{",
        "[]",
        "{}",
        '{"start_date":"2025-02-30","end_date":"2025-04-01"}',
        '{"start_date":"2025-12-01","end_date":"2025-10-01"}',
        '{"start_date":"2025-10-01","end_date":"2025-12-01","restore_page_ids":["0123456789abcdef0123456789abcdef"]}',
        '{"start_date":"2025-10-01","end_date":"2025-12-01","repair_page_ids":true}',
        '{"start_date":"2025-10-01","end_date":"2025-12-01","apply_digest":"invalid"}',
    ],
)
def test_history_route_rejects_invalid_request_before_planning(mock_plan, body):
    response = asyncio.run(_worker().fetch(_request(body=body)))

    assert response.status == 400
    _json_response(response)
    assert mock_plan.reads == mock_plan.writes == []


def test_history_preview_forwards_range_without_writes(mock_plan):
    worker = _worker(HISTORY_BACKFILL_VERSION=SimpleNamespace(id="test-version"))

    response = asyncio.run(worker.fetch(_request()))

    assert response.status == 200
    payload = _json_response(response)
    assert response.headers["x-ie-backfill-version"] == "test-version"
    assert payload["apply_digest"] == _DIGEST
    assert payload["counts"] == {"create": 1}
    assert mock_plan.reads == [(date(2025, 10, 1), date(2025, 12, 1))]
    assert mock_plan.writes == []


def test_history_apply_required_to_match_current_preview(mock_plan):
    namespace = make_sync_coordinator_namespace()
    worker = _worker(SYNC_COORDINATOR=namespace)
    body = json.dumps({**_RANGE, "apply_digest": _OTHER_DIGEST})

    response = asyncio.run(worker.fetch(_request(body=body)))

    assert response.status == 409
    _json_response(response)
    assert len(mock_plan.reads) == 1
    assert mock_plan.writes == []
    assert "lock" not in namespace.stub.durable_object.ctx.storage.data


def test_history_apply_fails_without_a_sync_coordinator(mock_plan):
    body = json.dumps({**_RANGE, "apply_digest": _DIGEST})

    response = asyncio.run(_worker().fetch(_request(body=body)))

    assert response.status == 503
    assert mock_plan.writes == []


def test_history_apply_fails_with_auto_cleanup_enabled(mock_plan):
    namespace = make_sync_coordinator_namespace()
    worker = _worker(SYNC_COORDINATOR=namespace, CRON_ENABLE_AUTO_CLEAN="true")
    body = json.dumps({**_RANGE, "apply_digest": _DIGEST})

    response = asyncio.run(worker.fetch(_request(body=body)))

    assert response.status == 409
    assert _json_response(response)["error"] == "history_auto_cleanup_enabled"
    assert mock_plan.reads == mock_plan.writes == []
    assert namespace.stub.calls == []


def test_history_apply_yields_to_existing_sync_owner(mock_plan):
    namespace = make_sync_coordinator_namespace()
    worker = _worker(SYNC_COORDINATOR=namespace)
    body = json.dumps({**_RANGE, "apply_digest": _DIGEST})

    async def request_with_lock():
        acquired = await namespace.stub.sync_state(
            json.dumps({"action": "acquire", "owner": "normal-sync", "ttl_seconds": 120})
        )
        assert json.loads(acquired)["ok"] is True
        return await worker.fetch(_request(body=body))

    response = asyncio.run(request_with_lock())

    assert response.status == 409
    assert mock_plan.writes == []
    lock = json.loads(namespace.stub.durable_object.ctx.storage.data["lock"])
    assert lock["owner"] == "normal-sync"


def test_history_apply_rechecks_owner_before_writes_and_releases_lock(mock_plan):
    namespace = make_sync_coordinator_namespace()
    worker = _worker(SYNC_COORDINATOR=namespace)
    body = json.dumps({**_RANGE, "apply_digest": _DIGEST})

    response = asyncio.run(worker.fetch(_request(body=body)))

    assert response.status == 200
    assert _json_response(response)["created"] == 1
    assert mock_plan.writes == ["create"]
    actions = [json.loads(call["payload_json"])["action"] for call in namespace.stub.calls]
    assert actions[0] == "acquire"
    assert "status" in actions[1:-1]
    assert actions[-1] == "release"
    assert "lock" not in namespace.stub.durable_object.ctx.storage.data


def test_history_apply_does_not_write_after_losing_sync_lock(mock_plan, monkeypatch):
    namespace = make_sync_coordinator_namespace()
    storage = namespace.stub.durable_object.ctx.storage
    sync_state = namespace.stub.sync_state
    worker = _worker(SYNC_COORDINATOR=namespace)
    body = json.dumps({**_RANGE, "apply_digest": _DIGEST})

    async def sync_state_after_lock_change(payload_json):
        if json.loads(payload_json)["action"] == "status":
            replacement = {"owner": "next-sync", "expires_at": time.time() + 120}
            await storage.put("lock", json.dumps(replacement))
        return await sync_state(payload_json)

    monkeypatch.setattr(namespace.stub, "sync_state", sync_state_after_lock_change)

    response = asyncio.run(worker.fetch(_request(body=body)))

    assert response.status == 409
    assert _json_response(response)["error"] == "sync_lock_lost"
    assert mock_plan.writes == []
    assert json.loads(storage.data["lock"])["owner"] == "next-sync"


def test_history_apply_stops_if_auth_window_closes_during_planning(mock_plan, monkeypatch):
    now = int(time.time())
    current_time = now
    namespace = make_sync_coordinator_namespace()
    worker = _worker(
        SYNC_COORDINATOR=namespace,
        HISTORY_BACKFILL_EXPIRES_AT=str(now + 45),
    )
    body = json.dumps({**_RANGE, "apply_digest": _DIGEST})
    plan_history = history_backfill_http.plan_history

    async def plan_near_auth_expiry(env, first, following, *, mapped_pages):
        nonlocal current_time
        plan = await plan_history(env, first, following, mapped_pages=mapped_pages)
        current_time = now + 30
        return plan

    monkeypatch.setattr(time, "time", lambda: current_time)
    monkeypatch.setattr(history_backfill_http, "plan_history", plan_near_auth_expiry)

    response = asyncio.run(worker.fetch(_request(body=body)))

    assert response.status == 409
    assert _json_response(response)["error"] == "history_window_closed"
    assert mock_plan.writes == []
    assert "lock" not in namespace.stub.durable_object.ctx.storage.data


def test_history_http_never_repairs_existing_pages(monkeypatch):
    event = {"id": "event", "summary": "定例会", "start": {"date": "2025-11-12"}, "end": {"date": "2025-11-13"}}
    page = {
        "id": "1" * 32, "last_edited_time": "2025-11-30T00:00:00Z",
        "properties": {
            "イベント名": {"title": [{"plain_text": event["summary"]}]}, "日時": {"date": {"start": "2025-11-12"}},
            "GoogleイベントID": {"rich_text": [{"plain_text": event["id"]}]}, "ページID": {"rich_text": []},
        },
    }
    notion = SimpleNamespace(read_pages=AsyncMock(return_value=[page]), create=AsyncMock(), repair=AsyncMock())
    monkeypatch.setattr(historical_calendar, "read_google_history", AsyncMock(return_value=[event]))
    monkeypatch.setattr(historical_calendar, "HistoricalNotion", lambda env: notion)
    monkeypatch.setattr(history_backfill_http, "get_google_access_token", AsyncMock(return_value="google-test-token"))
    worker = _worker(SYNC_COORDINATOR=make_sync_coordinator_namespace())

    preview = _json_response(asyncio.run(worker.fetch(_request())))
    assert preview["counts"] == {"existing": 1}
    body = json.dumps({**_RANGE, "apply_digest": preview["apply_digest"]})
    response = asyncio.run(worker.fetch(_request(body=body)))
    assert _json_response(response) == {"ok": True, "created": 0, "remaining": 0}
    notion.create.assert_not_awaited()
    notion.repair.assert_not_awaited()


@pytest.mark.parametrize("blocked_after", [None, 2])
def test_history_apply_bounds_real_plan_and_preserves_partial_counts(monkeypatch, blocked_after):
    events = [
        {
            "id": f"event-{day}",
            "summary": "定例会",
            "start": {"date": f"2025-11-{day:02d}"},
            "end": {"date": f"2025-11-{day + 1:02d}"},
        }
        for day in range(1, 8)
    ]
    written = []

    async def create(event, *, discord_id, before_write):
        await before_write()
        if len(written) == blocked_after:
            raise historical_calendar.HistoryWriteBlocked("sync_lock_lost")
        written.append(event["id"])

    notion = SimpleNamespace(read_pages=AsyncMock(return_value=[]), create=create)
    monkeypatch.setattr(historical_calendar, "read_google_history", AsyncMock(return_value=events))
    monkeypatch.setattr(historical_calendar, "HistoricalNotion", lambda env: notion)
    monkeypatch.setattr(history_backfill_http, "get_google_access_token", AsyncMock(return_value="google-test-token"))
    worker = _worker(SYNC_COORDINATOR=make_sync_coordinator_namespace())

    preview = asyncio.run(worker.fetch(_request()))
    assert preview.status == 200
    assert written == []
    body = json.dumps({**_RANGE, "apply_digest": _json_response(preview)["apply_digest"]})
    response = asyncio.run(worker.fetch(_request(body=body)))

    payload = _json_response(response)
    expected_count = 5 if blocked_after is None else blocked_after
    assert written == [event["id"] for event in events[:expected_count]]
    assert payload["created"] == expected_count
    assert "restored" not in payload
    assert payload["remaining"] == len(events) - expected_count
    if blocked_after is None:
        assert response.status == 200
        assert payload["ok"] is True
    else:
        assert response.status == 409
        assert payload["error"] == "sync_lock_lost"
