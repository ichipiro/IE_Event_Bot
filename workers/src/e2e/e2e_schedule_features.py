"""予定変更の実サービスE2Eを、実行が所有する予定・通知・Notion DBに限定する。"""

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from discord_notion_sync import _list_discord_scheduled_events, run_discord_notion_poll_sync
from e2e.e2e_discord_probe import _has_own_check_reaction
from e2e.e2e_google_sync_state import digest
from e2e.e2e_schedule_notion import cleanup_notion, edit_notion_schedule, prepare_notion, public_event_ids
from e2e.e2e_schedule_stage import (
    calendar_token, cleanup_calendar, cleanup_discord, move_calendar_single,
    owned_messages, read_calendar_event, seed_calendar,
)
from event_settings import EventOptions, SeriesRule
from google_calendar_sync import run_google_delta_fetch
from google_recurring import RECURRING_STATE_KEY
from jobs import _run_reminder_events
from notion_schedule_store import read_schedule_baseline, read_schedule_page, schedule_confirmed_date
from state import StateStore


SERVICE = "schedule_features"
PHASES = ("prepare", "initial", "requests", "conflict", "reminder", "rollover", "cleanup")
_JST = timezone(timedelta(hours=9))
_KV_KEYS = {
    RECURRING_STATE_KEY, "map:gcal_discord", "map:gcal_notion", "discord:snapshot", "sync:updated_min",
    "sync:last_epoch", "sync:google_apply_queue", "sync:discord_notion_queue", "result:sync_all", "reminder_cache",
    "sync:notion_schedule_scan", "sync:google_applied",
}
_PAGE_KEY_PREFIXES = ("sync:notion_schedule_baseline:", "sync:notion_schedule_notice:")
_PAGE_KEY = re.compile(r"sync:notion_schedule_(?:baseline|notice):([0-9a-f]{32})")
_TARGET_KEYS = ("GOOGLE_CALENDAR_ID", "DISCORD_GUILD_ID", "NOTION_EVENT_INTERNAL_ID", "EVENT_CREATE_CHANNEL_ID", "REMINDER_CHANNEL_ID")
_CREATED = "新しいイベントが作成されました"
_CHANGED = "イベントの日程が変更されました"
_REMINDER = "明日開催のイベントがあります"
_REPLY_MESSAGE_TYPE = 19


class ScheduleCheckError(RuntimeError):
    """ログに保存できる固定の検証エラー。"""


def _check(condition, code):
    if not condition:
        raise ScheduleCheckError(f"schedule_features_{code}")


def _do_error(step: str, exc: Exception | None = None) -> ScheduleCheckError:
    # 例外本文や任意の型名、ロック所有者はログにも応答にも渡さない。
    if exc is None:
        category = "invalid_response"
    elif isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        category = "timeout"
    elif isinstance(exc, ConnectionError):
        category = "connection_error"
    elif type(exc).__name__ == "JsException":
        category = "js_exception"
    elif isinstance(exc, TypeError):
        category = "type_error"
    elif isinstance(exc, RuntimeError):
        category = "runtime_error"
    else:
        category = "other"
    code = f"schedule_features_{step}_failed"
    print(json.dumps({"event": code, "exception": category}))
    return ScheduleCheckError(code)


async def _save_owner(store: StateStore, owner: dict) -> None:
    try:
        await store.put_e2e_manifest(SERVICE, owner)
    except Exception as exc:
        raise _do_error("manifest_write", exc) from None


def _targets(env):
    values = {key: str(getattr(env, key, "") or "").strip() for key in _TARGET_KEYS}
    _check(all(values.values()) and values["EVENT_CREATE_CHANNEL_ID"] != values["REMINDER_CHANNEL_ID"], "config_invalid")
    return {f"{key.lower()}_sha256": digest(value) for key, value in values.items()}


