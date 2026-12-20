"""履歴取り込みで使うイベント名と日本時間の開催日を解決する。"""

from datetime import date, datetime
from zoneinfo import ZoneInfoNotFoundError

from discord_calendar_data import _event_time
from notion_calendar_data import _property, _text_property


def event_match_key(title: str, start: object, time_zone: object = None) -> tuple[str, date] | None:
    name = title.strip()
    if not name:
        return None
    try:
        parsed = _event_time(start, time_zone)
    except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError):
        return None
    return name, parsed.date() if isinstance(parsed, datetime) else parsed


def notion_match_key(properties: dict, title_prop: str, date_prop: str) -> tuple[str, date] | None:
    when = _property(properties, date_prop, "date")
    if not isinstance(when, dict):
        return None
    title = _text_property(properties, title_prop, "title")
    return event_match_key(title, when.get("start"), when.get("time_zone"))
