"""内部Notion DBから日時を読み、Google同期済みの基準を保持する。"""

import json
from typing import Any
from urllib.parse import quote

from google_schedule_update import ScheduleValueError, google_schedule
from workers import fetch as _runtime_fetch


_NOTION_API = "https://api.notion.com/v1"
_NOTION_PAGE_LIMIT = 100


class NotionScheduleError(RuntimeError):
    """応答本文や認証情報を含めないNotion日時のアクセスエラー。"""


async def fetch(url: str, options: dict[str, Any] | None = None) -> Any:
    opts = options or {}
    try:
        return await _runtime_fetch(
            url, method=opts.get("method"), headers=opts.get("headers"), body=opts.get("body"),
        )
    except TypeError:
        return await _runtime_fetch(url, opts)


def _env_text(env, key: str) -> str:
    return str(getattr(env, key, "") or "").strip()


def _canonical_id(value: str) -> str:
    return value.replace("-", "").lower()


def schedule_baseline_key(page_id: str) -> str:
    return "sync:notion_schedule_baseline:" + _canonical_id(page_id)


def schedule_notice_key(page_id: str) -> str:
    return "sync:notion_schedule_notice:" + _canonical_id(page_id)


async def read_schedule_baseline(env, state, page_id: str, event_id: str) -> dict | None:
    calendar_id = _env_text(env, "GOOGLE_CALENDAR_ID")
    if not calendar_id:
        return None
    saved = await state.get_json(schedule_baseline_key(page_id))
    if (not isinstance(saved, dict) or saved.get("calendar_id") != calendar_id
            or saved.get("event_id") != event_id):
        return None
    schedule = saved.get("schedule")
    if not isinstance(schedule, dict):
        return None
    try:
        return google_schedule(schedule)
    except ScheduleValueError:
        return None


async def save_schedule_baseline(env, state, page_id: str, event_id: str, schedule: dict) -> None:
    calendar_id = _env_text(env, "GOOGLE_CALENDAR_ID")
    if calendar_id:
        await state.put_json_if_changed(schedule_baseline_key(page_id), {
            "calendar_id": calendar_id,
            "event_id": event_id,
            "schedule": google_schedule(schedule),
        })


def _configuration(env) -> tuple[str, str]:
    database_id = _env_text(env, "NOTION_EVENT_INTERNAL_ID")
    token = _env_text(env, "NOTION_TOKEN")
    if not database_id or not token:
        raise NotionScheduleError("notion_schedule_missing_configuration")
    return database_id, token


def _page_id(page_id: str) -> str:
    if not isinstance(page_id, str) or not page_id.strip():
        raise NotionScheduleError("notion_schedule_page_id_invalid")
    return page_id.strip()


async def _request(env, method: str, path: str, payload=None, *, allow_missing: bool = False):
    _, token = _configuration(env)
    options = {
        "method": method,
        "headers": {
            "Authorization": f"Bearer {token}",
            "Notion-Version": "2022-06-28",
            "Content-Type": "application/json",
        },
    }
    if payload is not None:
        options["body"] = json.dumps(payload, ensure_ascii=False)
    try:
        response = await fetch(f"{_NOTION_API}{path}", options)
        status = int(response.status)
        if allow_missing and status == 404:
            return None
        if status != 200:
            raise NotionScheduleError("notion_schedule_http_failed")
        text = await response.text()
    except NotionScheduleError:
        raise
    except Exception:
        raise NotionScheduleError("notion_schedule_transport_failed") from None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        raise NotionScheduleError("notion_schedule_response_invalid") from None
    if not isinstance(data, dict):
        raise NotionScheduleError("notion_schedule_response_invalid")
    return data


