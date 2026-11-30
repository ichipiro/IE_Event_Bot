"""外部公開用の予定をブラウザーに月間表示する。"""

import asyncio
import re
import secrets
from calendar import monthrange
from datetime import date, datetime
from urllib.parse import parse_qs, urlencode, urlsplit

from workers import Response

from discord_calendar_data import CALENDAR_TIMEZONE, MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR, CalendarReadError
from discord_calendar_web_view import render_calendar_notice, render_calendar_page
from notion_calendar_data import public_calendar_configured, read_public_month


_CALENDAR_TIMEOUT = 20
_MAX_BUTTON_URL_LENGTH = 512
_CALENDAR_PATH = "/calendar"
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*")


def _calendar_origin(env) -> str | None:
    value = str(getattr(env, "DISCORD_CALENDAR_ORIGIN", "") or "").strip()
    if not value or "?" in value or "#" in value or not public_calendar_configured(env):
        return None
    try:
        origin = urlsplit(value)
        host, port = origin.hostname, origin.port
    except ValueError:
        return None
    if origin.scheme != "https" or host is None or not _HOST.fullmatch(host) or port == 0:
        return None
    authority = host if port is None else f"{host}:{port}"
    if origin.netloc.lower() != authority or origin.path not in ("", "/"):
        return None
    return f"https://{host if port == 443 else authority}"


def calendar_web_url(env, year: int, month: int, day: int | None) -> str | None:
    origin = _calendar_origin(env)
    if origin is None:
        return None
    params = {"year": year, "month": month}
    if day is not None:
        params["day"] = day
    url = f"{origin}{_CALENDAR_PATH}?{urlencode(params)}"
    return url if len(url) <= _MAX_BUTTON_URL_LENGTH else None


def _response(content: str, status: int = 200, *, nonce: str | None = None, activity: bool = False) -> Response:
    policy = "default-src 'none'; base-uri 'none'; form-action 'none'"
    if activity:
        policy += "; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'"
    else:
        policy += "; style-src 'unsafe-inline'; frame-ancestors 'none'"
    if nonce:
        policy += f"; script-src 'nonce-{nonce}'"
    headers = {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "private, no-store",
        "Content-Security-Policy": policy,
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }
    if status == 405:
        headers["Allow"] = "GET"
    return Response(content, status=status, headers=headers)


def _notice(status: int, title: str, message: str) -> Response:
    return _response(render_calendar_notice(title, message), status)


def _date_selection(query: str, today: date, *, activity: bool = False) -> tuple[int, int, int | None]:
    values = parse_qs(query, keep_blank_values=True, max_num_fields=32 if activity else 5)
    if activity:
        values = {key: values[key] for key in ("year", "month", "day") if key in values}
    if set(values) - {"year", "month", "day"} or any(
        len(items) != 1 or not re.fullmatch(r"[0-9]{1,4}", items[0])
        for items in values.values()
    ):
        raise ValueError("invalid_calendar_date")
    year = int(values["year"][0]) if "year" in values else today.year
    month = int(values["month"][0]) if "month" in values else today.month
    day = int(values["day"][0]) if "day" in values else None
    if not (MIN_CALENDAR_YEAR <= year <= MAX_CALENDAR_YEAR and 1 <= month <= 12):
        raise ValueError("invalid_calendar_month")
    if day is not None and not 1 <= day <= monthrange(year, month)[1]:
        raise ValueError("invalid_calendar_day")
    if day is None and (year, month) == (today.year, today.month):
        day = today.day
    return year, month, day


async def serve_calendar_web(env, request, *, method: str) -> Response:
    origin = _calendar_origin(env)
    url = urlsplit(request.url)
    if origin is None or f"{url.scheme}://{url.netloc}" != origin:
        return _notice(404, "ページが見つかりません", "公開カレンダーの URL を確認してください。")
    if method != "GET":
        return _notice(405, "カレンダーを表示できません", "公開カレンダーの URL をブラウザーで開いてください。")

    today = datetime.now(CALENDAR_TIMEZONE).date()
    try:
        year, month, day = _date_selection(url.query, today)
    except ValueError:
        return _notice(400, "日付が正しくありません", "年・月・日の指定を確認してください。")

    nonce = secrets.token_urlsafe(24)
    status = 200
    try:
        days = await asyncio.wait_for(
            read_public_month(env, year, month), timeout=_CALENDAR_TIMEOUT,
        )
    except (CalendarReadError, TimeoutError):
        days = {}
        status = 503
    html = render_calendar_page(year, month, days, today=today, selected_day=day, nonce=nonce, error=status != 200)
    return _response(html, status, nonce=nonce)
