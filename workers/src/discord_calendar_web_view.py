"""公開ページと Discord Activity の月表示・日別詳細。"""

from calendar import monthrange
from datetime import date, datetime
from html import escape
from urllib.parse import urlencode

from discord_calendar_data import MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR, CalendarEvent
from discord_calendar_view import _MONTH_CALENDAR, _WEEKDAY_COLUMNS, _WEEKDAYS, _event_time, _month_shift


_STYLE = """
  :root {
    color-scheme: light;
    font-family: system-ui, sans-serif;
    color: var(--text);
    background: var(--background);
    --text: #17213c;
    --background: #f5f6fa;
    --surface: #fff;
    --line: #dce0eb;
    --muted: #535e77;
    --accent: #384ac7;
    --accent-soft: #e9edff;
    --focus: #3347bf;
    --button-text: #26314f;
    --button-hover-line: #a6afeb;
    --day-hover: #f1f3ff;
    --day-hover-line: #8b98e0;
    --saturday: #285188;
    --sunday: #9a374c;
    --selected: #384ac7;
    --event-accent: #293ba9;
    --selected-count: #dee4ff;
    --empty-cell: #f6f7fb;
  }
  *, *::before, *::after { box-sizing: border-box; }
  [hidden] { display: none !important; }
  body { margin: 0; }
  a { color: var(--accent); }
  a:focus-visible, button:focus-visible {
    outline: 3px solid var(--focus);
    outline-offset: 2px;
  }
  .page {
    width: min(100% - 48px, 1100px);
    margin: 0 auto;
    padding: 48px 0 64px;
  }
  .toolbar {
    display: flex;
    justify-content: space-between;
    align-items: flex-end;
    gap: 16px;
    margin-bottom: 20px;
  }
  h1, h2, p { margin: 0; }
  h1 {
    font-size: clamp(1.9rem, 5vw, 3rem);
    font-weight: 730;
    line-height: 1.12;
    letter-spacing: -.04em;
  }
  h2 { font-size: 1.35rem; line-height: 1.38; }
  .month-nav {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }
  .month-nav > * {
    display: inline-grid;
    place-items: center;
    min-height: 40px;
    padding: 0 12px;
    border: 1px solid var(--line);
    border-radius: 8px;
    background: var(--surface);
    color: var(--button-text);
    font-size: .875rem;
    font-weight: 630;
    text-decoration: none;
    white-space: nowrap;
  }
  .month-nav button { cursor: pointer; font-family: inherit; }
  .month-nav a:hover, .month-nav button:hover { background: var(--accent-soft); border-color: var(--button-hover-line); }
  .month-nav span { color: var(--muted); background: transparent; }
  .calendar-layout {
    display: grid;
    grid-template-columns: minmax(0, 1.85fr) minmax(0, 1fr);
    gap: 18px;
    align-items: start;
  }
  .surface {
    background: var(--surface);
    border: 1px solid var(--line);
    border-radius: 16px;
  }
  .month-grid {
    display: grid;
    grid-template-columns: repeat(7, minmax(0, 1fr));
    gap: 4px;
    padding: 14px;
  }
  .weekday {
    padding: 4px 0 8px;
    text-align: center;
    color: var(--muted);
    font-size: .82rem;
    font-weight: 650;
  }
  .weekday.saturday { color: var(--saturday); }
  .weekday.sunday { color: var(--sunday); }
  .day {
    display: flex;
    min-width: 0;
    min-height: 70px;
    padding: 8px;
    align-items: flex-start;
    flex-direction: column;
    gap: 6px;
    border: 1px solid var(--line);
    border-radius: 7px;
    background: var(--surface);
    color: inherit;
    font: inherit;
    text-align: left;
    cursor: pointer;
  }
  .day:hover { border-color: var(--day-hover-line); background: var(--day-hover); }
  .day[aria-current="date"] { border-color: var(--accent); }
  .day[aria-current="date"] .day-number { color: var(--accent); }
  .day[aria-pressed="true"] { border-color: var(--accent); background: var(--selected); color: #fff; }
  .day[aria-pressed="true"] .day-number { color: inherit; }
  .day-number { font-weight: 680; font-variant-numeric: tabular-nums; line-height: 1; }
  .day-count {
    max-width: 100%;
    padding: 2px 5px;
    overflow: hidden;
    border-radius: 4px;
    background: var(--accent-soft);
    color: var(--event-accent);
    font-size: .72rem;
    font-weight: 650;
    font-variant-numeric: tabular-nums;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .day[aria-pressed="true"] .day-count { background: var(--selected-count); }
  .empty-cell { background: var(--empty-cell); border-radius: 7px; }
  .day-details, .notice { padding: 22px; }
  .day-summary {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 4px 12px;
    margin-bottom: 18px;
  }
  .detail-count { color: var(--muted); font-size: .82rem; font-weight: 650; }
  .events { margin: 0; padding: 0; list-style: none; }
  .event { padding: 13px 0; border-top: 1px solid var(--line); overflow-wrap: anywhere; }
  .event:last-child { padding-bottom: 0; }
  .event-time { margin-bottom: 3px; color: var(--event-accent); font-size: .82rem; font-weight: 670; }
  .event-title { font-size: 1rem; font-weight: 660; }
  .event-location { margin-top: 5px; color: var(--muted); font-size: .85rem; }
  .empty-day { color: var(--muted); font-size: .95rem; }
  .notice { line-height: 1.6; }
  .notice p { color: var(--muted); }
  @media (max-width: 720px) {
    .page { width: calc(100% - 28px); padding-top: 26px; }
    .toolbar { align-items: flex-start; flex-direction: column; }
    .calendar-layout { grid-template-columns: minmax(0, 1fr); gap: 14px; }
    .month-grid { padding: 9px; }
    .day { min-height: 54px; padding: 6px 4px; }
    .day-details, .notice { padding: 17px; }
  }
"""