class _RunKV:
    """通常StateStoreのキーを専用namespace内のrun prefixへ限定する。"""

    def __init__(self, kv, run_id, page_ids, *, record_page=None):
        self.kv = kv
        self.prefix = f"e2e:schedule_features:{run_id}:"
        self.keys = _KV_KEYS | {prefix + page_id for prefix in _PAGE_KEY_PREFIXES for page_id in page_ids}
        self.record_page = record_page
        self.written = {}

    def _key(self, key, *, discover=False):
        _check(key in self.keys or (discover and self.record_page is not None and _PAGE_KEY.fullmatch(key)),
               "unexpected_state_key")
        return self.prefix + key

    async def get(self, key):
        storage_key = self._key(key, discover=True)
        if key in self.written:
            return self.written[key]
        return await self.kv.get(storage_key)

    async def put(self, key, value, **kwargs):
        storage_key = self._key(key, discover=True)
        if key not in self.keys:
            match = _PAGE_KEY.fullmatch(key)
            assert self.record_page is not None and match is not None
            page_id = match[1]
            # Notion作成直後のキーも、失敗後の回収で見つけられるよう先に記録する。
            await self.record_page(page_id)
            self.keys.update(prefix + page_id for prefix in _PAGE_KEY_PREFIXES)
        await self.kv.put(storage_key, value, **kwargs)
        self.written[key] = value

    async def delete(self, key):
        await self.kv.delete(self._key(key))
        self.written[key] = None

    async def cleanup(self):
        for key in sorted(self.keys):
            await self.delete(key)


class _ScenarioState(StateStore):
    """所有する親にのみ固定設定を与え、通常の設定用DOを読み書きしない。"""

    def __init__(self, env, owner, channel):
        super().__init__(env)
        self.owner = owner
        self.rule = SeriesRule(EventOptions(public=False, creation_channel=channel, reminder_channel=channel),
                               revision=1, notice_revision=1, projection_revision=1)

    async def get_series_rules(self):
        return {self.owner["parent_id"]: self.rule}

    async def bind_series_event(self, series_id, rule, event, discord_id):
        _check(series_id == self.owner["parent_id"] and event["id"] in (self.owner["first_id"], self.owner["second_id"])
               and discord_id and rule == self.rule, "series_binding_mismatch")


class _ScenarioEnv:
    EVENT_SETTINGS_ENABLED = "true"
    EXTERNAL_EVENT_EXCLUDE_THROUGH_YEAR = ""
    GOOGLE_RECURRING_NEXT_ONLY = "true"
    NOTION_SCHEDULE_REQUESTS_ENABLED: str = "true"
    SYNC_ALL_INCLUDE_DISCORD_NOTION = "true"
    DISCORD_SYNC_ENABLED = "true"
    DISCORD_TO_GOOGLE_SYNC_ENABLED = "true"
    KV_SYNC_COOLDOWN_ENABLED = "false"
    SYNC_COORDINATOR = None
    GOOGLE_TOKEN_BROKER_URL = ""

    def __init__(self, env, owner, token, *, record_page):
        self.base = env
        self.GOOGLE_API_BEARER_TOKEN = token
        self.NOTION_EVENT_INTERNAL_ID = owner["internal_db"]
        self.NOTION_EVENT_ID = owner["external_db"]
        self.REMINDER_CHANNEL_ID = env.EVENT_CREATE_CHANNEL_ID
        self.STATE_KV = _RunKV(env.STATE_KV, owner["run_id"], owner.get("schedule_page_ids", []), record_page=record_page)

    def __getattr__(self, name):
        return getattr(self.base, name)


def _instant(value):
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)


def _slot_time(event, field):
    return _instant((event.get(field) or {}).get("dateTime"))


def _owned_google(owner, events):
    ids = {owner[key] for key in ("parent_id", "single_id", "first_id", "second_id")}
    marking = f"ie-event-bot-e2e-schedule:{owner['run_id']}"
    selected = []
    for event in events:
        if event.get("id") not in ids:
            continue
        _check(event.get("status") == "cancelled" or marking in str(event.get("description") or ""), "google_owner_mismatch")
        selected.append(event)
    return selected


