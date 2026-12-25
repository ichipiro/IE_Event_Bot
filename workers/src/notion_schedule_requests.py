"""内部Notionで直接編集された日時を、同期済みのGoogle予定へ反映する。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from event_settings import SettingsError, settings_enabled
from google_auth import get_google_access_token
from google_recurring import RECURRING_STATE_KEY
from google_schedule_update import (
    GoogleScheduleError, ScheduleValueError, google_schedule, read_google_schedule_event,
    requested_schedule, set_google_occurrence_schedule,
)
from notion_schedule_store import (
    NotionScheduleError, list_schedule_pages, read_schedule_baseline, read_schedule_page,
    save_schedule_baseline, schedule_confirmed_date, schedule_notice_key,
)


_SCAN_KEY = "sync:notion_schedule_scan"
_SCAN_PAGE_SIZE = 10
_RECENT_PAGE_SIZE = 25
_MAX_CHANGES = 2
CheckOwner = Callable[[], Awaitable[None]]


class DateChanged(Exception):
    """処理中にNotionの日時が再編集された。"""


@dataclass
class ScheduleBatch:
    confirmed_events: dict[str, dict] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    pending: int = 0
    conflicts: int = 0
    invalid: int = 0
    completed: int = 0

    def detail(self) -> dict:
        return {
            "ok": not self.errors,
            "pending": self.pending,
            "conflicts": self.conflicts,
            "invalid": self.invalid,
            "completed": self.completed,
            "errors": self.errors,
        }


def _canonical_id(value: str) -> str:
    return value.replace("-", "").lower()


def _notion_date(env, page: dict) -> dict | None:
    try:
        return requested_schedule(schedule_confirmed_date(env, page), end_exclusive=True)
    except ScheduleValueError:
        return None


async def _mapped_targets(env, state, calendar_id: str) -> dict[str, tuple[str, str | None]]:
    mapping = (await state.get_gcal_notion_map()).get("internal", {})
    if not isinstance(mapping, dict):
        raise NotionScheduleError("notion_schedule_mapping_invalid")
    discord_mapping = await state.get_gcal_discord_map()
    selected: dict[str, str] = {}
    recurring_enabled = str(getattr(env, "GOOGLE_RECURRING_NEXT_ONLY", "") or "").strip().lower()
    if recurring_enabled in ("1", "true", "yes", "on"):
        registry = await state.get_json(RECURRING_STATE_KEY, {})
        if (isinstance(registry, dict) and registry.get("version") == 1
                and registry.get("calendar_id") == calendar_id and isinstance(registry.get("series"), dict)):
            for series_id, entry in registry["series"].items():
                if (isinstance(series_id, str) and isinstance(entry, dict)
                        and isinstance(entry.get("selected_id"), str) and entry["selected_id"]):
                    selected[entry["selected_id"]] = series_id
    rules = await state.get_series_rules() if settings_enabled(env) else {}
    excluded = set()
    for sid, rule in rules.items():
        # 未照合のIDを、Discordを取り下げ済みの開催回とは扱わない。
        rule.resolved_discord_id(discord_mapping)
        # 日時編集は差分の検査より先に走る。旧回が単発化されてもGoogleへ書き戻さない。
        excluded.update(gid for gid, _ in rule.retired if gid != rule.google_id)
        if rule.setup_pending or (rule.meeting and not rule.discord_id and rule.meeting.reset_message):
            # 初回再登録までは停止中の内部ページ編集をGoogleへ持ち込まない。
            excluded.add(rule.google_id)
            excluded.update(gid for gid, parent in selected.items() if parent == sid)
        if rule.meeting and selected.get(rule.google_id) != sid:
            excluded.add(rule.google_id)
    without_discord = {gid for gid, sid in selected.items() if sid in rules and not rules[sid].options.discord}
    targets = {}
    duplicate_pages = set()
    for event_id, page_id in mapping.items():
        if (not isinstance(event_id, str) or not event_id or not isinstance(page_id, str) or not page_id
                or event_id in excluded or (not discord_mapping.get(event_id) and event_id not in without_discord)):
            continue
        page_key = _canonical_id(page_id)
        if page_key in targets:
            duplicate_pages.add(page_key)
        targets[page_key] = (event_id, selected.get(event_id))
    for page_key in duplicate_pages:
        targets.pop(page_key)
    return targets


async def _reconcile_date(
    env, state, page: dict, event_id: str, series_id: str | None, calendar_id: str, token: str,
    baseline: dict | None, batch: ScheduleBatch, check_owner: CheckOwner,
) -> bool:
    page_id = page["id"]
    desired = _notion_date(env, page)

    async def still_edited():
        fresh = await read_schedule_page(env, page_id)
        if (fresh is None or fresh.get("archived") or fresh.get("in_trash")
                or _notion_date(env, fresh) != desired):
            raise DateChanged()
        await check_owner()

    if baseline is not None and desired is not None:
        confirmed = await set_google_occurrence_schedule(
            env, token, event_id, series_id, baseline, desired, before_write=still_edited,
        )
        if confirmed is not None:
            await check_owner()
            if series_id is None:
                # Discord側で反映済みの単発を逆同期せず、変更通知だけ送る。
                await state.put_json_if_changed(schedule_notice_key(page_id), {
                    "calendar_id": calendar_id, "event_id": event_id, "schedule": desired,
                })
            # Googleが受理した日時を記録し、その後のNotion再編集を次回に回す。
            await save_schedule_baseline(env, state, page_id, event_id, desired)
            batch.confirmed_events[event_id] = confirmed
            batch.completed += 1
            return True

    current = await read_google_schedule_event(env, token, event_id, series_id)
    if current is None:
        return False
    google_date = google_schedule(current)
    if baseline is None and google_date == desired:
        await check_owner()
        await save_schedule_baseline(env, state, page_id, event_id, google_date)
        return True
    if baseline is not None and desired is not None and google_date == baseline:
        # ETagが日時以外の変更で更新されていた場合は、次の同期で再試行する。
        batch.pending += 1
        return False
    if desired is None:
        batch.invalid += 1
    else:
        batch.conflicts += 1
    # Google差分に載らない場合も、その現在値でNotion・Discordを修復する。
    batch.confirmed_events[event_id] = current
    return True


async def apply_notion_schedule_requests(env, state, check_owner: CheckOwner) -> ScheduleBatch:
    batch = ScheduleBatch()
    internal_db = _canonical_id(str(getattr(env, "NOTION_EVENT_INTERNAL_ID", "") or "").strip())
    external_db = _canonical_id(str(getattr(env, "NOTION_EVENT_ID", "") or "").strip())
    calendar_id = str(getattr(env, "GOOGLE_CALENDAR_ID", "") or "").strip()
    if internal_db and internal_db == external_db:
        batch.errors.append("notion_schedule_scope_invalid")
        return batch
    if not internal_db or not calendar_id:
        batch.errors.append("notion_schedule_missing_configuration")
        return batch
    try:
        targets = await _mapped_targets(env, state, calendar_id)
        if not targets:
            return batch
        scope = {"database_id": internal_db, "calendar_id": calendar_id}
        saved = await state.get_json(_SCAN_KEY)
        cursor = None
        if isinstance(saved, dict) and all(saved.get(key) == value for key, value in scope.items()):
            entry = saved.get("cursor")
            cursor = entry if isinstance(entry, str) and entry else None
        recent, more = await list_schedule_pages(env, _RECENT_PAGE_SIZE, recent=True)
        older, next_cursor = [], None
        if more is not None:
            try:
                older, next_cursor = await list_schedule_pages(env, _SCAN_PAGE_SIZE, cursor)
            except NotionScheduleError:
                if cursor is None:
                    raise
                # ページ削除等により保存したカーソルが失効した場合は先頭から確認する。
                older, next_cursor = await list_schedule_pages(env, _SCAN_PAGE_SIZE)
        # 最近の編集を優先し、古い行や多数の更新に埋もれた行も作成順の巡回で拾う。
        pages = {_canonical_id(page["id"]): page for page in recent}
        for page in older:
            pages.setdefault(_canonical_id(page["id"]), page)
        token = None
        changed = 0
        for page_key, page in pages.items():
            target = targets.get(page_key)
            if target is None:
                continue
            event_id, series_id = target
            try:
                baseline = await read_schedule_baseline(env, state, page["id"], event_id)
                if baseline is not None and _notion_date(env, page) == baseline:
                    continue
                if changed >= _MAX_CHANGES:
                    batch.pending += 1
                    continue
                # 未初期化の行はGoogleを読むだけなので、一覧で照合したページを使う。
                fresh = page if baseline is None else await read_schedule_page(env, page["id"])
                if (fresh is None or fresh.get("archived") or fresh.get("in_trash")
                        or (baseline is not None and _notion_date(env, fresh) == baseline)):
                    continue
                if token is None:
                    token = await get_google_access_token(env, state)
                    if not token:
                        batch.errors.append("notion_schedule_google_token_missing")
                        break
                if await _reconcile_date(
                    env, state, fresh, event_id, series_id, calendar_id, token, baseline, batch, check_owner,
                ):
                    changed += 1
            except DateChanged:
                batch.pending += 1
            except (GoogleScheduleError, NotionScheduleError) as exc:
                batch.errors.append(str(exc))
            except ScheduleValueError:
                batch.errors.append("notion_schedule_google_date_invalid")
        # 実行上限に達した日時は、次回の最近順の取得や作成順の巡回で拾い直す。
        if next_cursor is not None or saved is not None:
            await check_owner()
            await state.put_json_if_changed(_SCAN_KEY, {**scope, "cursor": next_cursor})
    except (NotionScheduleError, SettingsError) as exc:
        batch.errors.append(str(exc))
    return batch
