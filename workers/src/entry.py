import asyncio
import json
import math
import time
from hmac import compare_digest
from inspect import isawaitable
from typing import Any
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from workers import Response, WorkerEntrypoint

import meeting_migration as migration
from discord_notion_sync import run_discord_notion_poll_sync
from google_auth import describe_google_auth_sources, set_google_access_token
from google_apply_sync import apply_google_events
from google_calendar_sync import run_google_delta_fetch
from google_recurring import RECURRING_STATE_KEY
from google_watch import ensure_watch_active
from health_checks import run_connectivity_checks
from jobs import run_auto_clean_job, run_day_before_reminder_job, run_qa_notification_job
from notion_schedule_requests import ScheduleBatch, apply_notion_schedule_requests
from state import JobStateWriteError, StateStore
from sync_lock_do import SyncCoordinator
from sync_lock_release import (
    _RPC_TIMEOUT_SECONDS, _recover_release, _release_error_type, _release_retry_blocked,
)


def _json_response(payload: dict, status: int = 200) -> Response:
    """JSON レスポンスを統一フォーマットで返す。"""
    return Response(
        json.dumps(payload, ensure_ascii=False),
        status=status,
        headers={"content-type": "application/json; charset=utf-8"},
    )


def _header(request, name: str) -> str | None:
    """HTTP ヘッダ値を trim して取得する。未設定時は None。"""
    value = request.headers.get(name)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _bool_env(value: str | None, default: bool = False) -> bool:
    """環境変数文字列を bool として解釈する。"""
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _detail_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {"ok": bool(value)}


async def _save_job_result(state, name: str, payload: dict) -> dict:
    if state.enabled():
        try:
            await state.set_last_result(name, payload)
        except JobStateWriteError as exc:
            return {**payload, "ok": False, "error": str(exc)}
    return payload


def _gcal_webhook_token_status(env, request) -> int:
    """Google webhook channel tokenを検証し、成功時は0を返す。"""
    required_token = str(getattr(env, "GCAL_WEBHOOK_TOKEN", "") or "").strip()
    if not required_token:
        return 503
    channel_token = _header(request, "X-Goog-Channel-Token")
    if not channel_token or not compare_digest(
        channel_token.encode("utf-8"),
        required_token.encode("utf-8"),
    ):
        return 401
    return 0


class SyncLockLost(Exception):
    """同期の途中でロック期限または所有者を失った。"""


