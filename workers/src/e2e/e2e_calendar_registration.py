"""E2E Discord サーバーにカレンダーコマンドを登録する。"""

import asyncio
import re
from datetime import datetime
from urllib.parse import urlsplit

from discord_calendar_data import CALENDAR_TIMEZONE, CalendarReadError
from discord_calendar_registration import (
    REQUEST_TIMEOUT_SECONDS,
    CalendarRegistrationConfigError,
    calendar_registration_settings,
    discord_json,
    upsert_guild_calendar,
)
from e2e.e2e_discord_probe import _env_text
from notion_calendar_data import read_internal_month


_PUBLIC_KEY = re.compile(r"[0-9a-fA-F]{64}")
_APPLICATION_PATH = "/applications/@me"
_INTERACTIONS_PATH = "/discord/interactions"
_ACTIVITY_FLAG = 1 << 17


def _https_origin(url: str) -> str:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme != "https" or not host or parsed.username is not None or parsed.password is not None:
        return ""
    authority = f"[{host}]" if ":" in host else host
    return f"https://{authority}:{port}" if port not in (None, 443) else f"https://{authority}"


async def _verify_discord_application(
    headers: dict[str, str], application_id: str, public_key: str, origin: str, activity_enabled: bool,
) -> tuple[str | None, bool]:
    status, application = await discord_json("GET", _APPLICATION_PATH, headers)
    if status != 200 or not isinstance(application, dict):
        return "calendar_registration_discord_metadata_failed", False
    if application.get("id") != application_id:
        return "calendar_registration_discord_application_mismatch", False
    key = application.get("verify_key")
    if not isinstance(key, str) or key.lower() != public_key.lower():
        return "calendar_registration_discord_public_key_mismatch", False
    if activity_enabled:
        flags = str(application.get("flags_new", application.get("flags", 0)))
        if not re.fullmatch(r"[0-9]{1,40}", flags) or not int(flags) & _ACTIVITY_FLAG:
            return "calendar_registration_discord_activity_disabled", False

    active_endpoint = application.get("interactions_endpoint_url")
    expected_endpoint = origin + _INTERACTIONS_PATH
    if active_endpoint is not None and active_endpoint != "":
        if not isinstance(active_endpoint, str) or _https_origin(active_endpoint) != origin:
            return "calendar_registration_discord_endpoint_origin_mismatch", False
        active_url = urlsplit(active_endpoint)
        if active_url.path == _INTERACTIONS_PATH:
            if active_url.query or active_url.fragment:
                return "calendar_registration_discord_endpoint_invalid", False
            return None, False

    # 修正先はバージョンを照合済みの E2E Worker と同じオリジンに限定する。
    status, updated = await discord_json(
        "PATCH", _APPLICATION_PATH, headers, {"interactions_endpoint_url": expected_endpoint},
    )
    if (status != 200 or not isinstance(updated, dict) or updated.get("id") != application_id
            or updated.get("interactions_endpoint_url") != expected_endpoint):
        return "calendar_registration_discord_endpoint_repair_failed", False
    return None, True


async def register_calendar(env, run_id: str, request_url: str) -> tuple[dict, int]:
    try:
        application_id, guild_id, headers = calendar_registration_settings(env)
    except CalendarRegistrationConfigError as exc:
        return {"ok": False, "error": str(exc)}, 503
    public_key = _env_text(env, "DISCORD_APPLICATION_PUBLIC_KEY")
    if not _PUBLIC_KEY.fullmatch(public_key):
        return {"ok": False, "error": "calendar_registration_public_key_invalid"}, 503
    origin = _https_origin(request_url)
    if not origin:
        return {"ok": False, "error": "calendar_registration_worker_origin_invalid"}, 503

    if _env_text(env, "NOTION_DISCORD_CALENDAR_ID"):
        today = datetime.now(CALENDAR_TIMEZONE).date()
        try:
            await asyncio.wait_for(read_internal_month(env, today.year, today.month), timeout=REQUEST_TIMEOUT_SECONDS)
        except (CalendarReadError, asyncio.TimeoutError):
            return {"ok": False, "error": "calendar_registration_notion_database_unavailable"}, 502

    try:
        activity_enabled = _env_text(env, "DISCORD_CALENDAR_ACTIVITY_ENABLED").lower() == "true"
        failure, endpoint_repaired = await asyncio.wait_for(
            _verify_discord_application(headers, application_id, public_key, origin, activity_enabled),
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if failure:
            return {"ok": False, "error": failure}, 502
    except asyncio.TimeoutError:
        return {"ok": False, "error": "calendar_registration_discord_timeout"}, 504
    except Exception:
        return {"ok": False, "error": "calendar_registration_discord_failed"}, 502

    registration, status = await upsert_guild_calendar(application_id, guild_id, headers)
    if status != 200:
        return registration, status
    result = {"ok": True, "run_id": run_id, "command": "calendar"}
    if endpoint_repaired:
        result["endpoint_repaired"] = True
    return result, 200
