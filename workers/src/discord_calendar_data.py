"""カレンダー表示で共有する予定と日付の処理。"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo


MIN_CALENDAR_YEAR = 1900
MAX_CALENDAR_YEAR = 9998
CALENDAR_TIMEZONE = timezone(timedelta(hours=9))
_JST_NAME = "Asia/Tokyo"
_DAY = timedelta(days=1)


class CalendarReadError(RuntimeError):
    """予定の取得に失敗したことを固定コードで通知する。"""


@dataclass(frozen=True)
class CalendarEvent:
    id: str
    title: str
    start: datetime | date
    end: datetime | date
    location: str
    discord_url: str | None


def _month_bounds(year: int, month: int) -> tuple[date, date]:
    try:
        if type(year) is not int or type(month) is not int or not MIN_CALENDAR_YEAR <= year <= MAX_CALENDAR_YEAR:
            raise ValueError
        first = date(year, month, 1)
        following = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    except ValueError:
        raise CalendarReadError("calendar_month_invalid") from None
    return first, following


def _event_time(value: object, time_zone: object) -> datetime | date:
    if not isinstance(value, str):
        raise ValueError
    if "T" not in value:
        return date.fromisoformat(value)
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        zone = time_zone or _JST_NAME
        if not isinstance(zone, str):
            raise ValueError
        tz = CALENDAR_TIMEZONE if zone == _JST_NAME else ZoneInfo(zone)
        instant = instant.replace(tzinfo=tz)
    return instant.astimezone(CALENDAR_TIMEZONE)


def _event_dates(start: datetime | date, end: datetime | date) -> tuple[date, date]:
    if isinstance(start, datetime):
        if not isinstance(end, datetime) or end < start:
            raise ValueError
        # 0 時ちょうどの終了は、その日には含めない。
        last_instant = end - timedelta(microseconds=1) if end > start else end
        return start.date(), last_instant.date()
    if isinstance(end, datetime) or end <= start:
        raise ValueError
    # 月表示では終日の終了日を排他的に扱う。
    return start, end - _DAY


def _month_days(first: date, following: date, start: datetime | date, end: datetime | date) -> range:
    first_day, last_day = _event_dates(start, end)
    begin = max(first, first_day)
    last = min(following - _DAY, last_day)
    return range(1 + (begin - first).days, 2 + (last - first).days)


def _display_order(event: CalendarEvent) -> tuple[bool, datetime, str, str]:
    if isinstance(event.start, datetime):
        return True, event.start, event.title, event.id
    return False, datetime.combine(event.start, time.min, CALENDAR_TIMEZONE), event.title, event.id
