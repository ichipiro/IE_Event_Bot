"""旧定例会の移行中だけ同期を停止し、照合した状態からの再開をglobal DOで許可する。"""

import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import datetime
from functools import partial

from workers import Response

from discord_notion_sync import (
    _discord_api_request, _discord_send_message, _notify_discord_event_created, _snapshot_schedule,
    _sync_discord_event_delete, _sync_discord_event_upsert,
    run_discord_notion_poll_sync,
)
from discord_retry_state import split_snapshot
from event_settings import EventOptions, MeetingDelivery, SeriesRule, decode_rules, protect_meetings, settings_scope
from google_apply_sync import _resolve_discord_event_id_for_google_event, _sync_to_discord
from google_auth import GoogleInspection
from google_calendar_sync import run_google_delta_fetch
from google_recurring import RECURRING_STATE_KEY
from jobs import _run_reminder_events
from meeting_migration_check import (
    MigrationBlocked, _check_page, _check_window, check_batch, check_discord, check_discord_absence, check_external_titles,
    check_notion, check_origin, check_poll, check_projection, check_reset_target, check_reverse_links, deferred_parent_proof,
    digest, inspect_legacy, queue_size, read_discord_event, verify_discord,
)
from notion_schedule_store import schedule_baseline_key, schedule_notice_key
from state import StateStore, _bool_env, _json_text


CONTROL = {f"/admin/meeting-migration/{op}": op for op in (
    "status", "check", "resume", "recover", "complete", "check-reset", "reset",
)}
FULL_SYNC = ("/sync/all", "/gcal/sync")
WRITERS = (
    *FULL_SYNC, "/sync/discord-notion", "/admin/google-token", "/admin/gcal/watch/ensure",
    "/admin/discord/calendar/register", "/jobs/qa-check", "/jobs/reminder", "/jobs/cleanup", "/jobs/run-all",
)
_KEYS = (
    RECURRING_STATE_KEY, "map:gcal_discord", "map:gcal_notion", "discord:snapshot",
    "sync:discord_notion_queue", "sync:google_apply_queue", "sync:google_applied", "sync:updated_min", "reminder_cache",
)
_HASH = re.compile(r"[0-9a-f]{64}")
_NEXT_PHASE = {
    "arm": "ready", "begin": "busy", "prepare": "saving", "finish": "running",
    "retry": "ready", "recover": "running", "complete": "closed",
    "reset": "resetting", "finish_reset": "closed",
}


def _absent(value) -> bool:
    return value is None or (not isinstance(value, str) and str(value) in ("jsnull", "jsundefined"))


def enabled(env) -> bool:
    # 設定の一部だけが残った場合、空文字、書式不正を通常運転への指示とはみなさない。
    return any(not _absent(getattr(env, key, None)) for key in (
        "MEETING_MIGRATION_START", "MEETING_MIGRATION_EXPECTED", "MEETING_MIGRATION_ENDED", "MEETING_MIGRATION_DEFER",
    ))


def session(env) -> str:
    start = str(getattr(env, "MEETING_MIGRATION_START", ""))
    if not re.fullmatch(r"[1-9][0-9]{8,10}", start):
        raise MigrationBlocked("meeting_start_invalid")
    return "meeting-migration:" + start


def _config(env) -> str:
    if not all(_bool_env(getattr(env, key, None)) for key in (
        "EVENT_SETTINGS_ENABLED", "SYNC_DO_LOCK_ENABLED", "GOOGLE_RECURRING_NEXT_ONLY", "SYNC_ALL_INCLUDE_DISCORD_NOTION",
    )) or not _bool_env(getattr(env, "DISCORD_SYNC_ENABLED", None), default=True):
        raise MigrationBlocked("meeting_config_invalid")
    discord_ids = [str(getattr(env, name, "")) for name in (
        "REGULAR_MEETING_CHANNEL_ID", "DISCORD_APPLICATION_ID", "DISCORD_GUILD_ID",
        "EVENT_CREATE_CHANNEL_ID", "REMINDER_CHANNEL_ID", "EVENT_CREATE_ROLE_ID", "REMINDER_ROLE_ID",
    )]
    if not all(re.fullmatch(r"[1-9][0-9]{0,19}", value) for value in discord_ids):
        raise MigrationBlocked("meeting_config_invalid")
    fields = [str(getattr(env, name, "") or "").strip() for name in (
        "MEETING_MIGRATION_EXPECTED", "NOTION_EVENT_INTERNAL_ID", "NOTION_EVENT_ID", "REMINDER_WINDOW_MINUTES",
    )]
    if (not all(fields) or not re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", fields[0])
            or not all(getattr(env, name, None) for name in ("DISCORD_TOKEN", "NOTION_TOKEN", "STATE_KV"))):
        raise MigrationBlocked("meeting_config_invalid")
    projection = [str(getattr(env, name, "") or "").strip() for name in (
        "NOTION_SCHEDULE_REQUESTS_ENABLED", "EXTERNAL_EVENT_EXCLUDE_THROUGH_YEAR", "GOOGLE_APPLY_MAX_EVENTS_PER_RUN",
        "DISCORD_TO_GOOGLE_SYNC_ENABLED", "DISCORD_APPEND_GCAL_MARKER", "DISCORD_ORIGIN_MARKER_PREFIX",
        "DISCORD_NAME_LIMIT", "DISCORD_LOCATION_FALLBACK", "DISCORD_LOCATION_LIMIT", "DISCORD_DESCRIPTION_LIMIT",
        "NOTION_PROP_MESSAGE_ID", "NOTION_PROP_GOOGLE_EVENT_ID", "NOTION_PROP_DATE", "NOTION_PROP_TITLE",
    )]
    review = getattr(env, "MEETING_MIGRATION_ENDED", None)
    if not _absent(review):
        if not isinstance(review, str) or not _HASH.fullmatch(review):
            raise MigrationBlocked("meeting_config_invalid")
        fields.append(review)
    deferred = getattr(env, "MEETING_MIGRATION_DEFER", None)
    if not _absent(deferred):
        if not isinstance(deferred, str) or not _HASH.fullmatch(deferred):
            raise MigrationBlocked("meeting_config_invalid")
        fields.extend(("defer", deferred))
    return digest([session(env), settings_scope(env), discord_ids, fields, projection])