def _owned_discord(owner, events):
    marker = f"ie-event-bot-e2e-schedule:{owner['run_id']}"
    titles = {f"定例会 E2E schedule {owner['run_id']}", f"E2E schedule {owner['run_id']}"}
    return [event for event in events if event.get("name") in titles
            and marker in str(event.get("description") or "")
            and (event.get("entity_metadata") or {}).get("location") == marker]


async def _sync(invoke, env, state, owner, now=None):
    async def fetch_owned(call_env, call_state, *, commit_cursor):
        return await run_google_delta_fetch(
            call_env, call_state, commit_cursor=commit_cursor, now_utc=now,
            event_selector=lambda events: _owned_google(owner, events),
        )

    async def poll_owned(call_env, call_state):
        async def select_events(events):
            return _owned_discord(owner, events)

        return await run_discord_notion_poll_sync(call_env, call_state, event_selector=select_events)

    result = {}
    for attempt in range(4):
        response = await invoke(None, state, "manual", dispatch_env=env, google_fetcher=fetch_owned, discord_runner=poll_owned)
        result = json.loads(await response.text())
        schedule_detail = result.get("notion_schedule") or {}
        schedule_ready = (
            schedule_detail.get("pending") == 0 if env.NOTION_SCHEDULE_REQUESTS_ENABLED == "true" else not schedule_detail
        )
        if (response.status == 200 and result.get("ok") is True
                and (result.get("google_apply") or {}).get("pending_events") == 0
                and (result.get("discord_notion") or {}).get("pending_changes") == 0
                and schedule_ready):
            return schedule_detail
        if attempt < 3:
            await asyncio.sleep(2)
    for name in ("google", "google_apply", "discord_notion", "notion_schedule"):
        detail = result.get(name) or {}
        if detail.get("ok") is not True:
            reason = detail.get("error") or next(iter(detail.get("errors") or []), "")
            code = str(reason).partition(":")[0]
            if re.fullmatch(r"[a-z][a-z0-9_]{1,40}", code):
                raise ScheduleCheckError(f"schedule_features_{name}_{code}")
            raise ScheduleCheckError(f"schedule_features_{name}_failed")
    raise ScheduleCheckError("schedule_features_sync_incomplete")


async def _discord_events(env, owner):
    events, error = await _list_discord_scheduled_events(env)
    _check(isinstance(events, list) and error is None, "discord_list_failed")
    return _owned_discord(owner, events or [])


async def _verify_projection(env, state, owner, google_id, expected_start, expected_end):
    page_id = (await state.get_gcal_notion_map())["internal"].get(google_id)
    discord_id = (await state.get_gcal_discord_map()).get(google_id)
    _check(bool(page_id and discord_id), "projection_missing")
    page = await read_schedule_page(env, page_id)
    discord = next((event for event in await _discord_events(env, owner) if event.get("id") == discord_id), None)
    google = await read_calendar_event(env, google_id)
    _check(bool(page and discord and google), "projection_unreadable")
    assert page is not None and discord is not None and google is not None
    shown = schedule_confirmed_date(env, page) or {}
    _check((_instant(shown.get("start")), _instant(shown.get("end"))) == (expected_start, expected_end), "notion_date_mismatch")
    _check((_instant(discord["scheduled_start_time"]), _instant(discord["scheduled_end_time"])) ==
           (expected_start, expected_end), "discord_date_mismatch")
    _check((_slot_time(google, "start"), _slot_time(google, "end")) == (expected_start, expected_end), "google_date_mismatch")
    return page_id, discord


async def _source_dates(env, event_id):
    source = await read_calendar_event(env, event_id)
    _check(source is not None, "google_fixture_missing")
    assert source is not None
    return _slot_time(source, "start"), _slot_time(source, "end")


