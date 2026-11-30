"""Discord の月間カレンダーと日別の予定詳細を組み立てる。"""

import re
from calendar import SUNDAY, Calendar, monthrange
from datetime import date, datetime, timedelta

from discord_calendar_data import CALENDAR_TIMEZONE, MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR, CalendarEvent


_WEEKDAYS = "月火水木金土日"
_MONTH_CALENDAR = Calendar(firstweekday=SUNDAY)
_WEEKDAY_COLUMNS = tuple(_WEEKDAYS[weekday] for weekday in _MONTH_CALENDAR.iterweekdays())
_SELECT_OPTION_LIMIT = 25
_DETAIL_PAGE_SIZE = 5
_TEXT_REPLACEMENTS = str.maketrans({"\x60": "｀", "@": "＠", "<": "＜", ">": "＞", "\\": "＼"})
_TEXT_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")
_DISCORD_EVENT_URL = re.compile(r"https://discord\.com/events/[0-9]{1,20}/[0-9]{1,20}")


def _month_shift(year: int, month: int, delta: int) -> tuple[int, int]:
    year, month_index = divmod(year * 12 + month - 1 + delta, 12)
    return year, month_index + 1


def _control_id(action: str, target: tuple[int, int], user_id: str, control: str,
                *, day: int | None = None, page: int = 0) -> str:
    year, month = target
    return f"iecal:{action}:{year:04d}-{month:02d}:{user_id}:{day or 0}:{page}:{control}"


def _button(label: str, custom_id: str, *, disabled: bool = False) -> dict:
    return {"type": 2, "style": 2, "label": label, "custom_id": custom_id, "disabled": disabled}


def _navigation(year: int, month: int, today: date, user_id: str,
                selected_day: int | None, detail_page: int) -> dict:
    current = (year, month)
    buttons = []
    for label, control, target in (
        ("前月", "prev", _month_shift(year, month, -1)),
        ("今月", "today", (today.year, today.month)),
        ("翌月", "next", _month_shift(year, month, 1)),
    ):
        available = MIN_CALENDAR_YEAR <= target[0] <= MAX_CALENDAR_YEAR
        buttons.append(_button(
            label, _control_id("show", target if available else current, user_id, control), disabled=not available,
        ))
    buttons.append(_button(
        "更新", _control_id("show", current, user_id, "refresh", day=selected_day, page=detail_page),
    ))
    return {"type": 1, "components": buttons}


def _month_grid(year: int, month: int, days: dict[int, list[CalendarEvent]], today: date) -> str:
    lines = ["".join(f" {label} " for label in _WEEKDAY_COLUMNS).rstrip()]
    today_in_month = today.day if (year, month) == (today.year, today.month) else None
    for week in _MONTH_CALENDAR.monthdayscalendar(year, month):
        labels = []
        for day in week:
            today_mark = "*" if day == today_in_month else " "
            labels.append(f"{today_mark}{day:2d} " if day else "    ")
        lines.append("".join(labels).rstrip())

        counts = [len(days.get(day, [])) if day else 0 for day in week]
        if any(counts):
            cells = []
            for count in counts:
                label = "999+" if count > 999 else f"{count:3d} "
                cells.append(label if count else "    ")
            lines.append("".join(cells).rstrip())
    return "```\n" + "\n".join(lines) + "\n```"


def _date_menus(target: tuple[int, int], user_id: str, days: dict[int, list[CalendarEvent]],
                selected_day: int | None) -> list[dict]:
    year, month = target
    available = [day for day, events in sorted(days.items()) if events]
    choices = [("予定のある日を選択", available)]
    if len(available) > _SELECT_OPTION_LIMIT:
        choices = [
            ("1〜15日の予定", [day for day in available if day <= 15]),
            ("16日以降の予定", [day for day in available if day > 15]),
        ]

    menus = []
    for index, (label, dates) in enumerate(choices, start=1):
        if not dates:
            continue
        options = [
            {
                "label": f"{month}/{day}（{_WEEKDAYS[date(year, month, day).weekday()]}）・{len(days[day])}件",
                "value": str(day),
                "default": day == selected_day,
            }
            for day in dates
        ]
        menus.append({"type": 1, "components": [{
            "type": 3, "custom_id": _control_id("pick", target, user_id, f"pick{index}"),
            "placeholder": label, "options": options,
        }]})
    return menus


def _inline_text(value: str, limit: int) -> str:
    # 外部の件名と場所を一行のコードスパンに収め、装飾・リンク・メンションの解釈を防ぐ。
    text = " ".join(_TEXT_CONTROLS.sub("", value).split()).translate(_TEXT_REPLACEMENTS)
    text = text if len(text) <= limit else text[:limit - 1] + "…"
    return f"`{text}`" if text else ""


