import json
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from typing import Any

from workers import fetch as _runtime_fetch

from event_settings import SettingsError, settings_enabled
from google_auth import GoogleInspection, get_google_access_token
from google_recurring import (
    RECURRING_STATE_KEY, RecurringError, prepare_recurring_state, select_recurring_events,
)
from google_recurring_end import read_series_end


DELTA_OVERLAP = timedelta(minutes=2)


async def fetch(url: str, options: dict[str, Any] | None = None) -> Any:
    opts = options or {}
    try:
        return await _runtime_fetch(
            url,
            method=opts.get("method"),
            headers=opts.get("headers"),
            body=opts.get("body"),
        )
    except TypeError:
        return await _runtime_fetch(url, opts)

"""
Google Calendar の差分取得を担当するモジュール。
- Google Events API から updatedMin ベースで変更分を取得
- 次回実行用カーソル（sync:updated_min）を算出
- Notion/Discord への反映は行わず、呼び出し元へ items を返す
"""


def _env_text(env, key: str, default: str = "") -> str:
    """
    Worker env から文字列を安全に取得する。
    """
    value = getattr(env, key, None)
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _parse_rfc3339(value: str | None):
    """
    RFC3339 文字列を datetime へ変換する。
    失敗時は None を返し、上位でスキップ判定できるようにする。
    """
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def _to_rfc3339_z(dt: datetime) -> str:
    # Google API クエリに使いやすい RFC3339(Z) 形式へ正規化。
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


async def ended_series_evidence(calendar: str, inspection: GoogleInspection, sid: str, uid: str) -> tuple[str, str, set[str]]:
    """移行の点検専用。取得・形式の異常を空の開催回一覧として扱わない。"""
    try:
        return await read_series_end(calendar, inspection.token, sid, uid, now=datetime.now(timezone.utc), fetch_impl=inspection.fetch)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        raise RecurringError("google_recurring_end_unconfirmed") from None


async def _google_events_list(
    calendar_id: str,
    bearer_token: str,
    *,
    updated_min: str | None,
    fetch_impl=None,
    single_events: bool = True,
    validate_response: bool = False,
    strict_delta: bool = False,
):
    # Google Calendar API の events.list を最後のページまで全部たどって、イベント一覧をまとめて取得する
    events = []
    page_token = None
    seen_tokens: set[str] = set()

    while True:
        params = [
            f"singleEvents={'true' if single_events else 'false'}",
            "showDeleted=true",
            "maxResults=2500",
        ]
        if updated_min:
            params.append(f"updatedMin={quote(updated_min, safe=':-T+.Z')}")
        if page_token:
            params.append(f"pageToken={quote(page_token, safe='')}")
        url = (
            "https://www.googleapis.com/calendar/v3/calendars/"
            f"{quote(calendar_id, safe='')}/events?{'&'.join(params)}"
        )
        # Google API リクエスト
        response = await (fetch_impl or fetch)(
            url,
            {
                "method": "GET",
                "headers": {
                    "Authorization": f"Bearer {bearer_token}",
                    "Accept": "application/json",
                },
            },
        )
        # 読み取り
        status = int(response.status) # HTTPステータス
        text = await response.text()
        if status >= 400:
            # 上位で status を見てリカバリできるように返す。
            return None, status, text
        data = {}
        if text:
            try:
                data = json.loads(text)
            except Exception:
                if validate_response:
                    return None, 502, "google_list_invalid_response"
                data = {}
        if strict_delta and (status != 200 or not isinstance(data, dict) or "items" not in data):
            return None, 502, "google_list_invalid_response"
        if validate_response and (
            not isinstance(data, dict) or not isinstance(data.get("items", []), list)
            or any(not isinstance(event, dict) for event in data.get("items", []))
        ):
            return None, 502, "google_list_invalid_response"
        events.extend(data.get("items") or [])

        # 次ページがあるかどうか判定
        page_token = data.get("nextPageToken")
        if strict_delta and "nextPageToken" in data:
            if not isinstance(page_token, str) or not page_token.strip() or page_token in seen_tokens:
                return None, 502, "google_list_invalid_response"
            seen_tokens.add(page_token)
        if not page_token:
            break
    return events, 200, ""


