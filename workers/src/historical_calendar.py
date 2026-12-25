"""終了済みの予定を Notion 内部イベント DB へ取り込む。"""

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, time
from zoneinfo import ZoneInfoNotFoundError

from discord_calendar_data import CALENDAR_TIMEZONE, _event_time
from event_settings import MeetingDelivery, SettingsError, pending_meeting_ids
from google_apply_sync import _google_origin_discord_event_id, _prop, page_id_to_fill
from notion_calendar_data import _notion_id, _text_property
from state import StateStore

from historical_google import GoogleHistoryReadError, read_google_history
from historical_notion import HistoricalNotion, HistoricalNotionError, _is_hidden
from history_match import notion_match_key


class HistoryReadError(RuntimeError):
    """履歴の照合に必要なデータの取得に失敗した。"""


class HistoryWriteBlocked(RuntimeError):
    """履歴の適用中に実行権限または排他を失った。"""


def _id(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _history_span(start, end, zone, *, end_zone=None) -> tuple[datetime, datetime, str] | None:
    try:
        first = _event_time(start, zone)
        last = _event_time(end, end_zone or zone)
        if isinstance(first, datetime) != isinstance(last, datetime):
            return None
        if isinstance(first, datetime) and isinstance(last, datetime):
            return (first, last, first.isoformat()) if first <= last else None
        if first < last:
            return (
                datetime.combine(first, time.min, CALENDAR_TIMEZONE),
                datetime.combine(last, time.min, CALENDAR_TIMEZONE),
                first.isoformat(),
            )
    except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError):
        pass
    return None


@dataclass(frozen=True)
class _Period:
    first: datetime
    following: datetime
    now: datetime

    def includes(self, span: tuple[datetime, datetime, str]) -> bool:
        start, end, _ = span
        return start < self.following and end <= self.now and (
            end > self.first or start == end == self.first
        )


@dataclass(frozen=True)
class _Item:
    google_id: str
    discord_id: str
    match_key: tuple[str, date]
    span: tuple[datetime, datetime, str]
    raw: dict


def _google_item(event: dict) -> _Item | None:
    event_id = _id(event.get("id"))
    title = _id(event.get("summary"))
    start, end = event.get("start"), event.get("end")
    if not event_id or not title or event.get("recurrence") or not isinstance(start, dict) or not isinstance(end, dict):
        return None
    start_time = start.get("dateTime") or start.get("date")
    end_time = end.get("dateTime") or end.get("date")
    if end_time is None:
        return None
    span = _history_span(start_time, end_time, start.get("timeZone"), end_zone=end.get("timeZone"))
    if span is None:
        return None
    if "dateTime" in start:
        # Google のタイムゾーン名付き日時も、Notion に保存できるオフセット付き日時へ揃える。
        event = {**event, "start": {"dateTime": span[0].isoformat()}, "end": {"dateTime": span[1].isoformat()}}
    discord_id = "" if event.get("recurringEventId") else _google_origin_discord_event_id(event) or ""
    return _Item(event_id, discord_id, (title, span[0].date()), span, event)


@dataclass(frozen=True)
class _Decision:
    action: str
    item: _Item
    pages: tuple[str, ...]
    reason: str = ""
    repair_page: dict | None = None

    def preview(self) -> dict:
        title, event_date = self.item.match_key
        return {
            "action": self.action, "title": title, "event_date": event_date.isoformat(),
            "start": self.item.span[2],
            "google_event_id": self.item.google_id,
            "notion_page_ids": list(self.pages), "reason": self.reason or None,
        }

    def write_details(self) -> dict:
        if self.repair_page is not None:
            fields = ("id", "last_edited_time", "in_trash", "is_archived", "archived")
            return {key: self.repair_page.get(key) for key in fields}
        if self.action != "create":
            return {}
        fields = ("summary", "description", "start", "end", "creator", "htmlLink", "location")
        return {**{key: self.item.raw.get(key) for key in fields}, "discord_id": self.item.discord_id}


