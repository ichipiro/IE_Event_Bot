"""Discord の署名付き操作を月間カレンダーへ接続する。"""

import asyncio
import json
import re
import time
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime
from typing import TypeGuard
from urllib.parse import quote

from workers import fetch

from discord_calendar_activity import calendar_activity_enabled
from discord_calendar_data import CALENDAR_TIMEZONE, MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR, CalendarReadError
from discord_calendar_launch import save_activity_month
from discord_calendar_view import _control_id, render_calendar, render_calendar_error
from discord_calendar_web import calendar_web_url
from discord_event_settings import can_manage, is_settings_request, settings_view
from discord_signature import verify_ed25519 as _verify_ed25519
from event_settings import SettingsError
from notion_calendar_data import read_internal_month


_MAX_BODY_BYTES = 65536
_SIGNATURE_WINDOW_SECONDS = 300
_CALENDAR_READ_SECONDS = 20
_EDIT_SECONDS = 5
_EPHEMERAL = 1 << 6
_BUTTON_COMPONENT = 2
_PRIMARY_BUTTON_STYLE = 1
_LINK_BUTTON_STYLE = 5
_LAUNCH_ACTIVITY = 12
_SNOWFLAKE = re.compile(r"[0-9]{1,20}")
_PUBLIC_KEY = re.compile(r"[0-9a-fA-F]{64}")
_SIGNATURE = re.compile(r"[0-9a-fA-F]{128}")
_CONTROL = re.compile(
    r"iecal:(show|pick):([0-9]{4})-([0-9]{2}):([0-9]{1,20}):([0-9]{1,2}):([0-9]{1,9}):([a-z0-9_]+)",
)


class BodyTooLarge(Exception):
    """Discord からの受信本文が上限を超えた。"""


@dataclass(frozen=True)
class CalendarSelection:
    year: int
    month: int
    day: int | None = None
    page: int = 0
    launch_activity: bool = False


def _env_text(env, name: str) -> str:
    return str(getattr(env, name, "") or "").strip()


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _snowflake(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _SNOWFLAKE.fullmatch(value) is not None


async def _read_body(request) -> bytes:
    """署名の対象となる元のバイト列を、サイズを制限して読み込む。"""
    stream = request.body
    if stream is None:
        return b""
    reader = stream.getReader()
    body = bytearray()
    try:
        while True:
            part = await reader.read()
            if part.done:
                return bytes(body)
            if len(body) + int(part.value.byteLength) > _MAX_BODY_BYTES:
                await reader.cancel()
                raise BodyTooLarge()
            body.extend(part.value.to_bytes())
    finally:
        reader.releaseLock()


def _command_selection(data: dict, today: date) -> CalendarSelection | None:
    options = data.get("options", [])
    if not isinstance(options, list):
        return None
    arguments = {}
    for option in options:
        option = _object(option)
        name = option.get("name")
        value = option.get("value")
        if (name not in ("year", "month") or name in arguments
                or option.get("type") != 4 or type(value) is not int):
            return None
        arguments[name] = value
    year = arguments.get("year", today.year)
    month = arguments.get("month", today.month)
    if not (MIN_CALENDAR_YEAR <= year <= MAX_CALENDAR_YEAR and 1 <= month <= 12):
        return None
    return CalendarSelection(year, month)


def _component_selection(data: dict, user_id: str, today: date) -> CalendarSelection | None:
    custom_id = data.get("custom_id")
    match = _CONTROL.fullmatch(custom_id) if isinstance(custom_id, str) else None
    if match is None:
        return None
    action, year_value, month_value, owner, day_value, page_value, control = match.groups()
    year, month, day, page = map(int, (year_value, month_value, day_value, page_value))
    if user_id != owner or not (MIN_CALENDAR_YEAR <= year <= MAX_CALENDAR_YEAR and 1 <= month <= 12):
        return None
    last_day = monthrange(year, month)[1]
    if action == "pick":
        values = data.get("values")
        if (data.get("component_type") != 3 or control not in ("pick1", "pick2") or day or page
                or not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], str)
                or re.fullmatch(r"[0-9]{1,2}", values[0]) is None):
            return None
        day = int(values[0])
        return CalendarSelection(year, month, day) if 1 <= day <= last_day else None
    if data.get("component_type") != 2 or day > last_day or (page and not day):
        return None
    if control == "today" and not day:
        return CalendarSelection(today.year, today.month)
    if control in ("prev", "next") and not day:
        return CalendarSelection(year, month)
    if control == "activity" and not day:
        return CalendarSelection(year, month, launch_activity=True)
    if control == "refresh" or (control in ("detail_prev", "detail_next") and day):
        return CalendarSelection(year, month, day or None, page)
    return None


