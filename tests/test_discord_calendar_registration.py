"""本番の管理 API からのカレンダーコマンド登録を検証する。"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from workers import Response

import discord_calendar_registration
from entry import Default
from tests.fakes import Request


REGISTER_URL = "https://bot.test/admin/discord/calendar/register"
APPLICATION_ID = "123456789012345678"
GUILD_ID = "234567890123456789"
COMMAND_ID = "345678901234567890"
ADMIN_TOKEN = "test-admin-token"
BOT_TOKEN = "test-bot-token"
AUTH_HEADERS = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


@pytest.fixture
def worker() -> Default:
    worker = Default()
    worker.env = SimpleNamespace(
        INTERNAL_API_TOKEN=ADMIN_TOKEN,
        DISCORD_TOKEN=BOT_TOKEN,
        DISCORD_APPLICATION_ID=APPLICATION_ID,
        DISCORD_GUILD_ID=GUILD_ID,
    )
    return worker


def command_result(**overrides: str) -> str:
    return json.dumps({
        "name": "calendar", "id": COMMAND_ID,
        "application_id": APPLICATION_ID, "guild_id": GUILD_ID, **overrides,
    })


async def unexpected_discord_request(*args, **kwargs) -> None:
    pytest.fail("Discord にリクエストを送信した")


@pytest.mark.parametrize(("method", "headers", "admin_token", "status"), [
    ("POST", {}, ADMIN_TOKEN, 401),
    ("POST", {"Authorization": "Bearer wrong-token"}, ADMIN_TOKEN, 401),
    ("POST", AUTH_HEADERS, None, 401),
    ("GET", AUTH_HEADERS, ADMIN_TOKEN, 405),
    ("GET", {}, ADMIN_TOKEN, 401),
])
def test_registration_rejects_unauthorized_requests_and_other_methods(
    worker, monkeypatch, method, headers, admin_token, status,
) -> None:
    worker.env.INTERNAL_API_TOKEN = admin_token
    monkeypatch.setattr(discord_calendar_registration, "fetch", unexpected_discord_request)

    response = asyncio.run(worker.fetch(Request(REGISTER_URL, method=method, headers=headers)))

    assert response.status == status


def test_event_settings_registration_is_opt_in_and_admin_by_default(worker, monkeypatch):
    url = REGISTER_URL.replace("calendar", "event-settings")
    requests = []

    async def discord(endpoint, **options):
        requests.append((endpoint, json.loads(options["body"])))
        return Response(command_result(name="event-settings"))

    monkeypatch.setattr(discord_calendar_registration, "fetch", discord)
    assert asyncio.run(worker.fetch(Request(url, method="POST"))).status == 401
    assert asyncio.run(worker.fetch(Request(url, headers=AUTH_HEADERS))).status == 405
    assert asyncio.run(worker.fetch(Request(url, method="POST", headers=AUTH_HEADERS))).status == 503
    worker.env.EVENT_SETTINGS_ENABLED = "true"
    worker.env.EVENT_SETTINGS_ROLE_IDS = "123,456"
    result = asyncio.run(worker.fetch(Request(url, method="POST", headers=AUTH_HEADERS)))
    assert result.status == 200 and asyncio.run(result.json())["command"] == "event-settings"
    [(endpoint, body)] = requests
    assert endpoint.endswith(f"/applications/{APPLICATION_ID}/guilds/{GUILD_ID}/commands")
    assert body["name"] == "event-settings" and body["default_member_permissions"] == "8"


@pytest.mark.parametrize("discord_status", [200, 201])
def test_registration_upserts_only_calendar_in_the_configured_guild(worker, monkeypatch, discord_status) -> None:
    requests = []

    async def discord(url, **options):
        requests.append((url, options))
        return Response(command_result(), status=discord_status)

    monkeypatch.setattr(discord_calendar_registration, "fetch", discord)
    request = Request(
        f"{REGISTER_URL}?application_id=999&guild_id=999", method="POST", headers=AUTH_HEADERS,
        body='{"application_id":"888","guild_id":"888","name":"other"}',
    )

    response = asyncio.run(worker.fetch(request))

    assert response.status == 200
    assert asyncio.run(response.json()) == {"ok": True, "command": "calendar", "command_id": COMMAND_ID}
    [(url, options)] = requests
    assert url == f"https://discord.com/api/v10/applications/{APPLICATION_ID}/guilds/{GUILD_ID}/commands"
    assert options["method"] == "POST"
    assert options["redirect"] == "manual"
    assert options["headers"]["Authorization"] == f"Bot {BOT_TOKEN}"
    command = json.loads(options["body"])
    assert command["name"] == "calendar"
    assert command["type"] == 1
    assert [
        (option["type"], option["name"], option["name_localizations"]["ja"], option["required"],
         option["min_value"], option["max_value"])
        for option in command["options"]
    ] == [(4, "year", "年", False, 1900, 9998), (4, "month", "月", False, 1, 12)]


@pytest.mark.parametrize(("setting", "value"), [
    ("DISCORD_APPLICATION_ID", None),
    ("DISCORD_APPLICATION_ID", "123/commands"),
    ("DISCORD_GUILD_ID", ""),
    ("DISCORD_GUILD_ID", "123?name=other"),
    ("DISCORD_TOKEN", None),
    ("DISCORD_TOKEN", "bad token"),
])
def test_registration_rejects_invalid_worker_configuration(worker, monkeypatch, setting, value) -> None:
    setattr(worker.env, setting, value)
    monkeypatch.setattr(discord_calendar_registration, "fetch", unexpected_discord_request)

    response = asyncio.run(worker.fetch(Request(REGISTER_URL, method="POST", headers=AUTH_HEADERS)))

    assert response.status == 503


@pytest.mark.parametrize("discord_status", [302, 403, 429])
def test_registration_omits_discord_error_body(worker, monkeypatch, discord_status) -> None:
    async def discord(url, **options):
        return Response(BOT_TOKEN, status=discord_status)

    monkeypatch.setattr(discord_calendar_registration, "fetch", discord)

    response = asyncio.run(worker.fetch(Request(REGISTER_URL, method="POST", headers=AUTH_HEADERS)))

    assert response.status == 502
    assert asyncio.run(response.json()) == {
        "ok": False, "error": "calendar_registration_discord_rejected", "discord_status": discord_status,
    }


@pytest.mark.parametrize("body", [
    BOT_TOKEN,
    command_result(name="other"),
    command_result(id="invalid"),
    command_result(application_id="888"),
    command_result(guild_id="999"),
])
def test_registration_rejects_unverified_success_response(worker, monkeypatch, body) -> None:
    async def discord(url, **options):
        return Response(body)

    monkeypatch.setattr(discord_calendar_registration, "fetch", discord)

    response = asyncio.run(worker.fetch(Request(REGISTER_URL, method="POST", headers=AUTH_HEADERS)))

    assert response.status == 502
    assert asyncio.run(response.json())["ok"] is False
    assert BOT_TOKEN not in asyncio.run(response.text())


def test_registration_reports_discord_timeout(worker, monkeypatch) -> None:
    async def discord(url, **options):
        raise TimeoutError

    monkeypatch.setattr(discord_calendar_registration, "fetch", discord)

    response = asyncio.run(worker.fetch(Request(REGISTER_URL, method="POST", headers=AUTH_HEADERS)))

    assert response.status == 504
    assert asyncio.run(response.json())["ok"] is False