def _validate_page(env, page, *, expected_id: str | None = None) -> None:
    if (not isinstance(page, dict) or not isinstance(page.get("id"), str) or not page["id"].strip()
            or not isinstance(page.get("properties"), dict) or not isinstance(page.get("parent"), dict)
            or page.get("object", "page") != "page"
            or type(page.get("archived", False)) is not bool
            or type(page.get("in_trash", False)) is not bool):
        raise NotionScheduleError("notion_schedule_page_invalid")
    parent = page["parent"]
    parent_id = parent.get("database_id")
    database_id = _env_text(env, "NOTION_EVENT_INTERNAL_ID")
    if (not isinstance(parent_id, str) or not database_id
            or parent.get("type", "database_id") != "database_id"
            or _canonical_id(parent_id) != _canonical_id(database_id)):
        raise NotionScheduleError("notion_schedule_scope_invalid")
    if expected_id is not None and _canonical_id(page["id"]) != _canonical_id(expected_id):
        raise NotionScheduleError("notion_schedule_page_invalid")


async def list_schedule_pages(
    env, limit: int, cursor: str | None = None, *, recent: bool = False,
) -> tuple[list[dict], str | None]:
    """内部DBの最近の編集、または順序が安定する作成順の1ページを取得する。"""
    database_id, _ = _configuration(env)
    if type(limit) is not int or limit < 1:
        raise NotionScheduleError("notion_schedule_limit_invalid")
    page_size = min(limit, _NOTION_PAGE_LIMIT)
    ordering = {"timestamp": "last_edited_time", "direction": "descending"} if recent else {
        "timestamp": "created_time", "direction": "ascending",
    }
    payload: dict[str, Any] = {"sorts": [ordering], "page_size": page_size}
    if cursor is not None:
        if not isinstance(cursor, str) or not cursor.strip():
            raise NotionScheduleError("notion_schedule_cursor_invalid")
        payload["start_cursor"] = cursor
    data = await _request(env, "POST", f"/databases/{quote(database_id, safe='')}/query", payload)
    if data is None:
        raise NotionScheduleError("notion_schedule_response_invalid")
    results, has_more, next_cursor = data.get("results"), data.get("has_more"), data.get("next_cursor")
    if not isinstance(results, list) or len(results) > page_size or type(has_more) is not bool:
        raise NotionScheduleError("notion_schedule_response_invalid")
    if has_more:
        if not isinstance(next_cursor, str) or not next_cursor.strip() or next_cursor == cursor:
            raise NotionScheduleError("notion_schedule_response_invalid")
    elif next_cursor is not None:
        raise NotionScheduleError("notion_schedule_response_invalid")

    pages = []
    for page in results:
        _validate_page(env, page)
        if not page.get("archived") and not page.get("in_trash"):
            pages.append(page)
    return pages, next_cursor


async def read_schedule_page(env, page_id: str) -> dict | None:
    """内部DB所属を再確認し、既に退役したアーカイブ済みページも返す。"""
    page_id = _page_id(page_id)
    page = await _request(env, "GET", f"/pages/{quote(page_id, safe='')}", allow_missing=True)
    if page is None:
        return None
    _validate_page(env, page, expected_id=page_id)
    return page


def schedule_confirmed_date(env, page: dict) -> dict | None:
    name = _env_text(env, "NOTION_PROP_DATE") or "日時"
    properties = page.get("properties")
    if not isinstance(properties, dict):
        raise NotionScheduleError("notion_schedule_property_invalid")
    prop = properties.get(name)
    if prop is None:
        return None
    if not isinstance(prop, dict) or prop.get("type", "date") != "date":
        raise NotionScheduleError("notion_schedule_property_invalid")
    value = prop.get("date")
    if value is None:
        return None
    if (not isinstance(value, dict) or not isinstance(value.get("start"), str) or not value["start"]
            or (value.get("end") is not None and not isinstance(value["end"], str))
            or (value.get("time_zone") is not None and not isinstance(value["time_zone"], str))):
        raise NotionScheduleError("notion_schedule_property_invalid")
    return dict(value)