_ACTIVITY_THEME = """
  :root {
    color-scheme: dark;
    --text: #f2f3f5;
    --background: #1a1b1e;
    --surface: #24252a;
    --line: #3e4049;
    --muted: #b5bac1;
    --accent: #a5adff;
    --accent-soft: #353957;
    --focus: #a5adff;
    --button-text: #e0e1e5;
    --button-hover-line: #727ad1;
    --day-hover: #303344;
    --day-hover-line: #727ad1;
    --saturday: #91b9f8;
    --sunday: #ff9da6;
    --selected: #4652ce;
    --event-accent: #d4d8ff;
    --selected-count: #30345f;
    --empty-cell: #202126;
  }
"""

_SCRIPT = """
  const page = document.querySelector("main.page");
  const arrowDays = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 };

  function setCalendarAddress(url) {
    const address = new URL(window.location.href);
    for (const key of ["year", "month", "day"]) {
      const value = url.searchParams.get(key);
      if (value === null) {
        address.searchParams.delete(key);
      } else {
        address.searchParams.set(key, value);
      }
    }
    history.replaceState(null, "", address);
  }

  page.addEventListener("click", (event) => {
    const target = event.target.closest(".month-grid button[data-day]");
    if (!target) {
      return;
    }
    const day = target.dataset.day;
    for (const button of page.querySelectorAll(".month-grid button[data-day]")) {
      button.setAttribute("aria-pressed", String(button === target));
    }
    for (const panel of page.querySelectorAll("[data-day-panel]")) {
      panel.hidden = panel.dataset.dayPanel !== day;
    }
    const refresh = document.getElementById("calendar-reload");
    const url = new URL(refresh.dataset.calendarUrl || refresh.href, window.location.origin);
    url.searchParams.set("day", day);
    if (refresh.dataset.calendarUrl) {
      refresh.dataset.calendarUrl = url.pathname + url.search;
    } else {
      refresh.href = url;
    }
    setCalendarAddress(url);
  });

  page.addEventListener("keydown", (event) => {
    const target = event.target.closest(".month-grid button[data-day]");
    const shift = arrowDays[event.key];
    if (!target || typeof shift !== "number") {
      return;
    }
    event.preventDefault();
    const days = page.querySelectorAll(".month-grid button[data-day]");
    days[Number(target.dataset.day) - 1 + shift]?.focus();
  });
"""


