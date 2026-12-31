"""E2E Worker からの Discord コマンド登録を確認する。"""

import asyncio
import json
from hashlib import sha256
from types import SimpleNamespace

import pytest
from workers import Response

import discord_calendar_registration
from discord_calendar_data import CalendarReadError
from entry import Default as ApplicationWorker
from e2e import e2e_calendar_registration
from e2e.e2e_entry import Default
from tests.fakes import Request


RUN_ID = "E2E-20261130T120000Z-abcdef01"
VERSION_ID = "test-worker-version"
APPLICATION_ID = "123456789012345678"
GUILD_ID = "234567890123456789"
REGISTER_URL = "https://test.example/admin/e2e/calendar/register"
APPLICATION_URL = "https://discord.com/api/v10/applications/@me"
INTERACTIONS_URL = "https://test.example/discord/interactions"


@pytest.fixture
def worker():
    instance = Default()
    instance.env = SimpleNamespace(
        INTERNAL_API_TOKEN="test-admin-token",
        DISCORD_TOKEN="test-bot-token",
        DISCORD_APPLICATION_ID=APPLICATION_ID,
        DISCORD_APPLICATION_PUBLIC_KEY="ab" * 32,
        DISCORD_CALENDAR_ACTIVITY_ENABLED="true",
        DISCORD_GUILD_ID=GUILD_ID,
        CF_VERSION_METADATA={"id": VERSION_ID, "tag": RUN_ID},
    )
    return instance


def register_request(method: str = "POST", *, url: str = REGISTER_URL, **overrides):
    headers = {
        "Authorization": "Bearer test-admin-token",
        "X-E2E-Run-ID": RUN_ID,
        "X-E2E-Version-Tag": RUN_ID,
        "X-E2E-Version-ID-SHA256": sha256(VERSION_ID.encode()).hexdigest(),
    }
    headers.update(overrides)
    return Request(url, method=method, headers=headers, body='{"guild_id":"999"}')


def _application(**overrides):
    return {
        "id": APPLICATION_ID, "verify_key": "AB" * 32, "flags_new": str(1 << 17),
        "interactions_endpoint_url": INTERACTIONS_URL, **overrides,
    }


def _command_response(status=200):
    return Response(json.dumps({
        "name": "calendar", "id": "345678901234567890", "application_id": APPLICATION_ID, "guild_id": GUILD_ID,
    }), status=status)


@pytest.mark.parametrize("discord_status", [200, 201])
def test_registers_calendar_for_the_configured_guild(worker, monkeypatch, discord_status):
    requests = []

    async def discord(url, **options):
        requests.append((url, options))
        if options["method"] == "GET":
            return Response(json.dumps(_application()))
        return _command_response(discord_status)

    monkeypatch.setattr(discord_calendar_registration, "fetch", discord)

    response = asyncio.run(worker.fetch(register_request()))

    assert response.status == 200
    assert asyncio.run(response.json()) == {"ok": True, "command": "calendar", "run_id": RUN_ID}
    [(app_url, app_options), (url, options)] = requests
    assert app_url == APPLICATION_URL
    assert app_options["method"] == "GET"
    assert app_options["redirect"] == "manual"
    assert app_options["headers"]["Authorization"] == "Bot test-bot-token"
    assert app_options.get("body") is None
    assert url == f"https://discord.com/api/v10/applications/{APPLICATION_ID}/guilds/{GUILD_ID}/commands"
    assert options["method"] == "POST"
    assert options["redirect"] == "manual"
    assert options["headers"]["Authorization"] == "Bot test-bot-token"
    command = json.loads(options["body"])
    assert command["name"] == "calendar"
    assert command["type"] == 1
    assert [
        (option["name"], option["name_localizations"]["ja"], option["min_value"], option["max_value"])
        for option in command["options"]
    ] == [("year", "年", 1900, 9998), ("month", "月", 1, 12)]
    assert all(option["required"] is False for option in command["options"])


@pytest.mark.parametrize("active_endpoint", [None, "https://TEST.example:443/old"])
def test_repairs_missing_or_same_origin_endpoint_once(worker, monkeypatch, active_endpoint):
    metadata = _application(interactions_endpoint_url=active_endpoint)
    requests = []

    async def discord(url, **options):
        requests.append((url, options))
        if options["method"] == "PATCH":
            assert url == APPLICATION_URL
            assert options["redirect"] == "manual"
            assert json.loads(options["body"]) == {"interactions_endpoint_url": INTERACTIONS_URL}
            metadata["interactions_endpoint_url"] = INTERACTIONS_URL
        if url == APPLICATION_URL:
            return Response(json.dumps(metadata))
        return _command_response()

    monkeypatch.setattr(discord_calendar_registration, "fetch", discord)

    first = asyncio.run(worker.fetch(register_request()))
    second = asyncio.run(worker.fetch(register_request()))

    assert (first.status, second.status) == (200, 200)
    assert asyncio.run(first.json())["endpoint_repaired"] is True
    assert "endpoint_repaired" not in asyncio.run(second.json())
    assert [options["method"] for _, options in requests] == ["GET", "PATCH", "POST", "GET", "POST"]


