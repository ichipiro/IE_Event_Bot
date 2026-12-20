"""Notion 内部イベント DB から履歴の照合に必要なページを取得し、復元・登録する。"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from datetime import date
from urllib.parse import urlencode

from workers import fetch

from google_apply_sync import (
    _build_notion_date,
    _env_text,
    _notion_create_event,
    _notion_headers,
    _notion_update_event,
    _prop,
    page_id_to_fill,
)
from notion_calendar_data import _notion_id, _text_property
from tools.history_match import event_match_key, notion_match_key


_WRITE_TIMEOUT_SECONDS = 15


class HistoricalNotionError(RuntimeError):
    """履歴取り込みの Notion 側の照合または操作を完了できなかった。"""


def _is_hidden(page: dict) -> bool:
    return page.get("in_trash") is True or page.get("is_archived") is True


def _check_properties(page: dict) -> None:
    if not isinstance(page.get("properties"), dict):
        raise HistoricalNotionError("historical_notion_page_properties_invalid")


class HistoricalNotion:
    def __init__(self, env):
        self.env = env
        self.database_id = _notion_id(_env_text(env, "NOTION_EVENT_INTERNAL_ID", ""))
        self.source_id = ""
        self.title_prop = _prop(env, "NOTION_PROP_TITLE", "イベント名")
        self.date_prop = _prop(env, "NOTION_PROP_DATE", "日時")
        self.google_prop = _prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID")
        self.page_prop = _prop(env, "NOTION_PROP_PAGE_ID", "ページID")
        fields = ("title", self.date_prop, self.google_prop, self.page_prop)
        self.fields_query = "?" + urlencode({"filter_properties": fields}, doseq=True)

    async def read_pages(self, known_ids: Iterable[str]) -> list[dict]:
        await self._load_source()
        pages = {}
        async for page in self._list_pages(self._query_path(), {"archive_status": "all"}):
            if not self._owns_page(page):
                raise HistoricalNotionError("historical_notion_query_parent_mismatch")
            _check_properties(page)
            pages[_notion_id(page["id"])] = page

        # DB の照会にはゴミ箱内のページが含まれない。Search の索引に加えて既知 ID を直接確認する。
        search_filter = {"property": "object", "value": "page", "in_trash": True}
        async for page in self._list_pages("/search" + self.fields_query, {"filter": search_filter}):
            if self._owns_page(page) and page.get("in_trash") is True:
                _check_properties(page)
                pages.setdefault(_notion_id(page["id"]), page)

        for value in dict.fromkeys(known_ids):
            page_id = _notion_id(value)
            if not page_id or page_id in pages:
                continue
            page = await self._get_page(page_id)
            if page is not None and self._owns_page(page):
                _check_properties(page)
                pages[page_id] = page
        return list(pages.values())

    async def restore(self, page: dict, *, before_write: Callable[[], Awaitable[None]] | None = None) -> None:
        await self._load_source()
        page_id = _notion_id(page.get("id"))
        if not self._owns_page(page) or not _is_hidden(page):
            raise HistoricalNotionError("historical_notion_restore_target_invalid")
        current = await self._get_page(page_id)
        if current is None or not self._owns_page(current):
            raise HistoricalNotionError("historical_notion_restore_target_missing")
        if not _is_hidden(current):
            return
        if current.get("last_edited_time") != page.get("last_edited_time"):
            raise HistoricalNotionError("historical_notion_restore_target_changed")
        _check_properties(current)
        key = notion_match_key(current["properties"], self.title_prop, self.date_prop)
        if (key is None or key != notion_match_key(page["properties"], self.title_prop, self.date_prop)
                or _text_property(current["properties"], self.google_prop, "rich_text")
                != _text_property(page["properties"], self.google_prop, "rich_text")):
            raise HistoricalNotionError("historical_notion_restore_target_changed")
        await self._reject_duplicate(key, except_page=page_id)

        changes = {key: False for key in ("in_trash", "is_archived") if current.get(key) is True}
        if before_write is not None:
            await before_write()
        try:
            restored = await asyncio.wait_for(
                self._request("PATCH", self._page_path(page_id), changes), timeout=_WRITE_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            raise HistoricalNotionError("historical_notion_restore_unverified") from None
        if (restored is None or not self._owns_page(restored) or _is_hidden(restored)
                or any(restored.get(key) is not False for key in changes)
                or _notion_id(restored.get("id")) != page_id):
            raise HistoricalNotionError("historical_notion_restore_unverified")

    async def create(self, event: dict, *, discord_id: str = "",
                     before_write: Callable[[], Awaitable[None]] | None = None) -> None:
        await self._load_source()
        google_id = event.get("id")
        title = str(event.get("summary") or "").strip()
        date_prop = _build_notion_date(event)
        key = event_match_key(title, (date_prop or {}).get("start"), (event.get("start") or {}).get("timeZone"))
        if key is None or not date_prop or not isinstance(google_id, str) or not google_id.strip():
            raise HistoricalNotionError("historical_notion_create_input_invalid")
        await self._reject_duplicate(key)
        if before_write is not None:
            await before_write()
        try:
            page_id = await asyncio.wait_for(
                _notion_create_event(
                    self.env, self.database_id,
                    name=title,
                    content=str(event.get("description") or ""),
                    date_prop=date_prop,
                    creator_id=str((event.get("creator") or {}).get("email") or "unknown"),
                    event_url=event.get("htmlLink"),
                    google_event_id=google_id,
                    message_id=discord_id,
                    location=event.get("location"),
                ),
                timeout=_WRITE_TIMEOUT_SECONDS,
            )
        except Exception:
            raise HistoricalNotionError("historical_notion_create_unverified") from None
        if not _notion_id(page_id):
            raise HistoricalNotionError("historical_notion_create_unverified")
        await self._verify_page(_notion_id(page_id), key, google_id, "create")

    async def _verify_page(self, page_id: str, key: tuple[str, date], google_id: str, operation: str) -> None:
        page = await self._get_page(page_id)
        if page is None or not self._owns_page(page) or _is_hidden(page):
            raise HistoricalNotionError(f"historical_notion_{operation}_unverified")
        _check_properties(page)
        props = page["properties"]
        if (notion_match_key(props, self.title_prop, self.date_prop) != key
                or _notion_id(_text_property(props, self.page_prop, "rich_text")) != page_id
                or _text_property(props, self.google_prop, "rich_text") != google_id):
            raise HistoricalNotionError(f"historical_notion_{operation}_unverified")

    async def repair(self, page: dict, *, before_write: Callable[[], Awaitable[None]] | None = None) -> None:
        """作成後に書き戻せなかった自ページIDだけを補完する。"""
        await self._load_source()
        page_id = _notion_id(page.get("id"))
        _check_properties(page)
        if (not self._owns_page(page) or _is_hidden(page) or not page.get("last_edited_time")
                or not page_id_to_fill(self.env, page)):
            raise HistoricalNotionError("historical_notion_repair_target_invalid")
        key = notion_match_key(page["properties"], self.title_prop, self.date_prop)
        google_id = _text_property(page["properties"], self.google_prop, "rich_text")
        current = await self._get_page(page_id)
        if (not key or not google_id or current is None or not self._owns_page(current) or _is_hidden(current)
                or current.get("last_edited_time") != page.get("last_edited_time")):
            raise HistoricalNotionError("historical_notion_repair_target_changed")
        _check_properties(current)
        props = current["properties"]
        fill_id = page_id_to_fill(self.env, current)
        if (not fill_id or _text_property(props, self.google_prop, "rich_text") != google_id
                or notion_match_key(props, self.title_prop, self.date_prop) != key):
            raise HistoricalNotionError("historical_notion_repair_target_changed")
        await self._reject_duplicate(key, except_page=page_id)
        if before_write is not None:
            await before_write()
        try:
            updated = await asyncio.wait_for(
                _notion_update_event(self.env, page_id, page_uuid=fill_id), timeout=_WRITE_TIMEOUT_SECONDS,
            )
        except Exception:
            raise HistoricalNotionError("historical_notion_repair_unverified") from None
        if not updated:
            raise HistoricalNotionError("historical_notion_repair_unverified")
        await self._verify_page(page_id, key, google_id, "repair")

    async def _load_source(self) -> None:
        if self.source_id:
            return
        public_id = _notion_id(_env_text(self.env, "NOTION_EVENT_ID", ""))
        if (not self.database_id or self.database_id == public_id
                or not _env_text(self.env, "NOTION_TOKEN", "")):
            raise HistoricalNotionError("historical_notion_config_invalid")
        database = await self._request("GET", f"/databases/{self.database_id}")
        if (not database or database.get("object") != "database"
                or _notion_id(database.get("id")) != self.database_id):
            raise HistoricalNotionError("historical_notion_database_invalid")
        sources = database.get("data_sources")
        # 既存設定はDB IDであり、複数データソースがある場合は書き込み先を特定できない。
        if not isinstance(sources, list) or len(sources) != 1 or not isinstance(sources[0], dict):
            raise HistoricalNotionError("historical_notion_source_undetermined")
        source_id = _notion_id(sources[0].get("id"))
        if not source_id:
            raise HistoricalNotionError("historical_notion_source_undetermined")
        self.source_id = source_id

    def _owns_page(self, page: dict) -> bool:
        parent = page.get("parent")
        return (
            page.get("object") == "page"
            and bool(_notion_id(page.get("id")))
            and isinstance(parent, dict)
            and parent.get("type") == "data_source_id"
            and _notion_id(parent.get("database_id")) == self.database_id
            and _notion_id(parent.get("data_source_id")) == self.source_id
        )

    def _query_path(self) -> str:
        return f"/data_sources/{self.source_id}/query" + self.fields_query

    def _page_path(self, page_id: str) -> str:
        return f"/pages/{page_id}" + self.fields_query

    async def _get_page(self, page_id: str) -> dict | None:
        page = await self._request("GET", self._page_path(page_id), allow_missing=True)
        if page is not None and _notion_id(page.get("id")) != page_id:
            raise HistoricalNotionError("historical_notion_page_id_mismatch")
        return page

    async def _reject_duplicate(self, key: tuple[str, date], *, except_page: str = "") -> None:
        query = {
            "archive_status": "active" if except_page else "all",
            "filter": {"property": self.title_prop, "title": {"contains": key[0]}},
        }
        async for page in self._list_pages(self._query_path(), query):
            if not self._owns_page(page):
                raise HistoricalNotionError("historical_notion_query_parent_mismatch")
            _check_properties(page)
            if (_notion_id(page.get("id")) != except_page
                    and notion_match_key(page["properties"], self.title_prop, self.date_prop) == key):
                raise HistoricalNotionError("historical_notion_duplicate_conflict")

    async def _list_pages(self, path: str, payload: dict) -> AsyncIterator[dict]:
        body = {"page_size": 100, **payload}
        cursors = set()
        while True:
            data = await self._request("POST", path, body, read_only=True)
            if (not data or not isinstance(data.get("results"), list)
                    or type(data.get("has_more")) is not bool):
                raise HistoricalNotionError("historical_notion_list_invalid")
            status = data.get("request_status") or {}
            if not isinstance(status, dict) or status.get("type") == "incomplete":
                raise HistoricalNotionError("historical_notion_list_incomplete")
            for page in data["results"]:
                if not isinstance(page, dict):
                    raise HistoricalNotionError("historical_notion_list_invalid")
                yield page
            if not data["has_more"]:
                return
            cursor = data.get("next_cursor")
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise HistoricalNotionError("historical_notion_cursor_invalid")
            cursors.add(cursor)
            body["start_cursor"] = cursor

    async def _request(self, method: str, path: str, payload: dict | None = None, *,
                       allow_missing: bool = False, read_only: bool = False) -> dict | None:
        headers = {**_notion_headers(self.env), "Notion-Version": "2026-12-01"}
        body = json.dumps(payload, ensure_ascii=False) if payload is not None else None
        for attempt in range(3):
            try:
                response = await fetch("https://api.notion.com/v1" + path, method=method,
                                       headers=headers, body=body, redirect="manual")
                status = int(response.status)
                if status == 404 and allow_missing:
                    return None
                if 200 <= status < 300:
                    result = json.loads(await response.text())
                    if isinstance(result, dict):
                        return result
                    raise HistoricalNotionError("historical_notion_response_invalid")
                if attempt < 2 and (method == "GET" or read_only) and (status == 429 or status >= 500):
                    delay = float(response.headers.get("Retry-After") or 1)
                    await asyncio.sleep(min(5, max(0.5, delay)))
                    continue
            except HistoricalNotionError:
                raise
            except Exception:
                raise HistoricalNotionError("historical_notion_request_failed") from None
            raise HistoricalNotionError(f"historical_notion_http_{status}")
        raise HistoricalNotionError("historical_notion_request_failed")
