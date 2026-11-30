"""起動中の Discord Activity と内部予定の表示範囲を検証する。"""

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

import discord_calendar_activity as activity
import discord_calendar_instance as instance_api
from discord_calendar_data import CalendarEvent, CalendarReadError
from entry import Default
from tests.fakes import Request


_ORIGIN = "https://worker.example"
_INSTANCE = "i-300-gc-100-200"
_UNRELATED_HEADERS = {
    "X-Discord-Proxy-Payload": "invalid",
    "X-Signature-Timestamp": "invalid",
    "X-Signature-Ed25519": "invalid",
}


@pytest.fixture
def worker():
    instance = Default()
    instance.env = SimpleNamespace(
        DISCORD_CALENDAR_ACTIVITY_ENABLED="true", DISCORD_APPLICATION_ID="800",
        DISCORD_GUILD_ID="100", DISCORD_TOKEN="test-discord-token",
        NOTION_TOKEN="test-notion-token", NOTION_EVENT_INTERNAL_ID="b" * 32,
    )
    return instance


def _get(worker, path, *, headers=None):
    response = asyncio.run(worker.fetch(Request(_ORIGIN + path, headers=headers)))
    return response, asyncio.run(response.text())


@pytest.mark.parametrize("headers", ({}, _UNRELATED_HEADERS))
def test_activity_reads_internal_calendar_without_a_proxy_signature(worker, monkeypatch, headers):
    checks = []

    async def verify_instance(env, instance_id):
        assert env is worker.env
        checks.append(instance_id)
        return "201"

    async def read_month(env, year, month):
        assert (env, year, month) == (worker.env, 2026, 12)
        return {18: [CalendarEvent("fixture", "内部定例会", date(2026, 12, 18), date(2026, 12, 19), "内部会場", None)]}

    monkeypatch.setattr(activity, "verified_activity_channel", verify_instance)
    monkeypatch.setattr(activity, "read_internal_month", read_month)

    response, content = _get(worker, f"/activity?instance_id={_INSTANCE}&year=2026&month=12&day=18", headers=headers)

    assert checks == [_INSTANCE]
    assert response.status == 200 and "内部定例会" in content and "内部会場" in content
    assert '<section data-day-panel="18">' in content
    assert 'data-calendar-url="/activity?year=2027&amp;month=1"' in content
    assert response.headers["Cache-Control"] == "private, no-store"
    assert "connect-src 'self'" in response.headers["Content-Security-Policy"]
    assert "Set-Cookie" not in response.headers


def test_activity_initial_month_uses_the_channel_verified_by_discord(worker, monkeypatch):
    async def verify_instance(env, instance_id):
        assert (env, instance_id) == (worker.env, _INSTANCE)
        return "201"

    async def load_month(env, channel_id):
        assert (env, channel_id) == (worker.env, "201")
        return 2027, 4

    async def read_month(env, year, month):
        assert (env, year, month) == (worker.env, 2027, 4)
        return {}

    monkeypatch.setattr(activity, "verified_activity_channel", verify_instance)
    monkeypatch.setattr(activity, "load_activity_month", load_month)
    monkeypatch.setattr(activity, "read_internal_month", read_month)

    response, content = _get(worker, f"/activity?instance_id={_INSTANCE}&channel_id=200")

    assert response.status == 200
    assert "<h1>2027年4月</h1>" in content


@pytest.mark.parametrize("query", (
    "",
    "?instance_id=",
    f"?instance_id={_INSTANCE}&instance_id={_INSTANCE}",
    "?instance_id=../../invalid",
))
def test_invalid_instance_argument_does_not_read_internal_calendar(worker, monkeypatch, query):
    async def unexpected(*args, **kwargs):
        pytest.fail("不正なインスタンス ID で Discord または内部 DB を照会した")

    monkeypatch.setattr(instance_api, "fetch", unexpected)
    monkeypatch.setattr(activity, "read_internal_month", unexpected)
    monkeypatch.setattr(activity, "load_activity_month", unexpected)
    response, content = _get(worker, "/activity" + query)

    assert response.status == 401
    assert "data-day-panel" not in content


def test_unverified_activity_does_not_read_internal_calendar(worker, monkeypatch):
    async def reject_instance(env, instance_id):
        assert (env, instance_id) == (worker.env, _INSTANCE)
        return None

    async def unexpected(*args):
        pytest.fail("照合を通っていない Activity で内部 DB を照会した")

    monkeypatch.setattr(activity, "verified_activity_channel", reject_instance)
    monkeypatch.setattr(activity, "read_internal_month", unexpected)
    monkeypatch.setattr(activity, "load_activity_month", unexpected)
    response, content = _get(worker, f"/activity?instance_id={_INSTANCE}&channel_id=200")

    assert response.status == 401
    assert "data-day-panel" not in content


@pytest.mark.parametrize("headers", ({}, _UNRELATED_HEADERS))
def test_activity_launch_always_serves_only_the_startup_page(worker, monkeypatch, headers):
    async def unexpected(*args):
        pytest.fail("起動ページで Discord、内部予定、初期表示月のいずれかを読み込んだ")

    monkeypatch.setattr(activity, "verified_activity_channel", unexpected)
    monkeypatch.setattr(activity, "read_internal_month", unexpected)
    monkeypatch.setattr(activity, "load_activity_month", unexpected)
    launch = f"/?frame_id=frame&instance_id={_INSTANCE}&channel_id=200&year=2026&month=12"
    response, content = _get(worker, launch, headers=headers)

    assert response.status == 200
    assert 'data-activity-loading' in content and 'src="/activity.js"' in content
    assert 'href="/activity.css"' in content
    assert 'data-activity-application-id="800"' in content
    assert "data-day-panel" not in content
    assert response.headers["Cache-Control"] == "private, no-store"


def test_activity_routes_require_configuration_and_get(worker):
    assert asyncio.run(worker.fetch(Request(_ORIGIN + "/activity", method="POST"))).status == 405
    assert _get(worker, "/activity.js")[0].headers["Content-Type"].startswith("text/javascript")
    assert _get(worker, "/activity.css")[0].headers["Content-Type"].startswith("text/css")
    worker.env.DISCORD_CALENDAR_ACTIVITY_ENABLED = "false"
    for path in ("/", "/activity", "/activity.js", "/activity.css"):
        assert _get(worker, path)[0].status == 404


@pytest.mark.parametrize("setting", (
    "DISCORD_APPLICATION_ID", "DISCORD_GUILD_ID", "DISCORD_TOKEN",
    "NOTION_TOKEN", "NOTION_EVENT_INTERNAL_ID",
))
def test_activity_data_route_requires_configuration_setting(worker, setting):
    setattr(worker.env, setting, "")
    assert _get(worker, f"/activity?instance_id={_INSTANCE}")[0].status == 404


def test_activity_preserves_navigation_on_upstream_failure(worker, monkeypatch):
    async def verify_instance(*args):
        return "201"

    async def read_month(*args):
        raise CalendarReadError("internal_details")

    monkeypatch.setattr(activity, "verified_activity_channel", verify_instance)
    monkeypatch.setattr(activity, "read_internal_month", read_month)
    response, content = _get(worker, f"/activity?instance_id={_INSTANCE}&year=2026&month=12")

    assert response.status == 503 and "取得できませんでした" in content and "更新" in content
    assert "internal_details" not in content