async def run_google_delta_fetch(
    env, state, *, commit_cursor: bool = True, fetch_impl=None, event_selector=None,
    now_utc: datetime | None = None, strict_delta: bool = False, inspection: GoogleInspection | None = None,
):
    """
    Googleカレンダーの差分イベントを取る
    KV の同期カーソル(updated_min)を更新する
    ただし Notion/Discord への同期はまだやらない
    """
    # 認証情報と対象カレンダーを先に検証し、失敗理由を明示的に返す。
    calendar_id = _env_text(env, "GOOGLE_CALENDAR_ID", "")
    if not calendar_id:
        return {"ok": False, "error": "missing_google_calendar_id", "events": 0}
    if strict_delta or inspection is not None:
        # 移行の差分は現物確認と同じ認可でのみ取得し、ここでは保存しない。
        if not strict_delta or inspection is None or commit_cursor or fetch_impl is not None:
            return {"ok": False, "error": "google_inspection_required", "events": 0}
        bearer_token, fetch_impl = inspection.token, inspection.fetch
    else:
        bearer_token = await get_google_access_token(env, state)
    if not bearer_token:
        return {"ok": False, "error": "missing_google_access_token", "events": 0}

    recurring_enabled = _env_text(env, "GOOGLE_RECURRING_NEXT_ONLY", "false").lower() in ("1", "true", "yes", "on")
    recurring_state: dict = {}
    bootstrap = False
    calendar_changed = False
    if recurring_enabled:
        if not state.enabled():
            return {"ok": False, "error": "google_recurring_state_required", "events": 0}
        try:
            previous_recurring = await state.get_json(RECURRING_STATE_KEY, None)
            calendar_changed = isinstance(previous_recurring, dict) and previous_recurring.get("calendar_id") != calendar_id
            recurring_state, bootstrap = prepare_recurring_state(
                calendar_id, previous_recurring,
            )
        except (RecurringError, SettingsError) as exc:
            return {"ok": False, "error": str(exc), "events": 0}

    updated_min = await state.get_sync_updated_min() if state.enabled() else None
    if calendar_changed:
        updated_min = None
    previous_cursor = _parse_rfc3339(updated_min)
    if previous_cursor is not None and previous_cursor.tzinfo is None:
        previous_cursor = previous_cursor.replace(tzinfo=timezone.utc)
    # 不正なカーソルでは完全同期に戻す。
    updated_min = _to_rfc3339_z(previous_cursor - DELTA_OVERLAP) if previous_cursor else None
    # 同期カーソル無しの最初の同期は常に完全同期を実行する.
    request_updated_min = None if bootstrap else updated_min
    list_options = {"single_events": False, "validate_response": True} if recurring_enabled else {}
    if strict_delta:
        if not request_updated_min or not recurring_enabled:
            return {"ok": False, "error": "google_delta_required", "events": 0}
        list_options["strict_delta"] = True
        # 移行終了時も全系列の現物を再選出する。変更するのは照合用の台帳コピーだけ。
        for entry in recurring_state["series"].values():
            entry.pop("projection", None)
    fetch_started = now_utc or datetime.now(timezone.utc)
    events, status, body = await _google_events_list(
        calendar_id,
        bearer_token,
        updated_min=request_updated_min,
        fetch_impl=fetch_impl,
        **list_options,
    )
    full_fallback = False
    if not strict_delta and events is None and status == 400 and request_updated_min:
        # カーソルが壊れている場合は完全同期にフォールバック.
        events, status, body = await _google_events_list(
            calendar_id,
            bearer_token,
            updated_min=None,
            fetch_impl=fetch_impl,
            **list_options,
        )
        full_fallback = True
    if not strict_delta and events is None and status == 410:
        # カーソルが古すぎる場合は完全同期にフォールバック.
        events, status, body = await _google_events_list(
            calendar_id,
            bearer_token,
            updated_min=None,
            fetch_impl=fetch_impl,
            **list_options,
        )
        full_fallback = True
    if events is None:
        return {
            "ok": False,
            "error": "google_list_failed",
            "status": status,
            "events": 0,
            "body": body[:500],
        }
    if event_selector is not None:
        events = event_selector(events)
    
    # 取得イベントの updated 時刻を解析
    updated_values = [_parse_rfc3339((e or {}).get("updated")) for e in events]
    updated_values = [d if d.tzinfo else d.replace(tzinfo=timezone.utc) for d in updated_values if d is not None]
    # 重複窓の古い変更だけが届いてもカーソルを戻さない。空の一覧では取得開始以降を次回に残す。
    next_instant = max(updated_values, default=fetch_started)
    if previous_cursor is not None and not full_fallback:
        next_instant = max(previous_cursor, next_instant)
    if strict_delta and next_instant > fetch_started:
        # 未来のカーソルや取得開始後の更新を確定し、未照合の差分を飛ばさない。
        return {"ok": False, "error": "google_delta_time_invalid", "events": 0}
    next_cursor = _to_rfc3339_z(next_instant)
    # 再選出で親・例外の差分が置き換わる前の一覧も、移行時だけ照合に渡す。
    result_extra = {"raw_items": events} if strict_delta else {}
    if recurring_enabled:
        if bootstrap and updated_min and not full_fallback:
            # 台帳初期化の全件一覧を、古い単発予定の再作成へ流さない。
            cutoff = _parse_rfc3339(updated_min)
            events = [event for event in events if (
                event.get("recurrence") or event.get("recurringEventId")
                or event.get("status") == "cancelled"
                or ((edited := _parse_rfc3339(event.get("updated"))) is not None
                    and cutoff is not None and edited >= cutoff)
            )]
        try:
            rules = await state.get_series_rules() if settings_enabled(env) else None
            events, recurring_state, selected_ids = await select_recurring_events(
                calendar_id, bearer_token, recurring_state, events,
                now_utc=now_utc or datetime.now(timezone.utc), fetch_impl=fetch_impl or fetch, rules=rules,
                strict_delta=strict_delta,
            )
        except (RecurringError, SettingsError) as exc:
            return {"ok": False, "error": str(exc), "events": 0}
        result_extra.update(recurring_state=recurring_state, recurring_selected_ids=selected_ids)
    # カーソル保存
    if commit_cursor and state.enabled():
        if recurring_enabled:
            await state.put_json_if_changed(RECURRING_STATE_KEY, recurring_state)
        await state.set_sync_updated_min(next_cursor)

    return {
        "ok": True,
        "events": len(events),
        "next_updated_min": next_cursor,
        "items": events,
        **result_extra,
    }