def _matches_defer(env, sid: str, uid_hash: str) -> bool:
    return digest(["defer", settings_scope(env), sid, uid_hash]) == env.MEETING_MIGRATION_DEFER


async def _arm_deferred(env, storage, payload: dict) -> None:
    key = f"event-settings:{settings_scope(env)}"
    data = json.loads(await storage.get(key))
    sid, uid_hash = payload["deferred"]
    if (not _matches_defer(env, sid, uid_hash) or sid in data
            or decode_rules(data) != decode_rules(payload["previous_rules"])):
        raise MigrationBlocked("meeting_settings_mismatch")
    data[sid] = asdict(SeriesRule.deferred(uid_hash))
    await storage.put(key, _json_text(data))


async def settings_frozen(env, storage) -> bool:
    return enabled(env) and not _absent(await storage.get(session(env)))


def _validate_marker(marker: dict, config: str) -> None:
    phase = marker["phase"]
    if (marker.get("config") != config or phase not in _NEXT_PHASE.values()
            or not _HASH.fullmatch(marker["digest"]) or not marker.get("owner")):
        raise MigrationBlocked("meeting_marker_invalid")
    if phase == "busy" and type(marker.get("initial")) is not bool:
        raise MigrationBlocked("meeting_marker_invalid")
    if phase == "saving" and (not _HASH.fullmatch(marker["previous"]) or not _HASH.fullmatch(marker["partial"])
                              or datetime.fromisoformat(marker["cursor"]).tzinfo is None):
        raise MigrationBlocked("meeting_marker_invalid")


def _permitted(marker: dict, payload: dict) -> bool:
    phase, action = marker["phase"], payload["transition"]
    same = marker.get("digest") == payload["digest"]
    owner = marker.get("owner") == payload["owner"]
    if action in ("arm", "reset"):
        return phase == "hold"
    if action == "finish_reset":
        return phase == "resetting" and owner and same
    if action == "begin":
        return phase in ("ready", "running") and same and payload.get("initial") is (phase == "ready")
    if action == "prepare":
        return phase == "busy" and marker["initial"] and owner and marker["digest"] == payload.get("previous")
    if action == "finish":
        return owner and ((phase == "busy" and not marker["initial"]) or (phase == "saving" and same))
    if action == "retry":
        return phase == "busy" and marker["initial"] and same
    if action == "recover":
        return phase == "saving" and same
    return action == "complete" and phase == "running" and same


def _reset_rules(previous: dict[str, SeriesRule], waiting: dict[str, SeriesRule]) -> dict[str, SeriesRule]:
    # 既存の設定を初期化で上書きしない。通常系列は確認済みのDiscord停止だけを引き継ぐ。
    if (not waiting or previous.keys() & waiting.keys() or any(
            not rule.setup_pending or rule.options != EventOptions(public=False, discord=False, creation=False, reminder=False)
            for rule in waiting.values())):
        raise MigrationBlocked("meeting_settings_mismatch")
    result = dict(waiting)
    for sid, rule in previous.items():
        if rule.options.discord or not rule.discord_id:
            raise MigrationBlocked("meeting_settings_mismatch")
        result[sid] = rule.bind(rule.google_id, "", rule.all_day, migrating=True)
    return result