async def _channel_messages(env, owner):
    normal = await owned_messages(env, owner["run_id"], env.EVENT_CREATE_CHANNEL_ID)
    meeting = await owned_messages(env, owner["run_id"], env.REMINDER_CHANNEL_ID)
    return normal, meeting


async def _verify_messages(env, owner, notice, *, normal, meeting):
    channels = await _channel_messages(env, owner)
    counts = [sum(notice in message["content"] for message in messages) for messages in channels]
    _check(counts == [normal, meeting], "notification_mismatch")
    return channels


async def _verify_change_replies(env, owner):
    event_prefix = f"https://discord.com/events/{str(env.DISCORD_GUILD_ID).strip()}/"
    for messages in await _verify_messages(env, owner, _CHANGED, normal=1, meeting=1):
        originals = [message for message in messages if _CREATED in message["content"]]
        _check(len(originals) == 1, "notification_original_mismatch")
        original = originals[0]
        change = next(message for message in messages if _CHANGED in message["content"])
        reference = change.get("message_reference")
        event_url = next((line for line in original["content"].splitlines() if line.startswith(event_prefix)), "")
        _check(bool(event_url) and change.get("type") == _REPLY_MESSAGE_TYPE and isinstance(reference, dict)
               and reference.get("message_id") == original["id"]
               and reference.get("channel_id") == original["channel_id"]
               and event_url in change["content"].splitlines(), "notification_reply_mismatch")
        _check(_has_own_check_reaction(original) and not _has_own_check_reaction(change)
               and "✅リアクション" not in change["content"], "notification_reply_attendance_mismatch")


