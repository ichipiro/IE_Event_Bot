import hashlib
import json
import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from workers import fetch as _runtime_fetch

from google_event_content import DISCORD_CONTENT_HASH, google_content_hash
from google_auth import get_google_access_token
from google_calendar_sync import DELTA_OVERLAP
from google_recurring import RecurringError, check_ended_changes, check_meeting_changes
from event_settings import SeriesRule, SettingsError, settings_enabled
from external_events import publication_allowed
from google_schedule_update import ScheduleValueError, google_schedule, requested_schedule
from notion_schedule_store import (
    NotionScheduleError,
    read_schedule_baseline,
    save_schedule_baseline,
    schedule_confirmed_date,
)

_DISCORD_ACK_PENDING = "_ie_discord_ack_pending"
_DISCORD_NOT_FOUND = object()
_APPLIED_KEY = "sync:google_applied"


class _PageIdWriteFailed(RuntimeError):
    """作成に成功したページを、書き戻しの再試行でも直接参照できるようにする。"""

    def __init__(self, database_id: str, page_id: str):
        super().__init__("notion_page_id_write_failed")
        self.database_id = database_id
        self.page_id = page_id


async def fetch(url: str, options: dict[str, Any] | None = None) -> Any:
    opts = options or {}
    try:
        request = _runtime_fetch(
            url,
            method=opts.get("method"),
            headers=opts.get("headers"),
            body=opts.get("body"),
        )
    except TypeError:
        request = _runtime_fetch(url, opts)
    # 送信後のTypeErrorでDiscord予定を重複作成しない。
    return await request

"""
Google Calendar 差分イベントを Notion / Discord へ適用するモジュール。

責務:
- GoogleイベントIDを主キーに internal/external Notion DB を upsert
- cancel イベントは Notion アーカイブ + Discord 削除
- gcal<->notion / gcal<->discord の対応マップを KV に保持
"""


def _env_text(env, key: str, default: str = "") -> str:
    """Worker env から文字列設定を取得する。"""
    value = getattr(env, key, None)
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _env_bool(env, key: str, default: bool) -> bool:
    """Worker env の bool 設定を取得する。"""
    value = getattr(env, key, None)
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _prop(env, key: str, default: str) -> str:
    """Notion プロパティ名の env 上書きを解決する。"""
    return _env_text(env, key, default)


