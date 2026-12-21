"""外部Notion専用の掲載期間と、書き込みを伴わない整理候補の確認。"""

from datetime import date, datetime
from zoneinfo import ZoneInfoNotFoundError

from discord_calendar_data import CALENDAR_TIMEZONE, CalendarReadError, _event_time


_CUTOFF_YEARS = ("2025", "2026")


def _cutoff_year(env) -> int | None:
    through = str(getattr(env, "EXTERNAL_EVENT_EXCLUDE_THROUGH_YEAR", "") or "").strip()
    if not through:
        return None
    if through not in _CUTOFF_YEARS:
        raise ValueError("invalid_external_event_cutoff")
    return int(through)


def publication_allowed(env, start: date | None) -> bool:
    """日本時間の開始年が除外対象より後の予定を掲載する。"""
    through = _cutoff_year(env)
    if through is None:
        return True
    if isinstance(start, datetime):
        start = start.astimezone(CALENDAR_TIMEZONE)
    return start is not None and start.year > through


async def preview_external_events(env, year: str) -> tuple[dict, int]:
    from google_apply_sync import _env_text, _prop
    from notion_calendar_data import _database_pages, _notion_id, _property, _public_database_id

    if year not in _CUTOFF_YEARS:
        return {"ok": False, "error": "through_year_required"}, 400
    try:
        cutoff = _cutoff_year(env)
    except ValueError:
        return {"ok": False, "error": "invalid_external_event_cutoff"}, 503
    if cutoff is not None and int(year) > cutoff:
        return {"ok": False, "error": "through_year_exceeds_cutoff"}, 400
    database_id = _public_database_id(env)
    if (not database_id or not _notion_id(_env_text(env, "NOTION_EVENT_INTERNAL_ID"))
            or not _env_text(env, "NOTION_TOKEN")):
        return {"ok": False, "error": "external_database_invalid"}, 503

    date_prop = _prop(env, "NOTION_PROP_DATE", "日時")
    targets, invalid_dates, seen = [], [], set()
    try:
        async for page in _database_pages(env, database_id):
            parent = page.get("parent")
            page_id = _notion_id(page.get("id"))
            if (not page_id or page_id in seen or page.get("object") != "page"
                    or not isinstance(parent, dict) or parent.get("type") != "database_id"
                    or _notion_id(parent.get("database_id")) != database_id):
                return {"ok": False, "error": "external_page_scope_invalid"}, 502
            seen.add(page_id)
            if page.get("archived") or page.get("in_trash"):
                continue
            props = page.get("properties")
            when = _property(props, date_prop, "date") if isinstance(props, dict) else None
            try:
                if not isinstance(when, dict):
                    raise ValueError
                start = _event_time(when.get("start"), when.get("time_zone"))
            except (ValueError, OverflowError, ZoneInfoNotFoundError):
                invalid_dates.append(page_id)
                continue
            if start.year <= int(year):
                targets.append({"page_id": page_id, "start_jst": start.isoformat()})
    except CalendarReadError:
        return {"ok": False, "error": "external_query_failed"}, 502
    return {"ok": True, "preview_only": True, "through_year": int(year), "count": len(targets),
            "targets": targets, "invalid_dates": invalid_dates}, 200