def _private_response(content: str) -> tuple[dict, int]:
    return {"type": 4, "data": {"content": content, "flags": _EPHEMERAL, "allowed_mentions": {"parse": []}}}, 200


def _activity_available(env, application_id: str) -> bool:
    return application_id == _env_text(env, "DISCORD_APPLICATION_ID") and calendar_activity_enabled(env)


def _calendar_open_button(env, application_id: str, selection: CalendarSelection, user_id: str) -> dict | None:
    label = "カレンダーを開く"
    if _activity_available(env, application_id):
        custom_id = _control_id("show", (selection.year, selection.month), user_id, "activity")
        return {"type": _BUTTON_COMPONENT, "style": _PRIMARY_BUTTON_STYLE, "label": label, "custom_id": custom_id}
    web_url = calendar_web_url(env, selection.year, selection.month, selection.day)
    if web_url is not None:
        return {"type": _BUTTON_COMPONENT, "style": _LINK_BUTTON_STYLE, "label": label, "url": web_url}
    return None


async def _edit_response(application_id: str, token: str, data: dict) -> None:
    url = f"https://discord.com/api/v10/webhooks/{application_id}/{quote(token, safe='')}/messages/@original"
    body = json.dumps(data, ensure_ascii=False)
    headers = {"Content-Type": "application/json", "User-Agent": "DiscordBot (https://github.com/lycanthr0pes/IE_Event_Bot_fork, 1.0)"}
    for attempt in range(2):
        response = await fetch(url, method="PATCH", body=body, redirect="manual", headers=headers)
        status = int(response.status)
        await response.text()
        if 200 <= status < 300:
            return
        if attempt or status != 404:
            break
        # Discord が受付応答を処理する前に編集が届いた場合に備える。
        await asyncio.sleep(0.25)
    raise RuntimeError("discord_calendar_edit_failed")


async def _render_and_edit(
    env, selection: CalendarSelection, today: date, user_id: str, application_id: str, token: str,
) -> None:
    view = {"today": today, "user_id": user_id, "selected_day": selection.day, "detail_page": selection.page}
    try:
        days = await asyncio.wait_for(
            read_internal_month(env, selection.year, selection.month),
            timeout=_CALENDAR_READ_SECONDS,
        )
        response = render_calendar(selection.year, selection.month, days, **view)
    except (CalendarReadError, TimeoutError):
        response = render_calendar_error(selection.year, selection.month, **view)
    except Exception:
        print("discord_calendar_render_failed")
        response = render_calendar_error(selection.year, selection.month, **view)
    open_button = _calendar_open_button(env, application_id, selection, user_id)
    if open_button is not None:
        response["components"][0]["components"].append(open_button)
    try:
        await asyncio.wait_for(_edit_response(application_id, token, response), timeout=_EDIT_SECONDS)
    except Exception:
        print("discord_calendar_edit_failed")


async def _edit_settings(env, user: str, data: dict, application_id: str, token: str) -> None:
    try:
        response = await asyncio.wait_for(settings_view(env, user, data), timeout=_CALENDAR_READ_SECONDS)
    except SettingsError as exc:
        text = {
            "sync_in_progress": "同期中です。同期が終わってから操作してください。",
            "event_settings_conflict": "設定が既に変更されています。",
            "event_settings_binding_pending": "予定の初回同期が完了していません。同期後に",
        }.get(str(exc), "設定を確認できませんでした。")
        response = {"content": f"{text} /event-settings を実行し直してください。", "components": []}
    except Exception:
        response = {"content": "設定の読み書きを確認できませんでした。/event-settings で確認してください。", "components": []}
    try:
        await asyncio.wait_for(_edit_response(application_id, token, response), timeout=_EDIT_SECONDS)
    except Exception:
        print("discord_event_settings_edit_failed")