async def coordinator(env, storage, payload: dict, lock: dict) -> tuple[dict, int]:
    """外部I/Oを挟まず、同一DOの所有者と移行段階を確認して遷移する。"""
    key = session(env)
    config = _config(env)
    if payload.get("config") != config:
        return {"ok": False}, 409
    raw = await storage.get(key)
    marker = {"phase": "hold"}
    if not _absent(raw):
        marker = json.loads(raw)
        _validate_marker(marker, config)
    phase = marker["phase"]
    action = payload.get("transition")
    if action == "read":
        return {"ok": True, **marker}, 200
    owner = payload.get("owner")
    fingerprint = payload.get("digest")
    if (not isinstance(action, str) or action not in _NEXT_PHASE
            or not owner or lock.get("owner") != owner or not lock.get("expires_at", 0) > time.time()
            or not isinstance(fingerprint, str) or not _HASH.fullmatch(fingerprint)):
        return {"ok": False}, 409
    if not _permitted(marker, payload):
        return {"ok": False}, 409
    proof = marker.get("deferred_proof")
    marker = {"phase": _NEXT_PHASE[action], "config": config, "digest": fingerprint, "owner": owner}
    if not _absent(getattr(env, "MEETING_MIGRATION_DEFER", None)):
        if action == "arm":
            proof = payload.get("deferred_proof")
        if (action in ("reset", "finish_reset") or not isinstance(proof, str) or not _HASH.fullmatch(proof)
                or proof != payload.get("deferred_proof")):
            return {"ok": False}, 409
        marker["deferred_proof"] = proof
    if action == "begin":
        marker["initial"] = phase == "ready"
    if action == "prepare":
        marker.update({name: payload[name] for name in ("previous", "partial", "cursor")})
    _validate_marker(marker, config)
    if action == "arm" and proof:
        # 設定保存後に中断しても、既存設定のある hold からは再承認できない。
        await _arm_deferred(env, storage, payload)
    if action == "reset":
        settings_key = f"event-settings:{settings_scope(env)}"
        old = await storage.get(settings_key)
        rules = {} if _absent(old) else decode_rules(json.loads(old))
        if rules != decode_rules(payload["previous_rules"]):
            return {"ok": False}, 409
        updated = _reset_rules(rules, decode_rules(payload["waiting"]))
        # 中断時に以前の承認でDELETEを繰り返さない。設定・着手記録の両方が確定するまで送信しない。
        await storage.put(key, json.dumps(marker))
        await storage.put(settings_key, _json_text({sid: asdict(rule) for sid, rule in updated.items()}))
        return {"ok": True, **marker}, 200
    if action == "complete":
        await protect_meetings(storage, settings_scope(env), payload["meetings"])
    if action == "recover" or (action == "finish" and payload.get("full") is True):
        # 全体同期の確定だけが最終成功時刻を進める。解放後の旧ownerからは更新しない。
        await storage.put("sync:last_epoch", json.dumps({"last_epoch": time.time()}))
    await storage.put(key, json.dumps(marker))
    return {"ok": True, **marker}, 200


async def _transition(state, transition: str, **fields) -> dict:
    config = _config(state.env)
    extra = {"meetings": await state.delivery_records()} if transition == "complete" else {}
    if transition == "reset":
        extra = {"previous_rules": {sid: asdict(rule) for sid, rule in (await state.get_series_rules()).items()},
                 "waiting": {sid: asdict(rule) for sid, rule in state.waiting.items()}}
    if transition == "arm" and state.planned:
        sid, rule = next(iter(state.planned.items()))
        if not rule.meeting:
            raise MigrationBlocked("meeting_settings_mismatch")
        extra = {"deferred": [sid, rule.meeting.uid_hash],
                 "previous_rules": {key: asdict(value) for key, value in state._rules.items()}}
    if transition != "read":
        if state.deferred_proof:
            fields["deferred_proof"] = state.deferred_proof
        state._check_inspection()
    response = await state._settings_rpc("meeting_migration", config=config, transition=transition, **fields, **extra)
    if transition == "read":
        if response != {"ok": True, "phase": "hold"}:
            _validate_marker(response, config)
            if not _absent(getattr(state.env, "MEETING_MIGRATION_DEFER", None)):
                state.deferred_proof = response["deferred_proof"]
                if not _HASH.fullmatch(state.deferred_proof):
                    raise MigrationBlocked("meeting_marker_invalid")
    else:
        expected = {key: value for key, value in fields.items() if key != "full"}
        if response != {"ok": True, "phase": _NEXT_PHASE[transition], "config": config, **expected}:
            raise RuntimeError("meeting_transition_unconfirmed")
    return response


async def phase(env) -> str:
    if not enabled(env):
        return "off"
    try:
        state = MigrationState(env)
        record = await _transition(state, "read")
        if record["phase"] == "ready" and _HASH.fullmatch(record["digest"]):
            return "ready"
        if record["phase"] == "running":
            # cooldownや同期なしのジョブ経路でも、照合できない状態では再開しない。
            await state.load()
            if state.checkpoint() == record["digest"]:
                return "running"
    except Exception:
        # 旧版DO・RPC障害・設定不備はすべて停止を維持する。
        return "hold"
    return "hold"


