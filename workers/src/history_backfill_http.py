"""Worker の認証を使う Google カレンダー履歴の単発取り込み API。"""

import json
import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from hmac import compare_digest

from workers import Response

from discord_calendar_data import CALENDAR_TIMEZONE
from google_auth import get_google_access_token
from historical_calendar import HistoryReadError, plan_history


_MAX_AUTH_SECONDS = 3600
_MAX_BODY_BYTES = 4096
_MAX_WRITES = 5
_DIGEST = re.compile(r"[0-9a-f]{64}")
_FIELDS = frozenset(("start_date", "end_date", "apply_digest"))


@dataclass(frozen=True)
class HistoryRequest:
    start_date: date
    end_date: date
    apply_digest: str | None


class _HistoryEnv:
    def __init__(self, env, bearer: str):
        self._env = env
        self.GOOGLE_API_BEARER_TOKEN = bearer

    def __getattr__(self, name: str):
        return getattr(self._env, name)


def history_auth_expiry(env, request) -> int | None:
    """期限と専用 Bearer が有効な場合だけ、このリクエストの期限を返す。"""
    expected = str(getattr(env, "HISTORY_BACKFILL_AUTH_SHA256", "") or "")
    expiry = str(getattr(env, "HISTORY_BACKFILL_EXPIRES_AT", "") or "")
    if not _DIGEST.fullmatch(expected) or not re.fullmatch(r"[0-9]{1,12}", expiry):
        return None
    expires_at = int(expiry)
    if not 0 < expires_at - time.time() <= _MAX_AUTH_SECONDS:
        return None
    scheme, _, token = str(request.headers.get("Authorization") or "").partition(" ")
    if scheme.lower() != "bearer" or not 32 <= len(token) <= 128 or not token.isascii():
        return None
    return expires_at if compare_digest(sha256(token.encode("ascii")).hexdigest(), expected) else None


def history_response(env, payload: dict, status: int) -> Response:
    headers = {"content-type": "application/json; charset=utf-8", "cache-control": "no-store"}
    version_id = getattr(getattr(env, "HISTORY_BACKFILL_VERSION", None), "id", "")
    if version_id:
        headers["x-ie-backfill-version"] = str(version_id)
    return Response(json.dumps(payload, ensure_ascii=False), status=status, headers=headers)


async def read_history_request(request) -> HistoryRequest | None:
    try:
        body = await request.text()
        if len(body.encode("utf-8")) > _MAX_BODY_BYTES:
            return None
        payload = json.loads(body)
        if not isinstance(payload, dict) or payload.keys() - _FIELDS:
            return None
        start, end = payload["start_date"], payload["end_date"]
        first, following = date.fromisoformat(start), date.fromisoformat(end)
        if first.isoformat() != start or following.isoformat() != end:
            return None
        if not date.min < first < following <= datetime.now(CALENDAR_TIMEZONE).date():
            return None
        digest = payload.get("apply_digest")
        if "apply_digest" in payload and (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
            return None
        return HistoryRequest(first, following, digest)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


async def run_history_backfill(env, state, params: HistoryRequest, *, before_write=None) -> tuple[dict, int]:
    try:
        bearer = await get_google_access_token(env, state)
    except Exception:
        return {"ok": False, "error": "history_google_auth_failed"}, 502
    if not bearer:
        return {"ok": False, "error": "history_google_auth_failed"}, 502
    try:
        mapped_pages = (await state.get_gcal_notion_map()).get("internal")
    except Exception:
        return {"ok": False, "error": "history_notion_map_unavailable"}, 502
    if not isinstance(mapped_pages, dict):
        return {"ok": False, "error": "history_notion_map_unavailable"}, 502
    try:
        plan = await plan_history(
            _HistoryEnv(env, bearer), params.start_date, params.end_date,
            mapped_pages=mapped_pages,
        )
    except HistoryReadError as exc:
        return {"ok": False, "error": str(exc)}, 502
    if params.apply_digest is None:
        return plan.preview(), 200
    if before_write is None or not compare_digest(params.apply_digest, plan.digest):
        return {"ok": False, "error": "history_plan_changed"}, 409
    result = await plan.apply(before_write=before_write, max_writes=_MAX_WRITES)
    if result.get("ok"):
        return result, 200
    if result.get("error") in ("sync_lock_lost", "history_window_closed"):
        return result, 409
    return result, 502
