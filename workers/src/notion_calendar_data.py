"""Notion のイベントデータベースからカレンダーに表示する予定を取得する。"""

import json
import re
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from zoneinfo import ZoneInfoNotFoundError

from workers import fetch

from discord_calendar_data import CalendarEvent, CalendarReadError, _display_order, _event_time, _month_bounds, _month_days
from discord_notion_sync import _discord_event_url
from event_names import is_regular_meeting
from google_apply_sync import _env_text, _notion_headers, _prop


_NOTION_ID = re.compile(r"(?:[a-f0-9]{32}|[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12})", re.IGNORECASE)
_DISCORD_ID = re.compile(r"[0-9]{1,20}")


def _notion_id(value: object) -> str:
    if isinstance(value, str) and _NOTION_ID.fullmatch(value):
        return value.replace("-", "").lower()
    return ""


def _discord_database_id(env) -> str:
    configured = _env_text(env, "NOTION_DISCORD_CALENDAR_ID", "")
    internal_id = _notion_id(_env_text(env, "NOTION_EVENT_INTERNAL_ID", ""))
    if not configured:
        return internal_id
    database_id = _notion_id(configured)
    if database_id in (internal_id, _notion_id(_env_text(env, "NOTION_EVENT_ID", ""))):
        return ""
    return database_id


def _public_database_id(env) -> str:
    database_id = _notion_id(_env_text(env, "NOTION_EVENT_ID", ""))
    if database_id in (
        _notion_id(_env_text(env, "NOTION_EVENT_INTERNAL_ID", "")),
        _notion_id(_env_text(env, "NOTION_DISCORD_CALENDAR_ID", "")),
    ):
        return ""
    return database_id


def public_calendar_configured(env) -> bool:
    return bool(_public_database_id(env) and _env_text(env, "NOTION_TOKEN", ""))


def internal_calendar_configured(env) -> bool:
    return bool(_discord_database_id(env) and _env_text(env, "NOTION_TOKEN", ""))


async def _database_pages(env, database_id: str) -> AsyncIterator[dict]:
    url = f"https://api.notion.com/v1/databases/{database_id}/query"
    headers = _notion_headers(env)
    query: dict[str, int | str] = {"page_size": 100}
    cursors: set[str] = set()
    while True:
        try:
            response = await fetch(url, method="POST", headers=headers, body=json.dumps(query), redirect="manual")
            if int(response.status) != 200:
                raise CalendarReadError("notion_calendar_api_failed")
            payload = json.loads(await response.text())
        except CalendarReadError:
            raise
        except Exception:
            raise CalendarReadError("notion_calendar_response_invalid") from None
        if (not isinstance(payload, dict) or not isinstance(payload.get("results"), list)
                or type(payload.get("has_more")) is not bool):
            raise CalendarReadError("notion_calendar_response_invalid")
        for page in payload["results"]:
            if not isinstance(page, dict):
                raise CalendarReadError("notion_calendar_response_invalid")
            yield page
        if not payload["has_more"]:
            return
        cursor = payload.get("next_cursor")
        if not isinstance(cursor, str) or not cursor.strip() or cursor in cursors:
            raise CalendarReadError("notion_calendar_pagination_invalid")
        cursors.add(cursor)
        query["start_cursor"] = cursor


def _property(properties: dict, name: str, kind: str):
    value = properties.get(name)
    if isinstance(value, dict) and value.get("type", kind) == kind:
        return value.get(kind)
    return None


def _text_property(properties: dict, name: str, kind: str) -> str:
    parts = _property(properties, name, kind)
    if not isinstance(parts, list):
        return ""
    texts = []
    for part in parts:
        if not isinstance(part, dict):
            return ""
        # メンションの表示名には連携先の権限で解決したユーザー名や別ページ名が含まれる。
        if part.get("type") == "mention":
            continue
        text = part.get("plain_text")
        if not isinstance(text, str):
            return ""
        texts.append(text)
    return "".join(texts).strip()


def _event_link(env, properties: dict) -> str | None:
    event_id = _text_property(properties, _prop(env, "NOTION_PROP_MESSAGE_ID", "メッセージID"), "rich_text")
    guild_id = _env_text(env, "DISCORD_GUILD_ID", "")
    if _DISCORD_ID.fullmatch(event_id) and _DISCORD_ID.fullmatch(guild_id):
        return _discord_event_url(env, event_id)
    return None


def _notion_event(env, database_id: str, page: dict, *, public: bool) -> CalendarEvent | None:
    parent = page.get("parent")
    page_id = _notion_id(page.get("id"))
    if (page.get("object") != "page" or not page_id or not isinstance(parent, dict)
            or parent.get("type") != "database_id" or _notion_id(parent.get("database_id")) != database_id
            or page.get("archived", False) is not False or page.get("in_trash", False) is not False):
        return None
    properties = page.get("properties")
    if not isinstance(properties, dict):
        return None
    title = _text_property(properties, _prop(env, "NOTION_PROP_TITLE", "イベント名"), "title")
    when = _property(properties, _prop(env, "NOTION_PROP_DATE", "日時"), "date")
    if not title or (public and is_regular_meeting(title)) or not isinstance(when, dict):
        return None

    zone = when.get("time_zone")
    start = _event_time(when.get("start"), zone)
    raw_end = when.get("end")
    end = _event_time(raw_end, zone) if raw_end is not None else start
    if not isinstance(start, datetime) and not isinstance(end, datetime):
        # Google から同期した終日は排他的終了日で保存する。Notion で入力した範囲は最終日を含む。
        google_id = _text_property(properties, _prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID"), "rich_text")
        if raw_end is None or not google_id:
            end += timedelta(days=1)
    location = _text_property(properties, _prop(env, "NOTION_PROP_LOCATION", "場所"), "rich_text")
    event_link = None if public else _event_link(env, properties)
    return CalendarEvent(page_id, title, start, end, location, event_link)


async def _read_notion_month(env, database_id: str, year: int, month: int, *, public: bool) -> dict[int, list[CalendarEvent]]:
    first, following = _month_bounds(year, month)
    if not database_id or not _env_text(env, "NOTION_TOKEN", ""):
        raise CalendarReadError("notion_calendar_config_missing")

    result: dict[int, list[CalendarEvent]] = {}
    seen: set[str] = set()
    async for page in _database_pages(env, database_id):
        try:
            event = _notion_event(env, database_id, page, public=public)
            if event is None or event.id in seen:
                continue
            days = _month_days(first, following, event.start, event.end)
        except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError):
            # 入力途中の行を除き、日時が確定している予定を表示する。
            continue
        seen.add(event.id)
        for day in days:
            result.setdefault(day, []).append(event)
    return {day: sorted(events, key=_display_order) for day, events in sorted(result.items())}


async def read_public_month(env, year: int, month: int) -> dict[int, list[CalendarEvent]]:
    return await _read_notion_month(env, _public_database_id(env), year, month, public=True)


async def read_internal_month(env, year: int, month: int) -> dict[int, list[CalendarEvent]]:
    return await _read_notion_month(env, _discord_database_id(env), year, month, public=False)
