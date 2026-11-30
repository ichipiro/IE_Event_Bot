"""内部Notion DBの日程変更申請だけを読み書きする。"""

import json
from typing import Any
from urllib.parse import quote

from workers import fetch as _runtime_fetch


REQUEST_DATE = "変更後の日時"
REQUEST_STATUS = "反映状態"
PENDING = "反映待ち"
IN_PROGRESS = "反映中"
DONE = "反映済み"
CONFLICT = "競合"
FAILED = "失敗"

_STATUSES = (PENDING, IN_PROGRESS, DONE, CONFLICT, FAILED)
_NOTION_API = "https://api.notion.com/v1"
_NOTION_PAGE_LIMIT = 100


class NotionScheduleError(RuntimeError):
    """応答本文や認証情報を含めない日程変更申請のアクセスエラー。"""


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


def schedule_request_key(page_id: str) -> str:
    return "sync:notion_schedule_request:" + _canonical_id(page_id)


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


async def list_schedule_requests(env, limit: int) -> list[dict]:
    """内部DBの未完了申請を、単一ページで上限件数まで取得する。"""
    database_id, _ = _configuration(env)
    if type(limit) is not int or limit < 1:
        raise NotionScheduleError("notion_schedule_limit_invalid")
    page_size = min(limit, _NOTION_PAGE_LIMIT)
    data = await _request(env, "POST", f"/databases/{quote(database_id, safe='')}/query", {
        "filter": {"or": [
            {"property": REQUEST_STATUS, "status": {"equals": PENDING}},
            {"property": REQUEST_STATUS, "status": {"equals": IN_PROGRESS}},
        ]},
        "page_size": page_size,
    })
    if (not isinstance(data, dict) or not isinstance(data.get("results"), list)
            or type(data.get("has_more", False)) is not bool):
        raise NotionScheduleError("notion_schedule_response_invalid")
    pages = []
    for page in data["results"]:
        _validate_page(env, page)
        if (not page.get("archived") and not page.get("in_trash")
                and schedule_request_status(page) in (PENDING, IN_PROGRESS)):
            pages.append(page)
    return pages[:page_size]


async def read_schedule_request(env, page_id: str) -> dict | None:
    """内部DB所属を再確認し、既に退役したアーカイブ済みページも返す。"""
    page_id = _page_id(page_id)
    page = await _request(env, "GET", f"/pages/{quote(page_id, safe='')}", allow_missing=True)
    if page is None:
        return None
    _validate_page(env, page, expected_id=page_id)
    return page


async def set_schedule_request_status(env, page_id: str, status: str) -> None:
    """list/readで内部DB所属を照合済みのページの反映状態だけを更新する。"""
    page_id = _page_id(page_id)
    if status not in _STATUSES:
        raise NotionScheduleError("notion_schedule_status_invalid")
    page = await _request(env, "PATCH", f"/pages/{quote(page_id, safe='')}", {
        "properties": {REQUEST_STATUS: {"status": {"name": status}}},
    })
    _validate_page(env, page, expected_id=page_id)


def _property(page: dict, name: str, expected_type: str) -> dict:
    properties = page.get("properties")
    if not isinstance(properties, dict):
        raise NotionScheduleError("notion_schedule_property_invalid")
    value = properties.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict) or value.get("type", expected_type) != expected_type:
        raise NotionScheduleError("notion_schedule_property_invalid")
    return value


def _date_property(page: dict, name: str) -> dict | None:
    value = _property(page, name, "date").get("date")
    if value is None:
        return None
    if (not isinstance(value, dict) or not isinstance(value.get("start"), str) or not value["start"]
            or (value.get("end") is not None and not isinstance(value["end"], str))
            or (value.get("time_zone") is not None and not isinstance(value["time_zone"], str))):
        raise NotionScheduleError("notion_schedule_property_invalid")
    return dict(value)


def schedule_request_date(page: dict) -> dict | None:
    return _date_property(page, REQUEST_DATE)


def schedule_request_status(page: dict) -> str:
    value = _property(page, REQUEST_STATUS, "status").get("status")
    if value is None:
        return ""
    if not isinstance(value, dict) or not isinstance(value.get("name"), str):
        raise NotionScheduleError("notion_schedule_property_invalid")
    return value["name"]


def schedule_confirmed_date(env, page: dict) -> dict | None:
    return _date_property(page, _env_text(env, "NOTION_PROP_DATE") or "日時")