class Default(WorkerEntrypoint):
    """
    Worker のエントリポイント。
    - HTTP ルーティング（fetch）
    - 定期ジョブ実行（scheduled）
    - 同期ディスパッチ制御（cooldown / lock / mode）
    """

    async def fetch(self, request):
        """
        HTTP エンドポイントを振り分ける。
        - 管理/ジョブ系は `_authorized` で保護
        - 成功/失敗の要約は `state.set_last_result` に保存
        - `/gcal/webhook` は dedupe 後に sync dispatch を呼ぶ
        """
        parsed_url = urlparse(request.url)
        path = parsed_url.path
        method = str(request.method or "GET").upper()
        state = StateStore(self.env)

        # ヘルスチェック
        if path == "/health" and method == "GET":
            return _json_response(
                {
                    "ok": True,
                    "kv_state_enabled": state.enabled(),
                }
            )

        if path == "/admin/history-backfill":
            return await self._history_backfill(request, method, state)
        
        if path in migration.CONTROL:
            return await migration.control(self, request, path, method)
        if path in migration.WRITERS and migration.enabled(self.env):
            if not self._authorized(request):
                return Response("unauthorized", status=401)
            phase = await migration.phase(self.env)
            if phase != "running" and not (phase == "ready" and path in migration.FULL_SYNC):
                return _json_response({"ok": False, "error": "meeting_migration_hold"}, 503)

        # 手動同期の入口
        if path in ("/sync/all", "/gcal/sync"):
            if not self._authorized(request):
                return Response("unauthorized", status=401)
            return await self._run_sync_dispatch(request, state, source="manual")

        # Discord → Notion のポーリング同期を実行
        if path == "/sync/discord-notion":
            if not self._authorized(request):
                return Response("unauthorized", status=401)
            result, status = await self._run_discord_sync(state, source="manual-discord-notion")
            return _json_response(result, status=status)

        # 管理API経由で Google access token を手動登録する入口
        if path == "/admin/google-token":
            if not self._authorized(request):
                return Response("unauthorized", status=401)
            if method != "POST":
                return _json_response({"ok": False, "error": "method_not_allowed"}, status=405)
            body_text = await request.text()
            try:
                payload = json.loads(body_text or "{}")
            except Exception:
                payload = {}
            token = str((payload or {}).get("access_token") or "").strip()
            expires_in = (payload or {}).get("expires_in")
            ok = await set_google_access_token(state, token, expires_in)
            return _json_response({"ok": ok}, status=200 if ok else 400)
        
        # Google Calendar watch を ensure する
        if path == "/admin/gcal/watch/ensure":
            if not self._authorized(request):
                return Response("unauthorized", status=401)
            result = await ensure_watch_active(self.env, state)
            if state.enabled() and str(result.get("action") or "") != "noop_valid":
                await state.set_last_result("gcal_watch_ensure", result)
            return _json_response(result, status=200 if result.get("ok") else 500)

        # 移行状況・システム状態の確認API
        if path == "/admin/migration-status":
            if not self._authorized(request):
                return Response("unauthorized", status=401)
            include_checks = self._to_bool_query(parsed_url.query, "include_checks")
            if include_checks and await migration.phase(self.env) not in ("off", "running"):
                return _json_response({"ok": False, "error": "meeting_migration_hold"}, 503)
            status_payload = await self._migration_status(state, include_checks=include_checks)
            return _json_response(status_payload, status=200)

        if path == "/admin/external-events/preview":
            if not self._authorized(request):
                return Response("unauthorized", status=401)
            if method != "POST":
                return _json_response({"ok": False, "error": "method_not_allowed"}, status=405)
            from external_events import preview_external_events

            query = parse_qs(parsed_url.query, keep_blank_values=True)
            values = query.get("through_year", [])
            year = values[0] if len(query) == len(values) == 1 else ""
            result, status = await preview_external_events(self.env, year)
            return Response(json.dumps(result), status=status, headers={
                "content-type": "application/json; charset=utf-8", "cache-control": "no-store",
            })

        if path in ("/admin/discord/calendar/register", "/admin/discord/event-settings/register"):
            if not self._authorized(request):
                return Response("unauthorized", status=401)
            if method != "POST":
                return _json_response({"ok": False, "error": "method_not_allowed"}, status=405)

            from discord_calendar_registration import register_calendar_command

            if path == "/admin/discord/event-settings/register":
                if not _bool_env(getattr(self.env, "EVENT_SETTINGS_ENABLED", None)):
                    return _json_response({"ok": False, "error": "event_settings_disabled"}, status=503)
                result, status = await register_calendar_command(self.env, settings=True)
            else:
                result, status = await register_calendar_command(self.env)
            return _json_response(result, status=status)

        # Google Calendar webhook 通知の受信口
        if path == "/gcal/webhook":
            if str(request.method or "GET").upper() != "POST":
                return _json_response({"ok": False, "error": "method_not_allowed"}, status=405)
            token_status = _gcal_webhook_token_status(self.env, request)
            if token_status:
                return Response("webhook unavailable" if token_status == 503 else "unauthorized", status=token_status)
            if getattr(self.env, "SYNC_COORDINATOR", None) is not None:
                from google_webhook_queue import enqueue
                return await enqueue(self.env, request)
            if migration.enabled(self.env):
                return Response("webhook unavailable", status=503)
            return await self._handle_gcal_webhook(request, state)

        if path == "/discord/interactions":
            from discord_calendar_interactions import handle_calendar_interaction

            payload, status = await handle_calendar_interaction(
                self.env, getattr(self, "ctx", None), request, method=method,
            )
            return _json_response(payload, status=status)

        if path == "/calendar":
            # 旧版では件名で非表示だった外部行を、設定照合前の公開画面に出さない。
            if await migration.phase(self.env) not in ("off", "running"):
                return Response("unavailable", status=503, headers={"cache-control": "no-store"})
            from discord_calendar_web import serve_calendar_web

            return await serve_calendar_web(self.env, request, method=method)

        if path in ("/", "/activity", "/activity.js", "/activity.css"):
            from discord_calendar_activity import calendar_activity_enabled, serve_calendar_activity

            if path != "/" or calendar_activity_enabled(self.env):
                return await serve_calendar_activity(self.env, request, path=path, method=method)

        # Q&A 未回答更新通知ジョブを実行
        if path == "/jobs/qa-check":
            if not self._authorized(request):
                return Response("unauthorized", status=401)
            detail = _detail_dict(await run_qa_notification_job(self.env, state, return_detail=True))
            payload = await _save_job_result(state, "job_qa_check", {"mode": "native", **detail})
            return _json_response(payload, status=200 if payload.get("ok") else 500)
        
        # 前日・当日リマインドジョブを実行
        if path == "/jobs/reminder":
            if not self._authorized(request):
                return Response("unauthorized", status=401)
            detail = _detail_dict(await self._run_reminder(state))
            if migration.enabled(self.env) and not detail.get("ok"):
                return _json_response(detail, 503)
            payload = await _save_job_result(state, "job_reminder", {"mode": "native", **detail})
            return _json_response(payload, status=200 if payload.get("ok") else 500)

        # Notion cleanup ジョブを実行
        if path == "/jobs/cleanup":
            if not self._authorized(request):
                return Response("unauthorized", status=401)
            detail = _detail_dict(await run_auto_clean_job(self.env, state, return_detail=True))
            payload = await _save_job_result(state, "job_cleanup", {"mode": "native", **detail})
            return _json_response(payload, status=200 if payload.get("ok") else 500)
        """
        全部まとめて実行する。
        手順:
        1) 同期ディスパッチ
        2) QA通知
        3) 前日・当日リマインド
        4) クリーンアップ
        """
        if path == "/jobs/run-all":
            if not self._authorized(request):
                return Response("unauthorized", status=401)
            sync_response = await self._run_sync_dispatch(request, state, source="jobs")
            sync_ok = int(sync_response.status) < 300
            if migration.enabled(self.env) and not sync_ok:
                return sync_response
            qa_detail = _detail_dict(
                await run_qa_notification_job(self.env, state, return_detail=True)
            )
            qa_ok = bool(qa_detail.get("ok"))
            reminder_detail = _detail_dict(await self._run_reminder(state))
            reminder_ok = bool(reminder_detail.get("ok"))
            if migration.enabled(self.env) and not reminder_ok:
                return _json_response(reminder_detail, 503)
            cleanup_detail = _detail_dict(
                await run_auto_clean_job(self.env, state, return_detail=True)
            )
            cleanup_ok = bool(cleanup_detail.get("ok"))
            all_ok = sync_ok and qa_ok and reminder_ok and cleanup_ok
            if state.enabled():
                await state.set_last_result(
                    "job_run_all",
                    {
                        "ok": all_ok,
                        "sync_ok": sync_ok,
                        "qa": qa_detail,
                        "reminder": reminder_detail,
                        "cleanup": cleanup_detail,
                    },
                )
            return _json_response(
                {
                    "ok": all_ok,
                    "sync_ok": sync_ok,
                    "qa": qa_detail,
                    "reminder": reminder_detail,
                    "cleanup": cleanup_detail,
                },
                status=200 if all_ok else 500,
            )
        
        # 未定義 -> 404 フォールバック
        return _json_response(
            {
                "ok": False,
                "error": "not_found",
                "path": path,
            },
            status=404,
        )

    async def scheduled(self, controller, env, ctx):
        """
        Cron Trigger 実行エントリ。
        有効化フラグに応じて sync / watch / jobs を順に実行し、
        実行結果を配列で返す。
        controller, env, ctx は Workers の scheduled handler で渡される引数。
        """
        phase = await migration.phase(self.env)
        if phase == "hold":
            return []
        # 全体同期を実行するかどうか
        run_sync = _bool_env(getattr(self.env, "CRON_ENABLE_SYNC", "true"), default=True)
        # Discord -> Notion のポーリング同期を実行するかどうか
        run_discord_notion_sync = _bool_env(
            getattr(self.env, "CRON_ENABLE_DISCORD_NOTION_SYNC", "false"),
            default=False,
        )
        # Google Calendar watch の ensure をするかどうか
        run_watch_ensure = _bool_env(
            getattr(self.env, "CRON_ENABLE_GCAL_WATCH_ENSURE", "false"),
            default=False,
        )
        # Q&A 通知ジョブを走らせるかどうか
        run_qa = _bool_env(getattr(self.env, "CRON_ENABLE_QA", "true"), default=True)
        # 前日・当日リマインドジョブを走らせるかどうか
        run_reminder = _bool_env(
            getattr(self.env, "CRON_ENABLE_REMINDER", "true"),
            default=True,
        )
        # Notion cleanup ジョブを走らせるかどうか
        run_cleanup = _bool_env(
            getattr(self.env, "CRON_ENABLE_AUTO_CLEAN", "true"),
            default=True,
        )

        results = [] # 結果配列
        # 全体同期を実行
        if run_sync:
            sync_response = await self._run_sync_dispatch(None, StateStore(self.env), source="cron")
            results.append(
                {
                    "path": "/sync/all",
                    "ok": int(sync_response.status) < 300,
                    "status": int(sync_response.status),
                }
            )
            if phase != "off" and int(sync_response.status) >= 300:
                return results
        if phase == "ready":
            # 初回反映の完了を確認してから、次の起動で通知等を再開する。
            return results
        if run_discord_notion_sync:
            result, _ = await self._run_discord_sync(StateStore(self.env), source="cron-discord-notion")
            result["path"] = "/sync/discord-notion"
            results.append(result)
            if phase != "off" and not result.get("ok"):
                return results
        if run_watch_ensure:
            watch_result = _detail_dict(await ensure_watch_active(self.env, StateStore(self.env)))
            watch_result["path"] = "/admin/gcal/watch/ensure"
            results.append(watch_result)
            if StateStore(self.env).enabled() and str(watch_result.get("action") or "") != "noop_valid":
                await StateStore(self.env).set_last_result("gcal_watch_ensure", watch_result)
        if run_qa:
            qa_detail = _detail_dict(
                await run_qa_notification_job(
                    self.env,
                    StateStore(self.env),
                    return_detail=True,
                )
            )
            payload = await _save_job_result(
                StateStore(self.env), "job_qa_check", {"mode": "native", "source": "cron", **qa_detail},
            )
            ok = bool(payload.get("ok"))
            results.append({"ok": ok, "path": "/jobs/qa-check", "status": 200 if ok else 500})
        if run_reminder:
            reminder_detail = _detail_dict(await self._run_reminder(StateStore(self.env)))
            if phase != "off" and not reminder_detail.get("ok"):
                results.append({"ok": False, "path": "/jobs/reminder", "status": 503})
                return results
            payload = await _save_job_result(
                StateStore(self.env), "job_reminder", {"mode": "native", "source": "cron", **reminder_detail},
            )
            ok = bool(payload.get("ok"))
            results.append({"ok": ok, "path": "/jobs/reminder", "status": 200 if ok else 500})
        if run_cleanup:
            cleanup_detail = _detail_dict(
                await run_auto_clean_job(
                    self.env,
                    StateStore(self.env),
                    return_detail=True,
                )
            )
            payload = await _save_job_result(
                StateStore(self.env), "job_cleanup", {"mode": "native", "source": "cron", **cleanup_detail},
            )
            ok = bool(payload.get("ok"))
            results.append({"ok": ok, "path": "/jobs/cleanup", "status": 200 if ok else 500})
        return results

    async def _run_reminder(self, state):
        if not migration.enabled(self.env):
            return await run_day_before_reminder_job(self.env, state, return_detail=True)
        # 移行中はreminder_cacheも同期と同じ照合対象に含める。
        lock = await self._acquire_sync_lock(source="meeting-reminder")
        owner = lock.get("owner")
        if lock.get("ok") is not True or not owner:
            return {"ok": False, "error": "meeting_lock_unavailable"}
        try:
            state = await migration.load_approved(self, owner)
            detail = await state.run_reminder()
            await migration.finish(state, owner)
            return detail
        except migration.MigrationBlocked as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:
            return {"ok": False, "error": "meeting_reminder_failed"}
        finally:
            await self._release_sync_lock(owner)

    async def _handle_gcal_webhook(
        self,
        request,
        state: StateStore,
        *,
        google_applier=None,
    ):
        """Google webhook の認証、重複抑止、同期起動を処理する。"""
        method = str(request.method or "GET").upper()
        if method != "POST":
            return _json_response({"ok": False, "error": "method_not_allowed"}, status=405)

        token_status = _gcal_webhook_token_status(self.env, request)
        if token_status == 503:
            return Response("webhook unavailable", status=503)
        if token_status:
            return Response("unauthorized", status=401)

        if await migration.phase(self.env) == "hold":
            return Response("sync unavailable", status=503)
        claim = None
        finished = False
        try:
            if state.enabled() and StateStore.is_gcal_dedupe_enabled(self.env):
                claim = await state.claim_google_message(
                    _header(request, "X-Goog-Channel-ID") or "",
                    _header(request, "X-Goog-Message-Number") or "",
                    self._sync_lock_ttl_seconds() + 30,
                )
                if claim["status"] == "duplicate":
                    return Response("", status=204)
                if claim["status"] == "busy":
                    return Response("sync in progress", status=503)
            sync_resp = await self._run_sync_dispatch(
                request, state, source="webhook", google_applier=google_applier,
            )
            succeeded = 200 <= int(sync_resp.status) < 300
            if claim:
                await state.finish_google_message(claim, succeeded=succeeded)
                finished = True
            if succeeded:
                return Response("", status=204)
            return Response("sync failed", status=500 if int(sync_resp.status) == 500 else 503)
        except Exception:
            # 例外時に成功応答を返さず、通知の再送を許す。
            return Response("sync unavailable", status=503)
        finally:
            if claim and claim.get("status") == "claimed" and not finished:
                try:
                    await state.finish_google_message(claim, succeeded=False)
                except Exception:
                    # DO障害時も処理済みにはせず、短期leaseの期限後に再取得可能。
                    pass

    def _authorized(self, request) -> bool:
        """
        Bearer 認可判定。
        INTERNAL_API_TOKEN 未設定時は安全側に倒して拒否する。
        """
        required_token = str(getattr(self.env, "INTERNAL_API_TOKEN", "") or "").strip()
        if not required_token:
            return False
        auth_header = _header(request, "Authorization")
        if not auth_header:
            return False
        # ヘッダが Bearer で始まるか確認
        if not auth_header.lower().startswith("bearer "):
            return False
        # 実際のトークン部分を取り出す
        token = auth_header[7:].strip()
        return compare_digest(token.encode("utf-8"), required_token.encode("utf-8"))

    async def _history_backfill(self, request, method: str, state: StateStore) -> Response:
        from historical_calendar import HistoryWriteBlocked
        from history_backfill_http import (
            history_auth_expiry, history_response, read_history_request, run_history_backfill,
        )

        expires_at = history_auth_expiry(self.env, request)
        if expires_at is None:
            return Response("not found", status=404, headers={"cache-control": "no-store"})
        if method != "POST":
            return history_response(self.env, {"ok": False, "error": "method_not_allowed"}, 405)
        if await migration.phase(self.env) not in ("off", "running"):
            return history_response(self.env, {"ok": False, "error": "meeting_migration_hold"}, 503)
        params = await read_history_request(request)
        if params is None:
            return history_response(self.env, {"ok": False, "error": "invalid_history_request"}, 400)
        if params.apply_digest is None:
            payload, status = await run_history_backfill(self.env, state, params)
            if expires_at <= time.time():
                return Response("not found", status=404, headers={"cache-control": "no-store"})
            return history_response(self.env, payload, status)

        cleanup_setting = str(getattr(self.env, "CRON_ENABLE_AUTO_CLEAN", "") or "").strip().lower()
        if cleanup_setting != "false":
            return history_response(self.env, {"ok": False, "error": "history_auto_cleanup_enabled"}, 409)
        if not self._durable_lock_enabled() or getattr(self.env, "SYNC_COORDINATOR", None) is None:
            return history_response(self.env, {"ok": False, "error": "sync_lock_unavailable"}, 503)
        lock = await self._acquire_sync_lock(source="history-backfill")
        owner = lock.get("owner")
        if lock.get("ok") is not True or not owner:
            if lock.get("locked"):
                return history_response(self.env, {"ok": False, "error": "sync_in_progress"}, 409)
            return history_response(self.env, {"ok": False, "error": "sync_lock_unavailable"}, 503)

        async def before_write():
            # Notion の15秒の書き込み期限を、専用認証と排他の両方で確保する。
            try:
                await self._require_sync_owner(owner, min_remaining_seconds=20)
            except SyncLockLost:
                raise HistoryWriteBlocked("sync_lock_lost") from None
            if expires_at - time.time() <= 20:
                raise HistoryWriteBlocked("history_window_closed")

        try:
            payload, status = await run_history_backfill(self.env, state, params, before_write=before_write)
            return history_response(self.env, payload, status)
        finally:
            await self._release_sync_lock(owner)

    async def _run_sync_dispatch(
        self,
        request,
        state: StateStore,
        source: str,
        *,
        google_applier=None,
        google_fetcher=None,
        discord_runner=None,
        lock_ttl_seconds=None,
        dispatch_env=None,
    ):
        """
        同期処理の中核ディスパッチ。
        手順:
        1) KV クールダウン判定
        2) Durable Object ロック取得後、クールダウンを再確認（有効時）
        3) mode に応じて Google fetch/apply + Discord poll sync 実行
        4) 成功時はカーソル/最終時刻/last_result を更新
        5) finally でロック解放

        google_applier は所有資源限定 E2E だけが差し替える。通常経路では
        production の apply_google_events を使用する。
        google_fetcher / discord_runner はロックE2Eの同期本体を隔離する。
        通常経路では省略し、既存の取得・ポーリングを呼ぶ。
        dispatch_env は全体同期E2Eのリクエスト内設定。省略時は通常設定を使う。
        """
        run_env = self.env if dispatch_env is None else dispatch_env
        # 同期間隔を取得
        sync_interval = self._sync_interval_seconds(run_env)
        # KV クールダウン判定
        if (
            state.enabled()
            and StateStore.is_kv_sync_cooldown_enabled(run_env)
            and await state.should_skip_sync_by_cooldown(sync_interval)
        ):
            return _json_response(
                {
                    "ok": True,
                    "status": "cooldown_skip",
                    "interval_seconds": sync_interval,
                    "source": source,
                },
                status=503 if source == "webhook" else 200,
            )
        lock_owner = None
        # Durable Object ロック要求(別の実行がまだ進行中なら失敗)
        if self._durable_lock_enabled():
            acquired = await self._acquire_sync_lock(source=source, **(
                {"ttl_seconds": lock_ttl_seconds} if lock_ttl_seconds is not None else {}
            ))
            if not acquired.get("ok"):
                if migration.enabled(self.env):
                    return _json_response({"ok": False, "error": "meeting_lock_unavailable"}, 503)
                return _json_response(
                    {
                        "ok": True,
                        "status": "in_progress_skip",
                        "source": source,
                        "lock": acquired,
                    },
                    status=503 if source == "webhook" else 200,
                )
            lock_owner = acquired.get("owner")
        try:
            # 取得前の判定後に別実行が成功した場合は、同期本体へ進めない。
            if (lock_owner and state.enabled()
                    and StateStore.is_kv_sync_cooldown_enabled(run_env)):
                await self._require_sync_owner(lock_owner)
                if await state.should_skip_sync_by_cooldown(sync_interval):
                    return _json_response(
                        {
                            "ok": True,
                            "status": "cooldown_skip",
                            "interval_seconds": sync_interval,
                            "source": source,
                        },
                        status=503 if source == "webhook" else 200,
                    )
            mode = self._sync_all_mode()
            if migration.enabled(self.env):
                state = await migration.load_approved(self, lock_owner, full=True)
                if state.initial:
                    await state.run_initial()
                    await migration.finish(state, lock_owner, full=True)
                    return _json_response({"ok": True, "mode": mode, "source": source, "phase": "running"})
                await state.start_writes()
            notion_schedule = None

            async def check_owner():
                await self._require_sync_owner(lock_owner)

            if source in ("cron", "manual", "jobs") and _bool_env(getattr(run_env, "NOTION_SCHEDULE_REQUESTS_ENABLED", None)):
                if not lock_owner or not state.enabled():
                    notion_schedule = ScheduleBatch(errors=["notion_schedule_sync_state_required"])
                elif not (
                    _bool_env(getattr(run_env, "SYNC_ALL_INCLUDE_DISCORD_NOTION", None))
                    and _bool_env(getattr(run_env, "DISCORD_SYNC_ENABLED", None), default=True)
                    and getattr(run_env, "DISCORD_TOKEN", None) and getattr(run_env, "DISCORD_GUILD_ID", None)
                ):
                    notion_schedule = ScheduleBatch(errors=["notion_schedule_google_discord_sync_required"])
                else:
                    notion_schedule = await apply_notion_schedule_requests(run_env, state, check_owner)
            # Google 差分取得
            google_result = await (google_fetcher or run_google_delta_fetch)(run_env, state, commit_cursor=False)
            await self._require_sync_owner(lock_owner)
            apply_result = {"ok": True, "skipped": True}
            if google_result.get("ok"):
                selected_applier = google_applier or apply_google_events
                recurring_state = google_result.get("recurring_state")
                apply_options = {}
                if isinstance(state, migration.MigrationState):
                    await state.check_updates(google_result, notion_schedule.confirmed_events if notion_schedule else {})
                    apply_options["verify_page"] = state.verify_page
                    apply_options["discord_syncer"] = state.sync_discord
                if google_applier is None:
                    # 差分適用だけで重複窓を管理する。明示的な再適用は対象外。
                    apply_options["delta_cursor"] = google_result.get("next_updated_min")
                if recurring_state is not None:
                    apply_options["recurring_selection"] = set(google_result["recurring_selected_ids"])
                    if google_applier is None and _bool_env(getattr(run_env, "EVENT_SETTINGS_ENABLED", None)):
                        apply_options["recurring_entries"] = recurring_state["series"]
                if notion_schedule is not None and notion_schedule.confirmed_events:
                    apply_options["confirmed_events"] = notion_schedule.confirmed_events
                apply_result = await selected_applier(
                    run_env,
                    state,
                    google_result.get("items") or [],
                    **apply_options,
                )
                if (recurring_state is not None and state.enabled()
                        and "pending_events" in apply_result):
                    # 選出済みにする前に、失敗分を含む未処理分の保存を完了させる。
                    await self._require_sync_owner(lock_owner)
                    await state.put_json_if_changed(RECURRING_STATE_KEY, recurring_state)
                # 通常の同期結果には台帳を載せず、取得結果の形式を維持する。
                google_result.pop("recurring_state", None)
                google_result.pop("recurring_selected_ids", None)
            """
            - Google差分取得成功
            - Google apply 成功
            - state 利用可能
            この3つがそろったときだけ、次回カーソルを保存する。
            """
            await self._require_sync_owner(lock_owner)
            if google_result.get("ok") and apply_result.get("ok") and state.enabled():
                next_cursor = str(google_result.get("next_updated_min") or "")
                if next_cursor:
                    await state.set_sync_updated_min(next_cursor)
            await self._require_sync_owner(lock_owner)
            discord_result = {"ok": True, "skipped": True}
            if isinstance(state, migration.MigrationState):
                # 作成応答を失ったDiscord予定を、対応表のない通常予定として逆同期させない。
                if not google_result.get("ok") or not apply_result.get("ok") or (notion_schedule and notion_schedule.errors):
                    raise migration.MigrationBlocked("meeting_sync_failed")
                discord_result = await state.run_poll()
            elif _bool_env(getattr(run_env, "SYNC_ALL_INCLUDE_DISCORD_NOTION", "false")):
                discord_result = await (discord_runner or run_discord_notion_poll_sync)(run_env, state)
            await self._require_sync_owner(lock_owner)
            # 全体成功判定
            ok = (
                bool(google_result.get("ok"))
                and bool(apply_result.get("ok"))
                and bool(discord_result.get("ok"))
            )
            schedule_detail = {}
            if notion_schedule is not None:
                schedule_detail["notion_schedule"] = notion_schedule.detail()
                ok = ok and not notion_schedule.errors
            if isinstance(state, migration.MigrationState):
                if not ok:
                    raise migration.MigrationBlocked("meeting_sync_failed")
                await migration.finish(state, lock_owner, full=True)
            elif ok and state.enabled():
                await state.set_sync_last_epoch_now()
            await self._require_sync_owner(lock_owner)
            if state.enabled():
                await state.set_last_result(
                    "sync_all",
                    {
                        "ok": ok,
                        "mode": mode,
                        "google_ok": bool(google_result.get("ok")),
                        "google_apply_ok": bool(apply_result.get("ok")),
                        "discord_notion_ok": bool(discord_result.get("ok")),
                        **schedule_detail,
                    },
                )
            if isinstance(state, migration.MigrationState):
                return _json_response({"ok": True, "mode": mode, "source": source, "phase": "running"})
            return _json_response(
                {
                    "ok": ok,
                    "mode": mode,
                    "source": source,
                    "google": google_result,
                    "google_apply": apply_result,
                    "discord_notion": discord_result,
                    **schedule_detail,
                },
                status=200 if ok else 500,
            )
        except migration.MigrationBlocked as exc:
            return _json_response({"ok": False, "error": str(exc)}, status=503)
        except SyncLockLost:
            return _json_response({"ok": False, "error": "sync_lock_lost"}, status=409)
        except Exception:
            if not migration.enabled(self.env):
                raise
            return _json_response({"ok": False, "error": "meeting_sync_unavailable"}, 503)
        # ロック解除
        finally:
            if lock_owner:
                await self._release_sync_lock(lock_owner)

    async def _run_discord_sync(self, state, *, source: str, poll_runner=None, lock_ttl_seconds=None) -> tuple[dict, int]:
        """Discord単独同期を全体同期と同じロックで保護し、結果保存まで待つ。"""
        owner = None
        if self._durable_lock_enabled():
            acquired = await self._acquire_sync_lock(source=source, **(
                {"ttl_seconds": lock_ttl_seconds} if lock_ttl_seconds is not None else {}
            ))
            if not acquired.get("ok"):
                if acquired.get("locked"):
                    return {"ok": False, "error": "sync_in_progress"}, 409
                return {"ok": False, "error": "sync_lock_unavailable"}, 503
            owner = acquired.get("owner")
        try:
            if migration.enabled(self.env):
                state = await migration.load_approved(self, owner)
                await state.start_writes()
                result = _detail_dict(await state.run_poll())
            else:
                result = _detail_dict(await (poll_runner or run_discord_notion_poll_sync)(self.env, state))
            await self._require_sync_owner(owner)
            if isinstance(state, migration.MigrationState) and result.get("ok") is not True:
                raise migration.MigrationBlocked("meeting_sync_failed")
            await migration.finish(state, owner)
            if source == "cron-discord-notion":
                result["path"] = "/sync/discord-notion"
            if state.enabled():
                await state.set_last_result("sync_discord_notion", result)
            return result, 200 if result.get("ok") else 500
        except migration.MigrationBlocked as exc:
            return {"ok": False, "error": str(exc)}, 503
        except SyncLockLost:
            return {"ok": False, "error": "sync_lock_lost"}, 409
        except Exception:
            if not migration.enabled(self.env):
                raise
            return {"ok": False, "error": "meeting_sync_unavailable"}, 503
        finally:
            if owner:
                await self._release_sync_lock(owner)

    def _sync_interval_seconds(self, env=None) -> float:
        """同期クールダウン秒数を返す。"""
        value = getattr(self.env if env is None else env, "SYNC_INTERVAL_SECONDS", "300")
        try:
            return max(0.0, float(value))
        except Exception:
            return 300.0

    def _sync_all_mode(self) -> str:
        """同期モード名を返す。現行実装は native 固定。"""
        return "native"

    def _sync_all_include_discord_notion(self) -> bool:
        """/sync/all で Discord->Notion を実行するか。"""
        return _bool_env(
            getattr(self.env, "SYNC_ALL_INCLUDE_DISCORD_NOTION", "false"),
            default=False,
        )

    def _durable_lock_enabled(self) -> bool:
        """Durable Object ロック有効/無効。"""
        return _bool_env(getattr(self.env, "SYNC_DO_LOCK_ENABLED", "true"), default=True)

    async def _acquire_sync_lock(self, source: str, *, ttl_seconds=None):
        """
        SyncCoordinator Durable Object で排他ロックを取得する。
        失敗時は `ok: false` を返し、呼び出し側で skip させる。
        """
        # SYNC_COORDINATOR : Workers の Durable Object namespace
        do_ns = getattr(self.env, "SYNC_COORDINATOR", None)
        if do_ns is None:
            return {"ok": True, "owner": None, "mode": "no_binding"}
        # owner を作る
        owner = f"{source}-{int(time.time())}-{uuid4()}"
        stage = "get_stub"
        try:
            # 同期ロックはグローバルに1つ
            stub = self._get_sync_stub(do_ns)
            # SyncCoordinator acquire をRPCで呼ぶ
            stage = "rpc_call"
            result = await self._do_stub_rpc(
                stub,
                {
                    "action": "acquire",
                    **({"migration": migration.session(self.env)} if migration.enabled(self.env) else {}),
                    "owner": owner,
                    "ttl_seconds": self._sync_lock_ttl_seconds() if ttl_seconds is None else max(10.0, float(ttl_seconds)),
                },
            )
            stage = "decode_rpc"
            data = self._decode_do_rpc(result)
            if not data.get("ok"):
                return {"ok": False, "status": 409 if data.get("locked") else 503, **data}
            if migration.enabled(self.env) and (data.get("ok") is not True or data.get("owner") != owner):
                return {"ok": False, "status": 503}
            return {"ok": True, "owner": data.get("owner") or owner}
        except Exception as exc:
            error_type = type(exc).__name__
            print(
                json.dumps(
                    {
                        "event": "sync_lock_acquire_failed",
                        "stage": stage,
                        "error_type": error_type,
                    },
                    ensure_ascii=False,
                )
            )
            return {
                "ok": False,
                "error": "do_acquire_exception",
                "stage": stage,
                "error_type": error_type,
            }

    async def _require_sync_owner(self, owner: str | None, *, min_remaining_seconds: float = 0):
        """段階間でDOの時刻・所有者を確認する。KV書込みとの原子性はない。"""
        if not owner:
            return
        status = await self._sync_lock_status()
        lock = status.get("lock")
        if status.get("ok") is not True or not isinstance(lock, dict):
            raise SyncLockLost()
        try:
            expires = float(lock["expires_at"])
            now = float(lock["now"])
        except (KeyError, TypeError, ValueError):
            raise SyncLockLost() from None
        if (lock.get("owner") != owner or not math.isfinite(expires)
                or not math.isfinite(now) or expires - now <= min_remaining_seconds):
            raise SyncLockLost()

    async def _release_sync_lock(self, owner: str):
        """解放失敗を記録して限定再試行し、同期本体の結果や例外は維持する。"""
        do_ns = getattr(self.env, "SYNC_COORDINATOR", None)
        if do_ns is None or not owner:
            return
        stage = "get_stub"
        error_type = "none"
        blocked = False
        try:
            stub = self._get_sync_stub(do_ns)
            stage = "rpc_call"
            result = await asyncio.wait_for(self._do_stub_rpc(
                stub,
                {"action": "release", "owner": owner},
            ), _RPC_TIMEOUT_SECONDS)
            stage = "decode_rpc"
            data = self._decode_do_rpc(result)
            if data.get("ok") is True:
                return
            stage = "release_response"
        except Exception as exc:
            # 例外本文・任意のクラス名・owner・応答本文をログへ流さない。
            error_type = _release_error_type(exc)
            blocked = _release_retry_blocked(exc)
        print(json.dumps({
            "event": "sync_lock_release_failed", "level": "error",
            "stage": stage, "error_type": error_type,
        }, ensure_ascii=False))

        async def rpc(stub, action, payload=None):
            raw = await self._do_stub_rpc(stub, {"action": action, **(payload or {})})
            return self._decode_do_rpc(raw)

        await _recover_release(lambda: self._get_sync_stub(do_ns), rpc, owner, "global", blocked=blocked)

    def _sync_lock_ttl_seconds(self) -> float:
        """ロック TTL を秒で返す（最小 10 秒）。"""
        raw = str(getattr(self.env, "SYNC_DO_LOCK_TTL_SECONDS", "120") or "120")
        try:
            return max(10.0, float(raw))
        except Exception:
            return 120.0

    async def _migration_status(self, state: StateStore, *, include_checks: bool = False) -> dict:
        """
        運用診断用ステータスを組み立てる。
        含む情報:
        - 環境変数充足
        - 認証ソース状態
        - 同期カーソル/最終時刻
        - watch 状態
        - last_results
        - lock 状態
        """
        connectivity_checks = None
        # include_checks 実行時は先に外部疎通を実行し、google_auth 診断に直近エラーを反映する
        if include_checks:
            connectivity_checks = await run_connectivity_checks(self.env, state)
        # Google 認証
        google_auth = await describe_google_auth_sources(self.env, state)
        # 最後に同期成功した時刻
        sync_last_epoch = await state.get_sync_last_epoch() if state.enabled() else 0.0
        # Google 差分取得用のカーソル
        sync_updated_min = await state.get_sync_updated_min() if state.enabled() else None
        # watch 状態
        watch_state = await state.get_json("gcal_watch_state", None) if state.enabled() else None
        if isinstance(watch_state, dict):
            watch_state = dict(watch_state)
            watch_state.pop("webhook_token_sha256", None)
        last_results = {}
        if state.enabled():
            for key in (
                "sync_all",
                "sync_discord_notion",
                "job_qa_check",
                "job_reminder",
                "job_cleanup",
                "job_run_all",
                "gcal_watch_ensure",
            ):
                last_results[key] = await state.get_last_result(key)
        payload = {
            "ok": True,
            "mode": self._sync_all_mode(),
            "kv_enabled": state.enabled(),
            "features": {
                "sync_all_include_discord_notion": self._sync_all_include_discord_notion(),
            },
            "required_envs": {
                "notion_token": bool(getattr(self.env, "NOTION_TOKEN", None)),
                "notion_internal_db": bool(getattr(self.env, "NOTION_EVENT_INTERNAL_ID", None)),
                "google_calendar_id": bool(getattr(self.env, "GOOGLE_CALENDAR_ID", None)),
                "discord_token": bool(getattr(self.env, "DISCORD_TOKEN", None)),
                "discord_guild_id": bool(getattr(self.env, "DISCORD_GUILD_ID", None)),
            },
            "google_auth": google_auth,
            "sync_state": {
                "last_epoch": sync_last_epoch,
                "updated_min": sync_updated_min,
            },
            "watch_state": watch_state,
            "last_results": last_results,
            "sync_lock": await self._sync_lock_status(),
        }
        if include_checks:
            payload["connectivity_checks"] = connectivity_checks
        return payload

    async def _sync_lock_status(self):
        """Durable Object から現在のロック状態を取得する。"""
        do_ns = getattr(self.env, "SYNC_COORDINATOR", None)
        if do_ns is None:
            return {"enabled": False, "reason": "no_binding"}
        try:
            stub = self._get_sync_stub(do_ns)
            # Durable Object status をRPCで取得する
            result = await self._do_stub_rpc(
                stub,
                {"action": "status"},
            )
            data = self._decode_do_rpc(result)
            return {"enabled": True, "status": 200, **data}
        except Exception as exc:
            return {"enabled": True, "error": "status_exception", "detail": str(exc)[:200]}

    @staticmethod
    def _get_sync_stub(do_ns):
        """
        Durable Object namespace から "global" stub を取得(DO生成)する。
        """
        return do_ns.getByName("global")

    @staticmethod
    async def _do_stub_rpc(stub, payload: dict):
        """SyncCoordinator RPCをJSON文字列だけで呼び出す。"""
        result = stub.sync_state(json.dumps(payload, ensure_ascii=False))
        # Python Workersのbinding wrapperがRPC結果を追加のcoroutineで包む場合がある。
        for _ in range(3):
            if not isawaitable(result):
                return result
            result = await result
        raise TypeError("sync_state_rpc_awaitable_depth_exceeded")

    @staticmethod
    def _decode_do_rpc(value) -> dict:
        """SyncCoordinator RPCのJSON文字列を辞書へ復元する。"""
        data = json.loads(str(value or "{}"))
        if not isinstance(data, dict):
            raise TypeError("invalid_sync_state_rpc_result")
        return data

    @staticmethod
    def _to_bool_query(query_string: str, key: str) -> bool:
        """クエリ文字列中の bool 値（1/true/yes/on）を判定する。"""
        if not query_string:
            return False
        # URL のクエリ文字列を辞書に変換
        parsed = parse_qs(query_string, keep_blank_values=False)
        values = parsed.get(key) or []
        if not values:
            return False
        # 最初の値だけ使う
        value = str(values[0]).strip().lower()
        return value in ("1", "true", "yes", "on")


class Application:
    """Alarmと検証から通常アプリケーション処理を呼ぶbinding view。"""

    def __init__(self, env):
        self.env = env

    def __getattr__(self, name):
        descriptor = Default.__dict__.get(name)
        if descriptor is None:
            raise AttributeError(name)
        return descriptor.__get__(self, type(self))