@pytest.mark.parametrize(("metadata", "error"), [
    ({"id": "987"}, "application_mismatch"),
    ({"verify_key": "cd" * 32}, "public_key_mismatch"),
    ({"flags_new": "0"}, "activity_disabled"),
    ({"interactions_endpoint_url": "https://other.example/discord/interactions"}, "endpoint_origin_mismatch"),
    ({"interactions_endpoint_url": "https://test.example:8443/old"}, "endpoint_origin_mismatch"),
    ({"interactions_endpoint_url": "http://test.example/old"}, "endpoint_origin_mismatch"),
    ({"interactions_endpoint_url": "https://test.example/discord/interactions?unexpected=1"}, "endpoint_invalid"),
])
def test_discord_application_mismatch_is_not_patched_or_registered(worker, monkeypatch, metadata, error):
    async def discord(url, **options):
        assert url == APPLICATION_URL and options["method"] == "GET"
        return Response(json.dumps(_application(**metadata)))

    monkeypatch.setattr(discord_calendar_registration, "fetch", discord)

    response = asyncio.run(worker.fetch(register_request()))

    assert response.status == 502
    assert asyncio.run(response.json()) == {"ok": False, "error": f"calendar_registration_discord_{error}"}


def test_does_not_register_if_discord_rejects_endpoint_repair(worker, monkeypatch):
    async def discord(url, **options):
        assert url == APPLICATION_URL
        if options["method"] == "GET":
            return Response(json.dumps(_application(interactions_endpoint_url=None)))
        assert options["method"] == "PATCH"
        return Response("unexpected response details", status=400)

    monkeypatch.setattr(discord_calendar_registration, "fetch", discord)

    response = asyncio.run(worker.fetch(register_request()))

    assert response.status == 502
    assert asyncio.run(response.json()) == {
        "ok": False, "error": "calendar_registration_discord_endpoint_repair_failed",
    }


def test_insecure_worker_url_does_not_repair_endpoint(worker, monkeypatch):
    async def discord(*args, **kwargs):
        pytest.fail("Discord API を呼び出した")

    monkeypatch.setattr(discord_calendar_registration, "fetch", discord)

    response = asyncio.run(worker.fetch(register_request(url=REGISTER_URL.replace("https:", "http:"))))

    assert response.status == 503
    assert asyncio.run(response.json()) == {"ok": False, "error": "calendar_registration_worker_origin_invalid"}


@pytest.mark.parametrize(("method", "headers", "status"), [
    ("POST", {"Authorization": "Bearer bad-token"}, 401),
    ("GET", {}, 405),
    ("POST", {"X-E2E-Run-ID": "invalid"}, 400),
    ("POST", {"X-E2E-Version-Tag": ""}, 409),
    ("POST", {"X-E2E-Version-ID-SHA256": "a" * 64}, 409),
])
def test_rejects_requests_before_registration(worker, monkeypatch, method, headers, status):
    async def register(*args):
        pytest.fail("登録処理を呼び出した")

    monkeypatch.setattr(e2e_calendar_registration, "register_calendar", register)

    response = asyncio.run(worker.fetch(register_request(method, **headers)))

    assert response.status == status


def test_application_worker_does_not_accept_registration(worker):
    app = ApplicationWorker()
    app.env = worker.env

    response = asyncio.run(app.fetch(register_request()))

    assert response.status == 404


@pytest.mark.parametrize("discord_status", [302, 403])
def test_discord_rejection_only_returns_status(worker, monkeypatch, discord_status):
    async def discord(url, **options):
        if options["method"] == "GET":
            return Response(json.dumps(_application()))
        return Response("test-bot-token", status=discord_status)

    monkeypatch.setattr(discord_calendar_registration, "fetch", discord)

    response = asyncio.run(worker.fetch(register_request()))

    assert response.status == 502
    assert asyncio.run(response.json()) == {
        "ok": False, "error": "calendar_registration_discord_rejected", "discord_status": discord_status,
    }


def test_invalid_public_key_prevents_registration(worker, monkeypatch):
    worker.env.DISCORD_APPLICATION_PUBLIC_KEY = ""

    async def discord(*args, **kwargs):
        pytest.fail("Discord API を呼び出した")

    monkeypatch.setattr(discord_calendar_registration, "fetch", discord)

    response = asyncio.run(worker.fetch(register_request()))

    assert response.status == 503
    assert asyncio.run(response.json())["error"] == "calendar_registration_public_key_invalid"


def test_unreadable_manual_database_prevents_registration(worker, monkeypatch):
    worker.env.NOTION_DISCORD_CALENDAR_ID = "a" * 32

    async def read_calendar(env, year, month):
        assert env is worker.env
        raise CalendarReadError("notion_calendar_api_failed")

    async def discord(*args, **kwargs):
        pytest.fail("Notion の確認前に Discord API を呼び出した")

    monkeypatch.setattr(e2e_calendar_registration, "read_internal_month", read_calendar)
    monkeypatch.setattr(discord_calendar_registration, "fetch", discord)

    response = asyncio.run(worker.fetch(register_request()))

    assert response.status == 502
    assert asyncio.run(response.json())["error"] == "calendar_registration_notion_database_unavailable"
