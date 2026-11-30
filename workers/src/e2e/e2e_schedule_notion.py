"""日程変更E2Eの実Notion資源を、run所有ページの配下に隔離する。"""

import re
from collections.abc import Awaitable, Callable

from e2e.e2e_notion_probe import (
    _EVENT_SCHEMA, _canonical_id, _env_text, _notion_request,
    _page_database_id, _property_text, _run_marker, _schema_matches, _title,
)
from google_schedule_update import ScheduleValueError, requested_schedule
from notion_schedule_store import NotionScheduleError, schedule_confirmed_date


_TITLE = "イベント名"
_DEFAULT_DATE_PROPERTY = "日時"


def _root_database(env, run_id: str) -> tuple[str, str]:
    database_id = _canonical_id(_env_text(env, "NOTION_EVENT_INTERNAL_ID"))
    if (not database_id or database_id == _canonical_id(_env_text(env, "NOTION_QA_ID"))
            or not re.fullmatch(r"E2E-\d{8}T\d{6}Z-[0-9a-f]{8}", run_id)):
        raise RuntimeError("schedule_notion_invalid_scope")
    return database_id, f"日程変更E2E {_run_marker(run_id)}"


def _fixture_database(env, database_id: str) -> str:
    database_id = _canonical_id(database_id)
    if not database_id or database_id in (
        _canonical_id(_env_text(env, "NOTION_EVENT_INTERNAL_ID")), _canonical_id(_env_text(env, "NOTION_QA_ID")),
    ):
        raise RuntimeError("schedule_notion_fixture_scope_invalid")
    return database_id


async def _read_or_write(env, method: str, path: str, error: str, payload: dict | None = None) -> dict:
    status, body, _ = await _notion_request(env, method, path, payload)
    if not (200 <= status < 300) or not isinstance(body, dict):
        raise RuntimeError(error)
    return body


def _page_in_database(page: dict, database_id: str) -> bool:
    parent = page.get("parent")
    return (isinstance(parent, dict) and parent.get("type") == "database_id"
            and _canonical_id(_page_database_id(page)) == database_id)


def _anchor_owned(page: dict, database_id: str, title: str) -> bool:
    return (page.get("object") == "page" and bool(_canonical_id(page.get("id")))
            and _page_in_database(page, database_id)
            and _property_text(page, _TITLE, "title") == title)


async def _find_anchor(env, database_id: str, title: str) -> dict | None:
    result = await _read_or_write(
        env, "POST", f"/databases/{database_id}/query", "schedule_notion_anchor_lookup_failed",
        {"page_size": 2, "filter": {"property": _TITLE, "title": {"equals": title}}},
    )
    pages = result.get("results")
    if not isinstance(pages, list) or result.get("has_more") is not False or len(pages) > 1:
        raise RuntimeError("schedule_notion_anchor_ambiguous")
    if not pages:
        return None
    page = pages[0]
    if not isinstance(page, dict) or not _anchor_owned(page, database_id, title):
        raise RuntimeError("schedule_notion_anchor_owner_mismatch")
    return page


def _database_owned(database: dict, anchor_id: str) -> bool:
    parent = database.get("parent")
    return (database.get("object") == "database" and bool(_canonical_id(database.get("id")))
            and isinstance(parent, dict) and parent.get("type") == "page_id"
            and _canonical_id(parent.get("page_id")) == anchor_id)


async def _prepare_database(env, anchor_id: str, title: str) -> str:
    schema = dict(_EVENT_SCHEMA)
    date_property = _env_text(env, "NOTION_PROP_DATE") or _DEFAULT_DATE_PROPERTY
    schema[date_property] = schema.pop(_DEFAULT_DATE_PROPERTY)
    created = await _read_or_write(env, "POST", "/databases", "schedule_notion_schema_create_failed", {
        "parent": {"type": "page_id", "page_id": anchor_id},
        "title": _title(title)["title"],
        "properties": {name: {kind: {}} for name, kind in schema.items()},
    })
    if not _database_owned(created, anchor_id):
        raise RuntimeError("schedule_notion_database_owner_mismatch")
    database_id = _canonical_id(created["id"])
    database = await _read_or_write(
        env, "GET", f"/databases/{database_id}", "schedule_notion_legacy_schema_read_failed",
    )
    if (_canonical_id(database.get("id")) != database_id or not _database_owned(database, anchor_id)
            or not _schema_matches(database, schema)):
        raise RuntimeError("schedule_notion_legacy_schema_mismatch")
    result = await _read_or_write(
        env, "POST", f"/databases/{database_id}/query", "schedule_notion_legacy_query_failed", {"page_size": 1},
    )
    if result.get("results") != [] or result.get("has_more") is not False:
        raise RuntimeError("schedule_notion_database_not_empty")
    return database_id


