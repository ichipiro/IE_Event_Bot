import asyncio
import json
import time
from dataclasses import asdict
from datetime import datetime, timezone
from inspect import isawaitable
from uuid import uuid4

from event_settings import (
    EventOptions, MeetingDelivery, SeriesRule, SettingsError, decode_rules, selected_binding, settings_enabled, settings_scope,
    validate_registry,
)


_JS_ABSENT_VALUES = frozenset(("jsnull", "jsundefined"))
_SERIES_INDEX_KEYS = frozenset(("sync:google_recurring", "map:gcal_discord"))
_JOB_WRITE_KEYS = frozenset((
    "qa_cache", "reminder_cache", "cleanup:last_epoch",
    "result:job_qa_check", "result:job_reminder", "result:job_cleanup",
))
_JOB_WRITE_ATTEMPTS = 3


class JobStateWriteError(RuntimeError):
    """通常ジョブのKV保存が回数制限内に成功しなかった。"""


_LEGACY_E2E_MANIFEST_KEYS = {
    "google": "e2e:google_calendar_crud",
    "discord": "e2e:discord_crud",
    "notion": "e2e:notion_crud",
}
_NOTION_BASELINE_PREFIX = "sync:notion_schedule_baseline:"
_NOTION_NOTICE_PREFIX = "sync:notion_schedule_notice:"


