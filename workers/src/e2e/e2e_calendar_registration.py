"""E2E Discord サーバーにカレンダーコマンドを登録する。"""

import asyncio
import json
import re
from datetime import datetime
from urllib.parse import urlsplit

from workers import fetch

from discord_calendar_data import CALENDAR_TIMEZONE, MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR, CalendarReadError
from e2e.e2e_discord_probe import _DISCORD_API_BASE, _USER_AGENT, _env_text
from notion_calendar_data import read_internal_month


_SNOWFLAKE = re.compile(r"[1-9][0-9]{0,19}")
_PUBLIC_KEY = re.compile(r"[0-9a-fA-F]{64}")
_REQUEST_TIMEOUT_SECONDS = 15
_APPLICATION_PATH = "/applications/@me"
_INTERACTIONS_PATH = "/discord/interactions"
_ACTIVITY_FLAG = 1 << 17
_CALENDAR_COMMAND = {
    "type": 1,
    "name": "calendar",
    "description": "Show the calendar for a month.",
    "description_localizations": {"ja": "指定した月のカレンダーを表示します"},
    "options": [
        {
            "type": 4,
            "name": "year",
            "name_localizations": {"ja": "年"},
            "description": "Year. Defaults to the current year in Japan.",
            "description_localizations": {"ja": "年。省略すると日本時間の現在年になります"},
            "required": False,
            "min_value": MIN_CALENDAR_YEAR,
            "max_value": MAX_CALENDAR_YEAR,
        },
        {
            "type": 4,
            "name": "month",
            "name_localizations": {"ja": "月"},
            "description": "Month. Defaults to the current month in Japan.",
            "description_localizations": {"ja": "月。省略すると日本時間の現在月になります"},
            "required": False,
            "min_value": 1,
            "max_value": 12,
        },
    ],
}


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


async def _discord_json(method: str, path: str, headers: dict[str, str], payload: dict | None = None) -> tuple[int, object]:
    response = await fetch(
        f"{_DISCORD_API_BASE}{path}", method=method, headers=headers, redirect="manual",
        body=json.dumps(payload) if payload is not None else None,
    )
    # エラー応答本文は登録結果に含めない。
    return response.status, await response.json() if response.status in (200, 201) else None


async def _verify_discord_application(
    headers: dict[str, str], application_id: str, public_key: str, origin: str, activity_enabled: bool,
) -> tuple[str | None, bool]:
    status, application = await _discord_json("GET", _APPLICATION_PATH, headers)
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
    status, updated = await _discord_json(
        "PATCH", _APPLICATION_PATH, headers, {"interactions_endpoint_url": expected_endpoint},
    )
    if (status != 200 or not isinstance(updated, dict) or updated.get("id") != application_id
            or updated.get("interactions_endpoint_url") != expected_endpoint):
        return "calendar_registration_discord_endpoint_repair_failed", False
    return None, True


async def register_calendar(env, run_id: str, request_url: str) -> tuple[dict, int]:
    application_id = _env_text(env, "DISCORD_APPLICATION_ID")
    guild_id = _env_text(env, "DISCORD_GUILD_ID")
    token = _env_text(env, "DISCORD_TOKEN")
    public_key = _env_text(env, "DISCORD_APPLICATION_PUBLIC_KEY")
    if not _SNOWFLAKE.fullmatch(application_id):
        return {"ok": False, "error": "calendar_registration_application_id_invalid"}, 503
    if not _SNOWFLAKE.fullmatch(guild_id):
        return {"ok": False, "error": "calendar_registration_guild_id_invalid"}, 503
    if not token or any(char.isspace() for char in token):
        return {"ok": False, "error": "calendar_registration_token_invalid"}, 503
    if not _PUBLIC_KEY.fullmatch(public_key):
        return {"ok": False, "error": "calendar_registration_public_key_invalid"}, 503
    origin = _https_origin(request_url)
    if not origin:
        return {"ok": False, "error": "calendar_registration_worker_origin_invalid"}, 503

    if _env_text(env, "NOTION_DISCORD_CALENDAR_ID"):
        today = datetime.now(CALENDAR_TIMEZONE).date()
        try:
            await asyncio.wait_for(read_internal_month(env, today.year, today.month), timeout=_REQUEST_TIMEOUT_SECONDS)
        except (CalendarReadError, asyncio.TimeoutError):
            return {"ok": False, "error": "calendar_registration_notion_database_unavailable"}, 502

    path = f"/applications/{application_id}/guilds/{guild_id}/commands"
    headers = {
        "Authorization": f"Bot {token}",
        "Content-Type": "application/json",
        "User-Agent": _USER_AGENT,
    }
    try:
        activity_enabled = _env_text(env, "DISCORD_CALENDAR_ACTIVITY_ENABLED").lower() == "true"
        failure, endpoint_repaired = await asyncio.wait_for(
            _verify_discord_application(headers, application_id, public_key, origin, activity_enabled),
            timeout=_REQUEST_TIMEOUT_SECONDS,
        )
        if failure:
            return {"ok": False, "error": failure}, 502
        discord_status, command = await asyncio.wait_for(
            _discord_json("POST", path, headers, _CALENDAR_COMMAND), timeout=_REQUEST_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        return {"ok": False, "error": "calendar_registration_discord_timeout"}, 504
    except Exception:
        return {"ok": False, "error": "calendar_registration_discord_failed"}, 502

    if discord_status not in (200, 201):
        return {"ok": False, "error": "calendar_registration_discord_rejected", "discord_status": discord_status}, 502
    if (
        not isinstance(command, dict)
        or command.get("name") != "calendar"
        or command.get("application_id") != application_id
        or command.get("guild_id") != guild_id
        or not _SNOWFLAKE.fullmatch(str(command.get("id") or ""))
    ):
        return {"ok": False, "error": "calendar_registration_response_invalid"}, 502
    result = {"ok": True, "run_id": run_id, "command": "calendar"}
    if endpoint_repaired:
        result["endpoint_repaired"] = True
    return result, 200