class MigrationState(StateStore):
    """照合したKVと設定を同じ同期で使い、自分の書き込みだけを次の基準に反映する。"""

    def __init__(self, env, owner: str = "", require_owner: Callable[[str], Awaitable[None]] | None = None):
        super().__init__(env)
        self._require_owner = require_owner
        self._values: dict[str, str | None] = {}
        self._written: set[str] = set()
        self._rules: dict[str, SeriesRule] = {}
        self._owner = owner
        self._approved = ""
        self._last_sync = 0.0
        self._first_reminder: float | None = None
        self._inspection: GoogleInspection | None = None
        self._inspection_projected = False
        self._reselected: dict | None = None
        self._ended: dict[str, tuple[str, str]] = {}
        self.initial = False
        self.waiting: dict[str, SeriesRule] = {}
        self.planned: dict[str, SeriesRule] = {}
        self.deferred_proof = ""

    async def load(self, *, arming: bool = False) -> None:
        for key in _KEYS:
            text = await super()._kv_text(key)
            if key == "reminder_cache" and text is None:
                self._values[key] = None
                continue
            if not text:
                raise MigrationBlocked("meeting_state_missing")
            if key == "sync:updated_min":
                if datetime.fromisoformat(text.replace("Z", "+00:00")).tzinfo is None:
                    raise MigrationBlocked("meeting_cursor_invalid")
            elif not isinstance(json.loads(text), list if key.endswith("_queue") else dict):
                raise MigrationBlocked("meeting_state_invalid")
            self._values[key] = text
        self._rules = await super().get_series_rules()
        pending = {sid: rule for sid, rule in self._rules.items() if rule.setup_pending}
        expected = {}
        if not _absent(getattr(self.env, "MEETING_MIGRATION_DEFER", None)):
            registry = await self.get_json(RECURRING_STATE_KEY)
            if not isinstance(registry, dict):
                raise MigrationBlocked("meeting_state_invalid")
            for sid, row in registry["series"].items():
                uid_hash = digest(row["ical_uid"])
                if _matches_defer(self.env, sid, uid_hash):
                    expected[sid] = SeriesRule.deferred(uid_hash)
            if len(expected) != 1:
                raise MigrationBlocked("meeting_unclassified_series")
        if arming:
            if expected.keys() & self._rules.keys() or pending:
                raise MigrationBlocked("meeting_settings_mismatch")
            self.planned = expected
        elif pending != expected:
            raise MigrationBlocked("meeting_settings_mismatch")
        await self._load_pages()

    async def _load_pages(self) -> None:
        # Discord停止中の選出回も含め、基準日時・通知印を点検と同期で同じ値に固定する。
        snapshot = await self.get_discord_snapshot()
        mapping = await self.get_gcal_discord_map()
        internal = (await self.get_gcal_notion_map())["internal"]
        stopped = {rule.google_id for rule in self._rules.values() if not rule.options.discord}
        pages = {page for gid, page in internal.items() if mapping.get(gid) in snapshot or gid in stopped}
        keys = {key for page in pages for key in (schedule_baseline_key(page), schedule_notice_key(page))}
        for key in self._values.keys() - keys - set(_KEYS):
            del self._values[key]
        for key in keys - self._values.keys():
            self._values[key] = await super()._kv_text(key)

    def checkpoint(self, changes: dict | None = None) -> str:
        values = {**self._values, **(changes or {})}
        rules = {**self._rules, **self.planned}
        return digest([_config(self.env), values, {sid: asdict(rule) for sid, rule in rules.items()}])

    async def get_series_rules(self) -> dict[str, SeriesRule]:
        # hold の点検でも保存予定の停止設定で再選出し、verify は保存前の実値と比較する。
        return {**self._rules, **self.planned}

    async def delivery_records(self) -> dict:
        """移行設定を外した後も、確認済みの開催回を初回掲載として再投稿させない。"""
        notices = {}
        snapshot, _ = split_snapshot(await self.get_discord_snapshot(), creation_notices=notices)
        cache = await self.get_json("reminder_cache", {})
        registry = await self.get_json(RECURRING_STATE_KEY)
        if not isinstance(cache, dict) or not isinstance(registry, dict):
            raise MigrationBlocked("meeting_state_invalid")
        series = registry["series"]
        records = {}
        for sid, rule in self._rules.items():
            if not rule.options.discord:
                # 送信保護は付けず、完了時のDO内で設定・紐付けの一致だけは再確認する。
                records[sid] = {"rule": asdict(rule), "delivery": None}
                continue
            did = rule.discord_id
            key = f"google:{settings_scope(self.env)}:{rule.google_id}"
            delivery = MeetingDelivery(
                uid_hash=digest(series[sid]["ical_uid"]),
                original=MeetingDelivery.fingerprint([notices[did]["channel_id"], notices[did]["message_id"]]),
                schedule=MeetingDelivery.fingerprint(_snapshot_schedule(snapshot[did])),
                reminder_started=did in cache or key in cache,
            )
            records[sid] = {"rule": asdict(rule), "delivery": asdict(delivery)}
        return records

    def _check_inspection(self) -> None:
        # 通常運転中は点検を伴わない。点検時はロックやキューの照会中にも期限が切れ得る。
        if self._inspection is not None:
            self._inspection.require_valid()
            if self.deferred_proof and self._first_reminder is not None:
                _check_window(self.env, self._first_reminder, projected=self._inspection_projected)

    async def _check_owner(self) -> None:
        if not self._owner or self._require_owner is None:
            raise MigrationBlocked("meeting_lock_unavailable")
        await self._require_owner(self._owner)
        self._check_inspection()

    async def bind_series_event(
        self, series_id: str, rule: SeriesRule, event: dict, discord_id: str, *, registration: str = "",
    ) -> None:
        await self._check_owner()
        await super().bind_series_event(series_id, rule, event, discord_id, registration=registration)
        # DOと同じ規則で、次回選出や取り下げ後の紐付けを追跡する。
        self._rules[series_id] = rule.bind(event["id"], discord_id, bool(event["start"].get("date")), migrating=True)

    async def _kv_text(self, key: str) -> str | None:
        if key in self._values:
            return self._values[key]
        return await super()._kv_text(key)

    async def put_text(self, key: str, value: str):
        if key in self._values and key not in self._written and await super()._kv_text(key) != self._values[key]:
            raise MigrationBlocked("meeting_state_changed")
        # 読み直しの間にもleaseは切れ得る。復旧経路も含めてput直前に確認する。
        await self._check_owner()
        await super().put_text(key, value)
        if key in self._values:
            self._written.add(key)
            self._values[key] = str(value)

    async def verify(self) -> None:
        # 自分が書いた値はKV伝播を待たず、次回実行時にDOの指紋と照合する。
        for key, value in self._values.items():
            if key not in self._written and await super()._kv_text(key) != value:
                raise MigrationBlocked("meeting_state_changed")
        if await super().get_series_rules() != self._rules:
            raise MigrationBlocked("meeting_settings_mismatch")
        if self._written.intersection(("map:gcal_notion", "map:gcal_discord", "discord:snapshot")):
            await self._load_pages()
        self._check_inspection()

    async def _inspect_delta(self) -> dict:
        return await run_google_delta_fetch(self.env, self, commit_cursor=False, strict_delta=True, inspection=self._inspection)

    async def inspect(self, *, projected: bool = False, reset: bool = False) -> dict:
        last = await self.get_sync_last_epoch()
        if not 0 < last <= time.time() or (not projected and last > int(self.env.MEETING_MIGRATION_START)):
            raise MigrationBlocked("meeting_legacy_sync_active")
        self._inspection_projected = projected
        waiting = self.waiting if reset else None
        result, self._ended, self._first_reminder, self._inspection = await inspect_legacy(
            self, projected=projected, waiting=waiting,
        )
        for sid, rule in (await self.get_series_rules()).items():
            if rule.setup_pending:
                proof = await deferred_parent_proof(self, self._inspection, sid)
                if self.deferred_proof and self.deferred_proof != proof:
                    raise MigrationBlocked("meeting_google_mismatch")
                self.deferred_proof = proof
                result["waiting"] = 1
        if not self.initial:
            # Webhook が空でも未取得の変更はあり得る。終了時にも初回と同じ条件で点検する。
            delta = await self._inspect_delta()
            await check_batch(self, delta, self._ended, waiting=waiting)
            if not projected:
                self._reselected = delta["recurring_state"]
        await self.verify()
        if await self.get_sync_last_epoch() != last:
            raise MigrationBlocked("meeting_state_changed")
        self._approved = digest([self.checkpoint(), last, self._ended])
        if self.deferred_proof:
            self._approved = digest([self._approved, self.deferred_proof])
        if reset:
            self._last_sync = last
            self._approved = digest([self._approved, self._reselected, {sid: asdict(rule) for sid, rule in self.waiting.items()}])
            result.update(waiting=len(self.waiting), deletions=result["private"])
        return result

    def _check_reset_window(self) -> None:
        # ロックが有効でも、照会中に停止上限や他の予定の通知窓に達し得る。
        if not self._reselected or self._first_reminder is None or self._inspection is None:
            raise MigrationBlocked("meeting_state_missing")
        self._inspection.require_valid()
        _check_window(self.env, self._first_reminder, projected=False)

    async def _verify_reset(self, marker: dict) -> None:
        # 外部照会の待ち時間にも状態が変わり得る。別DOのWebhookも各削除と完了の直前に調べる。
        await self.verify()
        if await self.get_sync_last_epoch() != self._last_sync or await _transition(self, "read") != marker:
            raise MigrationBlocked("meeting_state_changed")
        if await queue_size(self):
            raise MigrationBlocked("meeting_webhook_changed")
        await self._check_owner()
        self._check_reset_window()

    async def reset_meetings(self) -> None:
        updated = _reset_rules(self._rules, self.waiting)
        mapping = await self.get_gcal_discord_map()
        saved = await self.get_discord_snapshot()
        snapshot, _ = split_snapshot(saved)
        self._check_reset_window()
        marker = await _transition(self, "reset", owner=self._owner, digest=self._approved)
        self._rules = updated
        for rule in self.waiting.values():
            did = rule.withdrawn_id
            if not did:
                continue
            current = await read_discord_event(self.env, did)
            await self._verify_reset(marker)
            check_reset_target(self.env, current, snapshot[did])
            _, status = await _discord_api_request(self.env, "DELETE", f"/guilds/{self.env.DISCORD_GUILD_ID}/scheduled-events/{did}")
            if status != 204:
                raise MigrationBlocked("meeting_delete_unconfirmed")
            await check_discord_absence(self.env, did)
            del mapping[rule.google_id], snapshot[did], saved[did]
        await check_discord(self.env, snapshot)
        await self._verify_reset(marker)
        await self.set_gcal_discord_map(mapping)
        await self.set_discord_snapshot(saved)
        await self.put_json_if_changed(RECURRING_STATE_KEY, self._reselected)
        await self._verify_reset(marker)
        await _transition(self, "finish_reset", owner=self._owner, digest=self._approved)

    async def start_writes(self) -> None:
        await _transition(self, "begin", digest=self._approved, owner=self._owner, initial=self.initial)

    async def prepare_save(self, registry: dict, cursor: str) -> None:
        # 現物照合後に限り、台帳のみ到着・両方到着を後続の点検で区別する。
        await self.verify()
        ledger = {RECURRING_STATE_KEY: _json_text(registry)}
        await _transition(self, "prepare", owner=self._owner, previous=self._approved, cursor=cursor,
                          partial=self.checkpoint(ledger), digest=self.checkpoint({**ledger, "sync:updated_min": cursor}))

    def recovery_plan(self, record: dict) -> dict[str, str]:
        # KVが両方とも古く見えるときもsavingの証跡を捨てず、同じ台帳・同じcursorだけを補う。
        changes = {}
        if self._reselected is not None:
            if self._approved != record["previous"]:
                raise MigrationBlocked("meeting_state_changed")
            changes[RECURRING_STATE_KEY] = _json_text(self._reselected)
        if self.checkpoint(changes) not in (record["partial"], record["digest"]):
            raise MigrationBlocked("meeting_state_changed")
        changes["sync:updated_min"] = record["cursor"]
        if self.checkpoint(changes) != record["digest"]:
            raise MigrationBlocked("meeting_state_changed")
        return changes

    async def run_initial(self) -> None:
        """照合済みの選出回だけを引き継ぎ、通常の新規作成・削除・逆同期には渡さない。"""
        result = await self._inspect_delta()
        events = await check_batch(self, result, self._ended)
        await self.verify()
        await self.start_writes()
        registry = result["recurring_state"]
        mapping = await self.get_gcal_discord_map()
        notion = await self.get_gcal_notion_map()
        snapshot, _ = split_snapshot(await self.get_discord_snapshot())
        for event in events:
            sid, gid = event["recurringEventId"], event["id"]
            did = mapping[gid]
            rule = self._rules.get(sid, SeriesRule())
            await check_notion(self, notion, gid, did, registry["series"][sid]["schedule"],
                               private=not rule.options.public, direct=True,
                               title=event["summary"] if not rule.options.discord else "")
            if not rule.options.discord:
                await check_discord_absence(self.env, did)
                continue
            # 同じ内容のPATCHでも、取得直後に行われたDiscordの手編集を上書きし得る。
            verify_discord(self.env, [await read_discord_event(self.env, did)], {did: snapshot[did]})
        await check_external_titles(self.env)
        await check_discord(self.env, snapshot)
        cursor = result["next_updated_min"]
        await self.prepare_save(registry, cursor)
        await self.put_json_if_changed(RECURRING_STATE_KEY, registry)
        await self.set_sync_updated_min(cursor)

    async def _before_delivery(self) -> None:
        await self.verify()
        await self._check_owner()

    async def check_updates(self, delta: dict, confirmed: dict) -> None:
        # 滞留分の消化中に系列の分割・単発化があっても、既定の公開設定で適用しない。
        registry = await self.get_json(RECURRING_STATE_KEY)
        queued = await self.get_json("sync:google_apply_queue")
        if not isinstance(registry, dict) or not isinstance(queued, list):
            raise MigrationBlocked("meeting_state_invalid")
        previous = registry["series"]
        current = delta["recurring_state"]["series"]
        if (current.keys() != previous.keys()
                or any(row["ical_uid"] != previous[sid]["ical_uid"] for sid, row in current.items())
                or any(rule.setup_pending and current[sid]["selected_id"] for sid, rule in self._rules.items())):
            raise MigrationBlocked("meeting_selection_changed")
        for event in [*delta["items"], *confirmed.values(), *queued]:
            check_origin(event, previous, self._rules)

    def verify_page(self, page: dict | None, database: str, mapping: dict, gid: str, did: str) -> None:
        # 停止後の通常同期でメッセージIDがGoogle IDに切り替わった回に限る。
        if not did and any(not rule.options.discord and rule.google_id == gid and rule.withdrawn_id
                           for rule in self._rules.values()):
            did = gid
        _check_page(self.env, page, database, mapping, gid, did)

    async def sync_discord(self, env, event: dict, page, external, mapping: dict) -> str | None:
        await self._before_delivery()
        rule = self._rules.get(str(event.get("recurringEventId") or ""))
        if not rule or event.get("status") == "cancelled":
            return await _sync_to_discord(env, event, page, external, mapping)
        # 未照合の次回分でNotionの手入力IDを使い、既存のDiscord予定を更新しない。
        if (event["id"] != rule.google_id
                and _resolve_discord_event_id_for_google_event(env, event["id"], page, external, mapping)):
            raise MigrationBlocked("meeting_discord_mismatch")
        # 作成応答のIDをそのまま確定すると、実際の新規予定が通常先へ逆同期され得る。
        did = await _sync_to_discord(env, event, page, external, dict(mapping))
        if not did:
            return None
        if event["id"] == rule.google_id:
            if did != rule.discord_id:
                raise MigrationBlocked("meeting_discord_mismatch")
        else:
            if did in (await self.get_discord_snapshot()):
                raise MigrationBlocked("meeting_discord_mismatch")
            check_projection(env, event, await read_discord_event(env, did))
        mapping[event["id"]] = did
        return did

    async def _before_reverse(self, did: str, internal: dict | None, external: dict | None) -> None:
        await check_reverse_links(self, did, internal, external)
        await self._before_delivery()

    async def _notify(self, env, event: dict, *, delivery: dict) -> bool:
        rule = next((rule for rule in self._rules.values() if rule.discord_id == event["id"]), SeriesRule())
        await self._before_delivery()
        return await _notify_discord_event_created(
            env, event, delivery=delivery, options=rule.options, strict_reply=not rule.options.public,
        )

    async def run_poll(self) -> dict:
        return await run_discord_notion_poll_sync(
            self.env, self, event_selector=partial(check_poll, self), notify_runner=self._notify,
            upsert_runner=partial(_sync_discord_event_upsert, before_apply=self._before_reverse),
            delete_runner=partial(_sync_discord_event_delete, before_apply=self._before_reverse),
        )

    async def run_reminder(self) -> dict:
        # 一覧が前回同期と違うと、未照合の予定を共通チャンネルに送る可能性がある。
        snapshot, pending = split_snapshot(await self.get_discord_snapshot())
        if pending:
            raise MigrationBlocked("meeting_sync_pending")
        events = await check_discord(self.env, snapshot)
        await self.verify()
        await self.start_writes()

        async def send(env, channel_id, content, allowed_mentions):
            await self._before_delivery()
            # 空の成功応答を投稿済みとみなさず、作成通知と同様にメッセージIDを要求する。
            return bool(await _discord_send_message(env, channel_id, content, allowed_mentions))

        # 次回に設定が移った後も一覧に残る完了済みの旧回を、共通先の通知対象にしない。
        scheduled = [event for event in events.values() if str(event.get("status")) == "1"]
        result = await _run_reminder_events(self.env, self, scheduled, return_detail=True, send_message=send)
        if not isinstance(result, dict) or result.get("ok") is not True:
            # 投稿済みか、cache保存が完了したか不明なまま再送しない。
            raise MigrationBlocked("meeting_reminder_failed")
        return {**result, "listed_count": len(events)}