def _bool_env(value: str | None, default: bool = False) -> bool:
    """環境変数文字列を bool として解釈する。"""
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _json_text(payload) -> str:
    """JSON 比較/保存用に安定した文字列表現へ正規化する。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class StateStore:
    """
    Workers KV 上の状態アクセスを集約する。
    - 同期カーソル/最終実行時刻の保持
    - Google webhook 重複通知の抑止
    - gcal<->discord/notion マッピング保持
    - ジョブ結果の保存
    """

    def __init__(self, env):
        self.env = env
        self._recent_writes: dict[str, str] = {}

    def enabled(self) -> bool:
        """STATE_KV バインディングの有無を返す。"""
        return getattr(self.env, "STATE_KV", None) is not None

    def _kv(self):
        """内部ヘルパー: KV バインディングを返す。"""
        return getattr(self.env, "STATE_KV", None)

    def _sync_do(self):
        """内部ヘルパー: SyncCoordinator Durable Object namespace を返す。"""
        return getattr(self.env, "SYNC_COORDINATOR", None)

    def e2e_manifest_enabled(self) -> bool:
        """E2E cleanup 所有権用 Durable Object binding の有無を返す。"""
        return self._sync_do() is not None

    @staticmethod
    def _sync_do_stub(do_ns):
        """Durable Object namespace から global stub を取得する。"""
        if do_ns is None:
            return None
        return do_ns.getByName("global")

    @staticmethod
    async def _sync_do_rpc(stub, action: str, payload: dict | None = None):
        """SyncCoordinator RPCをJSON文字列だけで呼び出し、結果辞書を返す。"""
        if stub is None:
            return None
        body = _json_text({"action": action, **(payload or {})})
        result = stub.sync_state(body)
        # Python Workersのbinding wrapperがRPC結果を追加のcoroutineで包む場合がある。
        for _ in range(3):
            if not isawaitable(result):
                break
            result = await result
        if isawaitable(result):
            raise TypeError("sync_state_rpc_awaitable_depth_exceeded")
        try:
            data = json.loads(str(result or "{}"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    async def _kv_text(self, key: str) -> str | None:
        """未設定のJS値と、同じ文字列を含む保存済みデータを区別する。"""
        if key in self._recent_writes:
            return self._recent_writes[key]
        kv = self._kv()
        if kv is None:
            return None
        value = await kv.get(key)
        if value is None or (not isinstance(value, str) and str(value) in _JS_ABSENT_VALUES):
            return None
        return str(value).strip()

    async def get_text(self, key: str) -> str | None:
        """KV から文字列を取得し、未設定値と空文字は None として扱う。"""
        text = await self._kv_text(key)
        return None if text in _JS_ABSENT_VALUES else text or None

    async def put_text(self, key: str, value: str):
        """KV へ文字列を書き込む。"""
        kv = self._kv()
        if kv is None:
            return
        text = str(value)
        if key.startswith(_NOTION_NOTICE_PREFIX):
            try:
                await kv.put(key, text)
            except Exception as exc:
                if "429" not in str(exc):
                    raise
                # 受付と通知への引き継ぎが同じ秒に完了した場合のKV書込み制限。
                await asyncio.sleep(1)
                await kv.put(key, text)
            self._recent_writes[key] = text
            return
        if key not in _JOB_WRITE_KEYS:
            await kv.put(key, text)
            if key.startswith(_NOTION_BASELINE_PREFIX) or key in _SERIES_INDEX_KEYS:
                # 同じ同期内の通知では、KV反映待ちでも直前に保存した選出回とIDを使う。
                self._recent_writes[key] = text
            return
        # 外部通知やarchiveは再実行せず、応答喪失時も同じ値だけを再保存する。
        for attempt in range(_JOB_WRITE_ATTEMPTS):
            try:
                await kv.put(key, text)
                return
            except Exception:
                if attempt == _JOB_WRITE_ATTEMPTS - 1:
                    raise JobStateWriteError("job_kv_write_failed") from None
                await asyncio.sleep(attempt + 1)

    async def put_text_if_changed(self, key: str, value: str) -> bool:
        """現在値と異なる場合だけ KV へ文字列を書き込む。"""
        next_value = str(value)
        current = await self.get_text(key)
        if current == next_value:
            return False
        await self.put_text(key, next_value)
        return True

    async def get_json(self, key: str, default=None):
        """シリーズの照合に使う台帳と対応表は、破損時に空の状態へ戻さない。"""
        strict = key in _SERIES_INDEX_KEYS and settings_enabled(self.env)
        if strict:
            try:
                text = await self._kv_text(key)
            except Exception:
                raise SettingsError("event_settings_unavailable") from None
        else:
            text = await self.get_text(key)
        if text is None:
            return default
        try:
            value = json.loads(text)
        except Exception:
            if strict:
                raise SettingsError("event_settings_registry_invalid") from None
            return default
        if strict:
            if not isinstance(value, dict):
                raise SettingsError("event_settings_registry_invalid")
            if key == "sync:google_recurring":
                validate_registry(value)
            elif any(not gid or gid.strip() != gid or not isinstance(did, str) or not did or did.strip() != did
                     for gid, did in value.items()):
                raise SettingsError("event_settings_registry_invalid")
        return value

    async def put_json(self, key: str, payload):
        """Python オブジェクトを JSON 化して KV へ保存する。"""
        await self.put_text(
            key,
            _json_text(payload),
        )

    async def put_json_if_changed(self, key: str, payload) -> bool:
        """現在値と異なる場合だけ JSON を KV へ保存する。"""
        next_text = _json_text(payload)
        current = await self.get_text(key)
        if current == next_text:
            return False
        await self.put_text(key, next_text)
        return True

    async def _settings_rpc(self, action: str, **fields) -> dict:
        if (not settings_enabled(self.env) or not self.enabled()
                or not _bool_env(getattr(self.env, "SYNC_DO_LOCK_ENABLED", None), default=True)
                or not _bool_env(getattr(self.env, "GOOGLE_RECURRING_NEXT_ONLY", None))):
            raise SettingsError("event_settings_unavailable")
        scope = settings_scope(self.env)
        try:
            result = await self._sync_do_rpc(self._sync_do_stub(self._sync_do()), action, {"scope": scope, **fields})
        except Exception:
            raise SettingsError("event_settings_unavailable") from None
        if not result or result.get("ok") is not True:
            raise SettingsError((result or {}).get("error") or "event_settings_unavailable")
        return result

    async def get_series_rules(self) -> dict[str, SeriesRule]:
        if not settings_enabled(self.env):
            return {}
        result = await self._settings_rpc("get_event_settings")
        return decode_rules(result.get("rules"))

    async def save_series_rule(
        self, series_id: str, revision: int, options: EventOptions, *, setup_entry: dict | None = None,
    ) -> SeriesRule:
        initial = {}
        registry = await self.get_json("sync:google_recurring")
        # 初期化後は空の対応表も保存済み。キーの欠落を未登録の根拠にしない。
        mapping = await self.get_json("map:gcal_discord", {} if setup_entry is None else None)
        if not isinstance(mapping, dict):
            raise SettingsError("event_settings_registry_invalid")
        if registry is not None:
            if (registry.get("calendar_id") != str(getattr(self.env, "GOOGLE_CALENDAR_ID", "")).strip()
                    or series_id not in registry["series"]):
                raise SettingsError("event_settings_registry_invalid")
            entry = registry["series"][series_id]
            binding = selected_binding(entry, mapping)
            if (revision == 0 or setup_entry is not None) and binding["google_id"] and not binding["discord_id"]:
                # 台帳とキューの片方だけが反映待ちでも、初回保存・設定待ち解除には進めない。
                if entry.get("apply_pending"):
                    raise SettingsError("event_settings_binding_pending")
                queue = await self.get_json("sync:google_apply_queue", [] if setup_entry is None else None)
                if not isinstance(queue, list):
                    raise SettingsError("event_settings_registry_invalid")
                for event in queue:
                    if setup_entry is not None:
                        if not isinstance(event, dict) or not isinstance(event.get("id"), str) or not event["id"].strip():
                            raise SettingsError("event_settings_registry_invalid")
                        if event.get("recurringEventId") == series_id:
                            raise SettingsError("event_settings_binding_pending")
                    if isinstance(event, dict) and event.get("id") == binding["google_id"]:
                        raise SettingsError("event_settings_binding_pending")
            if revision == 0:
                initial["binding"] = binding
        if setup_entry is not None:
            # 画面選択後に開催回が切り替わっていれば、古い確認ボタンでは開始しない。
            if (not registry or registry["series"][series_id] != setup_entry or not setup_entry.get("selected_id")
                    or setup_entry.get("apply_pending") or mapping.get(setup_entry["selected_id"])
                    or setup_entry.get("projection", [])[:2] != [False, False] or not setup_entry.get("ical_uid")):
                raise SettingsError("event_settings_conflict")
            initial["setup_uid"] = MeetingDelivery.fingerprint(setup_entry["ical_uid"])
            initial["setup_projection"] = setup_entry["projection"][2]
        result = await self._settings_rpc("save_event_settings", series_id=series_id, revision=revision,
                                          options=asdict(options), **initial)
        return SeriesRule.decode(result.get("rule", {}))

    async def record_initial_registration(self, series_id: str, google_id: str, *, skipped: bool) -> None:
        """設定の初回保存前に、Discord未登録を確認した回だけを識別できるようにする。"""
        await self._settings_rpc("record_event_registration", series_id=series_id, revision=0,
                                 google_id=google_id, skipped=skipped)

    async def start_meeting_registration(self, series_id: str, rule: SeriesRule, google_id: str) -> str:
        claim = uuid4().hex
        await self._settings_rpc("start_meeting_registration", series_id=series_id, revision=rule.revision,
                                 google_id=google_id, previous=[rule.google_id, rule.discord_id], claim=claim)
        return claim

    async def bind_series_event(
        self, series_id: str, rule: SeriesRule, event: dict, discord_id: str, *, registration: str = "",
    ) -> None:
        await self._settings_rpc("bind_event_settings", series_id=series_id, revision=rule.revision,
                                 google_id=event["id"], discord_id=discord_id, registration=registration,
                                 all_day=bool((event.get("start") or {}).get("date")))

    async def start_meeting_post(self, rule: SeriesRule, original: str, schedule: str) -> str:
        claim = uuid4().hex
        await self._settings_rpc("start_meeting_post", revision=rule.revision, google_id=rule.google_id,
                                 discord_id=rule.discord_id, original=original, schedule=schedule, claim=claim)
        return claim

    async def finish_meeting_post(self, rule: SeriesRule, claim: str, original: str, schedule: str) -> None:
        await self._settings_rpc("finish_meeting_post", revision=rule.revision, google_id=rule.google_id,
                                 discord_id=rule.discord_id, original=original, schedule=schedule, claim=claim)

    async def start_meeting_reminder(self, rule: SeriesRule) -> None:
        await self._settings_rpc("start_meeting_reminder", revision=rule.revision, google_id=rule.google_id,
                                 discord_id=rule.discord_id)

    async def get_e2e_manifest(self, service: str) -> dict | None:
        """E2E cleanup manifest を強整合な Durable Object から取得する。"""
        do_ns = self._sync_do()
        if do_ns is None:
            raise RuntimeError("e2e_manifest_durable_object_required")
        result = await self._sync_do_rpc(
            self._sync_do_stub(do_ns),
            "get_e2e_manifest",
            {"service": str(service or "")},
        )
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise RuntimeError("e2e_manifest_read_failed")
        manifest = result.get("manifest")
        if manifest is None:
            return None
        if not isinstance(manifest, dict):
            raise RuntimeError("e2e_manifest_read_failed")
        return manifest

    async def put_e2e_manifest(self, service: str, payload: dict) -> None:
        """E2E cleanup manifest を強整合な Durable Object へ保存する。"""
        do_ns = self._sync_do()
        if do_ns is None:
            raise RuntimeError("e2e_manifest_durable_object_required")
        if not isinstance(payload, dict):
            raise RuntimeError("e2e_manifest_invalid_payload")
        result = await self._sync_do_rpc(
            self._sync_do_stub(do_ns),
            "put_e2e_manifest",
            {
                "service": str(service or ""),
                "manifest_json": _json_text(payload),
            },
        )
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise RuntimeError("e2e_manifest_write_failed")

    async def put_e2e_delta_checkpoint(self, owner: dict, checkpoint: dict) -> None:
        """所有runのsnapshotとqueueを、直前revision一致時だけ一括保存する。"""
        do_ns = self._sync_do()
        if do_ns is None:
            raise RuntimeError("e2e_manifest_durable_object_required")
        result = await self._sync_do_rpc(
            self._sync_do_stub(do_ns), "put_e2e_delta_checkpoint",
            {"owner": owner, "checkpoint": checkpoint},
        )
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise RuntimeError("e2e_delta_checkpoint_write_failed")

    async def claim_e2e_delta_resume(self, owner: dict) -> bool:
        """保存段階とrevisionが一致するrunの続行をDO上で一度だけ取得する。"""
        do_ns = self._sync_do()
        if do_ns is None:
            raise RuntimeError("e2e_manifest_durable_object_required")
        result = await self._sync_do_rpc(
            self._sync_do_stub(do_ns), "claim_e2e_delta_resume", {"owner": owner},
        )
        return isinstance(result, dict) and result.get("ok") is True

    async def pause_e2e_delta_resume(self, owner: dict, stages: dict, retries: dict) -> None:
        """更新完了のcheckpointと検証結果を確認して、次のrequestへ引き継ぐ。"""
        do_ns = self._sync_do()
        if do_ns is None:
            raise RuntimeError("e2e_manifest_durable_object_required")
        result = await self._sync_do_rpc(
            self._sync_do_stub(do_ns), "pause_e2e_delta_resume",
            {"owner": owner, "stages": stages, "retries": retries},
        )
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise RuntimeError("e2e_delta_pause_failed")

    async def attach_e2e_webhook_watch(
        self,
        *,
        run_id: str,
        channel_id: str,
        resource_id: str,
        expiration: str,
        watch_status: int,
    ) -> bool:
        """watch応答をrun所有manifestへ原子的に紐付ける。"""
        do_ns = self._sync_do()
        if do_ns is None:
            raise RuntimeError("e2e_manifest_durable_object_required")
        result = await self._sync_do_rpc(
            self._sync_do_stub(do_ns),
            "attach_e2e_webhook_watch",
            {
                "run_id": str(run_id or ""),
                "channel_id": str(channel_id or ""),
                "resource_id": str(resource_id or ""),
                "expiration": str(expiration or ""),
                "watch_status": watch_status,
            },
        )
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise RuntimeError("e2e_webhook_watch_attach_failed")
        return result.get("notification_received") is True

    async def record_e2e_webhook_delivery(
        self,
        *,
        channel_id: str,
        resource_id: str,
        resource_state: str,
        message_number: str,
    ) -> bool:
        """有効なrun所有watchへのGoogle初回通知だけを原子的に記録する。"""
        do_ns = self._sync_do()
        if do_ns is None:
            raise RuntimeError("e2e_manifest_durable_object_required")
        result = await self._sync_do_rpc(
            self._sync_do_stub(do_ns),
            "record_e2e_webhook_delivery",
            {
                "channel_id": str(channel_id or ""),
                "resource_id": str(resource_id or ""),
                "resource_state": str(resource_state or ""),
                "message_number": str(message_number or ""),
            },
        )
        if isinstance(result, dict) and result.get("ok") is True:
            if type(result.get("accepted")) is not bool:
                raise RuntimeError("e2e_webhook_delivery_record_failed")
            return result["accepted"]
        if isinstance(result, dict) and result.get("error") in {
            "inactive_e2e_webhook_delivery",
            "e2e_webhook_delivery_target_mismatch",
            "e2e_webhook_delivery_resource_mismatch",
            "e2e_webhook_delivery_notification_mismatch",
            "invalid_e2e_webhook_resource_id",
        }:
            return False
        raise RuntimeError("e2e_webhook_delivery_record_failed")

    async def attach_e2e_webhook_change_watch(
        self,
        *,
        run_id: str,
        channel_id: str,
        resource_id: str,
        expiration: str,
        watch_status: int,
    ) -> bool:
        """変更通知E2Eのwatch応答をrun所有manifestへ原子的に紐付ける。"""
        result = await self._e2e_webhook_change_rpc(
            "attach_e2e_webhook_change_watch",
            {
                "run_id": str(run_id or ""),
                "channel_id": str(channel_id or ""),
                "resource_id": str(resource_id or ""),
                "expiration": str(expiration or ""),
                "watch_status": watch_status,
            },
        )
        if result.get("ok") is not True:
            raise RuntimeError("e2e_webhook_change_watch_attach_failed")
        return result.get("notification_received") is True

    async def record_e2e_webhook_change_sync(
        self,
        *,
        channel_id: str,
        resource_id: str,
        resource_state: str,
        message_number: str,
    ) -> bool:
        """変更通知E2Eのwatch所有者へ届いた初回syncだけを記録する。"""
        result = await self._e2e_webhook_change_rpc(
            "record_e2e_webhook_change_sync",
            {
                "channel_id": str(channel_id or ""),
                "resource_id": str(resource_id or ""),
                "resource_state": str(resource_state or ""),
                "message_number": str(message_number or ""),
            },
        )
        if result.get("ok") is True and type(result.get("accepted")) is bool:
            return result["accepted"]
        if str(result.get("error") or "") in {
            "inactive_e2e_webhook_change",
            "e2e_webhook_change_target_mismatch",
            "e2e_webhook_change_resource_mismatch",
            "e2e_webhook_change_sync_mismatch",
            "invalid_e2e_webhook_change_resource_id",
        }:
            return False
        raise RuntimeError("e2e_webhook_change_sync_record_failed")

    async def prepare_e2e_webhook_change(
        self,
        *,
        run_id: str,
        updated_min: str,
    ) -> None:
        """event更新前のcursorと実行予定を原子的に記録する。"""
        result = await self._e2e_webhook_change_rpc(
            "prepare_e2e_webhook_change",
            {"run_id": str(run_id or ""), "updated_min": str(updated_min or "")},
        )
        if result.get("ok") is not True:
            raise RuntimeError("e2e_webhook_change_prepare_failed")

    async def record_e2e_webhook_change_update(
        self,
        *,
        run_id: str,
        update_status: int,
    ) -> None:
        """Google event更新のHTTP statusをrun所有manifestへ記録する。"""
        result = await self._e2e_webhook_change_rpc(
            "record_e2e_webhook_change_update",
            {"run_id": str(run_id or ""), "update_status": update_status},
        )
        if result.get("ok") is not True:
            raise RuntimeError("e2e_webhook_change_update_record_failed")

    async def claim_e2e_webhook_change(
        self,
        *,
        channel_id: str,
        resource_id: str,
        resource_state: str,
        message_number: str,
    ) -> dict[str, bool]:
        """run所有watchの最初のexists通知だけをdispatch用にclaimする。"""
        result = await self._e2e_webhook_change_rpc(
            "claim_e2e_webhook_change",
            {
                "channel_id": str(channel_id or ""),
                "resource_id": str(resource_id or ""),
                "resource_state": str(resource_state or ""),
                "message_number": str(message_number or ""),
            },
        )
        if result.get("ok") is True and all(
            type(result.get(key)) is bool for key in ("accepted", "duplicate")
        ):
            return {
                "accepted": result["accepted"],
                "duplicate": result["duplicate"],
            }
        if str(result.get("error") or "") in {
            "inactive_e2e_webhook_change",
            "e2e_webhook_change_target_mismatch",
            "e2e_webhook_change_resource_mismatch",
            "e2e_webhook_change_notification_mismatch",
            "invalid_e2e_webhook_change_resource_id",
        }:
            return {"accepted": False, "duplicate": False}
        raise RuntimeError("e2e_webhook_change_claim_failed")

    async def complete_e2e_webhook_change(
        self,
        *,
        run_id: str,
        channel_id: str,
        resource_id: str,
        message_number: str,
        dispatch: dict,
    ) -> None:
        """claimしたexists通知の同期dispatch結果を一度だけ確定する。"""
        result = await self._e2e_webhook_change_rpc(
            "complete_e2e_webhook_change",
            {
                "run_id": str(run_id or ""),
                "channel_id": str(channel_id or ""),
                "resource_id": str(resource_id or ""),
                "message_number": str(message_number or ""),
                **dict(dispatch or {}),
            },
        )
        if result.get("ok") is not True:
            raise RuntimeError("e2e_webhook_change_complete_failed")

    async def _e2e_webhook_change_rpc(self, action: str, payload: dict) -> dict:
        """変更通知E2E用のDurable Object RPCをfail closedで呼び出す。"""
        do_ns = self._sync_do()
        if do_ns is None:
            raise RuntimeError("e2e_manifest_durable_object_required")
        result = await self._sync_do_rpc(
            self._sync_do_stub(do_ns),
            action,
            payload,
        )
        if not isinstance(result, dict):
            raise RuntimeError("e2e_webhook_change_rpc_failed")
        return result

    async def get_legacy_e2e_manifest(self, service: str) -> dict | None:
        """旧KV manifestを移行判定専用に読む。所有権の正本にはしない。"""
        key = _LEGACY_E2E_MANIFEST_KEYS.get(str(service or "").strip().lower())
        if key is None:
            raise RuntimeError("invalid_e2e_manifest_service")
        value = await self.get_json(key, None)
        return value if isinstance(value, dict) else None

    async def claim_google_message(self, channel_id: str, message_number: str,
                                   lease_seconds: float, *, owner_run_id: str = "") -> dict:
        """処理済み通知と期限付き処理中通知を区別する。DO障害時はKVへ逃がさない。"""
        if not channel_id or not message_number:
            return {"status": "skipped"}
        claim = {"channel_id": channel_id, "message_number": message_number,
                 "claim_owner": uuid4().hex, "owner_run_id": owner_run_id}
        do_ns = self._sync_do()
        if do_ns is None:
            # 旧KV専用構成は処理済み判定だけを維持する。強整合の排他はDOが担う。
            seen = await self.get_text(f"gcal_msg:{channel_id}:{message_number}")
            return {**claim, "status": "duplicate" if seen is not None else "claimed"}
        result = await self._sync_do_rpc(self._sync_do_stub(do_ns), "claim_google_message",
                                         {**claim, "lease_seconds": lease_seconds})
        if not result or result.get("ok") is not True or result.get("status") not in ("claimed", "busy", "duplicate"):
            raise RuntimeError("google_message_claim_failed")
        return {**claim, "status": result["status"]}

    async def finish_google_message(self, claim: dict, *, succeeded: bool) -> None:
        """自分の処理中通知だけを成功確定または再試行可能に戻す。"""
        if claim.get("status") != "claimed":
            return
        do_ns = self._sync_do()
        if do_ns is None:
            if succeeded:
                await self.put_text(f"gcal_msg:{claim['channel_id']}:{claim['message_number']}", "1")
            return
        result = await self._sync_do_rpc(self._sync_do_stub(do_ns), "finish_google_message", {
            **claim, "succeeded": succeeded,
            "ttl_seconds": self.google_message_dedupe_ttl_seconds(self.env),
        })
        if not result or result.get("ok") is not True:
            raise RuntimeError("google_message_finish_failed")

    async def mark_google_message_seen(self, channel_id: str, message_number: str) -> bool:
        """
        Google webhook 重複通知抑止用。
        返り値:
            True: 既に処理済み
            False: 未処理だったので今回マークした
        """
        if not channel_id or not message_number:
            return False
        do_ns = self._sync_do()
        if do_ns is not None:
            stub = self._sync_do_stub(do_ns)
            result = await self._sync_do_rpc(
                stub,
                "mark_google_message_seen",
                {
                    "channel_id": channel_id,
                    "message_number": message_number,
                    "ttl_seconds": self.google_message_dedupe_ttl_seconds(self.env),
                },
            )
            if isinstance(result, dict) and "duplicate" in result:
                return bool(result.get("duplicate"))
        key = f"gcal_msg:{channel_id}:{message_number}"
        # 存在確認
        existing = await self.get_text(key)
        if existing is not None:
            return True
        await self.put_text(key, "1")
        return False

    async def mark_e2e_google_message_seen(
        self,
        channel_id: str,
        message_number: str,
        owner_run_id: str,
    ) -> bool:
        """E2E所有者付きのGoogle webhook重複状態を強整合に記録する。"""
        do_ns = self._sync_do()
        if do_ns is None:
            raise RuntimeError("e2e_google_message_durable_object_required")
        result = await self._sync_do_rpc(
            self._sync_do_stub(do_ns),
            "mark_google_message_seen",
            {
                "channel_id": str(channel_id or ""),
                "message_number": str(message_number or ""),
                "owner_run_id": str(owner_run_id or ""),
                "ttl_seconds": self.google_message_dedupe_ttl_seconds(self.env),
            },
        )
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise RuntimeError("e2e_google_message_mark_failed")
        if type(result.get("duplicate")) is not bool:
            raise RuntimeError("e2e_google_message_mark_failed")
        return result["duplicate"]

    async def clear_e2e_google_message_seen(
        self,
        channel_id: str,
        message_number: str,
        owner_run_id: str,
    ) -> bool:
        """所有runが一致するE2E webhook重複状態だけを削除する。"""
        do_ns = self._sync_do()
        if do_ns is None:
            raise RuntimeError("e2e_google_message_durable_object_required")
        result = await self._sync_do_rpc(
            self._sync_do_stub(do_ns),
            "clear_e2e_google_message_seen",
            {
                "channel_id": str(channel_id or ""),
                "message_number": str(message_number or ""),
                "owner_run_id": str(owner_run_id or ""),
            },
        )
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise RuntimeError("e2e_google_message_clear_failed")
        if type(result.get("cleared")) is not bool:
            raise RuntimeError("e2e_google_message_clear_failed")
        return result["cleared"]

    async def get_sync_updated_min(self) -> str | None:
        """Google差分同期カーソル(updatedMin)を取得する。"""
        return await self.get_text("sync:updated_min")

    async def set_sync_updated_min(self, updated_min: str):
        """Google差分同期カーソル(updatedMin)を保存する。"""
        if updated_min:
            await self.put_text_if_changed("sync:updated_min", str(updated_min))

    async def get_sync_last_epoch(self) -> float:
        """最後に同期成功した時刻(epoch秒)を取得する。"""
        do_ns = self._sync_do()
        if do_ns is not None:
            stub = self._sync_do_stub(do_ns)
            result = await self._sync_do_rpc(stub, "get_sync_last_epoch")
            try:
                return float((result or {}).get("last_epoch") or 0.0)
            except Exception:
                return 0.0
        text = await self.get_text("sync:last_epoch")
        if not text:
            return 0.0
        try:
            return float(text)
        except Exception:
            return 0.0

    async def set_sync_last_epoch_now(self):
        """最後の同期時刻を現在時刻で更新する。"""
        now_epoch = time.time()
        do_ns = self._sync_do()
        if do_ns is not None:
            stub = self._sync_do_stub(do_ns)
            await self._sync_do_rpc(stub, "set_sync_last_epoch", {"last_epoch": now_epoch})
            return
        await self.put_text("sync:last_epoch", str(now_epoch))

    async def should_skip_sync_by_cooldown(self, interval_seconds: float) -> bool:
        """クールダウン判定。直近実行から interval 未満なら True。"""
        if interval_seconds <= 0:
            return False
        now = time.time()
        last_epoch = await self.get_sync_last_epoch()
        return (now - last_epoch) < interval_seconds

    async def get_gcal_discord_map(self) -> dict:
        """GoogleイベントID -> DiscordイベントID の対応表を取得する。"""
        value = await self.get_json("map:gcal_discord", {})
        return value if isinstance(value, dict) else {}

    async def set_gcal_discord_map(self, data: dict):
        """GoogleイベントID -> DiscordイベントID の対応表を保存する。"""
        await self.put_json_if_changed("map:gcal_discord", data or {})

    async def get_gcal_notion_map(self) -> dict:
        """GoogleイベントID -> NotionページID の対応表を取得する。"""
        value = await self.get_json("map:gcal_notion", {"internal": {}, "external": {}})
        if not isinstance(value, dict):
            return {"internal": {}, "external": {}}
        value.setdefault("internal", {})
        value.setdefault("external", {})
        return value

    async def set_gcal_notion_map(self, data: dict):
        """GoogleイベントID -> NotionページID の対応表を保存する。"""
        payload = data if isinstance(data, dict) else {"internal": {}, "external": {}}
        payload.setdefault("internal", {})
        payload.setdefault("external", {})
        await self.put_json_if_changed("map:gcal_notion", payload)

    async def get_discord_snapshot(self) -> dict:
        """Discordポーリング差分検知用スナップショットを取得する。"""
        value = await self.get_json("discord:snapshot", {})
        return value if isinstance(value, dict) else {}

    async def set_discord_snapshot(self, data: dict):
        """Discordポーリング差分検知用スナップショットを保存する。"""
        await self.put_json_if_changed("discord:snapshot", data or {})

    async def set_last_result(self, op_name: str, payload: dict):
        """ジョブ/同期結果を `result:<op_name>` に保存する。"""
        if not op_name:
            return
        existing = await self.get_last_result(op_name)
        min_interval = self.result_write_min_interval_seconds(self.env)
        if isinstance(existing, dict):
            existing_payload = existing.get("payload") or {}
            existing_updated_at = str(existing.get("updated_at") or "")
            try:
                existing_dt = datetime.fromisoformat(existing_updated_at.replace("Z", "+00:00"))
            except Exception:
                existing_dt = None
            if existing_payload == (payload or {}) and existing_dt is not None:
                elapsed = (datetime.now(timezone.utc) - existing_dt).total_seconds()
                if elapsed < min_interval:
                    return
        now_iso = datetime.now(timezone.utc).isoformat()
        data = {
            "updated_at": now_iso,
            "payload": payload or {},
        }
        await self.put_json_if_changed(f"result:{op_name}", data)

    async def get_last_result(self, op_name: str):
        """`result:<op_name>` の最新結果を取得する。"""
        if not op_name:
            return None
        value = await self.get_json(f"result:{op_name}", None)
        return value if isinstance(value, dict) else None

    @staticmethod
    def result_write_min_interval_seconds(env) -> float:
        """同一内容の last_result を再保存する最小間隔を返す。"""
        raw = getattr(env, "KV_RESULT_MIN_WRITE_SECONDS", "3600")
        try:
            return max(0.0, float(raw))
        except Exception:
            return 3600.0

    @staticmethod
    def google_message_dedupe_ttl_seconds(env) -> float:
        """Google webhook 重複抑止の保持秒数を返す。"""
        raw = getattr(env, "GCAL_DEDUPE_TTL_SECONDS", "86400")
        try:
            return max(60.0, float(raw))
        except Exception:
            return 86400.0

    @staticmethod
    def is_kv_sync_cooldown_enabled(env) -> bool:
        """同期クールダウン機能の有効/無効を返す。"""
        return _bool_env(getattr(env, "KV_SYNC_COOLDOWN_ENABLED", "true"), default=True)

    @staticmethod
    def is_gcal_dedupe_enabled(env) -> bool:
        """Google webhook 重複抑止機能の有効/無効を返す。"""
        return _bool_env(getattr(env, "KV_GCAL_DEDUPE_ENABLED", "true"), default=True)