def _event_time(event: CalendarEvent, shown_date: date) -> str:
    start, end = event.start, event.end
    if isinstance(start, datetime) and isinstance(end, datetime):
        start = start.astimezone(CALENDAR_TIMEZONE)
        end = end.astimezone(CALENDAR_TIMEZONE)
        if start.date() == end.date() == shown_date:
            return f"{start:%H:%M}〜{end:%H:%M}"
        return f"{start.month}/{start.day} {start:%H:%M}〜{end.month}/{end.day} {end:%H:%M}"
    last_day = end - timedelta(days=1)
    return "" if start == last_day else f"{start.month}/{start.day}〜{last_day.month}/{last_day.day}"


def _detail_lines(events: list[CalendarEvent], shown_date: date, page: int, last_page: int) -> list[str]:
    weekday = _WEEKDAYS[shown_date.weekday()]
    heading = f"**{shown_date.month}月{shown_date.day}日（{weekday}）の予定**"
    if not events:
        return [heading, "この日の予定はありません。"]

    start_index = page * _DETAIL_PAGE_SIZE
    entries = events[start_index:start_index + _DETAIL_PAGE_SIZE]
    lines = [heading]
    if last_page:
        lines.append(f"{start_index + 1}〜{start_index + len(entries)}件目（全{len(events)}件）")
    for section, timed in (("終日", False), ("時刻付き", True)):
        group = [event for event in entries if isinstance(event.start, datetime) == timed]
        if not group:
            continue
        lines.append(f"**{section}**")
        for event in group:
            clock = _event_time(event, shown_date)
            title = _inline_text(event.title, 100) or "（タイトルなし）"
            row = f"・{clock} {title}" if clock else f"・{title}"
            location = _inline_text(event.location, 80)
            if location:
                row += f"\n　場所 {location}"
            if event.discord_url and _DISCORD_EVENT_URL.fullmatch(event.discord_url):
                row += f"\n　[Discord イベント]({event.discord_url})"
            lines.append(row)
    return lines


def _detail_navigation(target: tuple[int, int], user_id: str, day: int,
                       page: int, last_page: int) -> dict:
    return {"type": 1, "components": [
        _button("前の予定", _control_id("show", target, user_id, "detail_prev", day=day, page=max(0, page - 1)),
                disabled=page == 0),
        _button("次の予定", _control_id("show", target, user_id, "detail_next", day=day, page=min(last_page, page + 1)),
                disabled=page == last_page),
    ]}


def _payload(year: int, month: int, description: str, components: list[dict]) -> dict:
    return {
        "content": None,
        "embeds": [{"title": f"{year}年{month}月", "description": description}],
        "components": components,
        "allowed_mentions": {"parse": []},
    }


def render_calendar(year: int, month: int, days: dict[int, list[CalendarEvent]], *,
                    today: date, user_id: str, selected_day: int | None = None,
                    detail_page: int = 0) -> dict:
    """月間カレンダーを表示し、選択日があれば同じメッセージに詳細を載せる。"""
    target = (year, month)
    last_day = monthrange(year, month)[1]
    days = {day: events for day, events in days.items() if 1 <= day <= last_day and events}
    components = _date_menus(target, user_id, days, selected_day)
    description = [_month_grid(year, month, days, today)]
    legend = []
    if (year, month) == (today.year, today.month):
        legend.append("* 今日")
    if days:
        legend.append("日付の下は予定件数")
    if legend:
        description.append(" ・ ".join(legend))
    if not days:
        description.append("この月の予定はありません。")

    detail_page = max(0, detail_page)
    if selected_day is not None and 1 <= selected_day <= last_day:
        events = sorted(days.get(selected_day, []), key=lambda event: isinstance(event.start, datetime))
        last_page = max(0, (len(events) - 1) // _DETAIL_PAGE_SIZE)
        detail_page = min(detail_page, last_page)
        description.extend(["", *_detail_lines(events, date(year, month, selected_day), detail_page, last_page)])
        if last_page:
            components.append(_detail_navigation(target, user_id, selected_day, detail_page, last_page))

    components.insert(0, _navigation(year, month, today, user_id, selected_day, detail_page))
    return _payload(year, month, "\n".join(description), components)


def render_calendar_error(year: int, month: int, *, today: date, user_id: str,
                          selected_day: int | None = None, detail_page: int = 0) -> dict:
    """取得に失敗した月に再試行用のボタンを残す。"""
    controls = _navigation(year, month, today, user_id, selected_day, detail_page)
    return _payload(year, month, "予定を取得できませんでした。「更新」で再試行できます。", [controls])
