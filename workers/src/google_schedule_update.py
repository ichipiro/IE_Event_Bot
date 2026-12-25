"""Googleの同期対象予定に、競合を検査して日時だけを書き込む。"""

import json
import re
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from workers import fetch as _runtime_fetch


class ScheduleValueError(ValueError):
    pass


class GoogleScheduleError(RuntimeError):
    pass


def _day(value) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ScheduleValueError("google_schedule_invalid")
    try:
        return date.fromisoformat(value)
    except (ValueError, OverflowError):
        raise ScheduleValueError("google_schedule_invalid") from None


def _instant(value) -> tuple[datetime, str]:
    match = re.fullmatch(
        r"(?P<base>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?)(?:\.(?P<fraction>\d{1,9}))?(?P<zone>Z|[+-]\d{2}:\d{2})",
        value,
    ) if isinstance(value, str) else None
    if match is None or value.endswith("-00:00"):
        raise ScheduleValueError("google_schedule_invalid")
    fraction = str(match.group("fraction") or "").rstrip("0")
    if match.group("fraction") and match.group("base").count(":") != 2:
        raise ScheduleValueError("google_schedule_invalid")
    try:
        instant = datetime.fromisoformat(
            match.group("base") + match.group("zone").replace("Z", "+00:00"),
        ).astimezone(timezone.utc)
        return instant, fraction
    except (ValueError, OverflowError):
        raise ScheduleValueError("google_schedule_invalid") from None


def _instant_text(instant: tuple[datetime, str]) -> str:
    seconds, fraction = instant
    base = seconds.isoformat(timespec="seconds").removesuffix("+00:00")
    return f"{base}.{fraction}Z" if fraction else f"{base}Z"


def google_schedule(event: dict) -> dict:
    """Googleのstart/endを、終日またはUTC日時の同じ形式へ正規化する。"""
    if not isinstance(event, dict):
        raise ScheduleValueError("google_schedule_invalid")
    start = event.get("start")
    end = event.get("end")
    if not isinstance(start, dict) or not isinstance(end, dict):
        raise ScheduleValueError("google_schedule_invalid")
    if "dateTime" in start or "dateTime" in end:
        if "date" in start or "date" in end:
            raise ScheduleValueError("google_schedule_invalid")
        start_dt, end_dt = _instant(start.get("dateTime")), _instant(end.get("dateTime"))
        if end_dt <= start_dt:
            raise ScheduleValueError("google_schedule_invalid")
        return {
            "start": {"dateTime": _instant_text(start_dt)},
            "end": {"dateTime": _instant_text(end_dt)},
        }
    start_day, end_day = _day(start.get("date")), _day(end.get("date"))
    if end_day <= start_day:
        raise ScheduleValueError("google_schedule_invalid")
    return {"start": {"date": start_day.isoformat()}, "end": {"date": end_day.isoformat()}}