async def handle_calendar_interaction(env, ctx, request, *, method: str) -> tuple[dict, int]:
    public_key = _env_text(env, "DISCORD_APPLICATION_PUBLIC_KEY")
    if not public_key:
        return {"ok": False, "error": "not_found"}, 404
    if method != "POST":
        return {"ok": False, "error": "method_not_allowed"}, 405
    if _PUBLIC_KEY.fullmatch(public_key) is None:
        return {"ok": False, "error": "discord_application_public_key_invalid"}, 503

    timestamp = str(request.headers.get("X-Signature-Timestamp") or "")
    signature = str(request.headers.get("X-Signature-Ed25519") or "")
    now = time.time()
    if (re.fullmatch(r"[0-9]{1,12}", timestamp) is None or _SIGNATURE.fullmatch(signature) is None
            or abs(now - int(timestamp)) > _SIGNATURE_WINDOW_SECONDS):
        return {"ok": False, "error": "invalid_signature"}, 401
    try:
        body = await _read_body(request)
    except BodyTooLarge:
        return {"ok": False, "error": "body_too_large"}, 413
    except Exception:
        return {"ok": False, "error": "invalid_request_body"}, 400
    if not await _verify_ed25519(bytes.fromhex(public_key), bytes.fromhex(signature), timestamp.encode("ascii") + body):
        return {"ok": False, "error": "invalid_signature"}, 401
    try:
        payload = _object(json.loads(body.decode("utf-8")))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {"ok": False, "error": "invalid_interaction"}, 400

    interaction_type = payload.get("type")
    if type(interaction_type) is not int:
        return {"ok": False, "error": "invalid_interaction"}, 400
    if interaction_type == 1:
        return {"type": 1}, 200
    data = _object(payload.get("data"))
    settings_request = is_settings_request(interaction_type, data)
    if not settings_request and not ((interaction_type == 2 and data.get("type") == 1 and data.get("name") == "calendar")
            or (interaction_type == 3 and str(data.get("custom_id") or "").startswith("iecal:"))):
        return {"ok": False, "error": "unsupported_interaction"}, 400

    guild = _env_text(env, "DISCORD_GUILD_ID")
    member = _object(payload.get("member"))
    user_id = _object(member.get("user")).get("id")
    if not _snowflake(guild) or payload.get("guild_id") != guild or not _snowflake(user_id):
        return _private_response("このコマンドは対象のサーバーで利用できます。")

    if settings_request:
        application_id, token = payload.get("application_id"), payload.get("token")
        if (not _snowflake(application_id) or application_id != _env_text(env, "DISCORD_APPLICATION_ID")
                or not isinstance(token, str) or not 1 <= len(token) <= 1024):
            return {"ok": False, "error": "invalid_interaction"}, 400
        if not can_manage(env, member):
            return _private_response("予定の設定を変更する権限がありません。")
        if interaction_type == 3:
            flags = _object(payload.get("message")).get("flags")
            if (type(flags) is not int or not flags & _EPHEMERAL
                    or not str(data.get("custom_id")).startswith(f"ieevt:{user_id}:")):
                return _private_response("/event-settings を実行し直してください。")
        elif "custom_id" in data:
            return _private_response("無効な操作です。")
        work = _edit_settings(env, user_id, data, application_id, token)
        try:
            ctx.waitUntil(work)
        except Exception:
            work.close()
            return _private_response("設定画面を表示できませんでした。")
        return ({"type": 6} if interaction_type == 3 else {"type": 5, "data": {"flags": _EPHEMERAL}}), 200

    today = datetime.fromtimestamp(now, CALENDAR_TIMEZONE).date()
    if interaction_type == 2:
        selection = _command_selection(data, today)
        if selection is None:
            return _private_response(f"年は {MIN_CALENDAR_YEAR}～{MAX_CALENDAR_YEAR}、月は 1～12 で指定してください。")
        deferred = {"type": 5, "data": {"flags": _EPHEMERAL}}
    else:
        flags = _object(payload.get("message")).get("flags")
        selection = _component_selection(data, user_id, today)
        if selection is None or type(flags) is not int or not flags & _EPHEMERAL:
            return _private_response("このカレンダーを操作するには、/calendar を実行し直してください。")
        deferred = {"type": 6}

    application_id, token = payload.get("application_id"), payload.get("token")
    if not _snowflake(application_id) or not isinstance(token, str) or not 1 <= len(token) <= 1024:
        return {"ok": False, "error": "invalid_interaction"}, 400
    activity_available = _activity_available(env, application_id)
    if selection.launch_activity or (interaction_type == 2 and activity_available):
        if not activity_available:
            return _private_response("カレンダーの Activity を利用できません。")
        channel_id = payload.get("channel_id") or _object(payload.get("channel")).get("id")
        if _snowflake(channel_id):
            await save_activity_month(env, channel_id, selection.year, selection.month)
        return {"type": _LAUNCH_ACTIVITY}, 200
    work = _render_and_edit(env, selection, today, user_id, application_id, token)
    try:
        ctx.waitUntil(work)
    except Exception:
        work.close()
        return _private_response("カレンダーを表示できませんでした。/calendar を実行し直してください。")
    return deferred, 200
