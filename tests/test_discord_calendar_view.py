"""Discord カレンダーの表示とコンポーネントの境界を確認する。"""

from datetime import date, datetime, timedelta, timezone

import pytest

from discord_calendar_data import MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR, CalendarEvent
from discord_calendar_view import render_calendar, render_calendar_error


_USER_ID = "123456789012345678"


def _event(start, end, *, title="会議", location="", discord_url=None):
    return CalendarEvent(id="gcal-event", title=title, start=start, end=end,
                         location=location, discord_url=discord_url)


def _components(payload):
    return [part for row in payload["components"] for part in row["components"]]


def _control(payload, name):
    return next(part for part in _components(payload) if part["custom_id"].endswith(f":{name}"))


def test_calendar_grid_marks_today_and_counts_on_a_leap_day():
    today = date(2024, 2, 29)
    all_day = _event(today, today + timedelta(days=1))
    payload = render_calendar(2024, 2, {29: [all_day, all_day]}, today=today, user_id=_USER_ID)

    embed = payload["embeds"][0]
    assert embed["title"] == "2024年2月"
    assert "日本時間" not in embed["description"]
    grid = embed["description"].splitlines()
    assert grid[1].split() == list("日月火水木金土")
    assert not grid[2][:16].strip()
    assert grid[2][16:].split() == ["1", "2", "3"]
    assert grid[6][16:20].strip() == "*29"
    assert not grid[7][:16].strip() and grid[7][16:20].strip() == "2"
    assert _control(payload, "pick1")["options"] == [
        {"label": "2/29（木）・2件", "value": "29", "default": False}
    ]


def test_a_busy_month_uses_two_selects_and_unique_control_ids():
    today = date(2026, 3, 15)
    days = {day: [_event(date(2026, 3, day), date(2026, 3, day) + timedelta(days=1))] for day in range(1, 32)}
    payload = render_calendar(2026, 3, days, today=today, user_id=_USER_ID)
    controls = _components(payload)
    ids = [control["custom_id"] for control in controls]

    assert len(ids) == len(set(ids))
    assert all(len(custom_id) <= 100 for custom_id in ids)
    assert len(payload["components"]) == 3
    assert _control(payload, "today")["custom_id"] == f"iecal:show:2026-03:{_USER_ID}:0:0:today"
    assert _control(payload, "refresh")["custom_id"] == f"iecal:show:2026-03:{_USER_ID}:0:0:refresh"
    assert [choice["value"] for choice in _control(payload, "pick1")["options"]] == [
        str(day) for day in range(1, 16)
    ]
    assert [choice["value"] for choice in _control(payload, "pick2")["options"]] == [
        str(day) for day in range(16, 32)
    ]


def test_date_detail_shows_japan_times_and_treats_external_text_as_literal():
    today = date(2026, 3, 1)
    overnight = _event(
        datetime(2026, 3, 1, 14, 45, tzinfo=timezone.utc),
        datetime(2026, 3, 1, 16, 10, tzinfo=timezone.utc),
        title="` **告知** @everyone\n<#135>",
        location="(リンク) https://other.example.test",
        discord_url="https://discord.com/events/12/34",
    )
    all_day = _event(today, date(2026, 3, 3), title="学内行事", discord_url="https://other.example.test")
    payload = render_calendar(2026, 3, {1: [overnight, all_day]}, today=today, user_id=_USER_ID, selected_day=1)

    description = payload["embeds"][0]["description"]
    assert description.index("**終日**") < description.index("**時刻付き**")
    assert "3/1〜3/2 `学内行事`" in description
    assert "3/1 23:45〜3/2 01:10 `｀ **告知** ＠everyone ＜#135＞`" in description
    assert "場所 `(リンク) https://other.example.test`" in description
    assert "[Discord イベント](https://discord.com/events/12/34)" in description
    assert "[Discord イベント](https://other.example.test)" not in description
    assert payload["allowed_mentions"] == {"parse": []}
    assert _control(payload, "pick1")["options"][0]["default"] is True


def test_details_pagination_clamps_stale_page_and_keeps_message_under_limit():
    today = date(2026, 3, 2)
    events = [
        _event(today, today + timedelta(days=1), title=f"予定 {index} " + "🎼" * 180, location="🎼" * 150)
        for index in range(15)
    ]
    payload = render_calendar(2026, 3, {2: events}, today=today, user_id=_USER_ID,
                              selected_day=2, detail_page=9)

    description = payload["embeds"][0]["description"]
    assert "11〜15件目（全15件）" in description
    assert "予定 10" in description and "予定 9" not in description
    assert "…" in description
    assert len(description.encode("utf-16-le")) // 2 <= 4096
    assert _control(payload, "detail_prev")["custom_id"] == f"iecal:show:2026-03:{_USER_ID}:2:1:detail_prev"
    assert _control(payload, "detail_next")["disabled"]
    assert _control(payload, "refresh")["custom_id"] == f"iecal:show:2026-03:{_USER_ID}:2:2:refresh"


@pytest.mark.parametrize(
    ("year", "month", "blocked", "enabled"),
    [(MIN_CALENDAR_YEAR, 1, "prev", "next"), (MAX_CALENDAR_YEAR, 12, "next", "prev")],
)
def test_calendar_empty_and_error_views_keep_valid_navigation(year, month, blocked, enabled):
    today = date(year, month, 1)
    empty = render_calendar(year, month, {}, today=today, user_id=_USER_ID, selected_day=1)
    error = render_calendar_error(year, month, today=today, user_id=_USER_ID, selected_day=1)

    assert "この月の予定はありません。" in empty["embeds"][0]["description"]
    assert "この日の予定はありません。" in empty["embeds"][0]["description"]
    assert "予定を取得できませんでした" in error["embeds"][0]["description"]
    for payload in (empty, error):
        assert len(payload["components"]) == 1
        assert _control(payload, blocked)["disabled"]
        assert not _control(payload, enabled)["disabled"]
        assert _control(payload, "refresh")["custom_id"] == f"iecal:show:{year:04d}-{month:02d}:{_USER_ID}:1:0:refresh"