async def load_approved(app, owner, *, full: bool = False) -> MigrationState:
    try:
        state = MigrationState(app.env, owner, app._require_sync_owner)
        record = await _transition(state, "read")
        if not owner or record["phase"] not in (("ready", "running") if full else ("running",)):
            raise MigrationBlocked("meeting_migration_hold")
        await state.load()
        state.initial = record["phase"] == "ready"
        if state.initial:
            await state.inspect()
        else:
            state._approved = state.checkpoint()
        if state._approved != record["digest"]:
            raise MigrationBlocked("meeting_state_changed")
        return state
    except Exception:
        raise MigrationBlocked("meeting_migration_hold") from None


async def finish(state: StateStore, owner, *, full: bool = False) -> None:
    if isinstance(state, MigrationState):
        try:
            await state.verify()
            await _transition(state, "finish", digest=state.checkpoint(), owner=owner, full=full)
        except Exception:
            raise MigrationBlocked("meeting_checkpoint_failed") from None


def _response(payload: dict, status: int) -> Response:
    return Response(json.dumps(payload), status=status, headers={
        "cache-control": "no-store", "content-type": "application/json",
    })


async def _inspect_stage(state: MigrationState, record: dict) -> tuple[str, dict]:
    phase = record["phase"]
    if phase in ("ready", "closed", "resetting") or (phase == "busy" and not record["initial"]):
        # 通常運転中の失敗は投稿済みか判別できない。移行用の復旧では再実行しない。
        raise MigrationBlocked("meeting_transition_blocked")
    await state.load(arming=phase == "hold")
    current = state.checkpoint()
    if phase == "running":
        if current != record["digest"] or await state.get_sync_last_epoch() < int(state.env.MEETING_MIGRATION_START):
            raise MigrationBlocked("meeting_state_changed")
        return "complete", await state.inspect(projected=True)
    if phase == "saving":
        result = await state.inspect(projected=current in (record["partial"], record["digest"]))
        state.recovery_plan(record)
        return "recover", result
    result = await state.inspect()
    if phase == "hold":
        return "arm", result
    if state._approved != record["digest"]:
        raise MigrationBlocked("meeting_state_changed")
    return "retry", result


