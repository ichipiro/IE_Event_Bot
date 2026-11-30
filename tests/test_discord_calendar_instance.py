"""Discord Activity の起動先を設定したアプリとサーバーに限定する。"""

import asyncio
import json
from types import SimpleNamespace

import pytest

import discord_calendar_instance as instance
from tests.conftest import Response


_INSTANCE_ID = "i-100-gc-200-300"


@pytest.fixture
def env():
    return SimpleNamespace(
        DISCORD_APPLICATION_ID="800",
        DISCORD_GUILD_ID="200",
        DISCORD_TOKEN="test-bot-token",
    )


def test_activity_instance_returns_discord_channel(env, monkeypatch):
    requests = []

    async def fetch(url, **options):
        requests.append((url, options))
        return Response(json.dumps({
            "application_id": "800", "instance_id": _INSTANCE_ID,
            "location": {"kind": "gc", "guild_id": "200", "channel_id": "300"},
        }))

    monkeypatch.setattr(instance, "fetch", fetch)

    assert instance.activity_instance_configured(env)
    assert asyncio.run(instance.verified_activity_channel(env, _INSTANCE_ID)) == "300"
    [(url, options)] = requests
    assert url == f"https://discord.com/api/v10/applications/800/activity-instances/{_INSTANCE_ID}"
    assert options["method"] == "GET"
    assert options["redirect"] == "manual"
    assert options["headers"]["Authorization"] == "Bot test-bot-token"


@pytest.mark.parametrize(("key", "value"), [
    ("DISCORD_APPLICATION_ID", "../other"),
    ("DISCORD_GUILD_ID", "0"),
    ("DISCORD_TOKEN", ""),
    ("DISCORD_TOKEN", "invalid token"),
])
def test_invalid_instance_credentials_do_not_call_discord(env, monkeypatch, key, value):
    setattr(env, key, value)
    requests = []

    async def fetch(*args, **kwargs):
        requests.append(args)

    monkeypatch.setattr(instance, "fetch", fetch)

    assert not instance.activity_instance_configured(env)
    assert asyncio.run(instance.verified_activity_channel(env, _INSTANCE_ID)) is None
    assert requests == []


@pytest.mark.parametrize("instance_id", ["a/b", "some?parameter=true", "i" * 161])
def test_invalid_instance_identifier_does_not_call_discord(env, monkeypatch, instance_id):
    requests = []

    async def fetch(*args, **kwargs):
        requests.append(args)

    monkeypatch.setattr(instance, "fetch", fetch)

    assert asyncio.run(instance.verified_activity_channel(env, instance_id)) is None
    assert requests == []


@pytest.mark.parametrize(("app", "instance_id", "location"), [
    ("801", _INSTANCE_ID, {"guild_id": "200", "channel_id": "300"}),
    ("800", "different", {"guild_id": "200", "channel_id": "300"}),
    ("800", _INSTANCE_ID, {"guild_id": "201", "channel_id": "300"}),
    ("800", _INSTANCE_ID, {"kind": "pc", "channel_id": "300"}),
    ("800", _INSTANCE_ID, {"guild_id": "200", "channel_id": 300}),
    ("800", _INSTANCE_ID, {"guild_id": "200", "channel_id": "../300"}),
    ("800", _INSTANCE_ID, []),
])
def test_activity_instance_rejects_unexpected_discord_scope(env, monkeypatch, app, instance_id, location):
    async def fetch(*args, **kwargs):
        return Response(json.dumps({"application_id": app, "instance_id": instance_id, "location": location}))

    monkeypatch.setattr(instance, "fetch", fetch)

    assert asyncio.run(instance.verified_activity_channel(env, _INSTANCE_ID)) is None


@pytest.mark.parametrize(("status", "body"), [(404, ""), (429, ""), (200, "not JSON"), (200, "[]")])
def test_unavailable_activity_instance_is_rejected(env, monkeypatch, status, body):
    async def fetch(*args, **kwargs):
        return Response(body, status=status)

    monkeypatch.setattr(instance, "fetch", fetch)

    assert asyncio.run(instance.verified_activity_channel(env, _INSTANCE_ID)) is None


def test_activity_instance_times_out_while_reading_discord_response(env, monkeypatch):
    class SlowResponse:
        status = 200

        async def text(self):
            await asyncio.Event().wait()

    async def fetch(*args, **kwargs):
        return SlowResponse()

    monkeypatch.setattr(instance, "fetch", fetch)
    monkeypatch.setattr(instance, "_REQUEST_TIMEOUT_SECONDS", 0.01)

    assert asyncio.run(instance.verified_activity_channel(env, _INSTANCE_ID)) is None