_ACTIVITY_SCRIPT = """
  const parameters = new URLSearchParams(window.location.search);
  const opening = page.querySelector("[data-activity-loading]");
  let pending;

  async function loadActivityCalendar(url) {
    const loading = opening?.isConnected;
    const instanceId = parameters.get("instance_id");
    if (instanceId) {
      url.searchParams.set("instance_id", instanceId);
    }
    pending?.abort();
    const request = new AbortController();
    pending = request;
    page.setAttribute("aria-busy", "true");
    const previousError = page.querySelector("[data-load-error]");
    previousError?.remove();
    try {
      const response = await fetch(url, { redirect: "error", signal: request.signal });
      const text = await response.text();
      const next = new DOMParser().parseFromString(text, "text/html").querySelector("main.page");
      if (request.signal.aborted) {
        return;
      }
      if ((!response.ok && ![400, 401, 503].includes(response.status)) || !next?.querySelector("h1")) {
        throw new Error("activity_calendar_invalid_response");
      }
      page.replaceChildren(...next.children);
      document.title = page.querySelector("h1").textContent;
      setCalendarAddress(url);
      page.querySelector("#calendar-reload")?.focus();
    } catch (error) {
      if (!request.signal.aborted) {
        if (loading) {
          opening.remove();
        }
        const notice = document.createElement("p");
        notice.dataset.loadError = "true";
        notice.setAttribute("role", "alert");
        notice.textContent = loading
          ? "カレンダーを取得できませんでした。Discord で Activity を開き直してください。"
          : "予定を取得できませんでした。「更新」で再試行できます。";
        page.append(notice);
      }
    } finally {
      if (pending === request) {
        page.removeAttribute("aria-busy");
      }
    }
  }

  page.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-calendar-url]");
    if (button) {
      void loadActivityCalendar(new URL(button.dataset.calendarUrl, window.location.origin));
    }
  });

  const frameId = parameters.get("frame_id");
  if (frameId && window.parent !== window) {
    const source = window.parent.opener || window.parent;
    const discordOrigin = /^https:\\/\\/(?:[a-z]+\\.)?discord(?:app)?\\.com$|^https:\\/\\/staging\\.discord\\.co$/;
    const referrer = document.referrer ? new URL(document.referrer).origin : "";
    if (opening) {
      const onReady = (event) => {
        const allowedOrigin = discordOrigin.test(event.origin) || event.origin === window.location.origin || event.origin === "null";
        if (event.source !== source || !allowedOrigin ||
            !Array.isArray(event.data) || event.data[0] !== 1 || event.data[1]?.evt !== "READY") {
          return;
        }
        window.removeEventListener("message", onReady);
        window.clearTimeout(readyTimeout);
        const url = new URL("/activity", window.location.origin);
        for (const key of ["year", "month", "day"]) {
          for (const value of parameters.getAll(key)) {
            url.searchParams.append(key, value);
          }
        }
        void loadActivityCalendar(url);
      };
      const readyTimeout = window.setTimeout(() => {
        window.removeEventListener("message", onReady);
        opening.setAttribute("role", "alert");
        opening.textContent = "Discord と接続できませんでした。Activity を開き直してください。";
      }, 8000);
      window.addEventListener("message", onReady);
    }
    source.postMessage([0, {
      v: 1,
      encoding: "json",
      client_id: document.body.dataset.activityApplicationId,
      frame_id: frameId,
    }], discordOrigin.test(referrer) ? referrer : "*");
  }
"""


def calendar_activity_script() -> str:
    return _SCRIPT + _ACTIVITY_SCRIPT


def calendar_activity_styles() -> str:
    return _STYLE + _ACTIVITY_THEME


def _calendar_url(year: int, month: int, day: int | None = None, *, activity: bool) -> str:
    query = {"year": year, "month": month}
    if day is not None:
        query["day"] = day
    return ("/activity?" if activity else "/calendar?") + escape(urlencode(query))


def _month_nav(year: int, month: int, today: date, selected_day: int | None, *, activity: bool) -> str:
    def control(label: str, url: str, *, refresh: bool = False) -> str:
        identity = ' id="calendar-reload"' if refresh else ""
        if activity:
            return f'<button type="button"{identity} data-calendar-url="{url}">{label}</button>'
        return f'<a{identity} href="{url}">{label}</a>'

    controls = []
    for label, (target_year, target_month) in (
        ("前月", _month_shift(year, month, -1)),
        ("今月", (today.year, today.month)),
        ("翌月", _month_shift(year, month, 1)),
    ):
        if MIN_CALENDAR_YEAR <= target_year <= MAX_CALENDAR_YEAR:
            controls.append(control(label, _calendar_url(target_year, target_month, activity=activity)))
        else:
            controls.append(f'<span aria-disabled="true">{label}</span>')
    controls.append(control("更新", _calendar_url(year, month, selected_day, activity=activity), refresh=True))
    return '<nav class="month-nav" aria-label="月の移動と更新">' + "".join(controls) + "</nav>"


def _day_cell(day: date, count: int, today: date, selected: int) -> str:
    today_attribute = ' aria-current="date"' if day == today else ""
    weekday = _WEEKDAYS[day.weekday()]
    label = f"{day.month}月{day.day}日（{weekday}）・{count}件"
    pressed = str(day.day == selected).lower()
    count_badge = f'<span class="day-count" aria-hidden="true">{count}件</span>' if count else ""
    return (
        f'<button class="day" type="button" data-day="{day.day}" aria-label="{label}" '
        f'aria-controls="day-details" aria-pressed="{pressed}"{today_attribute}>'
        f'<span class="day-number" aria-hidden="true">{day.day}</span>{count_badge}</button>'
    )


