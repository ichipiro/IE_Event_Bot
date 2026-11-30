"""カレンダーを開いた Discord Activity の起動先を照合する。"""

import asyncio
import json
import re

from workers import fetch

from discord_notion_sync import _DISCORD_USER_AGENT, _env_text


_DISCORD_API_BASE = "https://discord.com/api/v10"
_DISCORD_ID = re.compile(r"[1-9][0-9]{0,19}")
_INSTANCE_ID = re.compile(r"[A-Za-z0-9_-]{1,160}")
_REQUEST_TIMEOUT_SECONDS = 2


def _activity_credentials(env) -> tuple[str, str, str] | None:
    app_id = _env_text(env, "DISCORD_APPLICATION_ID")
    guild_id = _env_text(env, "DISCORD_GUILD_ID")
    token = _env_text(env, "DISCORD_TOKEN")
    if not _DISCORD_ID.fullmatch(app_id) or not _DISCORD_ID.fullmatch(guild_id) or not token or any(ch.isspace() for ch in token):
        return None
    return app_id, guild_id, token


def activity_instance_configured(env) -> bool:
    return _activity_credentials(env) is not None


async def _fetch_discord_instance(app_id: str, instance_id: str, token: str) -> object:
    response = await fetch(
        f"{_DISCORD_API_BASE}/applications/{app_id}/activity-instances/{instance_id}",
        method="GET",
        headers={"Authorization": f"Bot {token}", "User-Agent": _DISCORD_USER_AGENT},
        redirect="manual",
    )
    if int(response.status) != 200:
        return None
    return json.loads(await response.text())


async def verified_activity_channel(env, instance_id: str) -> str | None:
    if not isinstance(instance_id, str) or not _INSTANCE_ID.fullmatch(instance_id):
        return None

    credentials = _activity_credentials(env)
    if credentials is None:
        return None
    app_id, guild_id, token = credentials

    try:
        instance = await asyncio.wait_for(
            _fetch_discord_instance(app_id, instance_id, token), timeout=_REQUEST_TIMEOUT_SECONDS,
        )
    except Exception:
        return None

    if not isinstance(instance, dict) or instance.get("application_id") != app_id or instance.get("instance_id") != instance_id:
        return None
    location = instance.get("location")
    if not isinstance(location, dict) or location.get("guild_id") != guild_id:
        return None
    channel_id = location.get("channel_id")
    return channel_id if isinstance(channel_id, str) and _DISCORD_ID.fullmatch(channel_id) else None
