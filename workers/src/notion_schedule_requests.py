"""内部Notionの明示的な日程変更を、同期済みのGoogle予定へ適用する。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from google_auth import get_google_access_token
from google_recurring import RECURRING_STATE_KEY
from google_schedule_update import GoogleScheduleError, ScheduleValueError, requested_schedule, set_google_occurrence_schedule
from notion_schedule_store import (
    CONFLICT, DONE, FAILED, IN_PROGRESS, PENDING, NotionScheduleError,
    list_schedule_requests, read_schedule_request, schedule_confirmed_date,
    schedule_request_date, schedule_request_key, schedule_request_status, set_schedule_request_status,
)


_MAX_REQUESTS = 2
CheckOwner = Callable[[], Awaitable[None]]


class RequestChanged(Exception):
    """処理中にNotionの申請内容または状態が変更された。"""


@dataclass(frozen=True)
class ScheduleRequest:
    page_id: str
    raw_date: dict
    desired: dict


@dataclass
class ScheduleBatch:
    waiting_for_sync: list[ScheduleRequest] = field(default_factory=list)
    confirmed_singles: dict[str, dict] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    listed: int = 0
    conflicts: int = 0
    invalid: int = 0
    completed: int = 0

    def detail(self) -> dict:
        return {
            "ok": not self.errors,
            "pending": self.listed - self.completed - self.conflicts - self.invalid,
            "conflicts": self.conflicts,
            "invalid": self.invalid,
            "completed": self.completed,
            "errors": self.errors,
        }


def _page_key(page_id: str) -> str:
    return page_id.replace("-", "").lower()


async def _change_status(env, page: dict, status: str, check_owner: CheckOwner) -> None:
    fresh = await read_schedule_request(env, page["id"])
    if (fresh is None or fresh.get("archived") or fresh.get("in_trash")
            or schedule_request_status(fresh) != schedule_request_status(page)
            or schedule_request_date(fresh) != schedule_request_date(page)):
        raise RequestChanged()
    await check_owner()
    await set_schedule_request_status(env, page["id"], status)


async def _apply_request(env, state, page: dict, targets: dict, token: str,
                         calendar_id: str, batch: ScheduleBatch, check_owner: CheckOwner) -> None:
    status = schedule_request_status(page)
    if status not in (PENDING, IN_PROGRESS):
        return
    date = schedule_request_date(page)
    try:
        desired = requested_schedule(date)
    except ScheduleValueError:
        await _change_status(env, page, FAILED, check_owner)
        batch.invalid += 1
        return

    page_id = page["id"]
    key = schedule_request_key(page_id)
    target = targets.get(_page_key(page_id))
    if not target:
        await _change_status(env, page, CONFLICT, check_owner)
        batch.conflicts += 1
        return
    series_id, event_id, baseline = target
    if status == PENDING:
        if series_id is not None and not baseline:
            return  # 選出済みの旧台帳は、今回のGoogle取得で日程を補う。
        try:
            displayed = requested_schedule(schedule_confirmed_date(env, page), end_exclusive=True)
        except ScheduleValueError:
            displayed = None
        if displayed is None or (series_id is not None and displayed != baseline):
            # Notionへの反映がまだ追いついていないGoogleの変更も競合扱いにする。
            await _change_status(env, page, CONFLICT, check_owner)
            batch.conflicts += 1
            return
        receipt = {"calendar_id": calendar_id, "series_id": series_id, "event_id": event_id,
                   "baseline": displayed, "desired": desired}
        await check_owner()
        await state.put_json_if_changed(key, receipt)
        await _change_status(env, page, IN_PROGRESS, check_owner)
    else:
        receipt = await state.get_json(key)
        if receipt is None:
            return  # Notionの状態変更がKVの記録より先に見える場合は次回に回す。
        if (not isinstance(receipt, dict) or receipt.get("calendar_id") != calendar_id
                or "series_id" not in receipt or receipt.get("series_id") != series_id or receipt.get("event_id") != event_id
                or receipt.get("desired") != desired or not isinstance(receipt.get("baseline"), dict)):
            await _change_status(env, page, CONFLICT, check_owner)
            batch.conflicts += 1
            return

    async def still_requested():
        fresh = await read_schedule_request(env, page_id)
        if (fresh is None or fresh.get("archived") or fresh.get("in_trash")
                or schedule_request_status(fresh) != IN_PROGRESS or schedule_request_date(fresh) != date):
            raise RequestChanged()
        await check_owner()

    try:
        confirmed = await set_google_occurrence_schedule(
            env, token, event_id, series_id, receipt["baseline"], desired, before_write=still_requested,
        )
    except ScheduleValueError:
        confirmed = None
    if confirmed is None:
        await still_requested()
        await set_schedule_request_status(env, page_id, CONFLICT)
        batch.conflicts += 1
    elif date is not None:
        batch.waiting_for_sync.append(ScheduleRequest(page_id, date, desired))
        if series_id is None:
            batch.confirmed_singles[event_id] = confirmed


async def apply_notion_schedule_requests(env, state, check_owner: CheckOwner) -> ScheduleBatch:
    batch = ScheduleBatch()
    internal_db = str(getattr(env, "NOTION_EVENT_INTERNAL_ID", "") or "").strip()
    external_db = str(getattr(env, "NOTION_EVENT_ID", "") or "").strip()
    if external_db and _page_key(internal_db) == _page_key(external_db):
        batch.errors.append("notion_schedule_scope_invalid")
        return batch
    try:
        pages = await list_schedule_requests(env, _MAX_REQUESTS)
        batch.listed = len(pages)
        if not pages:
            return batch
        calendar_id = str(getattr(env, "GOOGLE_CALENDAR_ID", "") or "").strip()
        recurring_enabled = str(getattr(env, "GOOGLE_RECURRING_NEXT_ONLY", "") or "").strip().lower() in ("1", "true", "yes", "on")
        selected = {}
        if recurring_enabled:
            registry = await state.get_json(RECURRING_STATE_KEY, {})
            if (not isinstance(registry, dict) or registry.get("version") != 1
                    or registry.get("calendar_id") != calendar_id or not isinstance(registry.get("series"), dict)):
                return batch  # 通常同期でこのカレンダーの台帳を構築してから受け付ける。
            for series_id, entry in registry["series"].items():
                if (isinstance(series_id, str) and isinstance(entry, dict)
                        and isinstance(entry.get("selected_id"), str) and entry["selected_id"]):
                    selected[entry["selected_id"]] = (series_id, entry.get("schedule"))
        mapping = (await state.get_gcal_notion_map()).get("internal", {})
        if not isinstance(mapping, dict):
            batch.errors.append("notion_schedule_mapping_invalid")
            return batch
        discord_mapping = await state.get_gcal_discord_map()
        requested_pages = {_page_key(page["id"]) for page in pages}
        targets = {}
        for event_id, page_id in mapping.items():
            if not isinstance(event_id, str) or not event_id or not isinstance(page_id, str) or not page_id:
                continue
            page_key = _page_key(page_id)
            if page_key not in requested_pages:
                continue
            series_id, baseline = selected.get(event_id, (None, None))
            target = None
            if page_key not in targets and discord_mapping.get(event_id):
                # 選出中でない予定はGoogleを読んで単発であることを確認する。
                target = (series_id, event_id, baseline)
            targets[page_key] = target
        token = await get_google_access_token(env, state)
        if not token:
            batch.errors.append("notion_schedule_google_token_missing")
            return batch
        for page in pages:
            try:
                # 一覧が古い場合に、既に受付済みの基準を上書きしない。
                fresh = await read_schedule_request(env, page["id"])
                if fresh is not None and not fresh.get("archived") and not fresh.get("in_trash"):
                    await _apply_request(env, state, fresh, targets, token, calendar_id, batch, check_owner)
            except RequestChanged:
                continue
            except (GoogleScheduleError, NotionScheduleError) as exc:
                batch.errors.append(str(exc))
    except NotionScheduleError as exc:
        batch.errors.append(str(exc))
    return batch


async def finish_notion_schedule_requests(env, batch: ScheduleBatch, check_owner: CheckOwner) -> None:
    for request in batch.waiting_for_sync:
        try:
            page = await read_schedule_request(env, request.page_id)
            if (page is None or schedule_request_status(page) != IN_PROGRESS
                    or schedule_request_date(page) != request.raw_date):
                continue
            if page.get("archived") or page.get("in_trash"):
                # 日程変更で次の回から外れた場合、既存同期がページを取り下げる。
                batch.completed += 1
                continue
            confirmed = requested_schedule(schedule_confirmed_date(env, page), end_exclusive=True)
            if confirmed == request.desired:
                await check_owner()
                await set_schedule_request_status(env, request.page_id, DONE)
                batch.completed += 1
        except ScheduleValueError:
            continue  # Google変更がNotionへ届くまで「反映中」を維持する。
        except NotionScheduleError as exc:
            batch.errors.append(str(exc))