def requested_schedule(notion_date: dict | None, *, end_exclusive: bool = False) -> dict:
    """Notion入力の終日範囲は終了日を含むものとしてGoogle形式へ変換する。"""
    if not isinstance(notion_date, dict):
        raise ScheduleValueError("google_schedule_invalid")
    start = notion_date.get("start")
    end = notion_date.get("end")
    if isinstance(start, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", start):
        start_day = _day(start)
        try:
            end_day = start_day + timedelta(days=1) if end is None else _day(end)
            if end is not None and not end_exclusive:
                end_day += timedelta(days=1)
        except OverflowError:
            raise ScheduleValueError("google_schedule_invalid") from None
        return google_schedule({"start": {"date": start_day.isoformat()}, "end": {"date": end_day.isoformat()}})
    # Notionは明示time_zone付きの日時をオフセットなしで返す場合がある。
    time_zone = notion_date.get("time_zone")
    offset = {"Asia/Tokyo": "+09:00", "UTC": "Z"}.get(time_zone) if isinstance(time_zone, str) else None
    if offset:
        if isinstance(start, str) and not re.search(r"(?:Z|[+-]\d{2}:\d{2})$", start):
            start += offset
        if isinstance(end, str) and not re.search(r"(?:Z|[+-]\d{2}:\d{2})$", end):
            end += offset
    return google_schedule({"start": {"dateTime": start}, "end": {"dateTime": end}})


async def fetch(url: str, options: dict[str, Any] | None = None) -> Any:
    opts = options or {}
    try:
        return await _runtime_fetch(
            url, method=opts.get("method"), headers=opts.get("headers"), body=opts.get("body"),
        )
    except TypeError:
        return await _runtime_fetch(url, opts)


async def _request(url: str, options: dict, *, fetch_impl=None) -> tuple[Any, int]:
    try:
        response = await (fetch_impl or fetch)(url, options)
        return response, int(response.status)
    except Exception:
        raise GoogleScheduleError("google_schedule_request_failed") from None


async def _event_body(response) -> dict:
    try:
        event = json.loads(await response.text())
    except Exception:
        raise GoogleScheduleError("google_schedule_response_invalid") from None
    if not isinstance(event, dict):
        raise GoogleScheduleError("google_schedule_response_invalid")
    return event


def _target_matches(event: dict, event_id: str, series_id: str | None) -> bool:
    if event.get("id") != event_id or event.get("status") == "cancelled":
        return False
    if series_id is not None:
        return event.get("recurringEventId") == series_id
    if "recurringEventId" in event or "recurrence" in event:
        return False
    properties = event.get("extendedProperties", {})
    if not isinstance(properties, dict):
        return False
    private = properties.get("private", {})
    if not isinstance(private, dict):
        return False
    origin = private.get("ie_origin", "")
    return isinstance(origin, str) and origin.strip().lower() != "discord"


def _event_request(env, token: str, event_id: str, series_id: str | None) -> tuple[str, dict]:
    calendar_id = str(getattr(env, "GOOGLE_CALENDAR_ID", "") or "").strip()
    if (not calendar_id or not isinstance(token, str) or not token.strip()
            or not isinstance(event_id, str) or not event_id
            or (series_id is not None and (not isinstance(series_id, str) or not series_id))):
        raise GoogleScheduleError("google_schedule_configuration_invalid")
    url = ("https://www.googleapis.com/calendar/v3/calendars/"
           f"{quote(calendar_id, safe='')}/events/{quote(event_id, safe='')}")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    return url, headers


async def _read_event(url: str, headers: dict, event_id: str, series_id: str | None, *, fetch_impl=None) -> dict | None:
    response, status = await _request(url, {"method": "GET", "headers": headers}, fetch_impl=fetch_impl)
    if status in (404, 410):
        return None
    if status != 200:
        raise GoogleScheduleError("google_schedule_read_failed")
    current_event = await _event_body(response)
    if not _target_matches(current_event, event_id, series_id):
        return None
    return current_event


async def read_google_schedule_event(env, token: str, event_id: str, series_id: str | None, *, fetch_impl=None) -> dict | None:
    """設定したカレンダーから、同期対象の予定と現在の日時を取得する。"""
    url, headers = _event_request(env, token, event_id, series_id)
    return await _read_event(url, headers, event_id, series_id, fetch_impl=fetch_impl)


async def set_google_occurrence_schedule(
    env, token: str, event_id: str, series_id: str | None, baseline: dict, desired: dict,
    *, before_write: Callable[[], Awaitable[Any]] | None = None,
) -> dict | None:
    """基準日時とETagを照合し、希望日時を確認できたGoogle予定を返す。"""
    baseline = google_schedule(baseline)
    desired = google_schedule(desired)
    url, headers = _event_request(env, token, event_id, series_id)
    current_event = await _read_event(url, headers, event_id, series_id)
    if current_event is None:
        return None
    try:
        current = google_schedule(current_event)
    except ScheduleValueError:
        raise GoogleScheduleError("google_schedule_response_invalid") from None
    if current == desired:
        return current_event
    if current != baseline:
        return None
    etag = current_event.get("etag")
    if not isinstance(etag, str) or not etag.strip() or "\r" in etag or "\n" in etag:
        raise GoogleScheduleError("google_schedule_etag_missing")
    if before_write is not None:
        await before_write()
    response, status = await _request(url, {
        "method": "PATCH", "headers": {**headers, "Content-Type": "application/json", "If-Match": etag},
        "body": json.dumps(desired),
    })
    if status in (404, 410, 412):
        return None
    if status != 200:
        raise GoogleScheduleError("google_schedule_write_failed")
    written = await _event_body(response)
    try:
        valid = _target_matches(written, event_id, series_id) and google_schedule(written) == desired
    except ScheduleValueError:
        valid = False
    if not valid:
        raise GoogleScheduleError("google_schedule_response_invalid")
    return written