async def _control_locked(app, operation: str, approved: str, owner: str) -> Response:
    state = MigrationState(app.env, owner, app._require_sync_owner)
    record = await _transition(state, "read")
    if operation in ("check-reset", "reset"):
        if record["phase"] != "hold" or any(not _absent(getattr(app.env, key, None)) for key in (
                "MEETING_MIGRATION_ENDED", "MEETING_MIGRATION_DEFER")):
            raise MigrationBlocked("meeting_transition_blocked")
        await state.load()
        transition = required = "reset"
        result = await state.inspect(reset=True)
    else:
        transition, result = await _inspect_stage(state, record)
        required = {"arm": "resume", "retry": "recover", "recover": "recover", "complete": "complete"}[transition]
    count = await queue_size(state)
    if transition in ("complete", "reset") and count:
        raise MigrationBlocked("meeting_webhook_pending")
    # 操作とDOの実行世代も含め、別の中断や終了に前の承認を流用させない。
    fingerprint = digest([record, transition, state._approved, count])
    await state._check_owner()
    if operation in ("check", "check-reset"):
        if transition == "reset":
            state._check_reset_window()
        target = "closed" if transition == "reset" else _NEXT_PHASE[transition]
        return _response({"ok": True, **result, "phase": record["phase"], "webhooks": count,
                          "action": required, "target": target, "digest": fingerprint}, 200)
    if operation != required or approved != fingerprint:
        raise MigrationBlocked("meeting_digest_changed")
    if transition == "recover":
        for key, value in state.recovery_plan(record).items():
            await state.put_text_if_changed(key, value)
    await state.verify()
    # キューはglobalとは別のDO。照合中にも受け付けているので、遷移直前にも件数を確認する。
    if await queue_size(state) != count:
        raise MigrationBlocked("meeting_webhook_changed")
    if transition == "reset":
        await state.reset_meetings()
        return _response({"ok": True, "phase": "closed", **result}, 200)
    proof = state._approved if transition in ("arm", "retry") else state.checkpoint()
    await _transition(state, transition, owner=owner, digest=proof)
    return _response({"ok": True, "phase": _NEXT_PHASE[transition]}, 200)


