"""設定済みの Discord サーバーにカレンダーコマンドを登録する。"""

import asyncio
import json
import re

from workers import fetch

from discord_calendar_data import MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR
from discord_notion_sync import _DISCORD_USER_AGENT, _env_text


_DISCORD_API_BASE = "https://discord.com/api/v10"
_SNOWFLAKE = re.compile(r"[1-9][0-9]{0,19}")
REQUEST_TIMEOUT_SECONDS = 15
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


_SETTINGS_COMMAND = {
    "type": 1, "name": "event-settings", "description": "繰り返し予定の公開範囲・Discord登録・通知を設定します",
    "default_member_permissions": "8",
}


class CalendarRegistrationConfigError(ValueError):
    """コマンド登録の設定エラーを固定コードで返す。"""


def calendar_registration_settings(env) -> tuple[str, str, dict[str, str]]:
    application_id = _env_text(env, "DISCORD_APPLICATION_ID")
    guild_id = _env_text(env, "DISCORD_GUILD_ID")
    token = _env_text(env, "DISCORD_TOKEN")
    if not _SNOWFLAKE.fullmatch(application_id):
        raise CalendarRegistrationConfigError("calendar_registration_application_id_invalid")
    if not _SNOWFLAKE.fullmatch(guild_id):
        raise CalendarRegistrationConfigError("calendar_registration_guild_id_invalid")
    if not token or any(char.isspace() for char in token):
        raise CalendarRegistrationConfigError("calendar_registration_token_invalid")
    return application_id, guild_id, {
        "Authorization": f"Bot {token}",
        "Content-Type": "application/json",
        "User-Agent": _DISCORD_USER_AGENT,
    }


async def discord_json(method: str, path: str, headers: dict[str, str], payload: dict | None = None) -> tuple[int, object]:
    response = await fetch(
        f"{_DISCORD_API_BASE}{path}", method=method, headers=headers, redirect="manual",
        body=json.dumps(payload) if payload is not None else None,
    )
    # エラー応答本文は登録結果に含めない。
    return response.status, await response.json() if response.status in (200, 201) else None


async def upsert_guild_calendar(
    application_id: str, guild_id: str, headers: dict[str, str], *, settings: bool = False,
) -> tuple[dict, int]:
    definition = _SETTINGS_COMMAND if settings else _CALENDAR_COMMAND
    path = f"/applications/{application_id}/guilds/{guild_id}/commands"
    try:
        discord_status, command = await asyncio.wait_for(
            discord_json("POST", path, headers, definition), timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        return {"ok": False, "error": "calendar_registration_discord_timeout"}, 504
    except Exception:
        return {"ok": False, "error": "calendar_registration_discord_failed"}, 502

    if discord_status not in (200, 201):
        return {"ok": False, "error": "calendar_registration_discord_rejected", "discord_status": discord_status}, 502
    if (
        not isinstance(command, dict)
        or command.get("name") != definition["name"]
        or command.get("application_id") != application_id
        or command.get("guild_id") != guild_id
        or not _SNOWFLAKE.fullmatch(str(command.get("id") or ""))
    ):
        return {"ok": False, "error": "calendar_registration_response_invalid"}, 502
    return {"ok": True, "command": definition["name"], "command_id": str(command["id"])}, 200


async def register_calendar_command(env, *, settings: bool = False) -> tuple[dict, int]:
    try:
        application_id, guild_id, headers = calendar_registration_settings(env)
    except CalendarRegistrationConfigError as exc:
        return {"ok": False, "error": str(exc)}, 503
    return await upsert_guild_calendar(application_id, guild_id, headers, settings=settings)