async def _test_phase(phase, env, store, owner, invoke):
    async def record_page(page_id):
        page_ids = owner.get("schedule_page_ids", [])
        if page_id not in page_ids:
            updated_ids = [*page_ids, page_id]
            await _save_owner(store, {**owner, "schedule_page_ids": updated_ids})
            owner["schedule_page_ids"] = updated_ids

    scenario = _ScenarioEnv(env, owner, await calendar_token(env), record_page=record_page)
    state = _ScenarioState(scenario, owner, str(env.REMINDER_CHANNEL_ID).strip())
    first, second, single = (owner[key] for key in ("first_id", "second_id", "single_id"))
    if phase == "initial":
        # 直接編集を導入する前の状態で、既存ページとDiscord予定を作る。
        scenario.NOTION_SCHEDULE_REQUESTS_ENABLED = "false"
        await _sync(invoke, scenario, state, owner)
        meeting_page, _ = await _verify_projection(scenario, state, owner, first, *(await _source_dates(scenario, first)))
        normal_page, _ = await _verify_projection(scenario, state, owner, single, *(await _source_dates(scenario, single)))
        _check(set((await state.get_gcal_discord_map()).keys()) == {first, single}, "extra_occurrence")
        _check(set((await state.get_gcal_notion_map())["internal"]) == {first, single}, "extra_notion_occurrence")
        _check(await public_event_ids(env, owner["external_db"]) == {single}, "public_visibility_mismatch")
        await _verify_messages(env, owner, _CREATED, normal=1, meeting=1)
        owner["page_ids"] = [meeting_page, normal_page]
        for event_id, page_id in zip((first, single), owner["page_ids"], strict=True):
            _check(await read_schedule_baseline(scenario, state, page_id, event_id) is None, "baseline_present_before_bootstrap")
        scenario.NOTION_SCHEDULE_REQUESTS_ENABLED = "true"
        await _sync(invoke, scenario, state, owner)
        for event_id, page_id in zip((first, single), owner["page_ids"], strict=True):
            _check(await read_schedule_baseline(scenario, state, page_id, event_id) is not None, "baseline_missing")
        await _verify_messages(env, owner, _CHANGED, normal=0, meeting=0)
    elif phase == "requests":
        desired = {}
        for event_id, page_id in zip((first, single), owner["page_ids"], strict=True):
            start, end = await _source_dates(scenario, event_id)
            desired[event_id] = [start + timedelta(minutes=20), end + timedelta(minutes=20)]
            await edit_notion_schedule(env, owner["internal_db"], page_id, *(value.isoformat() for value in desired[event_id]))
        detail = await _sync(invoke, scenario, state, owner)
        _check(detail.get("conflicts") == 0, "unexpected_conflict")
        for event_id, dates in desired.items():
            await _verify_projection(scenario, state, owner, event_id, *dates)
        await _verify_change_replies(env, owner)
    elif phase == "conflict":
        start, end = await _source_dates(scenario, single)
        requested = start + timedelta(minutes=20), end + timedelta(minutes=20)
        actual = start + timedelta(minutes=40), end + timedelta(minutes=40)
        await edit_notion_schedule(env, owner["internal_db"], owner["page_ids"][1], *(date.isoformat() for date in requested))
        await move_calendar_single(scenario, owner["run_id"], single, *actual)
        await _sync(invoke, scenario, state, owner)
        await _verify_projection(scenario, state, owner, single, *actual)
        await _verify_change_replies(env, owner)
    elif phase == "reminder":
        start, end = await _source_dates(scenario, first)
        _, event = await _verify_projection(scenario, state, owner, first, start, end)
        probe_now = start - timedelta(hours=24, minutes=1)
        for _ in range(2):
            reply = await _run_reminder_events(scenario, state, [event], now_utc=probe_now, return_detail=True)
            _check(isinstance(reply, dict) and reply.get("ok") is True, "reminder_failed")
        await _verify_messages(env, owner, _REMINDER, normal=0, meeting=1)
    elif phase == "rollover":
        start, end = await _source_dates(scenario, first)
        next_day = end.astimezone(_JST).date() + timedelta(days=1)
        rollover_at = datetime.combine(next_day, start.astimezone(_JST).timetz())
        await _sync(invoke, scenario, state, owner, rollover_at - timedelta(seconds=1))
        _check(second not in await state.get_gcal_discord_map(), "early_rollover")
        _check(second not in (await state.get_gcal_notion_map())["internal"], "early_notion_rollover")
        await _sync(invoke, scenario, state, owner, rollover_at)
        page_id, _ = await _verify_projection(scenario, state, owner, second, *(await _source_dates(scenario, second)))
        _check(await read_schedule_baseline(scenario, state, page_id, second) is not None, "baseline_missing")
        _check(await public_event_ids(env, owner["external_db"]) == {single}, "rollover_visibility_mismatch")
        await _verify_messages(env, owner, _CREATED, normal=1, meeting=2)


