"""移行用に、有限の通常系列の親と全開催回から終了の根拠を作る。"""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

from google_recurring import RecurringError
from google_schedule_update import _day, _instant as parse_instant


_PAGE_SIZE = 250
_MAX_PAGES = 4
_JST = timezone(timedelta(hours=9))
_INVALID = "google_recurring_end_unconfirmed"


def _instant(part: dict) -> datetime:
    if "date" in part:
        if "dateTime" in part:
            raise RecurringError(_INVALID)
        return datetime.combine(_day(part["date"]), datetime.min.time(), tzinfo=_JST)
    value = part["dateTime"]
    instant, fraction = parse_instant(value)
    # fromisoformat が正規化する不正な時差や、切り捨てが必要な精度では終了を断定しない。
    if (not value.endswith("Z") and int(value[-2:]) >= 60) or len(fraction) > 6:
        raise RecurringError(_INVALID)
    return instant.replace(microsecond=int(fraction.ljust(6, "0")))


def _limit(parent: dict, start: datetime, now: datetime) -> tuple[int | None, datetime | None]:
    # 複合規則・追加日・除外日は件数と実際の開催回が一致しないため扱わない。
    lines = parent.get("recurrence")
    if not isinstance(lines, list) or len(lines) != 1 or not lines[0].startswith("RRULE:"):
        raise RecurringError(_INVALID)
    parts = lines[0][6:].split(";")
    fields = dict(part.split("=") for part in parts)
    if (len(fields) != len(parts) or fields.pop("FREQ", None) not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")
            or not re.fullmatch(r"[1-9][0-9]*", fields.pop("INTERVAL", "1"))):
        raise RecurringError(_INVALID)
    weekday = r"(?:MO|TU|WE|TH|FR|SA|SU)"
    if (not re.fullmatch(weekday, fields.pop("WKST", "MO"))
            or not re.fullmatch(rf"{weekday}(?:,{weekday})*", fields.pop("BYDAY", "MO"))):
        raise RecurringError(_INVALID)
    if fields.keys() == {"COUNT"} and re.fullmatch(r"[1-9][0-9]*", fields["COUNT"]):
        count = int(fields["COUNT"])
        if count <= _MAX_PAGES * _PAGE_SIZE:
            return count, None
    if fields.keys() != {"UNTIL"}:
        raise RecurringError(_INVALID)
    value = fields["UNTIL"]
    if "date" in parent["start"] and re.fullmatch(r"[0-9]{8}", value):
        until = datetime.strptime(value, "%Y%m%d").replace(tzinfo=_JST)
        expired = until.date() < now.astimezone(_JST).date()
    elif "dateTime" in parent["start"] and re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", value):
        until = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        expired = until < now
    else:
        raise RecurringError(_INVALID)
    if until < start or not expired:
        raise RecurringError(_INVALID)
    return None, until


def _ordinary(event: dict, uid: str, now: datetime) -> datetime:
    title = event.get("summary")
    if (event.get("iCalUID") != uid or event.get("status") != "confirmed"
            or event.get("eventType", "default") != "default" or event.get("endTimeUnspecified", False) is not False
            or not isinstance(title, str) or not title.strip() or "定例会" in title
            or event.get("visibility", "default") not in ("default", "public")
            or event.get("extendedProperties", {}).get("private", {}).get("ie_origin")):
        raise RecurringError(_INVALID)
    start, end = _instant(event["start"]), _instant(event["end"])
    if ("date" in event["start"]) != ("date" in event["end"]) or not start < end <= now:
        raise RecurringError(_INVALID)
    return start


async def _get(url: str, token: str, fetch_impl) -> dict:
    response = await fetch_impl(url, {
        "method": "GET", "headers": {"Authorization": f"Bearer {token}", "Accept": "application/json"},
    })
    if int(response.status) != 200:
        raise RecurringError(_INVALID)
    data = json.loads(await response.text())
    if not isinstance(data, dict):
        raise RecurringError(_INVALID)
    return data


async def read_series_end(calendar: str, token: str, sid: str, uid: str, *, now: datetime, fetch_impl) -> tuple[str, str, set[str]]:
    """現在時刻や取得順を含めず、親と各回の同じ版から同じ指紋を得る。"""
    url = ("https://www.googleapis.com/calendar/v3/calendars/"
           f"{quote(calendar, safe='')}/events/{quote(sid, safe='')}")
    parent = await _get(url, token, fetch_impl)
    if parent.get("id") != sid or "recurringEventId" in parent or "originalStartTime" in parent:
        raise RecurringError(_INVALID)
    start = _ordinary(parent, uid, now)
    count, until = _limit(parent, start, now)
    params = {"showDeleted": "true", "maxResults": str(_PAGE_SIZE)}
    tokens, originals = set(), set()
    versions = {}
    # timeMin で絞ると、COUNT 消化の確認や最終回より後へ移動した例外回を見落とす。
    for _ in range(_MAX_PAGES):
        data = await _get(f"{url}/instances?{urlencode(params)}", token, fetch_impl)
        items = data.get("items")
        if not isinstance(items, list) or len(items) > _PAGE_SIZE:
            raise RecurringError(_INVALID)
        for event in items:
            gid = event.get("id")
            if (not isinstance(gid, str) or not gid.strip() or gid in versions or gid == sid
                    or event.get("recurringEventId") != sid or "recurrence" in event):
                raise RecurringError(_INVALID)
            # 取消の墓標だけでは元の公開範囲・時刻を確認できない。
            _ordinary(event, uid, now)
            original = event["originalStartTime"]
            if ("date" in original) != ("date" in parent["start"]):
                raise RecurringError(_INVALID)
            instant = _instant(original)
            if (instant in originals or instant < start or instant >= now or (until and instant > until)):
                raise RecurringError(_INVALID)
            originals.add(instant)
            versions[gid] = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()
        if "nextPageToken" not in data:
            break
        page = data["nextPageToken"]
        if not isinstance(page, str) or not page.strip() or page in tokens:
            raise RecurringError(_INVALID)
        tokens.add(page)
        params["pageToken"] = page
    else:
        raise RecurringError(_INVALID)
    if start not in originals or (count is not None and count != len(originals)):
        raise RecurringError(_INVALID)
    proof = hashlib.sha256(json.dumps([parent, versions], sort_keys=True).encode()).hexdigest()
    return proof, parent["summary"][:100], set(versions)
