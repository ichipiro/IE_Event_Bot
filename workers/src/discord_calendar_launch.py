"""Discord Activity を開くチャンネルに初期表示月を引き継ぐ。"""

import asyncio
import json
import re

from discord_calendar_data import MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR
from state import StateStore


_CHANNEL_ID = re.compile(r"[1-9][0-9]{0,19}")
_MONTH_TTL_SECONDS = 90
_RPC_TIMEOUT_SECONDS = 1.25
_STORAGE_KEY = "calendar-activity:month"


def _month(payload: dict) -> tuple[int, int] | None:
    year, month = payload.get("year"), payload.get("month")
    if (type(year) is not int or type(month) is not int
            or not MIN_CALENDAR_YEAR <= year <= MAX_CALENDAR_YEAR or not 1 <= month <= 12):
        return None
    return year, month


async def _month_rpc(env, channel_id: str, action: str, payload: dict | None = None) -> dict:
    namespace = getattr(env, "SYNC_COORDINATOR", None)
    if namespace is None or not isinstance(channel_id, str) or not _CHANNEL_ID.fullmatch(channel_id):
        return {}
    try:
        # チャンネルごとの Durable Object へ書き込み、同期状態の object から分離する。
        stub = namespace.getByName(f"calendar-activity:{channel_id}")
        result = await asyncio.wait_for(
            StateStore._sync_do_rpc(stub, action, payload), timeout=_RPC_TIMEOUT_SECONDS,
        )
    except Exception:
        # 引き継ぎが使えない場合も、Activity は当月を表示できる。
        return {}
    return result or {}


async def save_activity_month(env, channel_id: str, year: int, month: int) -> bool:
    month_data = {"year": year, "month": month}
    if _month(month_data) is None:
        return False
    result = await _month_rpc(env, channel_id, "save_activity_month", month_data)
    return result.get("ok") is True


async def load_activity_month(env, channel_id: str) -> tuple[int, int] | None:
    result = await _month_rpc(env, channel_id, "load_activity_month")
    return _month(result) if result.get("ok") is True else None


async def activity_month_action(storage, action: str, payload: dict, now: float) -> tuple[dict, int]:
    if action == "save_activity_month":
        selection = _month(payload)
        if selection is None:
            return {"ok": False, "error": "invalid_calendar_month"}, 400
        year, month = selection
        record = {"year": year, "month": month, "expires_at": now + _MONTH_TTL_SECONDS}
        await storage.put(_STORAGE_KEY, json.dumps(record))
        return {"ok": True}, 200

    raw_record = await storage.get(_STORAGE_KEY)
    if not isinstance(raw_record, str):
        return {"ok": True}, 200
    try:
        decoded = json.loads(raw_record)
    except ValueError:
        decoded = None
    record = decoded if isinstance(decoded, dict) else {}
    expiry = record.get("expires_at")
    selection = _month(record)
    if selection is None or not isinstance(expiry, (int, float)) or not now < expiry:
        await storage.delete(_STORAGE_KEY)
        return {"ok": True}, 200
    year, month = selection
    return {"ok": True, "year": year, "month": month}, 200
