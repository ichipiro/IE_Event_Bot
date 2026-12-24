"""繰返し予定の選出中の一回と、次回への切替時刻を管理する。"""

import hashlib
import json
import re
from copy import deepcopy
from datetime import datetime, time, timedelta, timezone
from urllib.parse import quote, urlencode

from event_settings import MeetingDelivery, SeriesRule
from google_event_content import google_content_hash
from google_schedule_update import ScheduleValueError, google_schedule


RECURRING_STATE_KEY = "sync:google_recurring"
_JST = timezone(timedelta(hours=9))


class RecurringError(RuntimeError):
    pass


def _parse_instant(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed
    except (ValueError, TypeError):
        pass
    raise RecurringError("google_recurring_time_invalid")


def _rfc3339(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _event_time(event: dict, key: str) -> datetime:
    part = event.get(key)
    if not isinstance(part, dict):
        raise RecurringError("google_recurring_time_invalid")
    if part.get("dateTime"):
        return _parse_instant(str(part["dateTime"]))
    try:
        return datetime.strptime(str(part["date"]), "%Y-%m-%d").replace(tzinfo=_JST)
    except (KeyError, ValueError, TypeError):
        raise RecurringError("google_recurring_time_invalid") from None


def _next_day(value: datetime, at: time = time.min) -> datetime:
    local = value.astimezone(_JST)
    return datetime.combine(local.date() + timedelta(days=1), at, tzinfo=_JST)


def _occurrence_advance_at(start: datetime, end: datetime) -> datetime:
    # Google の end は排他的で、0時終了の予定は前日まで開催される。
    return _next_day(end - timedelta(microseconds=1), start.astimezone(_JST).time())


def prepare_recurring_state(calendar_id: str, previous) -> tuple[dict, bool]:
    """Calendarが一致する台帳だけを再利用し、不正な状態では処理を止める。"""
    if previous is None or (isinstance(previous, dict) and previous.get("calendar_id") != calendar_id):
        return {"version": 1, "calendar_id": calendar_id, "series": {}}, True
    if (not isinstance(previous, dict) or previous.get("version") != 1
            or not isinstance(previous.get("series"), dict)):
        raise RecurringError("google_recurring_state_invalid")
    candidate = deepcopy(previous)
    for series_id, entry in candidate["series"].items():
        if (not isinstance(series_id, str) or not series_id or not isinstance(entry, dict)
                or not isinstance(entry.get("ical_uid"), str) or not entry["ical_uid"]
                or not isinstance(entry.get("selected_id"), str)
                or not isinstance(entry.get("content_hash"), str)
                or not isinstance(entry.get("advance_at"), str)):
            raise RecurringError("google_recurring_state_invalid")
        if "ended_proof" in entry and (
                not isinstance(entry["ended_proof"], str) or not re.fullmatch(r"[0-9a-f]{64}", entry["ended_proof"])
                or entry["selected_id"] or entry["content_hash"] or entry.get("schedule") is not None
                or entry.get("apply_pending")):
            raise RecurringError("google_recurring_state_invalid")
        _parse_instant(entry["advance_at"])
        if entry["selected_id"] and (schedule := entry.get("schedule")):
            if not isinstance(schedule, dict):
                raise RecurringError("google_recurring_state_invalid")
            # 既存の台帳は翌日0時を保持しているため、保存済みの日程から再計算する。
            entry["advance_at"] = _rfc3339(_occurrence_advance_at(
                _event_time(schedule, "start"), _event_time(schedule, "end"),
            ))
    return candidate, False


def _new_series(ical_uid: str) -> dict:
    if not ical_uid:
        raise RecurringError("google_recurring_ical_uid_missing")
    return {"ical_uid": ical_uid, "selected_id": "", "content_hash": "", "advance_at": "", "change_hash": ""}


def _changes_hash(events: list[dict]) -> str:
    changes = [{
        "id": event.get("id"), "updated": event.get("updated"), "etag": event.get("etag"),
        "status": event.get("status"), "recurrence": event.get("recurrence"),
        "ical_uid": event.get("iCalUID"),
        "content_hash": google_content_hash(event),
    } for event in events]
    encoded = json.dumps(sorted(changes, key=lambda value: str(value["id"])), sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest()


async def _next_instance(
    calendar_id: str, bearer_token: str, series_id: str, entry: dict,
    now_utc: datetime, fetch_impl, cancelled_ids: set, *, strict: bool = False,
) -> tuple[dict | None, bool]:
    """次の候補と、選出済みの回が切替時刻を過ぎたかを返す。"""
    time_min = now_utc.astimezone(_JST).replace(hour=0, minute=0, second=0, microsecond=0)
    if entry["selected_id"] and time_min.date() == _parse_instant(entry["advance_at"]).astimezone(_JST).date():
        # 切替日の再取得でも、前日に終了した選出回を Google の一覧に含める。
        time_min -= timedelta(days=1)
    page_token = None
    seen_tokens = set()
    current_elapsed = False
    while True:
        params = {
            "singleEvents": "true", "showDeleted": "false", "orderBy": "startTime",
            "timeMin": _rfc3339(time_min), "iCalUID": entry["ical_uid"], "maxResults": "2500",
        }
        if page_token:
            params["pageToken"] = page_token
        url = ("https://www.googleapis.com/calendar/v3/calendars/"
               f"{quote(calendar_id, safe='')}/events?{urlencode(params)}")
        response = await fetch_impl(url, {
            "method": "GET", "headers": {"Authorization": f"Bearer {bearer_token}", "Accept": "application/json"},
        })
        status = int(response.status)
        if status >= 400:
            raise RecurringError(f"google_recurring_list_failed_{status}")
        try:
            data = json.loads(await response.text() or "{}")
        except (ValueError, TypeError):
            raise RecurringError("google_recurring_list_invalid") from None
        if (not isinstance(data, dict) or not isinstance(data.get("items", []), list)
                or (strict and (status != 200 or "items" not in data))):
            raise RecurringError("google_recurring_list_invalid")
        if strict and "nextPageToken" in data:
            token = data["nextPageToken"]
            if not isinstance(token, str) or not token.strip() or token in seen_tokens:
                raise RecurringError("google_recurring_list_invalid")
        for event in data.get("items", []):
            if not isinstance(event, dict) or (strict and (
                    event.get("recurringEventId") != series_id or event.get("iCalUID") != entry["ical_uid"]
                    or event.get("status") != "confirmed")):
                raise RecurringError("google_recurring_list_invalid")
            if (event.get("recurringEventId") != series_id or event.get("status") == "cancelled"
                    or event.get("id") in cancelled_ids):
                continue
            if not isinstance(event.get("id"), str) or not event["id"]:
                raise RecurringError("google_recurring_list_invalid")
            start, end = _event_time(event, "start"), _event_time(event, "end")
            if start >= end:
                raise RecurringError("google_recurring_time_invalid")
            if end <= now_utc:
                if event["id"] != entry["selected_id"]:
                    continue
                if now_utc >= _occurrence_advance_at(start, end):
                    current_elapsed = True
                    continue
            return event, current_elapsed
        page_token = data.get("nextPageToken")
        if not page_token:
            return None, current_elapsed
        if not isinstance(page_token, str) or page_token in seen_tokens:
            raise RecurringError("google_recurring_list_invalid")
        seen_tokens.add(page_token)


def check_ended_changes(series: dict, events: list[dict], *, queued: bool = False) -> None:
    """終了確認の印を単発化・系列の分割や古い残件で迂回させない。"""
    ended = {sid: row["ical_uid"] for sid, row in series.items() if "ended_proof" in row}
    if not ended:
        return
    for event in events:
        gid, sid, uid = event.get("id"), event.get("recurringEventId"), event.get("iCalUID")
        if gid not in ended and sid not in ended and uid not in ended.values():
            continue
        parent = gid in ended and not sid and event.get("recurrence")
        if (queued or (not parent and (sid not in ended or gid in ended))
                or uid != ended[sid or gid] or event.get("status") != "confirmed"):
            raise RecurringError("google_recurring_review_required")


def check_meeting_changes(
    rules: dict[str, SeriesRule], events: list[dict], *, series: dict | None = None, raw: bool = False,
) -> None:
    """親の削除で台帳から行が消えた後も、移行時の系列と旧回を照合する。"""
    for sid, rule in rules.items():
        if not rule.meeting:
            continue
        known = {sid, rule.google_id, *(gid for gid, _ in rule.retired)}
        if rule.setup_pending and series and sid in series:
            # 設定待ちの次回はDOに紐付けず、選出台帳だけが更新される。
            known.add(series[sid]["selected_id"])
        for event in events:
            gid, parent = event.get("id"), event.get("recurringEventId")
            uid = event.get("iCalUID")
            same_uid = bool(uid) and MeetingDelivery.fingerprint(uid) == rule.meeting.uid_hash
            cancelled = event.get("status") == "cancelled"
            if raw and gid == sid and not parent and (cancelled or event.get("recurrence")):
                pass  # 非展開差分の親は選出処理にだけ渡す。
            elif parent != sid or gid == sid:
                if gid in known or parent == sid or same_uid:
                    raise RecurringError("google_recurring_review_required")
                continue
            if not same_uid and (not cancelled or uid):
                raise RecurringError("google_recurring_review_required")


async def select_recurring_events(
    calendar_id: str, bearer_token: str, candidate: dict, events: list[dict],
    *, now_utc: datetime, fetch_impl, rules: dict[str, SeriesRule] | None = None,
    strict_delta: bool = False,
) -> tuple[list[dict], dict, list[str]]:
    """通常予定と選出回の変更だけを返し、保存は呼出元の適用成功後へ委ねる。"""
    series = candidate["series"]
    check_ended_changes(series, events)
    check_meeting_changes(rules or {}, events, series=series, raw=True)
    incoming: dict[str, list[dict]] = {}
    selected_events = []
    cancelled_ids = set()
    retired_series = {
        str(event.get("id") or "") for event in events if not event.get("recurringEventId")
        and (event.get("status") == "cancelled" or (event.get("id") in series and not event.get("recurrence")))
    }
    cancelled_occurrences = {
        event.get("id") for event in events if event.get("recurringEventId") and event.get("status") == "cancelled"
    }

    def cancel_selected(series_id: str, entry: dict):
        selected_id = entry["selected_id"]
        if selected_id and selected_id not in cancelled_ids:
            selected_events.append({"id": selected_id, "status": "cancelled", "recurringEventId": series_id})
            cancelled_ids.add(selected_id)

    # 非展開一覧の順序には依存せず、親の台帳を先に用意する。
    ordered_events = [event for event in events if not event.get("recurringEventId")]
    ordered_events.extend(event for event in events if event.get("recurringEventId"))
    for event in ordered_events:
        event_id = str((event or {}).get("id") or "")
        series_id = str((event or {}).get("recurringEventId") or "")
        if series_id:
            if series_id in retired_series:
                continue
            if series_id not in series:
                if event.get("status") == "cancelled":
                    continue
                series[series_id] = _new_series(str(event.get("iCalUID") or ""))
            incoming.setdefault(series_id, []).append(event)
            if event.get("status") == "cancelled" and event_id == series[series_id]["selected_id"]:
                cancel_selected(series_id, series[series_id])
            continue
        if event.get("status") == "cancelled" and rules and event_id in rules and rules[event_id].setup_pending:
            # 重複窓に同じ親取消が残っても、台帳から消えた親を単発の削除には渡さない。
            series.pop(event_id, None)
            continue
        if event.get("recurrence") or event_id in series:
            if event.get("status") == "cancelled" or not event.get("recurrence"):
                old = series.pop(event_id, None)
                if old:
                    cancel_selected(event_id, old)
                if event.get("status") != "cancelled":
                    selected_events.append(event)
            else:
                if event_id not in series:
                    series[event_id] = _new_series(str(event.get("iCalUID") or ""))
                elif event.get("iCalUID"):
                    series[event_id]["ical_uid"] = str(event["iCalUID"])
                incoming.setdefault(event_id, []).append(event)
            continue
        selected_events.append(event)

    for series_id, entry in series.items():
        changes = _changes_hash(incoming[series_id]) if series_id in incoming else entry.get("change_hash", "")
        dirty = changes != entry.get("change_hash", "")
        due = not entry["advance_at"] or now_utc >= _parse_instant(entry["advance_at"])
        missing_schedule = bool(entry["selected_id"] and not entry.get("schedule"))
        # Googleの更新がなくても、初回移行・公開範囲・Discord登録の変更を適用する。
        rule = (rules or {}).get(series_id, SeriesRule())
        projection = [rule.options.public, rule.options.discord, rule.projection_revision]
        reapply = rules is not None and entry.get("projection") != projection
        if not dirty and not due and not missing_schedule and not reapply:
            continue
        selected, current_elapsed = await _next_instance(
            calendar_id, bearer_token, series_id, entry, now_utc, fetch_impl, cancelled_occurrences,
            strict=strict_delta or "ended_proof" in entry,
        )
        if selected and "ended_proof" in entry:
            # 移行後に公開範囲を明示して保存するまでは、既定の公開設定で再開しない。
            if strict_delta or not rule.revision or rule.binding_pending:
                raise RecurringError("google_recurring_review_required")
            del entry["ended_proof"]
        old_id = entry["selected_id"]
        new_id = str((selected or {}).get("id") or "")
        if old_id != new_id and not (due or current_elapsed):
            cancel_selected(series_id, entry)
        if rules is not None:
            entry["projection"] = projection
        if selected is None:
            entry.update(selected_id="", content_hash="", advance_at=_rfc3339(_next_day(now_utc)), change_hash=changes, schedule=None)
            continue
        content_hash = google_content_hash(selected)
        try:
            schedule = google_schedule(selected)
        except ScheduleValueError:
            raise RecurringError("google_recurring_schedule_invalid") from None
        if rules is not None:
            entry["title"] = str(selected.get("summary") or "(タイトルなし)")[:100]
        if reapply or old_id != new_id or content_hash != entry["content_hash"]:
            selected_events.append(selected)
        advance_at = _occurrence_advance_at(_event_time(selected, "start"), _event_time(selected, "end"))
        entry.update(selected_id=new_id, content_hash=content_hash, advance_at=_rfc3339(advance_at), change_hash=changes, schedule=schedule)

    return selected_events, candidate, [entry["selected_id"] for entry in series.values() if entry["selected_id"]]