async def prepare_notion(env, run_id: str, save_anchor: Callable[[str], Awaitable[None]]) -> tuple[str, str]:
    """所有アンカーを記録した後、内部用DBと公開用DBを作る。"""
    root_database, title = _root_database(env, run_id)
    if await _find_anchor(env, root_database, title) is not None:
        raise RuntimeError("schedule_notion_anchor_exists")
    page = await _read_or_write(
        env, "POST", "/pages", "schedule_notion_anchor_create_failed",
        {"parent": {"database_id": root_database}, "properties": {_TITLE: _title(title)}},
    )
    if not _anchor_owned(page, root_database, title):
        raise RuntimeError("schedule_notion_anchor_owner_mismatch")
    anchor_id = _canonical_id(page["id"])
    try:
        await save_anchor(anchor_id)
    except Exception:
        raise RuntimeError("schedule_notion_anchor_record_failed") from None
    internal_db = await _prepare_database(env, anchor_id, f"{title} 内部")
    public_db = await _prepare_database(env, anchor_id, f"{title} 外部公開")
    if internal_db == public_db or root_database in (internal_db, public_db):
        raise RuntimeError("schedule_notion_database_id_collision")
    return internal_db, public_db


async def _read_notion_page(env, page_id: str) -> dict | None:
    page_id = _canonical_id(page_id)
    if not page_id:
        raise RuntimeError("schedule_notion_page_id_invalid")
    status, page, _ = await _notion_request(env, "GET", f"/pages/{page_id}")
    if status == 404:
        return None
    if (not (200 <= status < 300) or not isinstance(page, dict) or page.get("object") != "page"
            or _canonical_id(page.get("id")) != page_id):
        raise RuntimeError("schedule_notion_page_read_failed")
    return page


async def cleanup_notion(env, run_id: str, anchor_id: str | None) -> None:
    root_database, title = _root_database(env, run_id)
    page = await _read_notion_page(env, anchor_id) if anchor_id is not None else None
    if page is None:
        # 作成応答を失った場合も、親DB内の完全一致する名前で探す。
        page = await _find_anchor(env, root_database, title)
        if page is None:
            return
    if (not _anchor_owned(page, root_database, title)
            or (anchor_id is not None and _canonical_id(page.get("id")) != _canonical_id(anchor_id))):
        raise RuntimeError("schedule_notion_anchor_owner_mismatch")
    if page.get("archived") is True or page.get("in_trash") is True:
        return
    owned_id = _canonical_id(page["id"])
    archived = await _read_or_write(
        env, "PATCH", f"/pages/{owned_id}", "schedule_notion_anchor_archive_failed", {"archived": True},
    )
    if (_canonical_id(archived.get("id")) != owned_id
            or not _anchor_owned(archived, root_database, title)
            or not (archived.get("archived") is True or archived.get("in_trash") is True)):
        raise RuntimeError("schedule_notion_anchor_archive_unconfirmed")


async def edit_notion_schedule(env, internal_db: str, page_id: str, start: str, end: str | None) -> None:
    """今回の内部DBに属する予定の日時だけを編集する。"""
    target_db = _fixture_database(env, internal_db)
    page_id = _canonical_id(page_id)
    existing = await _read_notion_page(env, page_id)
    if (existing is None or not _page_in_database(existing, target_db)
            or existing.get("archived") or existing.get("in_trash")):
        raise RuntimeError("schedule_notion_edit_scope_invalid")
    date_property = _env_text(env, "NOTION_PROP_DATE") or _DEFAULT_DATE_PROPERTY
    date = {"start": start, "end": end}
    try:
        desired = requested_schedule(date, end_exclusive=True)
    except ScheduleValueError:
        raise RuntimeError("schedule_notion_edit_date_invalid") from None
    updated = await _read_or_write(
        env, "PATCH", f"/pages/{page_id}", "schedule_notion_edit_write_failed",
        {"properties": {date_property: {"date": date}}},
    )
    try:
        confirmed = (updated.get("object") == "page" and _canonical_id(updated.get("id")) == page_id
                     and _page_in_database(updated, target_db)
                     and requested_schedule(schedule_confirmed_date(env, updated), end_exclusive=True) == desired)
    except (NotionScheduleError, ScheduleValueError):
        confirmed = False
    if not confirmed:
        raise RuntimeError("schedule_notion_edit_write_unconfirmed")


async def public_event_ids(env, external_db: str) -> set[str]:
    """公開用フィクスチャDBから同期済みのGoogle予定IDをすべて読み戻す。"""
    database_id = _fixture_database(env, external_db)
    ids: set[str] = set()
    cursors: set[str] = set()
    query: dict = {"page_size": 100}
    while True:
        result = await _read_or_write(
            env, "POST", f"/databases/{database_id}/query", "schedule_notion_public_query_failed", query,
        )
        pages = result.get("results")
        has_more = result.get("has_more")
        if not isinstance(pages, list) or type(has_more) is not bool:
            raise RuntimeError("schedule_notion_public_query_invalid")
        for page in pages:
            if (not isinstance(page, dict) or page.get("object") != "page"
                    or not _page_in_database(page, database_id)):
                raise RuntimeError("schedule_notion_public_row_invalid")
            event_id = _property_text(page, "GoogleイベントID", "rich_text")
            if not event_id or event_id in ids:
                raise RuntimeError("schedule_notion_public_event_id_invalid")
            ids.add(event_id)
        if not has_more:
            return ids
        cursor = result.get("next_cursor")
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise RuntimeError("schedule_notion_public_cursor_invalid")
        cursors.add(cursor)
        query["start_cursor"] = cursor