def _group_decision(env, events: list[_Item], pages: list[dict], *, repair_page_ids: bool) -> _Decision:
    # 同日同名の候補が複数あれば、新規登録には開始が最も早い予定を使う。
    event = min(events, key=lambda item: (item.span[0], item.google_id))
    if not pages:
        return _Decision("create", event, ())
    page_ids = tuple(sorted({_notion_id(page.get("id")) for page in pages}))
    active = [page for page in pages if not _is_hidden(page)]
    if len(active) > 1:
        return _Decision("conflict", event, page_ids, "multiple_active_notion_pages")
    if not active:
        return _Decision("archived", event, page_ids)
    if repair_page_ids:
        page = active[0]
        props = page["properties"]
        google_id = _text_property(props, _prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID"), "rich_text")
        match = next((item for item in events if item.google_id == google_id), None)
        if match is not None:
            stored_id = _text_property(props, _prop(env, "NOTION_PROP_PAGE_ID", "ページID"), "rich_text")
            if stored_id and _notion_id(stored_id) != _notion_id(page.get("id")):
                return _Decision("conflict", match, page_ids, "page_id_mismatch")
            if page.get("last_edited_time") and page_id_to_fill(env, page):
                return _Decision("repair", match, page_ids, "missing_page_id", page)
    return _Decision("existing", event, page_ids)


@dataclass
class HistoryPlan:
    notion: HistoricalNotion
    first: date
    following: date
    decisions: list[_Decision]
    digest: str

    def preview(self) -> dict:
        return {
            "ok": True, "start_date": self.first.isoformat(), "end_date": self.following.isoformat(),
            "apply_digest": self.digest, "counts": dict(Counter(row.action for row in self.decisions)),
            "items": [row.preview() for row in self.decisions],
        }

    async def apply(self, before_write: Callable[[], Awaitable[None]] | None = None,
                    *, max_writes: int | None = None) -> dict:
        created = repaired = 0
        writes = [row for row in self.decisions if row.action in ("create", "repair")]
        error = ""
        for row in writes[:max_writes]:
            try:
                if row.action == "create":
                    await self.notion.create(row.item.raw, discord_id=row.item.discord_id, before_write=before_write)
                    created += 1
                elif row.repair_page is not None:
                    await self.notion.repair(row.repair_page, before_write=before_write)
                    repaired += 1
                else:
                    raise HistoricalNotionError("historical_notion_repair_target_invalid")
            except HistoryWriteBlocked as exc:
                error = str(exc)
                break
            except HistoricalNotionError:
                error = "history_notion_write_failed"
                break
        result: dict = {"ok": not error, "created": created}
        if repaired:
            result["repaired"] = repaired
        if max_writes is not None:
            result["remaining"] = len(writes) - created - repaired
        if error:
            result["error"] = error
        return result


async def plan_history(env, first: date, following: date, *, mapped_pages: dict | None = None,
                       repair_page_ids: bool = False) -> HistoryPlan:
    """新規登録を計画する。CLI から明示した場合だけ既存ページの ID 補完を含める。"""
    period = _Period(
        datetime.combine(first, time.min, CALENDAR_TIMEZONE),
        datetime.combine(following, time.min, CALENDAR_TIMEZONE),
        datetime.now(CALENDAR_TIMEZONE),
    )
    try:
        pending, pending_uids = await pending_meeting_ids(env, StateStore(env))
        google = await read_google_history(env, first, following)
    except SettingsError:
        raise HistoryReadError("history_settings_unavailable") from None
    except GoogleHistoryReadError:
        raise HistoryReadError("history_google_read_failed") from None
    # ページ送りの途中で取り消された予定は、先のページの旧版も除外する。
    cancelled_ids = {_id(event.get("id")) for event in google if event.get("status") == "cancelled"}
    google_by_key: dict[tuple[str, date], list[_Item]] = defaultdict(list)
    for event in google:
        if _id(event.get("id")) in cancelled_ids:
            continue
        # 同名の通常予定を除外しないよう、件名・日付でグループ化する前に照合する。
        if pending and (_id(event.get("id")) in pending or _id(event.get("recurringEventId")) in pending
                        or _google_origin_discord_event_id(event) in pending
                        or MeetingDelivery.fingerprint(event.get("iCalUID")) in pending_uids):
            continue
        item = _google_item(event)
        if item is not None and period.includes(item.span):
            google_by_key[item.match_key].append(item)

    notion = HistoricalNotion(env)
    pages = []
    try:
        # ゴミ箱検索から漏れたページの候補を補う。照合には読み取った件名と開催日を使う。
        mapping = mapped_pages or {}
        linked = {
            page_id for events in google_by_key.values() for event in events
            if (page_id := _notion_id(mapping.get(event.google_id)))
        }
        if google_by_key:
            pages = await notion.read_pages(linked, include_ids=repair_page_ids)
    except HistoricalNotionError:
        raise HistoryReadError("history_notion_read_failed") from None
    title_prop = _prop(env, "NOTION_PROP_TITLE", "イベント名")
    date_prop = _prop(env, "NOTION_PROP_DATE", "日時")
    notion_by_key: dict[tuple[str, date], list[dict]] = defaultdict(list)
    for page in pages:
        key = notion_match_key(page["properties"], title_prop, date_prop)
        if key is not None and key in google_by_key:
            notion_by_key[key].append(page)

    decisions = []
    for key in sorted(google_by_key, key=lambda pair: (pair[1], pair[0])):
        decisions.append(_group_decision(env, google_by_key[key], notion_by_key[key], repair_page_ids=repair_page_ids))

    body = {
        "start": first.isoformat(), "end": following.isoformat(),
        "calendar": _id(getattr(env, "GOOGLE_CALENDAR_ID", None)),
        "database": _id(getattr(env, "NOTION_EVENT_INTERNAL_ID", None)),
        "decisions": [(row.preview(), row.write_details()) for row in decisions],
    }
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return HistoryPlan(notion, first, following, decisions, digest)