def _month_grid(year: int, month: int, days: dict[int, list[CalendarEvent]], today: date, selected: int) -> str:
    weekend_classes = {"日": " sunday", "土": " saturday"}
    cells = [f'<span class="weekday{weekend_classes.get(weekday, "")}" aria-hidden="true">{weekday}</span>'
             for weekday in _WEEKDAY_COLUMNS]
    for week in _MONTH_CALENDAR.monthdayscalendar(year, month):
        for day in week:
            if day:
                cells.append(_day_cell(date(year, month, day), len(days.get(day, [])), today, selected))
            else:
                cells.append('<span class="empty-cell" aria-hidden="true"></span>')
    return '<div class="month-grid surface" role="group" aria-label="日付を選択">' + "".join(cells) + "</div>"


def _event_item(event: CalendarEvent, day: date) -> str:
    time = _event_time(event, day)
    if not isinstance(event.start, datetime):
        time = f"終日 · {time}" if time else "終日"
    location = f'<p class="event-location">{escape(event.location)}</p>' if event.location else ""
    return (
        f'<li class="event"><p class="event-time">{time}</p>'
        f'<p class="event-title">{escape(event.title)}</p>{location}</li>'
    )


def _day_details(year: int, month: int, days: dict[int, list[CalendarEvent]], selected: int) -> str:
    panels = []
    for number in range(1, monthrange(year, month)[1] + 1):
        day = date(year, month, number)
        events = days.get(number, [])
        weekday = _WEEKDAYS[day.weekday()]
        detail = '<p class="empty-day">予定なし</p>'
        if events:
            detail = '<ul class="events">' + "".join(_event_item(event, day) for event in events) + "</ul>"
        hidden = "" if number == selected else " hidden"
        panels.append(
            f'<section data-day-panel="{number}"{hidden}><div class="day-summary">'
            f'<h2>{month}月{number}日（{weekday}）</h2>'
            f'<span class="detail-count">{len(events)}件</span></div>{detail}</section>'
        )
    return (
        '<aside class="day-details surface" id="day-details" aria-label="日別の予定" aria-live="polite">'
        + "".join(panels) + "</aside>"
    )


def _document(
    title: str, content: str, script: str = "", *, activity_application_id: str | None = None, dark: bool = False,
) -> str:
    body_attribute = ""
    styles = calendar_activity_styles() if dark else _STYLE
    stylesheet = f"<style>{styles}</style>"
    if activity_application_id is not None:
        body_attribute = f' data-activity-application-id="{escape(activity_application_id)}"'
        stylesheet = '<link rel="stylesheet" href="/activity.css">'
        script = '<script src="/activity.js" defer></script>'
    return f"""<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escape(title)}</title>
  {stylesheet}
</head>
<body{body_attribute}><main class="page">{content}</main>{script}</body>
</html>"""


def render_calendar_page(
    year: int,
    month: int,
    days: dict[int, list[CalendarEvent]],
    *,
    today: date,
    selected_day: int | None,
    nonce: str | None = None,
    error: bool = False,
    activity_application_id: str | None = None,
) -> str:
    title = f"{year}年{month}月"
    default_day = today.day if (today.year, today.month) == (year, month) else 1
    selected = selected_day if selected_day and 1 <= selected_day <= monthrange(year, month)[1] else default_day
    activity = activity_application_id is not None
    nav = _month_nav(year, month, today, selected, activity=activity)
    header = f'<header class="toolbar"><h1>{title}</h1>{nav}</header>'
    if error:
        return _document(
            title, header + '<div class="surface notice" role="alert">予定を取得できませんでした。</div>',
            activity_application_id=activity_application_id,
        )
    grid = _month_grid(year, month, days, today, selected)
    details = _day_details(year, month, days, selected)
    script = f'<script nonce="{escape(nonce)}">{_SCRIPT}</script>' if nonce is not None else ""
    return _document(
        title, header + f'<div class="calendar-layout">{grid}{details}</div>', script,
        activity_application_id=activity_application_id,
    )


def render_calendar_notice(title: str, message: str, *, activity: bool = False) -> str:
    header = f'<header class="toolbar"><h1>{escape(title)}</h1></header>'
    return _document(title, header + f'<section class="surface notice"><p>{escape(message)}</p></section>', dark=activity)


def render_calendar_activity_bootstrap(application_id: str) -> str:
    return _document(
        "カレンダー",
        '<header class="toolbar"><h1>カレンダー</h1></header>'
        '<p class="surface notice" data-activity-loading role="status">カレンダーを読み込んでいます。</p>',
        activity_application_id=application_id,
    )
