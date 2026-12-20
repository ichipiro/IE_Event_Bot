"""終了済みの予定を Notion 内部イベント DB へ取り込む。"""

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfoNotFoundError

from discord_calendar_data import CALENDAR_TIMEZONE, _event_time
from google_apply_sync import _google_origin_discord_event_id, _prop, page_id_to_fill
from notion_calendar_data import _notion_id, _property, _text_property

from tools.historical_google import GoogleHistoryReadError, read_google_history
from tools.historical_notion import HistoricalNotion, HistoricalNotionError
from tools.history_match import event_match_key, notion_match_key


class HistoryReadError(RuntimeError):
    """履歴の照合に必要なデータの取得に失敗した。"""


def _id(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _history_span(start, end, zone, *, end_zone=None, inclusive_end=False) -> tuple[datetime, datetime, str] | None:
    try:
        first = _event_time(start, zone)
        last = _event_time(end, end_zone or zone) if end is not None else first
        if isinstance(first, datetime) != isinstance(last, datetime):
            return None
        if isinstance(first, datetime) and isinstance(last, datetime):
            return (first, last, first.isoformat()) if first <= last else None
        if inclusive_end or end is None:
            last += timedelta(days=1)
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

    def includes(self, span: tuple[datetime, datetime, str] | None) -> bool:
        if span is None:
            return False
        start, end, _ = span
        return start < self.following and end <= self.now and (
            end > self.first or start == end == self.first
        )


@dataclass(frozen=True)
class _Item:
    google_id: str
    discord_id: str
    match_key: tuple[str, date]
    span: tuple[datetime, datetime, str] | None
    raw: dict
    page_id: str = ""
    archived: bool = False
    stored_page_id: str | None = None  # 空欄は ""、未取得・判定不能は None。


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


def _notion_item(env, page: dict) -> _Item | None:
    props = page["properties"]
    title_prop = _prop(env, "NOTION_PROP_TITLE", "イベント名")
    date_prop = _prop(env, "NOTION_PROP_DATE", "日時")
    when = _property(props, date_prop, "date")
    if not isinstance(when, dict):
        return None
    key = notion_match_key(props, title_prop, date_prop)
    if key is None:
        return None
    google_id = _text_property(props, _prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID"), "rich_text")
    span = _history_span(when.get("start"), when.get("end"), when.get("time_zone"), inclusive_end=not google_id)
    stored_id = _text_property(props, _prop(env, "NOTION_PROP_PAGE_ID", "ページID"), "rich_text")
    return _Item(
        google_id, "", key, span, page, _notion_id(page.get("id")),
        any(page.get(field) is True for field in ("in_trash", "is_archived", "archived")),
        "" if page_id_to_fill(env, page) else stored_id or None,
    )


@dataclass(frozen=True)
class _Decision:
    action: str
    item: _Item
    pages: tuple[str, ...]
    reason: str = ""

    def preview(self) -> dict:
        title, event_date = self.item.match_key
        return {
            "action": self.action, "title": title, "event_date": event_date.isoformat(),
            "start": self.item.span[2] if self.item.span else None,
            "google_event_id": self.item.google_id or None,
            "notion_page_ids": list(self.pages), "reason": self.reason or None,
        }

    def write_details(self) -> dict:
        if self.action in ("restore", "repair"):
            fields = ("id", "last_edited_time", "in_trash", "is_archived", "archived")
        elif self.action == "create":
            fields = ("summary", "description", "start", "end", "creator", "htmlLink", "location")
        else:
            return {}
        return {**{key: self.item.raw.get(key) for key in fields}, "discord_id": self.item.discord_id}


def _decision(action: str, item: _Item, pages: Iterable[_Item] = (), reason: str = "") -> _Decision:
    return _Decision(action, item, tuple(sorted({row.page_id for row in pages})), reason)


def _group_decision(events: list[_Item], pages: list[_Item], period: _Period, selected: set[str],
                    *, cancelled: bool, cancelled_ids: set[str]) -> _Decision | None:
    # 同日同名の候補が複数あれば、記録する内容には開始が最も早い予定を使う。
    google = min(events, default=None,
                 key=lambda item: (item.span[0] if item.span else period.following, item.google_id))
    if not pages:
        return _decision("create", google) if google else None
    relevant = [page for page in pages if period.includes(page.span) and (page.archived or page.page_id in selected)]
    if google is None and not relevant:
        return None

    active = [page for page in pages if not page.archived]
    if len(active) == 1:
        page = active[0]
        if (page.stored_page_id is not None and period.includes(page.span)
                and any(event.google_id == page.google_id for event in events)):
            if page.stored_page_id == "":
                return _decision("repair", page, pages, "missing_page_id")
            if _notion_id(page.stored_page_id) != page.page_id:
                return _decision("conflict", page, pages, "page_id_mismatch")
        return _decision("existing", page, pages)
    if active:
        return _decision("conflict", active[0], pages, "multiple_active_notion_pages")

    choices = [page for page in relevant if page.page_id in selected]
    # 削除済み予定はID以外が欠落し得る。明示指定でも取消済みページは復元しない。
    target = choices[0] if len(choices) == 1 else pages[0]
    if target.google_id in cancelled_ids or (cancelled and not any(
            event.google_id == target.google_id for event in events)):
        return _decision("conflict", target, pages, "google_cancelled")
    if len(choices) == 1:
        return _decision("restore", choices[0], pages)
    if len(pages) > 1:
        return _decision("conflict", pages[0], pages, "multiple_archived_notion_pages")
    if not relevant:
        return _decision("conflict", pages[0], pages, "notion_date_ineligible")
    if google is None:
        return _decision("review", pages[0], pages, "no_google_match")
    return _decision("restore", pages[0], pages)


@dataclass
class HistoryPlan:
    notion: HistoricalNotion
    first: date
    following: date
    decisions: list[_Decision]
    missing_selected: list[str]
    digest: str

    def preview(self) -> dict:
        return {
            "ok": True, "start_date": self.first.isoformat(), "end_date": self.following.isoformat(),
            "apply_digest": self.digest, "counts": dict(Counter(row.action for row in self.decisions)),
            "items": [row.preview() for row in self.decisions], "unavailable_selected_page_ids": self.missing_selected,
        }

    async def apply(self, before_write: Callable[[], Awaitable[None]] | None = None) -> dict:
        counts = {"created": 0, "restored": 0}
        for row in self.decisions:
            if row.action not in ("restore", "create", "repair"):
                continue
            try:
                if row.action == "restore":
                    await self.notion.restore(row.item.raw, before_write=before_write)
                    counts["restored"] += 1
                elif row.action == "repair":
                    await self.notion.repair(row.item.raw, before_write=before_write)
                    counts["repaired"] = counts.get("repaired", 0) + 1
                else:
                    await self.notion.create(row.item.raw, discord_id=row.item.discord_id, before_write=before_write)
                    counts["created"] += 1
            except HistoricalNotionError:
                return {"ok": False, **counts, "error": "history_notion_write_failed"}
        return {"ok": True, **counts}


async def plan_history(env, first: date, following: date, restore_page_ids: Iterable[str]) -> HistoryPlan:
    """Google と Notion の予定をイベント名・開催日で照合する。"""
    selected = {page_id for value in restore_page_ids if (page_id := _notion_id(value))}
    period = _Period(
        datetime.combine(first, time.min, CALENDAR_TIMEZONE),
        datetime.combine(following, time.min, CALENDAR_TIMEZONE),
        datetime.now(CALENDAR_TIMEZONE),
    )
    try:
        google = await read_google_history(env, first, following)
    except GoogleHistoryReadError:
        raise HistoryReadError("history_google_read_failed") from None
    try:
        notion = HistoricalNotion(env)
        pages = await notion.read_pages(selected)
    except HistoricalNotionError:
        raise HistoryReadError("history_notion_read_failed") from None
    cancelled_ids = {event_id for event in google if event.get("status") == "cancelled"
                     and (event_id := _id(event.get("id")))}
    cancelled: set[tuple[str, date]] = set()
    google_by_key: dict[tuple[str, date], list[_Item]] = defaultdict(list)
    for event in google:
        if event.get("status") == "cancelled":
            start = event.get("start")
            if isinstance(start, dict):
                key = event_match_key(_id(event.get("summary")), start.get("dateTime") or start.get("date"),
                                      start.get("timeZone"))
                if key:
                    cancelled.add(key)
            continue
        item = _google_item(event)
        if item is not None and item.google_id not in cancelled_ids and period.includes(item.span):
            google_by_key[item.match_key].append(item)
    notion_by_key: dict[tuple[str, date], list[_Item]] = defaultdict(list)
    for page in pages:
        row = _notion_item(env, page)
        if row is not None:
            notion_by_key[row.match_key].append(row)

    decisions = []
    for key in sorted(google_by_key.keys() | notion_by_key.keys(), key=lambda pair: (pair[1], pair[0])):
        rows = sorted(notion_by_key.get(key, ()), key=lambda item: item.page_id)
        decision = _group_decision(google_by_key.get(key, []), rows, period, selected,
                                   cancelled=key in cancelled, cancelled_ids=cancelled_ids)
        if decision:
            decisions.append(decision)

    unavailable = sorted(selected - {page_id for row in decisions for page_id in row.pages})
    body = {
        "start": first.isoformat(), "end": following.isoformat(), "selected": sorted(selected),
        "calendar": _id(getattr(env, "GOOGLE_CALENDAR_ID", None)),
        "database": _id(getattr(env, "NOTION_EVENT_INTERNAL_ID", None)),
        "decisions": [(row.preview(), row.write_details()) for row in decisions],
        "unavailable": unavailable,
    }
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return HistoryPlan(notion, first, following, decisions, unavailable, digest)
