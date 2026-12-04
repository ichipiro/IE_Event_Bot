"""単発の履歴取り込みに使う Google カレンダーの過去予定を取得する。"""

import json
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import quote, urlencode

from workers import fetch


_JST = timezone(timedelta(hours=9))


class GoogleHistoryReadError(RuntimeError):
    """Google の過去予定を完全に取得できなかった。"""


def _day_boundary(day: date) -> str:
    start = datetime.combine(day, time.min, _JST)
    return start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


async def read_google_history(env, first: date, following: date) -> list[dict]:
    """日本時間の指定期間と重なる予定を、繰り返しの各回を展開して取得する。"""
    if first >= following:
        raise GoogleHistoryReadError("google_history_invalid_range")
    calendar_id = (getattr(env, "GOOGLE_CALENDAR_ID", None) or "").strip()
    bearer_token = (getattr(env, "GOOGLE_API_BEARER_TOKEN", None) or "").strip()
    if not calendar_id:
        raise GoogleHistoryReadError("missing_google_calendar_id")
    if not bearer_token:
        raise GoogleHistoryReadError("missing_google_access_token")

    url = f"https://www.googleapis.com/calendar/v3/calendars/{quote(calendar_id, safe='')}/events"
    headers = {"Authorization": f"Bearer {bearer_token}", "Accept": "application/json"}
    events: list[dict] = []
    seen_tokens: set[str] = set()
    try:
        params = {"singleEvents": "true", "showDeleted": "false", "maxResults": "2500",
                  "timeMin": _day_boundary(first), "timeMax": _day_boundary(following)}
        while True:
            response = await fetch(f"{url}?{urlencode(params)}", method="GET", headers=headers, redirect="manual")
            if response.status != 200:
                raise GoogleHistoryReadError("google_history_read_failed")
            payload = json.loads(await response.text())
            if not isinstance(payload, dict):
                raise GoogleHistoryReadError("google_history_read_failed")
            page = payload.get("items", [])
            if not isinstance(page, list) or any(not isinstance(event, dict) for event in page):
                raise GoogleHistoryReadError("google_history_read_failed")
            events.extend(page)
            if "nextPageToken" not in payload:
                return events
            token = payload["nextPageToken"]
            if not isinstance(token, str) or not token.strip() or token in seen_tokens:
                raise GoogleHistoryReadError("google_history_read_failed")
            seen_tokens.add(token)
            params["pageToken"] = token
    except (ValueError, OverflowError, OSError):
        raise GoogleHistoryReadError("google_history_read_failed") from None
