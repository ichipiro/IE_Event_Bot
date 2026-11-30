"""外部公開カレンダーを通常の HTTP 入口から検証する。"""

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

import discord_calendar_web as web
from discord_calendar_data import CalendarEvent, CalendarReadError
from entry import Default
from tests.fakes import Request


_ORIGIN = "https://calendar.example.test"


@pytest.fixture
def worker():
    instance = Default()
    instance.env = SimpleNamespace(
        DISCORD_CALENDAR_ORIGIN=_ORIGIN, NOTION_TOKEN="test-notion-token",
        NOTION_EVENT_ID="a" * 32, NOTION_EVENT_INTERNAL_ID="b" * 32,
    )
    return instance


@pytest.mark.parametrize(("url", "method", "status"), [
    ("https://other.example.test/calendar", "GET", 404),
    (_ORIGIN + "/calendar", "POST", 405),
    (_ORIGIN + "/calendar?year=2026&month=2&day=29", "GET", 400),
    (_ORIGIN + "/calendar?month=1&month=2", "GET", 400),
    (_ORIGIN + "/calendar?include_meetings=true", "GET", 400),
])
def test_calendar_accepts_only_the_configured_read_only_route(worker, url, method, status):
    response = asyncio.run(worker.fetch(Request(url, method=method)))
    assert response.status == status
    if status != 404 or url.endswith("/calendar"):
        assert response.headers["Cache-Control"] == "private, no-store"
        assert response.headers["Referrer-Policy"] == "no-referrer"


@pytest.mark.parametrize("external_db", ("", "b" * 32))
def test_calendar_unavailable_without_separate_public_database(worker, external_db):
    worker.env.NOTION_EVENT_ID = external_db
    response = asyncio.run(worker.fetch(Request(_ORIGIN + "/calendar")))
    assert response.status == 404
    assert web.calendar_web_url(worker.env, 2026, 12, None) is None


def test_calendar_renders_selected_date_without_login(worker, monkeypatch):
    async def read_public_month(env, year, month):
        assert env is worker.env and (year, month) == (2026, 12)
        return {18: [CalendarEvent(
            "fixture", "公開予定 <span>", date(2026, 12, 18), date(2026, 12, 19), "公開会議室",
            "https://discord.com/events/100/800",
        )]}

    monkeypatch.setattr(web, "read_public_month", read_public_month)
    response = asyncio.run(worker.fetch(Request(_ORIGIN + "/calendar?year=2026&month=12&day=18")))
    content = asyncio.run(response.text())
    assert response.status == 200
    assert "2026年12月" in content and "公開予定 &lt;span&gt;" in content
    assert "公開会議室" in content
    assert '<section data-day-panel="18">' in content
    assert "discord.com" not in content and "日本時間" not in content
    assert "Set-Cookie" not in response.headers and "Location" not in response.headers
    assert "script-src 'nonce-" in response.headers["Content-Security-Policy"]


def test_calendar_read_failure_shows_retry(worker, monkeypatch):
    async def unavailable(*args):
        raise CalendarReadError("upstream_unavailable")

    monkeypatch.setattr(web, "read_public_month", unavailable)
    response = asyncio.run(worker.fetch(Request(_ORIGIN + "/calendar")))
    body = asyncio.run(response.text())
    assert response.status == 503 and "取得できませんでした" in body and "更新" in body
    assert "upstream_unavailable" not in body