def _notion_headers(env) -> dict:
    """Notion API 共通ヘッダを返す。"""
    token = _env_text(env, "NOTION_TOKEN", "")
    return {
        "Authorization": f"Bearer {token}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }


def _parse_rfc3339(value: str | None):
    """RFC3339 文字列を datetime へ変換する。失敗時は None。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def _at_least_as_recent(candidate: dict, previous: dict) -> bool:
    candidate_time = _parse_rfc3339(candidate.get("updated"))
    previous_time = _parse_rfc3339(previous.get("updated"))
    return (candidate_time is None or previous_time is None or candidate_time.tzinfo is None
            or previous_time.tzinfo is None or candidate_time >= previous_time)


def _to_discord_iso(dt):
    """Discord API 向けの UTC ISO8601(Z) へ変換する。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_google_event_times(event: dict):
    """
    Googleイベントの開始/終了時刻を datetime として返す。
    - dateTime と date(日付のみ)の両方を扱う
    - end が欠ける/不正な場合は +1h で補完
    """

    def parse_part(part: dict, is_end: bool = False):
        date_time = part.get("dateTime")
        date_only = part.get("date")
        # 変換
        if date_time:
            dt = _parse_rfc3339(date_time)
            if dt:
                return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        if date_only:
            try:
                d = datetime.strptime(date_only, "%Y-%m-%d") # datetime変換
                base = d.replace(tzinfo=timezone(timedelta(hours=9))) # JST(UTC+9)を付ける
                """
                開始なら9時間足す -> 09:00 JST
                終了なら1時間足す -> 01:00 JST
                """
                return base + (timedelta(hours=1) if is_end else timedelta(hours=9))
            except Exception:
                return None
        return None

    start_dt = parse_part((event or {}).get("start") or {}, is_end=False)
    end_dt = parse_part((event or {}).get("end") or {}, is_end=True)
    if not start_dt:
        return None, None
    # 終了が開始以下なら1時間イベントとして補完
    if not end_dt or end_dt <= start_dt:
        end_dt = start_dt + timedelta(hours=1)
    return start_dt, end_dt


def _build_notion_date(event: dict):
    """Google の start/end を Notion date 形式へ変換する。"""
    start = (event or {}).get("start") or {}
    end = (event or {}).get("end") or {}
    start_iso = start.get("dateTime") or start.get("date")
    end_iso = end.get("dateTime") or end.get("date")
    if not start_iso:
        return None
    payload = {"start": start_iso}
    if end_iso:
        payload["end"] = end_iso
    return payload


def _tracked_schedule(event: dict, recurring_selection: set[str] | None) -> dict | None:
    """直接編集の対象になるGoogle予定の日時を正規化する。"""
    private = _google_private_props(event)
    if str(private.get("ie_origin") or "").strip().lower() == "discord" or event.get("recurrence"):
        return None
    if event.get("recurringEventId") and (recurring_selection is None or event.get("id") not in recurring_selection):
        return None
    try:
        return google_schedule(event)
    except ScheduleValueError:
        return None


async def _can_skip_internal_date(env, state, page: dict, event_id: str, schedule: dict) -> bool:
    """Googleの日時が変わっていなければ、内部ページの有効な日時を残す。"""
    baseline = await read_schedule_baseline(env, state, str(page["id"]), event_id)
    if baseline != schedule:
        return False
    try:
        requested_schedule(schedule_confirmed_date(env, page), end_exclusive=True)
    except (NotionScheduleError, ScheduleValueError):
        return False
    return True


def _notion_extract_rich_text(page: dict | None, prop_name: str):
    """Notion rich_text の先頭要素を文字列化して返す。"""
    props = (page or {}).get("properties", {}) or {}
    rich = ((props.get(prop_name) or {}).get("rich_text") or [])
    if not rich:
        return None
    node = rich[0] or {}
    plain = node.get("plain_text")
    if plain:
        text = str(plain).strip()
        return text or None
    content = (node.get("text") or {}).get("content")
    if content:
        text = str(content).strip()
        return text or None
    return None


def page_id_to_fill(env, page: dict) -> str | None:
    """自ページIDの欄が明確に空なら補完値を返す。未取得の列や別の値は上書きしない。"""
    properties = page.get("properties")
    if not isinstance(properties, dict):
        return None
    prop = properties.get(_prop(env, "NOTION_PROP_PAGE_ID", "ページID"))
    if not isinstance(prop, dict) or prop.get("type", "rich_text") != "rich_text":
        return None
    parts = prop.get("rich_text")
    if not isinstance(parts, list):
        return None
    for part in parts:
        if not isinstance(part, dict) or part.get("type", "text") != "text":
            return None
        if "text" in part:
            text = part["text"]
            if not isinstance(text, dict) or text.get("content") != "" or part.get("plain_text", "") != "":
                return None
        elif part.get("plain_text") != "":
            return None
    page_id = page.get("id")
    return page_id if isinstance(page_id, str) and page_id.strip() else None


def _page_in_database(page: dict, database_id: str) -> bool:
    """ページの親DBをハイフン表記の差を除いて照合する。"""
    parent_id = str(((page or {}).get("parent") or {}).get("database_id") or "")
    return bool(parent_id) and parent_id.replace("-", "").lower() == database_id.replace("-", "").lower()


def _resolve_discord_event_id_for_google_event(
    env,
    google_event_id: str,
    notion_page: dict | None,
    fallback_page: dict | None,
    gcal_discord_map: dict,
) -> str | None:
    """
    Googleイベントに対応する Discord event id を既知情報から推定する。

    探索順:
    1) internal/external Notion page の message_id
    2) KV の gcal_discord_map
    """
    prop_message_id = _prop(env, "NOTION_PROP_MESSAGE_ID", "メッセージID")
    for page in (notion_page, fallback_page):
        notion_discord_id = _notion_extract_rich_text(page, prop_message_id)
        # Discord 連携前の Notion ページでは、検索用に Google ID を保存している。
        if notion_discord_id and notion_discord_id != google_event_id:
            return notion_discord_id
    mapped_id = str((gcal_discord_map or {}).get(google_event_id) or "").strip()
    return mapped_id or None


def _google_private_props(event: dict) -> dict:
    """Google event.extendedProperties.private を辞書で返す。"""
    props = (((event or {}).get("extendedProperties") or {}).get("private") or {})
    return props if isinstance(props, dict) else {}


async def _ack_discord_content(env, state, event: dict, content_hash: str) -> bool:
    """Discordへ適用済みのGoogle内容を記録し、古いhashの再一致を防ぐ。"""
    calendar_id = _env_text(env, "GOOGLE_CALENDAR_ID")
    token = await get_google_access_token(env, state)
    if not calendar_id or not token:
        return False
    event_id = str(event.get("id") or "")
    response = await fetch(
        "https://www.googleapis.com/calendar/v3/calendars/"
        f"{quote(calendar_id, safe='')}/events/{quote(event_id, safe='')}",
        {
            "method": "PATCH",
            "headers": {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            "body": json.dumps({"extendedProperties": {"private": {DISCORD_CONTENT_HASH: content_hash}}}),
        },
    )
    return int(response.status) == 200


def _google_origin_discord_event_id(event: dict) -> str | None:
    """
    Discord 由来で Google に作られたイベントなら元の Discord event id を返す。
    """
    props = _google_private_props(event)
    origin = str(props.get("ie_origin") or "").strip().lower()
    discord_event_id = str(props.get("ie_discord_event_id") or "").strip()
    if origin == "discord" and discord_event_id:
        return discord_event_id
    return None


def _log_notion_http_failure(operation: str, status: int) -> None:
    """Cronで失敗した操作を、予定IDやAPI応答本文を含めずに記録する。"""
    print(json.dumps({
        "event": "google_apply_notion_request_failed",
        "operation": operation,
        "http_status": status,
    }))


async def _notion_query_by_google_event_id(env, db_id: str, google_event_id: str):
    """GoogleイベントID一致で Notion ページを1件検索する。"""
    if not db_id or not google_event_id:
        return None
    prop_google_id = _prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID")
    body = {
        "filter": {
            "property": prop_google_id,
            "rich_text": {"equals": str(google_event_id)},
        }
    }
    # E2Eではこの照会だけを差し替え、通常のHTTP失敗処理へ応答を渡す。
    query_fetch = getattr(env, "_google_notion_query_fetch", None) or fetch
    response = await query_fetch(
        f"https://api.notion.com/v1/databases/{db_id}/query",
        {
            "method": "POST",
            "headers": _notion_headers(env),
            "body": json.dumps(body, ensure_ascii=False),
        },
    )
    # 読み取り
    status = int(response.status)
    if status != 200:
        _log_notion_http_failure("query_by_google_id", status)
        raise RuntimeError("notion_google_query_failed")
    data = json.loads(await response.text() or "{}")
    results = data.get("results") or []
    return results[0] if results else None


async def _notion_query_by_message_id(env, db_id: str, message_id: str):
    """message_id一致で Notion ページを1件検索する（外部DB互換用途）。"""
    if not db_id or not message_id:
        return None
    prop_message_id = _prop(env, "NOTION_PROP_MESSAGE_ID", "メッセージID")
    body = {
        "filter": {
            "property": prop_message_id,
            "rich_text": {"equals": str(message_id)},
        }
    }
    # Notion API リクエスト
    response = await fetch(
        f"https://api.notion.com/v1/databases/{db_id}/query",
        {
            "method": "POST",
            "headers": _notion_headers(env),
            "body": json.dumps(body, ensure_ascii=False),
        },
    )
    # 読み取り
    status = int(response.status)
    if status != 200:
        _log_notion_http_failure("query_by_message_id", status)
        raise RuntimeError("notion_message_query_failed")
    data = json.loads(await response.text() or "{}")
    results = data.get("results") or []
    return results[0] if results else None


async def _notion_get_page(env, page_id: str):
    """Notion page_id からページを直接取得する。"""
    if not page_id:
        return None
    # Notion API リクエスト
    response = await fetch(
        f"https://api.notion.com/v1/pages/{page_id}",
        {"method": "GET", "headers": _notion_headers(env)},
    )
    # 読み取り
    status = int(response.status)
    if status == 404:
        return None
    if status != 200:
        _log_notion_http_failure("page_read", status)
        raise RuntimeError("notion_page_read_failed")
    data = json.loads(await response.text() or "{}")
    return data if data.get("id") else None


async def _notion_update_event(
    env,
    page_id: str,
    *,
    name=None,
    content=None,
    date_prop=None,
    event_url=None,
    google_event_id=None,
    page_uuid=None,
    message_id=None,
    location=None,
):
    """
    Notion イベントページを部分更新する。

    設計:
    - None の引数は更新対象から除外
    - プロパティ名は NOTION_PROP_* で上書き可能
    """
    if not page_id:
        return False
    prop_title = _prop(env, "NOTION_PROP_TITLE", "イベント名")
    prop_content = _prop(env, "NOTION_PROP_CONTENT", "内容")
    prop_date = _prop(env, "NOTION_PROP_DATE", "日時")
    prop_message_id = _prop(env, "NOTION_PROP_MESSAGE_ID", "メッセージID")
    prop_page_id = _prop(env, "NOTION_PROP_PAGE_ID", "ページID")
    prop_event_url = _prop(env, "NOTION_PROP_EVENT_URL", "イベントURL")
    prop_google_id = _prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID")
    prop_location = _prop(env, "NOTION_PROP_LOCATION", "場所")

    props = {}
    if name is not None:
        props[prop_title] = {"title": [{"text": {"content": str(name)}}]}
    if content is not None:
        props[prop_content] = {"rich_text": [{"text": {"content": str(content)}}]}
    if date_prop is not None:
        props[prop_date] = {"date": date_prop}
    if event_url is not None:
        props[prop_event_url] = {"url": str(event_url)}
    if google_event_id is not None:
        props[prop_google_id] = {"rich_text": [{"text": {"content": str(google_event_id)}}]}
    if page_uuid is not None:
        props[prop_page_id] = {"rich_text": [{"text": {"content": str(page_uuid)}}]}
    if message_id is not None:
        props[prop_message_id] = {"rich_text": [{"text": {"content": str(message_id)}}]}
    if location is not None:
        props[prop_location] = {"rich_text": [{"text": {"content": str(location)}}]}

    # 所有資源E2EではDiscord IDだけの書戻し要求にAPI拒否を注入する。
    update_fetch = (
        getattr(env, "_google_notion_writeback_fetch", None)
        if set(props) == {prop_message_id} else None
    ) or fetch
    response = await update_fetch(
        f"https://api.notion.com/v1/pages/{page_id}",
        {
            "method": "PATCH",
            "headers": _notion_headers(env),
            "body": json.dumps({"properties": props}, ensure_ascii=False),
        },
    )
    return int(response.status) in (200, 201)


async def _notion_create_event(
    env,
    db_id: str,
    *,
    name: str,
    content: str,
    date_prop: dict,
    creator_id: str,
    event_url,
    google_event_id,
    message_id,
    location=None,
):
    """
    Notion イベントページを新規作成する。
    作成後に page_uuid を自ページIDで更新する。
    """
    if not db_id:
        return None
    prop_title = _prop(env, "NOTION_PROP_TITLE", "イベント名")
    prop_content = _prop(env, "NOTION_PROP_CONTENT", "内容")
    prop_date = _prop(env, "NOTION_PROP_DATE", "日時")
    prop_message_id = _prop(env, "NOTION_PROP_MESSAGE_ID", "メッセージID")
    prop_creator_id = _prop(env, "NOTION_PROP_CREATOR_ID", "作成者ID")
    prop_page_id = _prop(env, "NOTION_PROP_PAGE_ID", "ページID")
    prop_event_url = _prop(env, "NOTION_PROP_EVENT_URL", "イベントURL")
    prop_google_id = _prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID")
    prop_location = _prop(env, "NOTION_PROP_LOCATION", "場所")

    props = {
        prop_title: {"title": [{"text": {"content": str(name)}}]},
        prop_content: {"rich_text": [{"text": {"content": str(content)}}]},
        prop_date: {"date": date_prop},
        prop_message_id: {"rich_text": [{"text": {"content": str(message_id or "")}}]},
        prop_creator_id: {"rich_text": [{"text": {"content": str(creator_id)}}]},
        prop_page_id: {"rich_text": [{"text": {"content": ""}}]},
    }
    if event_url is not None:
        props[prop_event_url] = {"url": str(event_url)}
    if google_event_id is not None:
        props[prop_google_id] = {"rich_text": [{"text": {"content": str(google_event_id)}}]}
    if location is not None:
        props[prop_location] = {"rich_text": [{"text": {"content": str(location)}}]}

    # Notion API リクエスト
    create_fetch = getattr(env, "_google_notion_create_fetch", None) or fetch
    response = await create_fetch(
        "https://api.notion.com/v1/pages",
        {
            "method": "POST",
            "headers": _notion_headers(env),
            "body": json.dumps(
                {"parent": {"database_id": db_id}, "properties": props},
                ensure_ascii=False,
            ),
        },
    )
    # 読み取り
    if int(response.status) not in (200, 201):
        return None
    data = json.loads(await response.text() or "{}")
    page_id = data.get("id")
    if not page_id:
        return None
    try:
        saved = await _notion_update_event(env, page_id, page_uuid=page_id)
    except Exception as exc:
        raise _PageIdWriteFailed(db_id, page_id) from exc
    if not saved:
        raise _PageIdWriteFailed(db_id, page_id)
    return page_id


async def _notion_archive_page(env, page: dict):
    """Notion ページをゴミ箱に移し、移動済みなら完了として扱う。"""
    page_id = (page or {}).get("id")
    if not page_id:
        return False
    if page.get("archived") is True or page.get("in_trash") is True:
        return True
    # Notion API リクエスト
    response = await fetch(
        f"https://api.notion.com/v1/pages/{page_id}",
        {
            "method": "PATCH",
            "headers": _notion_headers(env),
            "body": json.dumps({"archived": True}, ensure_ascii=False),
        },
    )
    status = int(response.status)
    if status not in (200, 201):
        _log_notion_http_failure("page_archive", status)
        return False
    return True


async def _discord_api_request(env, method: str, path: str, payload=None):
    """Discord REST API 共通ラッパー。失敗時は None。"""
    token = _env_text(env, "DISCORD_TOKEN", "")
    if not token:
        return None
    # Dicord REST API リクエスト
    response = await fetch(
        f"https://discord.com/api/v10{path}",
        {
            "method": method.upper(),
            "headers": {
                "Authorization": f"Bot {token}",
                "Content-Type": "application/json",
            },
            "body": None if payload is None else json.dumps(payload, ensure_ascii=False),
        },
    )
    # 読み取り
    status = int(response.status)
    if method.upper() == "GET" and status == 404:
        return _DISCORD_NOT_FOUND
    if method.upper() == "DELETE" and status == 404:
        # 前回の削除成功後に状態保存が失敗していても、取消を完了できる。
        return {}
    if status >= 400:
        print(json.dumps({"event": "google_apply_discord_request_failed", "method": method, "http_status": status}))
        return None
    text = await response.text()
    if status == 204 or not text:
        return {}
    try:
        return json.loads(text)
    except Exception:
        return {}


def _discord_sync_available(env):
    """Discord 反映に必要な設定が揃っているか判定する。"""
    if not _env_bool(env, "DISCORD_SYNC_ENABLED", True):
        return False
    if not _env_text(env, "DISCORD_TOKEN", ""):
        return False
    if not _env_text(env, "DISCORD_GUILD_ID", ""):
        return False
    return True


def _build_discord_description(env, description: str | None, google_event_id: str):
    """
    Discord説明文を組み立てる。
    - 必要なら Googleカレンダー用の識別マーカーを末尾に付ける
    - 長すぎる場合は文字数制限で切る
    """
    base = str(description or "").strip()
    append_marker = _env_bool(env, "DISCORD_APPEND_GCAL_MARKER", False)
    marker_prefix = _env_text(env, "DISCORD_ORIGIN_MARKER_PREFIX", "[gcal-id:")
    limit_raw = _env_text(env, "DISCORD_DESCRIPTION_LIMIT", "1000") # 最大文字数
    try:
        limit = int(limit_raw)
    except Exception:
        limit = 1000
    if append_marker:
        marker = f"{marker_prefix}{google_event_id}]"
        text = f"{base}\n\n{marker}" if base else marker
    else:
        text = base
    return text[: max(1, limit)]


def _build_discord_payload(env, event: dict):
    """Google イベントを Discord イベント payload へ変換する。"""
    google_event_id = str((event or {}).get("id") or "")
    if not google_event_id:
        return None
    start_dt, end_dt = _parse_google_event_times(event)
    if not start_dt:
        return None
    limit_name = int(_env_text(env, "DISCORD_NAME_LIMIT", "100") or "100")
    limit_loc = int(_env_text(env, "DISCORD_LOCATION_LIMIT", "100") or "100")
    # Googleイベントに location が無い場合に使う代替文字列
    fallback_loc = _env_text(env, "DISCORD_LOCATION_FALLBACK", "Google Calendar")
    location = str((event or {}).get("location") or fallback_loc).strip()
    original_name = str((event or {}).get("summary") or "(タイトルなし)")
    name = original_name[: max(1, limit_name)]
    return {
        "name": name,
        "description": _build_discord_description(
            env,
            (event or {}).get("description"),
            google_event_id,
        ),
        "privacy_level": 2,
        "entity_type": 3,
        "scheduled_start_time": _to_discord_iso(start_dt),
        "scheduled_end_time": _to_discord_iso(end_dt),
        "entity_metadata": {"location": location[: max(1, limit_loc)]},
    }


def _matches_discord_projection(env, event: dict, current: dict) -> bool:
    """終了時刻を補わず、Googleからの投影とDiscordの現物を照合する。"""
    payload = _build_discord_payload(env, event)
    return bool(payload and str(current.get("status")) == "1"
                and all(_parse_rfc3339(current.get(key)) == _parse_rfc3339(payload[key])
                        for key in ("scheduled_start_time", "scheduled_end_time"))
                and payload["name"] == current.get("name") and payload["description"] == (current.get("description") or "")
                and payload["entity_metadata"]["location"].strip()
                == str((current.get("entity_metadata") or {}).get("location") or "").strip())


async def _register_meeting(env, state, rule: SeriesRule, event: dict, mapping: dict) -> str:
    """移行済み系列の新規登録だけは、現物を確認してからDOと対応表を確定する。"""
    sid, gid = event["recurringEventId"], event["id"]
    snapshot = await state.get_discord_snapshot()
    claim = await state.start_meeting_registration(sid, rule, gid)
    created = await _discord_create_event(env, event)
    did = created.get("id") if isinstance(created, dict) else None
    if (not isinstance(did, str) or not did.strip() or did in snapshot or did in mapping.values()
            or did in (rule.discord_id, rule.withdrawn_id)):
        raise RuntimeError("meeting_registration_pending")
    guild = _env_text(env, "DISCORD_GUILD_ID")
    current = await _discord_api_request(env, "GET", f"/guilds/{guild}/scheduled-events/{quote(did, safe='')}")
    if (not isinstance(current, dict) or current.get("id") != did or current.get("guild_id") != guild
            or not _matches_discord_projection(env, event, current)):
        raise RuntimeError("meeting_registration_pending")
    await state.bind_series_event(sid, rule, event, did, registration=claim)
    mapping[gid] = did
    return did


async def _discord_create_event(env, event: dict):
    """Discord イベントを新規作成する。"""
    guild_id = _env_text(env, "DISCORD_GUILD_ID", "")
    payload = _build_discord_payload(env, event)
    if not guild_id or not payload:
        return None
    # Dicord REST API リクエスト
    return await _discord_api_request(
        env,
        "POST",
        f"/guilds/{guild_id}/scheduled-events",
        payload=payload,
    )


async def _discord_update_event(env, discord_event_id: str, event: dict):
    """Discord イベントを更新する。"""
    guild_id = _env_text(env, "DISCORD_GUILD_ID", "")
    payload = _build_discord_payload(env, event)
    if not guild_id or not discord_event_id or not payload:
        return None
    # Dicord REST API リクエスト
    return await _discord_api_request(
        env,
        "PATCH",
        f"/guilds/{guild_id}/scheduled-events/{discord_event_id}",
        payload=payload,
    )


async def _discord_delete_event(env, discord_event_id: str):
    """Discord イベントを削除する。"""
    guild_id = _env_text(env, "DISCORD_GUILD_ID", "")
    if not guild_id or not discord_event_id:
        return False
    # Dicord REST API リクエスト
    result = await _discord_api_request(
        env,
        "DELETE",
        f"/guilds/{guild_id}/scheduled-events/{discord_event_id}",
    )
    return result is not None


async def _sync_to_discord(
    env,
    event: dict,
    notion_page: dict | None,
    fallback_page: dict | None,
    gcal_discord_map: dict,
    *,
    discord_deleter=None,
):
    """
    Googleイベントを Discord 側へ同期し、DiscordイベントIDを返す。
ws    Discord ID(message_id / mapped_id) 探索順:
    1) notion_page.message_id
    2) fallback_page.message_id
    3) KVマップ(gcal_discord_map)
    """
    if not _discord_sync_available(env):
        return None
    google_event_id = str((event or {}).get("id") or "")
    if not google_event_id:
        return None
    discord_event_id = _resolve_discord_event_id_for_google_event(
        env, google_event_id, notion_page, fallback_page, gcal_discord_map,
    )

    # 同期時にGoogle側で削除されていたらDiscord側も削除
    if (event or {}).get("status") == "cancelled":
        if discord_event_id:
            if not await (discord_deleter or _discord_delete_event)(env, discord_event_id):
                raise RuntimeError("discord_delete_failed")
        gcal_discord_map.pop(google_event_id, None)
        return None
    
    # discord_event_idがNoneでなければDiscord側更新
    if discord_event_id:
        updated = await _discord_update_event(env, discord_event_id, event)
        if isinstance(updated, dict):
            resolved = str(updated.get("id") or discord_event_id)
            gcal_discord_map[google_event_id] = resolved
            return resolved
        return None
    # discord_event_idがNoneならDiscord側新規作成
    created = await _discord_create_event(env, event)
    if isinstance(created, dict) and created.get("id"):
        resolved = str(created["id"])
        gcal_discord_map[google_event_id] = resolved
        return resolved
    return None


def _check_external_link(env, page: dict, database: str, google_id: str, rule: SeriesRule, mapping: dict) -> None:
    """旧形式の公開行は、内部ページの編集可能なIDだけでは所有を認めない。"""
    if not _page_in_database(page, database):
        raise RuntimeError("notion_external_page_scope_mismatch")
    linked = _notion_extract_rich_text(page, _prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID"))
    if linked:
        if linked != google_id:
            raise RuntimeError("notion_external_page_scope_mismatch")
        return
    message_id = _notion_extract_rich_text(page, _prop(env, "NOTION_PROP_MESSAGE_ID", "メッセージID"))
    if not message_id or not (message_id == google_id or message_id == mapping.get(google_id)
                              or (rule.google_id == google_id and message_id == rule.discord_id)):
        raise RuntimeError("notion_external_page_scope_mismatch")


def _verified_discord_id(env, google_id: str, rule: SeriesRule, mapping: dict, page, external_page) -> str:
    """ページのアーカイブやDiscordの更新・削除前に、両DBと紐付けを照合する。"""
    discord_id = str(mapping.get(google_id) or "")
    if discord_id == rule.withdrawn_id and discord_id != rule.discord_id:
        discord_id = ""
    if rule.google_id == google_id and rule.discord_id:
        if discord_id and discord_id != rule.discord_id:
            raise RuntimeError("discord_binding_conflict")
        discord_id = rule.discord_id
    # 編集可能なNotionのメッセージIDだけを根拠に別のDiscord予定を削除しない。
    for target in (page, external_page):
        linked_id = _resolve_discord_event_id_for_google_event(env, google_id, target, None, {})
        if linked_id and linked_id not in (discord_id, rule.withdrawn_id):
            raise RuntimeError("discord_binding_unverified")
    if discord_id and any(gid != google_id and did == discord_id for gid, did in mapping.items()):
        raise RuntimeError("discord_binding_conflict")
    return discord_id


async def _withdraw_discord(env, state, event: dict, rule: SeriesRule, discord_id: str, page, external_page):
    """削除着手と完了を記録し、Notionには検索用のGoogle IDを残す。"""
    google_id = event["id"]
    series_id = event["recurringEventId"]
    if discord_id:
        if not _discord_sync_available(env):
            raise RuntimeError("discord_delete_unavailable")
        await state.bind_series_event(series_id, rule, event, discord_id)
        if not await _discord_delete_event(env, discord_id):
            raise RuntimeError("discord_delete_failed")
    await state.bind_series_event(series_id, rule, event, "")
    for target in (page, external_page):
        if target and not await _notion_update_event(env, target["id"], message_id=google_id):
            raise RuntimeError("notion_withdraw_writeback_failed")


async def _resume_discord_id(env, rule: SeriesRule) -> str:
    """削除の成否が不明なときだけ実在を確認し、通信失敗では重複作成しない。"""
    if not rule.discord_id or rule.discord_id != rule.withdrawn_id:
        return rule.discord_id
    guild_id = _env_text(env, "DISCORD_GUILD_ID")
    result = await _discord_api_request(env, "GET", f"/guilds/{guild_id}/scheduled-events/{rule.discord_id}")
    if result is _DISCORD_NOT_FOUND:
        return ""
    if (not isinstance(result, dict) or result.get("id") != rule.discord_id
            or result.get("guild_id", guild_id) != guild_id):
        raise RuntimeError("discord_binding_unverified")
    return rule.discord_id


def _fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _event_version(event: dict) -> dict:
    """同じupdatedでも、取消・表示内容・同期元が違えば別の変更として扱う。"""
    fields = ("status", "summary", "description", "location", "start", "end", "htmlLink",
              "creator", "recurringEventId", "extendedProperties")
    return {"updated": str(event.get("updated") or ""), "hash": _fingerprint([event.get(k) for k in fields])}


def _applied_scope(env, *, recurring: bool, track_notion_schedule: bool) -> str:
    return _fingerprint([
        _env_text(env, "GOOGLE_CALENDAR_ID"), _env_text(env, "NOTION_EVENT_INTERNAL_ID"), _env_text(env, "NOTION_EVENT_ID"),
        _env_text(env, "DISCORD_GUILD_ID"), _discord_sync_available(env), recurring, track_notion_schedule,
    ])


def _read_applied(saved, scope: str) -> dict[str, dict]:
    """不完全な版の時刻だけで新しい変更を捨てない。"""
    if not isinstance(saved, dict) or saved.get("scope") != scope or not isinstance(saved.get("events"), dict):
        return {}
    return {
        event_id: version for event_id, version in saved["events"].items()
        if isinstance(version, dict) and set(version) == {"updated", "hash"}
        and isinstance(version["updated"], str) and isinstance(version["hash"], str)
        and re.fullmatch(r"[0-9a-f]{64}", version["hash"])
    }


def _trim_applied(applied: dict, cursor: datetime, listed_ids: set[str]) -> dict:
    """次回の重複窓に残る版だけ保持する。日時のない削除は一覧にある間だけ残す。"""
    cutoff = cursor - DELTA_OVERLAP
    kept = {}
    for event_id, version in applied.items():
        updated = _parse_rfc3339(version["updated"])
        if updated is not None and updated.tzinfo is not None:
            if updated >= cutoff:
                kept[event_id] = version
        elif event_id in listed_ids:
            kept[event_id] = version
    return kept


async def apply_google_events(
    env, state, events: list[dict], *, discord_syncer=None, notion_updater=None,
    recurring_selection: set[str] | None = None,
    recurring_entries: dict[str, dict] | None = None,
    confirmed_events: dict[str, dict] | None = None,
    delta_cursor: str | None = None,
    verify_page: Callable[[dict | None, str, dict, str, str], None] | None = None,
):
    """
    Google Calendar のイベント一覧を受け取り、Notion と Discord に反映する。
    1回で処理しすぎないように件数制限し、失敗分は次回へ繰り越す。
    """
    internal_db = _env_text(env, "NOTION_EVENT_INTERNAL_ID", "")
    external_db = _env_text(env, "NOTION_EVENT_ID", "")
    if not _env_text(env, "NOTION_TOKEN", "") or not internal_db:
        return {"ok": False, "error": "missing_notion_env", "processed": 0}
    track_notion_schedule = (
        state.enabled()
        and _env_bool(env, "NOTION_SCHEDULE_REQUESTS_ENABLED", False)
        and internal_db.replace("-", "").lower() != external_db.replace("-", "").lower()
    )

    try:
        rules = await state.get_series_rules() if settings_enabled(env) else {}
        # 設定値の誤りで期間制限を解除しない。
        publication_allowed(env, None)
        gcal_discord_map = await state.get_gcal_discord_map() if state.enabled() else {}
        # 古い対応表には別の開催回しかないこともある。対象のIDが届くまで上書きしない。
        for rule in rules.values():
            if rule.binding_pending:
                rule.resolved_discord_id(gcal_discord_map)
    except (SettingsError, ValueError) as exc:
        return {"ok": False, "error": str(exc), "processed": 0}

    # 1回あたりの最大処理件数を決める
    queue_key = "sync:google_apply_queue"
    max_events_raw = _env_text(env, "GOOGLE_APPLY_MAX_EVENTS_PER_RUN", "10")
    try:
        max_events = max(1, int(max_events_raw))
    except Exception:
        max_events = 10

    # state からマップとキューを読む
    if state.enabled():
        gcal_notion_map = await state.get_gcal_notion_map()
        queued_events = await state.get_json(queue_key, [])
        if not isinstance(queued_events, list):
            queued_events = []
    else:
        gcal_notion_map = {"internal": {}, "external": {}}
        queued_events = []
 
    # 選出外の残件を捨てる前に、別経路からの単発化・再公開を拒否する。
    try:
        batch = [*queued_events, *(confirmed_events or {}).values(), *(events or [])]
        if recurring_entries is not None:
            check_ended_changes(recurring_entries, batch, queued=True)
        check_meeting_changes(rules, batch, series=recurring_entries)
        protected = {did for rule in rules.values() if rule.meeting
                     for did in (rule.discord_id, rule.withdrawn_id, *(old for _, old in rule.retired)) if did}
        if protected and any(_google_origin_discord_event_id(event) in protected for event in batch):
            raise RecurringError("google_recurring_review_required")
    except RecurringError as exc:
        return {"ok": False, "error": str(exc), "processed": 0}

    # 今回渡されたイベントと、前回残りをマージ
    # 一覧にまだ載っていない確定日時も反映する。繰り返し予定は選出中の回に限定する。
    selected_ids = recurring_selection or set()
    unlisted = {
        event_id: event for event_id, event in (confirmed_events or {}).items()
        if not event.get("recurringEventId") or event_id in selected_ids
    }
    confirmed_ids = set(unlisted)
    incoming_events = []
    for event in events or []:
        event_id = str((event or {}).get("id") or "")
        confirmed = unlisted.pop(event_id, None)
        if confirmed is not None:
            if event.get("status") != "cancelled" and _at_least_as_recent(confirmed, event):
                event = confirmed
            else:
                # 新しい一覧の変更まで、確定日時による再投影として扱わない。
                confirmed_ids.discard(event_id)
        incoming_events.append(event)
    incoming_events.extend(unlisted.values())
    if recurring_selection is not None:
        # 切替前の残件や翌日まで待機していた回は、現在の選出結果に従う。
        queued_events = [
            event for event in queued_events
            if not (event or {}).get("recurringEventId")
            or (event or {}).get("status") == "cancelled"
            or str((event or {}).get("id") or "") in recurring_selection
        ]
    cursor = _parse_rfc3339(delta_cursor) if state.enabled() else None
    applied = {}
    scope = ""
    if cursor is not None:
        scope = _applied_scope(env, recurring=recurring_selection is not None, track_notion_schedule=track_notion_schedule)
        applied = _read_applied(await state.get_json(_APPLIED_KEY, {}), scope)

    # 同じIDの新版は、繰越位置とDiscordへの反映済み情報を保ったまま差し替える。
    pending = {str(e["id"]): e for e in queued_events if (e or {}).get("id")}
    queued_ids = set(pending)
    for event in incoming_events:
        event_id = str((event or {}).get("id") or "")
        if not event_id:
            continue
        queued = pending.get(event_id)
        if queued:
            if not _at_least_as_recent(event, queued):
                continue
            if (queued.get("status") == "cancelled" and event.get("status") != "cancelled"
                    and event_id in confirmed_ids):
                continue
            if queued.get(_DISCORD_ACK_PENDING):
                event = {**event, _DISCORD_ACK_PENDING: queued[_DISCORD_ACK_PENDING]}
        pending[event_id] = event

    # 台帳が先に届いた場合、空や一部だけのキューを書き戻すと未着の残件を消してしまう。
    if recurring_entries is not None and any(
        entry.get("apply_pending") and entry["selected_id"] and entry["selected_id"] not in pending
        for entry in recurring_entries.values()
    ):
        return {"ok": False, "error": "google_recurring_queue_pending", "processed": 0}

    # 取得の重複だけを除外する。キュー、日時確定、台帳による選出は再試行・再投影が必要。
    merged_queue = []
    for event_id, event in pending.items():
        # 設定待ちでは選出台帳だけを進める。旧キューや取消もNotion・Discordに反映しない。
        rule = rules.get(event.get("recurringEventId"))
        if rule and rule.setup_pending:
            continue
        previous = applied.get(event_id)
        if (previous is not None and event_id not in queued_ids and event_id not in confirmed_ids
                and not (recurring_selection is not None and event.get("recurringEventId"))
                and (not _at_least_as_recent(event, previous) or previous == _event_version(event))):
            continue
        merged_queue.append(event)

    # 今回処理する分と、次回に回す分を分ける
    target_events = merged_queue[:max_events]
    remaining_events = merged_queue[max_events:]

    processed = 0
    had_error = False
    errors = []
    internal_map = gcal_notion_map.get("internal") or {}
    external_map = gcal_notion_map.get("external") or {}
    retry_events = []

    # 各Googleイベントを1件ずつ処理
    for index, event in enumerate(target_events):
        google_event_id = str((event or {}).get("id") or "")
        if not google_event_id:
            continue
        origin_discord_event_id = _google_origin_discord_event_id(event)
        series_id = str(event.get("recurringEventId") or "")
        rule = rules.get(series_id, SeriesRule())
        cancelled = event.get("status") == "cancelled"
        exclude_external = not cancelled and not rule.options.public
        processed += 1
        event_failed = False
        if external_db and external_db.replace("-", "").lower() == internal_db.replace("-", "").lower():
            had_error = True
            errors.append(f"notion_external_database_conflict:{google_event_id}")
            retry_events.append(event)
            continue
        try:
            start_dt, end_dt = _parse_google_event_times(event)
            within_period = cancelled or publication_allowed(env, start_dt)
            # Notion内部DB (マップ -> direct fetch -> DBクエリ).
            page = None
            mapped_discord_id = gcal_discord_map.get(google_event_id, "")
            mapped_internal_page_id = str(internal_map.get(google_event_id) or "")
            # マップで引く
            if mapped_internal_page_id:
                page = await _notion_get_page(env, mapped_internal_page_id)
                if rule.revision and page and (
                    not _page_in_database(page, internal_db)
                    or _notion_extract_rich_text(page, _prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID"))
                    != google_event_id
                ):
                    page = None
                if not page and not verify_page:
                    internal_map.pop(google_event_id, None)
            # 移行時は照合前の検索結果で対応表を上書きしない。既存の対応先が消えても作り直さない。
            if not page and not (verify_page and mapped_internal_page_id):
                page = await _notion_query_by_google_event_id(env, internal_db, google_event_id)
                if not page and origin_discord_event_id:
                    page = await _notion_query_by_message_id(env, internal_db, origin_discord_event_id)
                if page and page.get("id") and not verify_page:
                    internal_map[google_event_id] = str(page["id"])
            if verify_page and (page or mapped_internal_page_id):
                verify_page(page, internal_db, internal_map, google_event_id, mapped_discord_id)

            # Notion外部DB (マップ -> direct fetch -> DBクエリ).
            external_page = None
            if external_db and (within_period or exclude_external):
                mapped_external_page_id = str(external_map.get(google_event_id) or "")
                # マップで引く
                if mapped_external_page_id:
                    external_page = await _notion_get_page(env, mapped_external_page_id)
                    if rule.revision and external_page and (
                        (not exclude_external and (external_page.get("archived") or external_page.get("in_trash")))
                        or not _page_in_database(external_page, external_db)
                        or _notion_extract_rich_text(
                            external_page, _prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID"),
                        ) != google_event_id
                    ):
                        # 古い対応表だけを根拠に、別DB・別予定のページを取り下げない。
                        external_page = None
                    # ページが無ければ削除
                    if not external_page and not verify_page:
                        external_map.pop(google_event_id, None)
                # GoogleイベントIDでDB検索
                if not external_page and not (verify_page and mapped_external_page_id):
                    external_page = await _notion_query_by_message_id(env, external_db, google_event_id)
                    if not external_page:
                        external_page = await _notion_query_by_google_event_id(env, external_db, google_event_id)
                    if not external_page:
                        discord_event_id = _resolve_discord_event_id_for_google_event(
                            env,
                            google_event_id,
                            page,
                            None,
                            gcal_discord_map,
                        )
                        # Discord同期済みなら、その DiscordイベントID で探す
                        if discord_event_id:
                            external_page = await _notion_query_by_message_id(
                                env,
                                external_db,
                                discord_event_id,
                            )
                    # Discord由来なら DiscordイベントID でも探す
                    if not external_page and origin_discord_event_id:
                        external_page = await _notion_query_by_message_id(
                            env,
                            external_db,
                            origin_discord_event_id,
                        )
                    if external_page and external_page.get("id") and not verify_page:
                        external_map[google_event_id] = str(external_page["id"])
                if verify_page and (external_page or mapped_external_page_id):
                    verify_page(external_page, external_db, external_map, google_event_id, mapped_discord_id)

            if rule.revision and external_page:
                _check_external_link(env, external_page, external_db, google_event_id, rule, gcal_discord_map)
            same_occurrence = rule.google_id == google_event_id
            verified_id = ""
            # 移行時は通常予定の手入力リンクも、別の予定の更新・削除に使わせない。
            if verify_page or (rule.revision and (
                    cancelled or not rule.options.discord or same_occurrence or rule.meeting or google_event_id in gcal_discord_map)):
                verified_id = _verified_discord_id(env, google_event_id, rule, gcal_discord_map, page, external_page)
            if rule.meeting and not cancelled and (origin_discord_event_id or (not same_occurrence and verified_id)):
                raise RuntimeError("discord_binding_unverified")
            if verify_page and not rule.options.discord and verified_id:
                # 移行時のOFFは削除済みと照合した回だけ。変更・取消でも旧IDにDELETEを送らない。
                if not same_occurrence or verified_id != rule.discord_id:
                    raise RuntimeError("discord_binding_unverified")
                verified_id = ""

            # キャンセル済みイベントの処理
            if cancelled:
                if page:
                    if not await _notion_archive_page(env, page):
                        raise RuntimeError("notion_internal_archive_failed")
                    internal_map.pop(google_event_id, None)
                if external_page:
                    if not await _notion_archive_page(env, external_page):
                        raise RuntimeError("notion_external_archive_failed")
                    external_map.pop(google_event_id, None)
                if origin_discord_event_id:
                    gcal_discord_map[google_event_id] = origin_discord_event_id
                else:
                    if rule.revision:
                        # 取り下げ後の取消でも、削除対象をNotionから再推定しない。
                        page = external_page = None
                        if verified_id:
                            gcal_discord_map[google_event_id] = verified_id
                        else:
                            gcal_discord_map.pop(google_event_id, None)
                    await (discord_syncer or _sync_to_discord)(env, event, page, external_page, gcal_discord_map)
                if same_occurrence and rule.binding_pending:
                    await state.bind_series_event(series_id, rule, event, "")
                continue

            if exclude_external and external_db:
                if external_page:
                    external_discord_id = _notion_extract_rich_text(
                        external_page, _prop(env, "NOTION_PROP_MESSAGE_ID", "メッセージID"),
                    )
                    if (not external_page.get("archived") and not external_page.get("in_trash")
                            and not await _notion_archive_page(env, external_page)):
                        raise RuntimeError("notion_external_archive_failed")
                    # 公開ページが唯一の対応情報でも、内部同期の失敗後にDiscordを重複作成しない。
                    if (rule.options.discord and external_discord_id and external_discord_id != google_event_id
                            and not gcal_discord_map.get(google_event_id)):
                        gcal_discord_map[google_event_id] = external_discord_id
                external_map.pop(google_event_id, None)
                external_page = None

            # イベント内容を取り出す
            name = str((event or {}).get("summary") or "(untitled)")
            content = str((event or {}).get("description") or "")
            event_url = (event or {}).get("htmlLink")
            location = (event or {}).get("location")
            creator_id = str((((event or {}).get("creator") or {}).get("email")) or "unknown")
            now_utc = datetime.now(timezone.utc)
            # すでに終わったイベントは内部ページ新規作成しない
            skip_internal_create = page is None and end_dt is not None and end_dt.astimezone(timezone.utc) <= now_utc
            # Notionの日付プロパティを作る
            date_prop = _build_notion_date(event)
            if not date_prop:
                continue
            tracked_schedule = (
                _tracked_schedule(event, recurring_selection)
                if track_notion_schedule and (not page or _page_in_database(page, internal_db))
                else None
            )

            # 内部Notionページを更新または作成
            # 既存ページがある場合は更新
            if page:
                internal_date = date_prop
                restoring = rule.meeting and rule.meeting.reset_message and not rule.discord_id
                if not restoring and tracked_schedule is not None and await _can_skip_internal_date(
                    env, state, page, google_event_id, tracked_schedule,
                ):
                    internal_date = None
                ok = await (notion_updater or _notion_update_event)(
                    env,
                    page["id"],
                    name=name,
                    content=content,
                    date_prop=internal_date,
                    page_uuid=page_id_to_fill(env, page),
                    event_url=event_url,
                    google_event_id=google_event_id,
                    location=location,
                )
                if not ok:
                    had_error = True
                    event_failed = True
                    errors.append(f"notion_internal_update_failed:{google_event_id}")
                else:
                    internal_map[google_event_id] = str(page["id"])
                    if tracked_schedule is not None and internal_date is not None:
                        await save_schedule_baseline(env, state, str(page["id"]), google_event_id, tracked_schedule)
            # ページが無い場合は作成
            elif not skip_internal_create and not origin_discord_event_id:
                page_id = await _notion_create_event(
                    env,
                    internal_db,
                    name=name,
                    content=content,
                    date_prop=date_prop,
                    creator_id=creator_id,
                    event_url=event_url,
                    google_event_id=google_event_id,
                    location=location,
                    message_id="",
                )
                if not page_id:
                    had_error = True
                    event_failed = True
                    errors.append(f"notion_internal_create_failed:{google_event_id}")
                    retry_events.append(event)
                    continue
                page = {"id": page_id, "properties": {}}
                internal_map[google_event_id] = str(page_id)
                if tracked_schedule is not None:
                    await save_schedule_baseline(env, state, str(page_id), google_event_id, tracked_schedule)

            # 外部Notionページを更新または作成
            if external_db and within_period and not exclude_external:
                # 既存ページがある場合は更新
                if external_page:
                    external_message_id = _notion_extract_rich_text(
                        external_page, _prop(env, "NOTION_PROP_MESSAGE_ID", "メッセージID"),
                    )
                    ext_ok = await _notion_update_event(
                        env,
                        external_page["id"],
                        name=name,
                        content=content,
                        date_prop=date_prop,
                        message_id=None if external_message_id else google_event_id,
                        page_uuid=page_id_to_fill(env, external_page),
                        google_event_id=google_event_id,
                    )
                    if not ext_ok:
                        had_error = True
                        event_failed = True
                        errors.append(f"notion_external_update_failed:{google_event_id}")
                    else:
                        external_map[google_event_id] = str(external_page["id"])
                # ページが無い場合は作成
                elif not origin_discord_event_id:
                    ext_page_id = await _notion_create_event(
                        env,
                        external_db,
                        name=name,
                        content=content,
                        date_prop=date_prop,
                        creator_id=creator_id,
                        event_url=None,
                        google_event_id=google_event_id,
                        location=None,
                        message_id=google_event_id,
                    )
                    if not ext_page_id:
                        had_error = True
                        event_failed = True
                        errors.append(f"notion_external_create_failed:{google_event_id}")
                    else:
                        external_page = {"id": ext_page_id, "properties": {}}
                        external_map[google_event_id] = str(ext_page_id)

            # Googleのキャンセルと異なり、Discordだけを取り下げる。
            if not rule.options.discord:
                await _withdraw_discord(env, state, event, rule, verified_id, page, external_page)
                gcal_discord_map.pop(google_event_id, None)
                if event_failed:
                    retry_events.append(event)
                continue

            # KV反映待ちやNotion書き戻し失敗でも、DOで確認済みの予定を再作成しない。
            discord_pages = (page, external_page)
            if same_occurrence and (rule.discord_id or rule.withdrawn_id):
                discord_pages = (None, None)
                resumed_id = await _resume_discord_id(env, rule)
                if resumed_id:
                    gcal_discord_map[google_event_id] = resumed_id
                else:
                    gcal_discord_map.pop(google_event_id, None)

            # Google -> Discord 同期.
            # 元が Discord 由来なら元 Discord イベントIDをそのまま使う
            content_hash = google_content_hash(event)
            private = _google_private_props(event)
            applied_hash = event.get(_DISCORD_ACK_PENDING)
            ack_pending = applied_hash == content_hash
            linked_id = _resolve_discord_event_id_for_google_event(env, google_event_id, *discord_pages, gcal_discord_map)
            skip_started = not linked_id and start_dt is not None and start_dt <= datetime.now(timezone.utc)
            if series_id and not rule.revision and google_event_id in selected_ids and settings_enabled(env):
                # 未設定の回でも、登録を見送った事実と対応表の反映遅延を区別する。
                # 以前の見送り記録は、Discordへの作成要求より先に無効にする。
                skipped = not (origin_discord_event_id or linked_id) and (skip_started or not _discord_sync_available(env))
                await state.record_initial_registration(series_id, google_event_id, skipped=skipped)
            register_meeting = rule.meeting and not linked_id and not skip_started and _discord_sync_available(env)
            if register_meeting:
                discord_event_id = await _register_meeting(env, state, rule, event, gcal_discord_map)
            elif origin_discord_event_id:
                discord_event_id = origin_discord_event_id
                gcal_discord_map[google_event_id] = origin_discord_event_id
            elif (gcal_discord_map.get(google_event_id)
                  and (ack_pending or (not applied_hash and private.get(DISCORD_CONTENT_HASH) == content_hash))):
                # Discordへ反映済みの内容だけを省略し、Googleの実編集は通常適用する。
                discord_event_id = str(gcal_discord_map[google_event_id])
            elif skip_started:
                # Discord に対応するイベントがなければ、開始済みの予定は新規作成しない。
                discord_event_id = None
            # そうでなければ Googleイベントを Discord 側へ作成または更新
            else:
                # 所有資源E2Eでは、この呼出しだけ固定失敗を注入できる。
                discord_event_id = await (discord_syncer or _sync_to_discord)(
                    env, event, *discord_pages, dict(gcal_discord_map) if rule.meeting else gcal_discord_map,
                )
                if rule.meeting and discord_event_id and discord_event_id != linked_id:
                    raise RuntimeError("discord_binding_conflict")
                if _discord_sync_available(env) and not discord_event_id:
                    had_error = True
                    event_failed = True
                    errors.append(f"discord_sync_failed:{google_event_id}")

            if rule.revision and not register_meeting and (discord_event_id or (rule.binding_pending and not event_failed)):
                # Discord同期が無効な場合も、照合できた既存IDを未登録に戻さない。
                await state.bind_series_event(series_id, rule, event, discord_event_id or verified_id)

            if (discord_event_id and not origin_discord_event_id
                    and (applied_hash or (private.get(DISCORD_CONTENT_HASH)
                                         and private[DISCORD_CONTENT_HASH] != content_hash))):
                # 応答失敗後も適用済みのDiscordへ再送せず、queueから記録だけを再試行する。
                event[_DISCORD_ACK_PENDING] = content_hash
                if not await _ack_discord_content(env, state, event, content_hash):
                    raise RuntimeError("google_discord_ack_failed")
                private[DISCORD_CONTENT_HASH] = content_hash
                event.pop(_DISCORD_ACK_PENDING, None)

            # Notionページに Discord ID を書き戻す
            if page and discord_event_id:
                if not await _notion_update_event(env, page["id"], message_id=discord_event_id):
                    raise RuntimeError("notion_internal_message_id_failed")
            if external_page and discord_event_id:
                if not await _notion_update_event(env, external_page["id"], message_id=discord_event_id):
                    raise RuntimeError("notion_external_message_id_failed")
        except Exception as exc:
            had_error = True
            event_failed = True
            if isinstance(exc, _PageIdWriteFailed):
                mapping = internal_map if exc.database_id == internal_db else external_map
                mapping[google_event_id] = exc.page_id
            detail = str(exc.__cause__ if isinstance(exc, _PageIdWriteFailed) and exc.__cause__ else exc)
            if "too many subrequests" in detail.lower():
                errors.append(f"subrequests_exceeded:{google_event_id}")
                retry_events.append(event)
                # 未着手の予定は元の順序のまま、失敗した予定より先に処理する。
                remaining_events = target_events[index + 1:] + remaining_events
                break
            errors.append(f"exception:{google_event_id}:{type(exc).__name__}")

        if event_failed:
            retry_events.append(event)

    # 次回のためにマップとキューを保存
    gcal_notion_map["internal"] = internal_map
    gcal_notion_map["external"] = external_map
    next_queue = remaining_events + retry_events
    pending_events = len(next_queue)
    if state.enabled():
        await state.set_gcal_discord_map(gcal_discord_map)
        await state.set_gcal_notion_map(gcal_notion_map)
        await state.put_json_if_changed(queue_key, next_queue)
        waiting = {str(event["id"]) for event in next_queue}
        if recurring_entries is not None:
            for entry in recurring_entries.values():
                if entry["selected_id"] in waiting:
                    entry["apply_pending"] = True
                else:
                    entry.pop("apply_pending", None)
        if cursor is not None:
            # 途中で打ち切った未着手分と失敗分は適用済みにしない。
            for event in target_events:
                event_id = str(event["id"])
                if event_id not in waiting and not (recurring_selection is not None and event.get("recurringEventId")):
                    applied[event_id] = _event_version(event)
            if not had_error:
                applied = _trim_applied(applied, cursor, set(pending))
            await state.put_json_if_changed(_APPLIED_KEY, {"scope": scope, "events": applied})

    return {
        "ok": not had_error,
        "processed": processed,
        "pending_events": pending_events,
        "max_events_per_run": max_events,
        "error_count": len(errors),
        "errors": errors[:20],
    }