async def _phase(env, store, run_id, phase, invoke):
    try:
        owner = await store.get_e2e_manifest(SERVICE)
    except Exception as exc:
        raise _do_error("manifest_read", exc) from None
    fingerprints = _targets(env)
    if phase == "prepare":
        _check(not owner or not owner.get("dirty"), "environment_dirty")
        _check(bool(getattr(env, "STATE_KV", None)), "kv_binding_missing")
        _check(not any(await _channel_messages(env, {"run_id": run_id})), "notification_fixture_collision")
        await calendar_token(env)
        owner = {"kind": SERVICE, "version": 1, "dirty": True, "run_id": run_id,
                 "stage": "preparing", "stages": {}, "resource_fingerprints": fingerprints}
        await _save_owner(store, owner)

        async def save_anchor(anchor_id):
            assert owner is not None
            owner["anchor_id"] = anchor_id
            await _save_owner(store, owner)

        owner["internal_db"], owner["external_db"] = await prepare_notion(env, run_id, save_anchor)
        owner.update(await seed_calendar(env, run_id))
    elif phase == "cleanup":
        if not owner or (not owner.get("dirty") and owner.get("last_run_id") == run_id):
            return
        _check(owner.get("run_id") == run_id and owner.get("resource_fingerprints") == fingerprints, "cleanup_owner_mismatch")
        failed = False
        for cleanup in (
            lambda: cleanup_discord(env, run_id), lambda: cleanup_calendar(env, run_id),
            lambda: cleanup_notion(env, run_id, owner.get("anchor_id")),
            lambda: _RunKV(env.STATE_KV, run_id, owner.get("schedule_page_ids", [])).cleanup(),
        ):
            try:
                await cleanup()
            except Exception:
                failed = True
        _check(not failed, "cleanup_incomplete")
        await _save_owner(store, {
            "kind": SERVICE, "version": 1, "dirty": False, "last_run_id": run_id, "stage": phase,
            "outcome": "passed" if owner["stage"] == "rollover" else "failed_clean",
            "stages": {**owner["stages"], f"{SERVICE}_{phase}": 200},
            "resource_fingerprints": fingerprints,
        })
        return
    else:
        previous_phase = PHASES[PHASES.index(phase) - 1]
        _check(bool(owner and owner.get("dirty") and owner.get("run_id") == run_id
                    and owner.get("resource_fingerprints") == fingerprints and owner.get("stage") == previous_phase),
               "phase_owner_mismatch")
        assert owner is not None
        await _test_phase(phase, env, store, owner, invoke)
    owner["stage"] = phase
    owner["stages"][f"{SERVICE}_{phase}"] = 200
    await _save_owner(store, owner)


async def _acquire_control(store: StateStore, control: str):
    try:
        stub = store.env.SYNC_COORDINATOR.getByName("e2e:schedule-features-control")
    except Exception as exc:
        raise _do_error("control_stub", exc) from None
    if stub is None:
        raise _do_error("control_stub")

    try:
        lock = await store._sync_do_rpc(stub, "acquire", {"owner": control, "ttl_seconds": 300})
    except Exception as exc:
        raise _do_error("control_acquire", exc) from None
    if isinstance(lock, dict) and lock.get("ok") is True and lock.get("owner") == control:
        return stub
    if isinstance(lock, dict) and lock.get("ok") is False and lock.get("locked") is True:
        return None
    raise _do_error("control_acquire")


async def _release_control(store: StateStore, stub, control: str) -> None:
    try:
        released = await store._sync_do_rpc(stub, "release", {"owner": control})
    except Exception as exc:
        raise _do_error("control_release", exc) from None
    if not isinstance(released, dict) or released.get("ok") is not True:
        raise _do_error("control_release")


async def run_schedule_features(env, run_id, phase, invoke):
    store = StateStore(env)
    control = f"{run_id}-{uuid4().hex}"
    result = {"ok": True, "stage": phase, "run_id": run_id, "dirty": phase != "cleanup"}
    try:
        stub = await _acquire_control(store, control)
    except ScheduleCheckError as exc:
        return {**result, "ok": False, "error": str(exc), "dirty": True}
    if stub is None:
        return {**result, "ok": False, "error": "schedule_features_busy"}
    try:
        await asyncio.wait_for(_phase(env, store, run_id, phase, invoke), timeout=150)
    except RuntimeError as exc:
        code = str(exc)
        if not re.fullmatch(r"schedule_(?:features|notion|stage)_[a-z0-9_]{1,70}", code):
            code = "schedule_features_probe_failed"
        result.update(ok=False, error=code, dirty=True)
    except Exception:
        result.update(ok=False, error="schedule_features_probe_failed", dirty=True)
    finally:
        try:
            await _release_control(store, stub, control)
        except ScheduleCheckError as exc:
            # 解放失敗はログに残し、再試行を禁止する所有権エラーなどを上書きしない。
            result.update(ok=False, dirty=True)
            result.setdefault("error", str(exc))
    return result