async def control(app, request, path: str, method: str) -> Response:
    if not enabled(app.env):
        return _response({"ok": False, "error": "not_found"}, 404)
    if not app._authorized(request):
        return _response({"ok": False, "error": "unauthorized"}, 401)
    if method != "POST":
        return _response({"ok": False, "error": "method_not_allowed"}, 405)
    operation = CONTROL[path]
    if operation == "status":
        try:
            state = MigrationState(app.env)
            record = await _transition(state, "read")
            count = await queue_size(state, require_space=False)
            return _response({"ok": True, "phase": record["phase"], "webhooks": count}, 200)
        except Exception:
            return _response({"ok": False, "error": "meeting_status_unavailable"}, 503)
    approved = str(request.headers.get("X-Migration-Digest") or "")
    if operation not in ("check", "check-reset") and not _HASH.fullmatch(approved):
        return _response({"ok": False, "error": "meeting_digest_required"}, 400)
    lock = await app._acquire_sync_lock(source="meeting-migration")
    owner = lock.get("owner")
    if lock.get("ok") is not True or not owner:
        return _response({"ok": False, "error": "meeting_lock_unavailable"}, 409 if lock.get("locked") else 503)
    try:
        return await _control_locked(app, operation, approved, owner)
    except MigrationBlocked as exc:
        return _response({"ok": False, "error": str(exc)}, 409)
    except Exception:
        return _response({"ok": False, "error": "meeting_check_unavailable"}, 503)
    finally:
        await app._release_sync_lock(owner)
