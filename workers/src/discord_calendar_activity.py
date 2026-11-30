"""対象サーバーで起動中の Discord Activity に内部予定を表示する。"""

import asyncio
import time
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urlsplit

from workers import Response

from discord_calendar_data import CALENDAR_TIMEZONE, CalendarReadError
from discord_calendar_instance import activity_instance_configured, verified_activity_channel
from discord_calendar_launch import load_activity_month
from discord_calendar_web import _CALENDAR_TIMEOUT, _date_selection, _response
from discord_calendar_web_view import (
    calendar_activity_script,
    calendar_activity_styles,
    render_calendar_activity_bootstrap,
    render_calendar_notice,
    render_calendar_page,
)
from notion_calendar_data import internal_calendar_configured, read_internal_month


def _activity_application_id(env) -> str:
    return str(getattr(env, "DISCORD_APPLICATION_ID", "") or "").strip()


def calendar_activity_enabled(env) -> bool:
    enabled = str(getattr(env, "DISCORD_CALENDAR_ACTIVITY_ENABLED", "") or "").strip().lower()
    return enabled == "true" and activity_instance_configured(env) and internal_calendar_configured(env)


def _activity_notice(status: int, title: str, message: str) -> Response:
    return _response(render_calendar_notice(title, message, activity=True), status, activity=True)


def _activity_asset(path: str) -> Response:
    if path == "/activity.js":
        content, content_type = calendar_activity_script(), "text/javascript; charset=utf-8"
    else:
        content, content_type = calendar_activity_styles(), "text/css; charset=utf-8"
    return Response(content, headers={
        "Content-Type": content_type, "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff",
    })


async def serve_calendar_activity(env, request, *, path: str, method: str) -> Response:
    if not calendar_activity_enabled(env):
        return _activity_notice(404, "ページが見つかりません", "Discord からカレンダーを開いてください。")
    if method != "GET":
        return _activity_notice(405, "カレンダーを表示できません", "Discord からカレンダーを開いてください。")
    if path in ("/activity.js", "/activity.css"):
        return _activity_asset(path)
    query = urlsplit(request.url).query
    try:
        params = parse_qs(query, keep_blank_values=True, max_num_fields=32)
    except ValueError:
        params = {}
    instances = params.get("instance_id", [])
    if path == "/":
        frames = params.get("frame_id", [])
        if len(frames) == len(instances) == 1 and all(1 <= len(value) <= 256 for value in (frames[0], instances[0])):
            # 接続を初期化する HTML に予定を含めず、/activity で起動先を照合する。
            return _response(render_calendar_activity_bootstrap(_activity_application_id(env)), activity=True)
        return _activity_notice(401, "カレンダーを表示できません", "Discord からカレンダーを開いてください。")

    verified_channel = await verified_activity_channel(env, instances[0]) if len(instances) == 1 else None
    if verified_channel is None:
        return _activity_notice(
            401, "カレンダーを表示できません",
            "起動中の Activity を確認できませんでした。対象サーバーで /calendar を実行し直してください。",
        )

    today = datetime.fromtimestamp(int(time.time()), CALENDAR_TIMEZONE).date()
    try:
        if params.keys().isdisjoint(("year", "month", "day")):
            launch_month = await load_activity_month(env, verified_channel)
            if launch_month is not None:
                query = urlencode({"year": launch_month[0], "month": launch_month[1]})
        year, month, day = _date_selection(query, today, activity=True)
    except ValueError:
        return _activity_notice(400, "日付が正しくありません", "年・月・日の指定を確認してください。")

    try:
        days = await asyncio.wait_for(read_internal_month(env, year, month), timeout=_CALENDAR_TIMEOUT)
        status = 200
    except (CalendarReadError, TimeoutError):
        days = {}
        status = 503
    html = render_calendar_page(
        year, month, days, today=today, selected_day=day, error=status != 200,
        activity_application_id=_activity_application_id(env),
    )
    return _response(html, status, activity=True)
