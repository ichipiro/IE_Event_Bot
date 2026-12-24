import json
import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from workers import fetch as _runtime_fetch

from discord_retry_state import merge_retry_ops, snapshot_with_pending, split_snapshot
from event_notifications import creation_channel
from event_settings import (
    EventOptions, MeetingDelivery, SeriesRule, SettingsError, discord_series, settings_enabled, settings_scope,
)
from external_events import publication_allowed
from google_auth import get_google_access_token
from google_apply_sync import _google_origin_discord_event_id, _parse_google_event_times, page_id_to_fill
from google_event_content import DISCORD_CONTENT_HASH, google_content_hash
from google_recurring import _event_time, _occurrence_advance_at
from google_schedule_update import ScheduleValueError, google_schedule, requested_schedule
from notion_schedule_store import (
    NotionScheduleError, read_schedule_baseline, schedule_baseline_key, schedule_confirmed_date, schedule_notice_key,
)
from state import StateStore

_BeforeApply = Callable[[str, dict | None, dict | None], Awaitable[None]]
_CheckedDelete = tuple[dict | None, dict | None, str]
_DISCORD_EVENT_CANCELLED = 4
_DISCORD_GET_ATTEMPTS = 4
_DISCORD_MAX_RETRY_DELAY = 10.0
_DISCORD_USER_AGENT = "DiscordBot (https://github.com/lycanthr0pes/IE_Event_Bot_fork, 1.0)"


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
    # 引数形式の違いだけを吸収し、送信後の例外で再度POSTしない。
    return await request

"""
Discord Scheduled Events の一覧をポーリングし、前回スナップショットとの差分を
Notion / Google Calendar に反映するモジュール。

設計方針:
- Gateway 依存のリアルタイムイベントではなく、定期実行 + 差分比較で同期する。
- 1回の実行で create/update/delete をまとめて処理する。
- 失敗時は最小限の情報を返し、次回ポーリングで再試行できるようにする。
"""


def _env_text(env, key: str, default: str = "") -> str:
    """
    Worker env から文字列設定を安全に取得する。

    - 未設定時は `default` を返す
    - 文字列の場合は strip() して空文字を default 扱いにする
    """
    value = getattr(env, key, None)
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _prop(env, key: str, default: str) -> str:
    """
    Notion プロパティ名の解決ヘルパー。
    env 側で上書きされていればそれを使い、なければ既定名を返す。
    """
    return _env_text(env, key, default)


def _notion_headers(env) -> dict:
    """
    Notion REST API 呼び出しに必要な共通ヘッダを返す。
    """
    token = _env_text(env, "NOTION_TOKEN", "")
    return {
        "Authorization": f"Bearer {token}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }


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


def _notion_extract_rich_text(page: dict, prop_name: str):
    """
    Notion ページの rich_text プロパティ先頭要素を文字列として抽出する。
    page: Notion ページオブジェクト
    prop_name: 抽出対象プロパティ名
    返り値:文字列または None
    """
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


def _parse_discord_event_times(event: dict):
    """
    Discord Scheduled Event の開始/終了時刻を datetime として返す。
    - 終了時刻が未設定のイベントがあるため、開始 +1時間で補完する
    - 開始が不正な場合は (None, None) を返して呼び出し側で除外する
    """
    start_dt = _parse_rfc3339((event or {}).get("scheduled_start_time"))
    end_dt = _parse_rfc3339((event or {}).get("scheduled_end_time"))
    if not start_dt:
        return None, None
    if not end_dt or end_dt <= start_dt:
        end_dt = start_dt + timedelta(hours=1)
    return start_dt, end_dt


def _discord_unix_timestamp(dt) -> int | None:
    """Discord メッセージ用の Unix timestamp を返す。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return int(dt.timestamp())
    except Exception:
        return None


def _date_prop_from_datetimes(start_dt, end_dt):
    """
    datetime を Notion date プロパティ形式へ変換する。
    返り値: {"start": "...", "end": "..."} 形式または None
    """
    if not start_dt:
        return None
    if end_dt and end_dt <= start_dt:
        end_dt = start_dt + timedelta(hours=1)
    date_prop = {"start": start_dt.astimezone(timezone.utc).isoformat()}
    if end_dt:
        date_prop["end"] = end_dt.astimezone(timezone.utc).isoformat()
    return date_prop


def _event_location(event: dict):
    """
    Discord event から location(場所) を抽出する。
    entity_metadata.location を優先し、空なら None。
    """
    metadata = (event or {}).get("entity_metadata") or {}
    location = metadata.get("location")
    if not location:
        return None
    text = str(location).strip()
    return text or None


def _normalize_event(event: dict):
    """
    差分検知用に Discord event を正規化する。
    差分判定に不要な項目は落とし、比較対象を安定化する。
    """
    event_id = str((event or {}).get("id") or "")
    if not event_id:
        return None
    return {
        "id": event_id,
        "name": str((event or {}).get("name") or ""),
        "description": str((event or {}).get("description") or ""),
        "scheduled_start_time": str((event or {}).get("scheduled_start_time") or ""),
        "scheduled_end_time": str((event or {}).get("scheduled_end_time") or ""),
        "location": str(_event_location(event) or ""),
        "status": str((event or {}).get("status") or ""),
    }


def _fingerprint(event: dict):
    """
    正規化イベントを JSON 文字列にして指紋化する。
    前回スナップショットとの文字列比較で更新有無を判定する。
    """
    normalized = _normalize_event(event)
    if not normalized:
        return None
    return json.dumps(normalized, sort_keys=True, ensure_ascii=False)


def _snapshot_status(snapshot_value) -> str:
    """
    保存済みスナップショット文字列から Discord event status を取り出す。
    読み取れない場合は空文字を返す。
    """
    if not snapshot_value:
        return ""
    try:
        data = json.loads(str(snapshot_value))
    except Exception:
        return ""
    return str((data or {}).get("status") or "").strip()


def _should_treat_missing_event_as_delete(snapshot_value) -> bool:
    """
    前回スナップショットにしか存在しないイベントを削除扱いにするか判定する。
    Discord の完了イベントは一覧取得から外れることがあるため、
    completed 相当の status は delete と見なさない。
    """
    status = _snapshot_status(snapshot_value)
    return status not in ("3", "completed", "COMPLETED")


def _recurring_next_only(env) -> bool:
    return _env_text(env, "GOOGLE_RECURRING_NEXT_ONLY").lower() in ("1", "true", "yes", "on")


def _notion_date_sync_enabled(env) -> bool:
    return _env_text(env, "NOTION_SCHEDULE_REQUESTS_ENABLED").lower() in ("1", "true", "yes", "on")


async def _notion_notice_sources(env, state, events: dict, previous: dict, selected: dict) -> dict[str, str]:
    """Notionから変更した単発予定がDiscordへ反映された時点で通知する。"""
    if not _notion_date_sync_enabled(env) or not state.enabled():
        return {}
    changed = {}
    for event_id, event in events.items():
        if event_id in selected:
            continue
        old_schedule = _snapshot_schedule(previous.get(event_id))
        new_schedule = _event_schedule(event)
        if old_schedule is not None and new_schedule is not None and old_schedule != new_schedule:
            changed[event_id] = new_schedule
    if not changed:
        return {}
    calendar_id = _env_text(env, "GOOGLE_CALENDAR_ID")
    if not calendar_id:
        return {}
    discord_mapping = await state.get_gcal_discord_map()
    internal_mapping = (await state.get_gcal_notion_map()).get("internal", {})
    if not isinstance(internal_mapping, dict):
        raise NotionScheduleError("notion_schedule_mapping_invalid")
    notices = {}
    for google_id, discord_id in discord_mapping.items():
        if (not isinstance(google_id, str) or not google_id
                or not isinstance(discord_id, str) or discord_id not in changed):
            continue
        page_id = internal_mapping.get(google_id)
        if not isinstance(page_id, str) or not page_id:
            continue
        key = schedule_notice_key(page_id)
        notice = await state.get_json(key)
        if (not isinstance(notice, dict) or notice.get("calendar_id") != calendar_id
                or notice.get("event_id") != google_id or not isinstance(notice.get("schedule"), dict)):
            continue
        try:
            schedule = google_schedule(notice["schedule"])
        except ScheduleValueError:
            continue
        if changed[discord_id] == _projected_schedule(schedule):
            notices[discord_id] = key
    return notices


def _projected_schedule(schedule: dict) -> list[str] | None:
    start, end = _parse_google_event_times(schedule)
    if start is None or end is None:
        return None
    return _event_schedule({"scheduled_start_time": start.isoformat(), "scheduled_end_time": end.isoformat()})


async def _pending_notion_edit(env, page: dict, google_id: str, event: dict) -> dict | None:
    """Discordの日時が前回同期と同じ場合は、Notionで編集中の日時を保つ。"""
    if not _notion_date_sync_enabled(env):
        return None
    state = StateStore(env)
    page_id = page.get("id")
    if not state.enabled() or not isinstance(page_id, str) or not page_id:
        return None
    internal_mapping = (await state.get_gcal_notion_map()).get("internal", {})
    mapped_page_id = internal_mapping.get(google_id) if isinstance(internal_mapping, dict) else None
    if not isinstance(mapped_page_id, str) or _canonical_page_id(mapped_page_id) != _canonical_page_id(page_id):
        return None
    baseline = await read_schedule_baseline(env, state, page_id, google_id)
    if baseline is None or _event_schedule(event) != _projected_schedule(baseline):
        return None
    try:
        notion_schedule = requested_schedule(schedule_confirmed_date(env, page), end_exclusive=True)
    except ScheduleValueError:
        return None
    return baseline if notion_schedule != baseline else None


def _canonical_page_id(page_id: str) -> str:
    return page_id.replace("-", "").lower()


def _event_schedule(event: dict) -> list[str] | None:
    start, end = _parse_discord_event_times(event)
    if start is None or end is None:
        return None
    return [dt.replace(tzinfo=timezone.utc).isoformat() if dt.tzinfo is None
            else dt.astimezone(timezone.utc).isoformat() for dt in (start, end)]


def _snapshot_schedule(value) -> list[str] | None:
    try:
        event = json.loads(value)
    except (TypeError, ValueError):
        return None
    return _event_schedule(event) if isinstance(event, dict) else None


def _only_completed_change(previous, event: dict) -> bool:
    if str(event.get("status") or "") not in ("3", "completed", "COMPLETED"):
        return False
    try:
        old = json.loads(previous)
    except (TypeError, ValueError):
        return False
    current = _normalize_event(event)
    if not isinstance(old, dict) or current is None:
        return False
    old.pop("status", None)
    current.pop("status", None)
    return old == current


def _validate_notice(delivery, *, followup: bool = False) -> None:
    if (not isinstance(delivery, dict) or not isinstance(delivery.get("channel_id"), str)
            or not delivery["channel_id"].strip()
            or ("message_id" in delivery and (
                not isinstance(delivery["message_id"], str) or not delivery["message_id"].strip()))):
        raise RuntimeError("discord_notification_state_invalid")
    if "kind" in delivery and delivery["kind"] != "rescheduled":
        raise RuntimeError("discord_notification_state_invalid")
    if "reply_to" in delivery and (delivery.get("kind") != "rescheduled"
            or not isinstance(delivery["reply_to"], str) or not delivery["reply_to"].strip()):
        raise RuntimeError("discord_notification_state_invalid")
    if "schedule" in delivery:
        schedule = delivery["schedule"]
        if (not isinstance(schedule, list) or len(schedule) != 2
                or any(not isinstance(value, str) or _parse_rfc3339(value) is None for value in schedule)):
            raise RuntimeError("discord_notification_state_invalid")
    elif delivery.get("kind") == "rescheduled":
        raise RuntimeError("discord_notification_state_invalid")
    for key in ("revision", "settings_revision"):
        if key in delivery and (type(delivery[key]) is not int or delivery[key] < 0):
            raise RuntimeError("discord_notification_state_invalid")
    if "following" in delivery:
        following = delivery["following"]
        if followup or not isinstance(following, list) or len(following) > 1:
            raise RuntimeError("discord_notification_state_invalid")
        for notice in following:
            _validate_notice(notice, followup=True)


def _queue_schedule_notice(delivery, event: dict, previous, channel_id: str):
    """投稿済み通知を保持し、まだ投稿していない日程は最新の一つにまとめる。"""
    schedule = _event_schedule(event)
    old_schedule = _snapshot_schedule(previous)
    changed = schedule is not None and old_schedule is not None and schedule != old_schedule
    if delivery is None:
        return ({"channel_id": channel_id, "kind": "rescheduled", "schedule": schedule,
                 "revision": time.time_ns() // 1000}
                if changed and channel_id else None)
    _validate_notice(delivery)
    delivery = dict(delivery)
    if schedule is None:
        return delivery
    delivery.setdefault("schedule", old_schedule or schedule)
    delivery.setdefault("revision", time.time_ns() // 1000)
    if delivery["schedule"] == schedule:
        delivery.pop("following", None)
    elif delivery.get("message_id"):
        # 古い投稿へのリアクション再試行と、新日程の新規投稿を混同しない。
        following = delivery.get("following") or []
        if not following or following[0].get("schedule") != schedule:
            delivery["following"] = [{
                "channel_id": channel_id or delivery["channel_id"],
                "kind": "rescheduled", "schedule": schedule,
                "revision": max(time.time_ns() // 1000, delivery["revision"] + 1),
            }]
    else:
        delivery["schedule"] = schedule
        delivery["revision"] = max(time.time_ns() // 1000, delivery["revision"] + 1)
        delivery.pop("following", None)
    return delivery


async def _discord_api_request(env, method: str, path: str, payload=None, *, retry_rate_limit: bool = True):
    """
    Discord REST API の共通ラッパー。
    返り値: (response_json_or_none, status_code)
    - HTTP 4xx/5xx は None を返す
    - 204(返す本文なし) や空ボディは {} を返す
    """
    token = _env_text(env, "DISCORD_TOKEN", "")
    if not token:
        return None, 401
    url = f"https://discord.com/api/v10{path}" # v10
    body = None if payload is None else json.dumps(payload, ensure_ascii=False)
    for attempt in range(_DISCORD_GET_ATTEMPTS):
        # Discord REST API リクエスト
        try:
            response = await fetch(
                url,
                {
                    "method": method.upper(),
                    "headers": {
                        "Authorization": f"Bot {token}",
                        "Content-Type": "application/json",
                        "User-Agent": _DISCORD_USER_AGENT,
                    },
                    "body": body,
                },
            )
        except Exception as exc:
            detail = str(exc).lower()
            if "too many subrequests" in detail:
                return None, 598
            return None, 599

        # レスポンス読み取り
        status = int(response.status)
        text = await response.text()
        if retry_rate_limit and status == 429 and method.upper() == "GET" and attempt + 1 < _DISCORD_GET_ATTEMPTS:
            try:
                data = json.loads(text)
                delay = float(data.get("retry_after"))
            except (ValueError, TypeError, AttributeError):
                delay = -1
            if math.isfinite(delay) and 0 <= delay <= _DISCORD_MAX_RETRY_DELAY:
                await asyncio.sleep(delay)
                continue
        if status >= 400:
            return None, status
        if status == 204 or not text:
            return {}, status
        try:
            return json.loads(text), status
        except Exception:
            return {}, status

    return None, 429


async def _list_discord_scheduled_events(env, *, strict: bool = False):
    """
    ギルド(サーバ)のイベント一覧を取得する。
    """
    guild_id = _env_text(env, "DISCORD_GUILD_ID", "")
    if not guild_id:
        return None, "missing_discord_guild_id"
    result, _status = await _discord_api_request(
        env,
        "GET",
        f"/guilds/{guild_id}/scheduled-events?with_user_count=false",
        retry_rate_limit=not strict,
    )
    if not isinstance(result, list) or (strict and _status != 200):
        status = int(_status or 0)
        if status >= 400:
            return None, f"discord_list_failed:{status}"
        return None, "discord_list_invalid_response"
    return result, None


async def _discord_send_message(
    env, channel_id: str, content: str, allowed_mentions=None, *, reply_to: str | None = None,
    require_reply: bool = False,
) -> str | None:
    """Discord チャンネルへ投稿し、message_id を返す。"""
    if not channel_id or not content or (require_reply and not reply_to):
        return None
    payload: dict[str, Any] = {"content": content}
    if allowed_mentions is not None:
        payload["allowed_mentions"] = allowed_mentions
    if reply_to:
        payload["message_reference"] = {"message_id": reply_to, "fail_if_not_exists": require_reply}
    result, _status = await _discord_api_request(
        env,
        "POST",
        f"/channels/{channel_id}/messages",
        payload=payload,
    )
    if (not 200 <= _status < 300 or not isinstance(result, dict) or not isinstance(result.get("id"), str)
            or result.get("channel_id", channel_id) != channel_id):
        return None
    return result["id"].strip() or None


async def _discord_add_reaction(env, channel_id: str, message_id: str, emoji: str) -> bool:
    """Discord メッセージへリアクションを追加する。"""
    if not channel_id or not message_id or not emoji:
        return False
    encoded_emoji = quote(str(emoji), safe="")
    result, status = await _discord_api_request(
        env,
        "PUT",
        f"/channels/{channel_id}/messages/{message_id}/reactions/{encoded_emoji}/@me",
    )
    return result is not None or int(status or 0) == 204


async def _notion_query_by_message_id(env, db_id: str, message_id: str, *, strict: bool = True):
    """
    Notion DB からメッセージID一致のページを1件取得する。
    一致がなければ None。
    """
    if not db_id or not message_id:
        return None
    # \u30e1\u30c3\u30bb\u30fc\u30b8ID = メッセージID
    prop_message_id = _prop(env, "NOTION_PROP_MESSAGE_ID", "\u30e1\u30c3\u30bb\u30fc\u30b8ID")
    # Notion API 用の検索リクエスト本文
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
    # 成功時は200 OK
    if int(response.status) != 200:
        if strict:
            raise RuntimeError("notion_query_failed")
        return None
    data = json.loads(await response.text() or "{}")
    if strict and (not isinstance(data, dict) or not isinstance(data.get("results"), list)):
        raise RuntimeError("notion_query_invalid")
    results = data.get("results") or []
    if strict and any(
        not isinstance(page, dict)
        or not isinstance(page.get("id"), str) or not page["id"].strip()
        or not isinstance(page.get("properties"), dict)
        for page in results
    ):
        raise RuntimeError("notion_query_invalid")
    return results[0] if results else None


async def _notion_update_event(
    env,
    page_id: str,
    *,
    name=None,
    content=None,
    date_prop=None,
    message_id=None,
    creator_id=None,
    page_uuid=None,
    event_url=None,
    location=None,
    google_event_id=None,
):
    """
    Notion イベントページを部分更新する。

    設計:
    - 引数が None の項目は更新対象から除外
    - プロパティ名は env の NOTION_PROP_* で上書き可能
    """
    if not page_id:
        return False
    prop_title = _prop(env, "NOTION_PROP_TITLE", "\u30a4\u30d9\u30f3\u30c8\u540d")
    prop_content = _prop(env, "NOTION_PROP_CONTENT", "\u5185\u5bb9")
    prop_date = _prop(env, "NOTION_PROP_DATE", "\u65e5\u6642")
    prop_message_id = _prop(env, "NOTION_PROP_MESSAGE_ID", "\u30e1\u30c3\u30bb\u30fc\u30b8ID")
    prop_creator_id = _prop(env, "NOTION_PROP_CREATOR_ID", "\u4f5c\u6210\u8005ID")
    prop_page_id = _prop(env, "NOTION_PROP_PAGE_ID", "\u30da\u30fc\u30b8ID")
    prop_event_url = _prop(env, "NOTION_PROP_EVENT_URL", "\u30a4\u30d9\u30f3\u30c8URL")
    prop_location = _prop(env, "NOTION_PROP_LOCATION", "\u5834\u6240")
    prop_google_id = _prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID")

    props = {}
    if name is not None:
        props[prop_title] = {"title": [{"text": {"content": str(name)}}]}
    if content is not None:
        props[prop_content] = {"rich_text": [{"text": {"content": str(content)}}]}
    if date_prop is not None:
        props[prop_date] = {"date": date_prop}
    if message_id is not None:
        props[prop_message_id] = {"rich_text": [{"text": {"content": str(message_id)}}]}
    if creator_id is not None:
        props[prop_creator_id] = {"rich_text": [{"text": {"content": str(creator_id)}}]}
    if page_uuid is not None:
        props[prop_page_id] = {"rich_text": [{"text": {"content": str(page_uuid)}}]}
    if event_url is not None:
        props[prop_event_url] = {"url": str(event_url)}
    if location is not None:
        props[prop_location] = {"rich_text": [{"text": {"content": str(location)}}]}
    if google_event_id is not None:
        props[prop_google_id] = {"rich_text": [{"text": {"content": str(google_event_id)}}]}

    # Notion API リクエスト
    response = await fetch(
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
    message_id: str,
    creator_id: str,
    event_url=None,
    location=None,
    google_event_id=None,
):
    """
    Notion イベントページを新規作成する。
    作成後に page_uuid（ページID）を同ページへ書き戻す。
    """
    if not db_id:
        return None
    prop_title = _prop(env, "NOTION_PROP_TITLE", "\u30a4\u30d9\u30f3\u30c8\u540d")
    prop_content = _prop(env, "NOTION_PROP_CONTENT", "\u5185\u5bb9")
    prop_date = _prop(env, "NOTION_PROP_DATE", "\u65e5\u6642")
    prop_message_id = _prop(env, "NOTION_PROP_MESSAGE_ID", "\u30e1\u30c3\u30bb\u30fc\u30b8ID")
    prop_creator_id = _prop(env, "NOTION_PROP_CREATOR_ID", "\u4f5c\u6210\u8005ID")
    prop_page_id = _prop(env, "NOTION_PROP_PAGE_ID", "\u30da\u30fc\u30b8ID")
    prop_event_url = _prop(env, "NOTION_PROP_EVENT_URL", "\u30a4\u30d9\u30f3\u30c8URL")
    prop_location = _prop(env, "NOTION_PROP_LOCATION", "\u5834\u6240")
    prop_google_id = _prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID")

    props = {
        prop_title: {"title": [{"text": {"content": str(name)}}]},
        prop_content: {"rich_text": [{"text": {"content": str(content)}}]},
        prop_date: {"date": date_prop},
        prop_message_id: {"rich_text": [{"text": {"content": str(message_id)}}]},
        prop_creator_id: {"rich_text": [{"text": {"content": str(creator_id)}}]},
        prop_page_id: {"rich_text": [{"text": {"content": ""}}]},
    }
    if event_url is not None:
        props[prop_event_url] = {"url": str(event_url)}
    if location is not None:
        props[prop_location] = {"rich_text": [{"text": {"content": str(location)}}]}
    if google_event_id is not None:
        props[prop_google_id] = {"rich_text": [{"text": {"content": str(google_event_id)}}]}

    # Notion API リクエスト
    response = await fetch(
        "https://api.notion.com/v1/pages",
        {
            "method": "POST",
            "headers": _notion_headers(env),
            "body": json.dumps(
                {
                    "parent": {"database_id": db_id},
                    "properties": props,
                },
                ensure_ascii=False,
            ),
        },
    )
    # 読み込み
    if int(response.status) not in (200, 201):
        return None
    data = json.loads(await response.text() or "{}")
    page_id = data.get("id")
    if not page_id:
        return None
    if not await _notion_update_event(env, page_id, page_uuid=page_id):
        # 再試行時はメッセージIDで同じページを探し、空欄を補完する。
        return None
    return page_id


async def _notion_archive_page(env, page_id: str):
    """
    Notion ページを archived=true に更新する。
    """
    if not page_id:
        return False
    # Notion API リクエスト
    response = await fetch(
        f"https://api.notion.com/v1/pages/{page_id}",
        {
            "method": "PATCH",
            "headers": _notion_headers(env),
            "body": json.dumps({"archived": True}, ensure_ascii=False),
        },
    )
    return int(response.status) in (200, 201)


def _discord_event_url(env, event_id: str):
    """
    Discordイベントの公開URLを組み立てる。
    """
    guild_id = _env_text(env, "DISCORD_GUILD_ID", "")
    if not guild_id or not event_id:
        return None
    return f"https://discord.com/events/{guild_id}/{event_id}"


def _build_event_created_message(env, event: dict, *, rescheduled: bool = False) -> str | None:
    """イベントの作成・日程変更通知を組み立てる。"""
    event_id = str((event or {}).get("id") or "").strip()
    if not event_id:
        return None
    name = str((event or {}).get("name") or "(タイトルなし)").strip() or "(タイトルなし)"
    start_dt, end_dt = _parse_discord_event_times(event)
    lines = []
    role_id = _env_text(env, "EVENT_CREATE_ROLE_ID", "")
    if role_id:
        lines.append(f"<@&{role_id}>")
    lines.append("📢 イベントの日程が変更されました" if rescheduled else "📢 新しいイベントが作成されました")
    if not rescheduled:
        lines.append("参加者は✅リアクションで参加表明してください")
    lines.extend(["", f"イベント名: {name}"])
    start_unix = _discord_unix_timestamp(start_dt)
    if start_unix is not None:
        lines.append(f"開始日時: <t:{start_unix}:F>")
    end_unix = _discord_unix_timestamp(end_dt)
    if rescheduled and end_unix is not None:
        lines.append(f"終了日時: <t:{end_unix}:F>")
    location = str(_event_location(event) or "").strip()
    if location:
        lines.append(f"場所: {location}")
    event_url = _discord_event_url(env, event_id)
    if event_url:
        lines.append(event_url)
    return "\n".join(lines)


async def _notify_discord_event_created(
    env, event: dict, *, delivery: dict | None = None, options: EventOptions = EventOptions(),
    send_message=None, add_reaction=None, strict_reply: bool = False,
) -> bool:
    """イベントの作成・日程変更を Discord へ通知する。"""
    rescheduled = (delivery or {}).get("kind") == "rescheduled"
    message_id = str((delivery or {}).get("message_id") or "")
    if rescheduled and message_id:
        # 旧版で投稿済みの変更通知に、参加リアクションを追加する再試行は不要。
        return True
    channel_id = creation_channel(env, options)
    if not channel_id or (delivery is not None and delivery.get("channel_id") != channel_id):
        return False
    react = add_reaction or _discord_add_reaction
    if message_id:
        return await react(env, channel_id, message_id, "✅")
    role_id = _env_text(env, "EVENT_CREATE_ROLE_ID", "")
    notice_event = event
    schedule = (delivery or {}).get("schedule")
    if schedule is not None:
        notice_event = {**event, "scheduled_start_time": schedule[0], "scheduled_end_time": schedule[1]}
    message = _build_event_created_message(env, notice_event, rescheduled=rescheduled)
    if not message:
        return False
    send_options: dict[str, Any] = {"allowed_mentions": None}
    if rescheduled or role_id:
        send_options["allowed_mentions"] = {
            "parse": [],
            "roles": [role_id] if role_id else [],
            "replied_user": False,
        }
    if rescheduled and (reply_to := (delivery or {}).get("reply_to")):
        send_options["reply_to"] = reply_to
    if rescheduled and strict_reply:
        send_options["require_reply"] = True
    send = send_message or _discord_send_message
    message_id = await send(
        env,
        channel_id,
        message,
        **send_options,
    )
    if not message_id:
        return False
    if rescheduled:
        return True
    if delivery is not None:
        # 投稿成功・リアクション失敗を次回の再投稿にしない。
        delivery["message_id"] = message_id
    # 参加表明用の✅リアクションを付与する
    return await react(env, channel_id, message_id, "✅")


async def _notify_meeting(env, state: StateStore, event: dict, rule: SeriesRule, delivery: dict,
                          confirmations: list[tuple[SeriesRule, str, str, str]]) -> bool:
    """送信前にDOで着手を記録する。応答不明・KV保存失敗では自動再送しない。"""
    meeting = rule.meeting
    if not meeting or meeting.posting or not delivery.get("schedule"):
        return False
    channel = delivery["channel_id"]
    reply = delivery.get("reply_to")
    if delivery.get("message_id"):
        # 投稿済みならリアクションだけを再試行する。
        if meeting.original != MeetingDelivery.fingerprint([channel, delivery["message_id"]]):
            return False
        return await _notify_discord_event_created(env, event, delivery=delivery, options=rule.options)
    if delivery.get("kind") == "rescheduled" and not reply:
        return False
    original = MeetingDelivery.fingerprint([channel, reply]) if reply else ""
    schedule = MeetingDelivery.fingerprint(delivery["schedule"])
    if original != meeting.original:
        return False
    if reply and schedule == meeting.schedule:
        # KVだけが古い。同じ元投稿・日程への通知はDOで確定済み。
        return True
    try:
        claim = await state.start_meeting_post(rule, original, schedule)
        sent = await _notify_discord_event_created(env, event, delivery=delivery, options=rule.options, strict_reply=True)
    except Exception:
        # RPCやPOSTの応答を読めなかった場合も、専用先の残件を残す。
        return False
    if not reply and delivery.get("message_id"):
        original = MeetingDelivery.fingerprint([channel, delivery["message_id"]])
    if sent or delivery.get("message_id"):
        confirmations.append((rule, claim, original, schedule))
    return sent


def _google_sync_enabled(env) -> bool:
    """
    Discord -> Google 同期を有効化する条件判定。
    必要条件:
    - DISCORD_TO_GOOGLE_SYNC_ENABLED が true
    - GOOGLE_CALENDAR_ID が設定済み
    """
    enabled = str(getattr(env, "DISCORD_TO_GOOGLE_SYNC_ENABLED", "true") or "true").strip().lower()
    if enabled not in ("1", "true", "yes", "on"):
        return False
    return bool(_env_text(env, "GOOGLE_CALENDAR_ID", ""))


def _google_event_body(
    name: str,
    description: str,
    start_dt,
    end_dt,
    location=None,
    discord_event_id: str | None = None,
):
    """
    Discordイベント情報を Google Calendar events API 用のボディに変換する。
    """
    payload = {
        "summary": name,
        "description": description,
        "start": {"dateTime": start_dt.astimezone(timezone.utc).isoformat(), "timeZone": "Asia/Tokyo"},
        "end": {"dateTime": end_dt.astimezone(timezone.utc).isoformat(), "timeZone": "Asia/Tokyo"},
        "location": str(location or ""),
    }
    # Discord 側で作られたイベントであることを示す
    if discord_event_id:
        payload["extendedProperties"] = {
            "private": {
                "ie_origin": "discord",
                "ie_discord_event_id": str(discord_event_id),
            }
        }
    return payload


async def _google_create_event(env, token: str, payload: dict):
    """
    Google Calendar にイベントを新規作成する。
    成功時はレスポンス JSON、失敗時は None。
    """
    calendar_id = _env_text(env, "GOOGLE_CALENDAR_ID", "")
    # Google Calendar API リクエスト
    response = await fetch(
        f"https://www.googleapis.com/calendar/v3/calendars/{quote(calendar_id, safe='')}/events",
        {
            "method": "POST",
            "headers": {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            "body": json.dumps(payload, ensure_ascii=False),
        },
    )
    if int(response.status) >= 400:
        return None
    return json.loads(await response.text() or "{}")


async def _google_update_event(env, token: str, google_event_id: str, payload: dict):
    """
    Google Calendar イベントを PATCH 更新する。
    """
    calendar_id = _env_text(env, "GOOGLE_CALENDAR_ID", "")
    # Google Calendar API リクエスト
    response = await fetch(
        "https://www.googleapis.com/calendar/v3/calendars/"
        f"{quote(calendar_id, safe='')}/events/{quote(google_event_id, safe='')}",
        {
            "method": "PATCH",
            "headers": {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            "body": json.dumps(payload, ensure_ascii=False),
        },
    )
    return int(response.status) < 400


async def _google_delete_event(env, token: str, google_event_id: str):
    """
    Google Calendar イベントを削除する。
    """
    calendar_id = _env_text(env, "GOOGLE_CALENDAR_ID", "")
    # Google Calendar API リクエスト
    response = await fetch(
        "https://www.googleapis.com/calendar/v3/calendars/"
        f"{quote(calendar_id, safe='')}/events/{quote(google_event_id, safe='')}",
        {
            "method": "DELETE",
            "headers": {"Authorization": f"Bearer {token}"},
        },
    )
    return int(response.status) < 400


async def _google_event_kind(
    env, token: str, google_event_id: str, *, by_series: dict[str, str] | None = None, unmapped_id: str = "",
) -> str:
    """過去回も含めてGoogle側の繰返し予定を識別する。"""
    calendar_id = _env_text(env, "GOOGLE_CALENDAR_ID")
    response = await fetch(
        f"https://www.googleapis.com/calendar/v3/calendars/{quote(calendar_id, safe='')}/events/{quote(google_event_id, safe='')}",
        {"method": "GET", "headers": {"Authorization": f"Bearer {token}"}},
    )
    status = int(response.status)
    if status in (404, 410):
        return "missing"
    if status != 200:
        return "error"
    event = json.loads(await response.text() or "{}")
    if not isinstance(event, dict) or event.get("id") != google_event_id:
        return "error"
    if event.get("status") == "cancelled":
        return "missing"
    if event.get("recurringEventId") or event.get("recurrence"):
        if by_series is not None:
            # 未選出行だけでは終了と判断せず、選出処理と同じ切替時刻を確認する。
            if (unmapped_id or event.get("recurringEventId") not in by_series
                    or event.get("status") != "confirmed" or event.get("endTimeUnspecified")):
                return "error"
            try:
                schedule = google_schedule(event)
            except ScheduleValueError:
                return "error"
            advance = _occurrence_advance_at(_event_time(schedule, "start"), _event_time(schedule, "end"))
            if datetime.now(timezone.utc) < advance:
                return "error"
        return "recurring"
    # 対応表にない単発は、編集可能なNotionリンクだけで別の予定を削除しない。
    if unmapped_id and _google_origin_discord_event_id(event) != unmapped_id:
        return "error"
    return "single"


async def _sync_discord_event_upsert(
    env,
    event: dict,
    google_token: str | None,
    *,
    expected_internal_page_id: str | None = None,
    require_new_internal_page: bool = False,
    new_google_event_id: str | None = None,
    before_google_create=None,
    before_internal_create=None,
    before_apply: _BeforeApply | None = None,
) -> bool:
    """
    Discordの単一イベントを Notion/Google に同期する。
    処理順:
    1) 時刻/基本情報の正規化
    2) 内部/外部 Notion ページ探索
    3) Google 同期（有効時）: 既存IDがあれば更新、なければ作成
    4) Notion 内部/外部ページへ反映
    """
    if new_google_event_id is not None and (
        not require_new_internal_page or not _google_sync_enabled(env) or not google_token
    ):
        return False
    # 時刻/基本情報の正規化
    event_id = str((event or {}).get("id") or "")
    if not event_id:
        return True
    name = str((event or {}).get("name") or "(タイトルなし)")
    internal_db = _env_text(env, "NOTION_EVENT_INTERNAL_ID", "")
    external_db = _env_text(env, "NOTION_EVENT_ID", "")
    if external_db and (require_new_internal_page or expected_internal_page_id is not None
                        or internal_db.replace("-", "").lower() == external_db.replace("-", "").lower()):
        return False
    if _google_sync_enabled(env) and not google_token:
        return False
    description = str((event or {}).get("description") or "(本文なし)")
    creator_id = str((event or {}).get("creator_id") or "不明")
    event_url = _discord_event_url(env, event_id)
    location = _event_location(event)
    start_dt, end_dt = _parse_discord_event_times(event)
    if not start_dt:
        return True
    date_prop = _date_prop_from_datetimes(start_dt, end_dt)
    if not date_prop:
        return True
    
    # 内部/外部 Notion ページ探索
    prop_google_id = _prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID")

    if require_new_internal_page:
        if not internal_db or external_db:
            return False
        internal_page = await _notion_query_by_message_id(env, internal_db, event_id, strict=True)
        if internal_page is not None:
            return False
    else:
        internal_page = await _notion_query_by_message_id(env, internal_db, event_id) if internal_db else None
    if not publication_allowed(env, start_dt):
        external_db = ""
    external_page = await _notion_query_by_message_id(env, external_db, event_id) if external_db else None
    # 所有済みpage限定の更新では、検索失敗を新規作成へ切り替えない。
    if expected_internal_page_id is not None and (
        not internal_page or internal_page.get("id") != expected_internal_page_id
    ):
        return False
    google_event_id = _notion_extract_rich_text(internal_page, prop_google_id) if internal_page else None
    pending_notion_edit = (
        await _pending_notion_edit(env, internal_page, google_event_id, event)
        if internal_page and google_event_id else None
    )

    if before_apply:
        await before_apply(event_id, internal_page, external_page)

    # Google 同期（有効時）: 既存IDがあれば更新、なければ作成
    if _google_sync_enabled(env) and google_token:
        google_payload = _google_event_body(
            name,
            description,
            start_dt,
            end_dt,
            location=location,
            # 既存Google予定の由来情報はPATCHで上書きしない。
            discord_event_id=event_id if not google_event_id else None,
        )
        # 同一内容の再取得がDiscordの新しい編集を上書きしないようにする。
        private = google_payload.setdefault("extendedProperties", {}).setdefault("private", {})
        if pending_notion_edit is None:
            private[DISCORD_CONTENT_HASH] = google_content_hash(google_payload)
        else:
            # Googleの差分書き戻しを抑止できるのは、Googleの日時も基準と同じ場合だけ。
            private[DISCORD_CONTENT_HASH] = google_content_hash({**google_payload, **pending_notion_edit})
            del google_payload["start"], google_payload["end"]
        if google_event_id:
            google_ok = await _google_update_event(env, google_token, google_event_id, google_payload)
            if not google_ok:
                return False
        else:
            if new_google_event_id is not None:
                google_payload["id"] = new_google_event_id
            if before_google_create is not None:
                await before_google_create()
            created_google = await _google_create_event(env, google_token, google_payload)
            new_google_id = str((created_google or {}).get("id") or "")
            if not new_google_id or (new_google_event_id is not None and new_google_id != new_google_event_id):
                return False
            google_event_id = new_google_id

    # Notion 内部/外部ページへ反映
    if internal_db:
        if internal_page:
            ok = await _notion_update_event(
                env,
                internal_page.get("id"),
                page_uuid=page_id_to_fill(env, internal_page),
                name=name,
                content=description,
                date_prop=date_prop if pending_notion_edit is None else None,
                message_id=event_id,
                creator_id=creator_id,
                event_url=event_url,
                location=location,
                google_event_id=google_event_id,
            )
            if not ok:
                return False
        else:
            if before_internal_create is not None:
                await before_internal_create()
            created_id = await _notion_create_event(
                env,
                internal_db,
                name=name,
                content=description,
                date_prop=date_prop,
                message_id=event_id,
                creator_id=creator_id,
                event_url=event_url,
                location=location,
                google_event_id=google_event_id,
            )
            if not created_id:
                return False

    if external_db:
        if external_page:
            ok = await _notion_update_event(
                env,
                external_page.get("id"),
                page_uuid=page_id_to_fill(env, external_page),
                name=name,
                content=description,
                date_prop=date_prop if pending_notion_edit is None else None,
                message_id=event_id,
                google_event_id=google_event_id,
            )
            if not ok:
                return False
        else:
            created_id = await _notion_create_event(
                env,
                external_db,
                name=name,
                content=description,
                date_prop=date_prop,
                message_id=event_id,
                creator_id=creator_id,
                event_url=None,
                location=None,
                google_event_id=google_event_id,
            )
            if not created_id:
                return False

    return True


async def _sync_discord_event_delete(
    env, event_id: str, google_token: str | None, *,
    expected_internal_page_id: str | None = None,
    before_apply: _BeforeApply | None = None,
    checked: _CheckedDelete | None = None,
) -> bool:
    """
    Discord から削除されたイベントを Google/Notion から除去する。
    - Notion 内部ページからGoogleイベントIDを取得できた場合は Google も削除
    - Notion は 内部/外部ページ の双方をアーカイブする。
    """
    internal_db = _env_text(env, "NOTION_EVENT_INTERNAL_ID", "")
    external_db = _env_text(env, "NOTION_EVENT_ID", "")
    prop_google_id = _prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID")

    if _google_sync_enabled(env) and not google_token:
        return False
    if expected_internal_page_id is not None and not internal_db:
        return False
    # 事前照合済みなら、再検索で別ページや別の開催回にすり替えない。
    if checked is not None:
        internal_page, external_page, kind = checked
    else:
        internal_page = await _notion_query_by_message_id(env, internal_db, event_id) if internal_db else None
        external_page = None
        kind = "single"
    if before_apply:
        # 移行中は内部を消す前に両方の参照を確認し、照合したページをそのまま使う。
        if external_db and checked is None:
            external_page = await _notion_query_by_message_id(env, external_db, event_id)
        await before_apply(event_id, internal_page, external_page)
    if internal_db:
        if expected_internal_page_id is not None and (
            not internal_page or internal_page.get("id") != expected_internal_page_id
        ):
            return False
        google_event_id = _notion_extract_rich_text(internal_page, prop_google_id) if internal_page else None
        if google_event_id and _google_sync_enabled(env) and google_token:
            if checked is None and _recurring_next_only(env):
                kind = await _google_event_kind(env, google_token, google_event_id)
            # 選出解除済みの過去回でも、Googleの繰り返し予定は削除しない。
            if kind == "single":
                if not await _google_delete_event(env, google_token, google_event_id):
                    return False
            elif kind not in ("missing", "recurring"):
                return False
        if internal_page and not await _notion_archive_page(env, internal_page["id"]):
            return False
    if external_db and not before_apply and checked is None:
        external_page = await _notion_query_by_message_id(env, external_db, event_id)
    if external_page and not await _notion_archive_page(env, external_page["id"]):
        return False
    return True


async def run_discord_notion_poll_sync(
    env, state, *, event_selector=None, upsert_runner=None, delete_runner=None,
    notify_runner=None,
):
    """
    定期ポーリングのメイン処理。
    手順:
    1) 最大処理件数の制御
    2) Discordイベント一覧を取得して現在のスナップショットを生成
    3) KV の前回のキューとスナップショットと比較して作成/更新/削除を判定
    4) 各差分を Notion / Google に反映
    4) 現在のスナップショットとキューを保存して次回基準にする
    """
    # 現在のDiscord一覧から新スナップショットを生成。
    events, list_error = await _list_discord_scheduled_events(env)
    if list_error or events is None:
        error = list_error or "discord_list_invalid_response"
        return {
            "ok": False,
            "error": error,
            "created": 0,
            "updated": 0,
            "deleted": 0,
            "error_count": 1,
            "errors": [error],
        }

    # E2Eでは一覧取得後・状態読込み前に所有範囲を検証する。
    if event_selector is not None:
        events = await event_selector(events)
    return await _apply_discord_event_diff(
        env, state, events, upsert_runner=upsert_runner, delete_runner=delete_runner,
        notify_runner=notify_runner,
    )


async def _confirm_discord_removal(env, did: str) -> None:
    """他の対応を確認できないときは、一覧だけの欠落で元投稿を捨てない。"""
    guild = _env_text(env, "DISCORD_GUILD_ID")
    event, status = await _discord_api_request(env, "GET", f"/guilds/{guild}/scheduled-events/{quote(did, safe='')}")
    if status == 404:
        return
    if status != 200 or not isinstance(event, dict) or event.get("id") != did or event.get("guild_id") != guild:
        raise SettingsError("event_settings_unavailable")
    if event.get("status") != _DISCORD_EVENT_CANCELLED:
        raise SettingsError("event_settings_registry_invalid")


async def _check_removed_parents(state, removed: dict[str, str], known: dict[str, str]) -> None:
    """親取消を反映済みなら、旧回の対応も取り下げ済みのはず。"""
    if not removed:
        return
    pages = await state.get_gcal_notion_map()
    for did, gid in removed.items():
        if did in known or gid in pages["internal"] or gid in pages["external"]:
            raise SettingsError("event_settings_registry_invalid")


async def _check_discord_removals(
    env, state, token: str | None, candidates: list[str], known: dict[str, str], by_series: dict[str, str],
    previous: dict[str, str],
) -> dict[str, _CheckedDelete]:
    """旧snapshotや親の消失時も、単発・選出解除と索引の未到着を削除前に区別する。"""
    checked = {}
    active = set(by_series.values()) - {""}
    mapped = set(known.values())
    unlinked = active - mapped
    internal = _env_text(env, "NOTION_EVENT_INTERNAL_ID")
    external = _env_text(env, "NOTION_EVENT_ID")
    prop = _prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID")
    for did in candidates:
        try:
            page = await _notion_query_by_message_id(env, internal, did)
            external_page = await _notion_query_by_message_id(env, external, did)
            linked = _notion_extract_rich_text(page, prop) if page else None
            external_link = _notion_extract_rich_text(external_page, prop) if external_page else None
            gid = known.get(did) or linked or external_link
            if ((not gid and unlinked) or gid in active or (linked and linked != gid)
                    or (external_link and external_link != gid) or (did not in known and gid in mapped)):
                raise SettingsError("event_settings_registry_invalid")
            if did not in known and (page or external_page):
                # 正式取消ならページも取り下げ済み。旧snapshotでは内部ページの同期基準も照合する。
                if did in previous:
                    raise SettingsError("event_settings_registry_invalid")
                if page:
                    baseline = await state.get_json(schedule_baseline_key(page["id"]))
                    if baseline is not None and (not isinstance(baseline, dict) or baseline.get("event_id") != gid):
                        raise SettingsError("event_settings_registry_invalid")
            kind = "missing"
            if gid and (internal or external):
                # 逆書込みOFFでも、親の照合には読取が必要。
                if not _google_sync_enabled(env) and not token:
                    token = await get_google_access_token(env, state)
                if not token:
                    raise SettingsError("event_settings_unavailable")
                kind = await _google_event_kind(
                    env, token, gid, by_series=by_series, unmapped_id=did if did not in known else "",
                )
                if kind == "error" or (kind == "single" and did in previous):
                    raise SettingsError("event_settings_registry_invalid")
            if internal or external:
                if did not in known and kind == "missing":
                    await _confirm_discord_removal(env, did)
                checked[did] = (page, external_page, kind)
        except SettingsError:
            raise
        except Exception:
            raise SettingsError("event_settings_unavailable") from None
    return checked


async def _apply_discord_event_diff(
    env, state, events: list[dict], *, upsert_runner=None, delete_runner=None,
    notify_runner=None,
):
    """取得済みイベントの差分判定・適用とsnapshot / queue更新を行う。"""
    current_snapshot = {} # フィンガープリント
    current_events = {} # イベント本体
    for event in events:
        normalized = _normalize_event(event)
        if not normalized:
            continue
        event_id = normalized["id"]
        current_events[event_id] = event
        current_snapshot[event_id] = _fingerprint(event)

    # 前回のスナップショットを取得
    saved_snapshot = await state.get_discord_snapshot() if state.enabled() else {}
    if not isinstance(saved_snapshot, dict):
        saved_snapshot = {}

    creation_notices: dict = {}
    previous_missing: dict[str, str] = {}
    saved_selections: dict[str, tuple[str, str, str]] = {}
    previous_snapshot, snapshot_ops = split_snapshot(
        saved_snapshot, creation_notices=creation_notices, missing=previous_missing, selections=saved_selections,
    )
    retired: dict[str, str] = {}
    by_series: dict[str, str] = {}
    previous_selections: dict[str, tuple[str, str]] = {}
    check_deletes = _recurring_next_only(env) and state.enabled() and delete_runner is None
    to_check: list[str] = []
    scope = ""
    try:
        if saved_selections and _recurring_next_only(env):
            scope = settings_scope(env)
            for did, (old_scope, sid, gid) in saved_selections.items():
                if did not in current_snapshot:
                    if scope != old_scope:
                        raise SettingsError("event_settings_registry_invalid")
                    previous_missing[did] = gid
                if scope == old_scope:
                    previous_selections[did] = (sid, gid)
        selected_google, known_google, rules = await discord_series(
            env, state, retired=retired, missing=previous_missing, previous=previous_selections, by_series=by_series,
        )
        removed = {did: gid for did, (sid, gid) in previous_selections.items() if sid not in by_series}
        # 旧snapshotに選出記録がなくても、設定済みの回はDOの紐付けを使える。
        for did, sid in retired.items():
            if did not in previous_snapshot:
                continue
            if sid not in by_series:
                if did in current_snapshot:
                    raise SettingsError("event_settings_registry_invalid")
                removed[did] = selected_google[did]
            # 最終回は通常のdeleteを通らず元投稿を破棄するため、先に照合対象に含める。
            if check_deletes and did not in current_snapshot and _should_treat_missing_event_as_delete(previous_snapshot[did]):
                previous_missing[did] = selected_google[did]
                to_check.append(did)
        await _check_removed_parents(state, removed, known_google)
        if by_series and selected_google and not scope:
            scope = settings_scope(env)
    except SettingsError as exc:
        return {"ok": False, "error": str(exc), "processed_changes": 0}

    # 取り下げ済みのIDは、古いsnapshotや再試行キューからの逆同期にも使わない。
    withdrawn = {eid for eid, rule in rules.items() if not rule.options.discord}
    for eid in withdrawn:
        current_events.pop(eid, None)
        if eid in retired and rules[eid].meeting and eid not in previous_snapshot:
            # 古い未選出台帳でも、新しい紐付けの初回掲載を消費しない。
            current_snapshot.pop(eid, None)
        if eid in current_snapshot:
            # 削除失敗後に登録を再開しても、残った同一予定を新規扱いしない。
            previous_snapshot[eid] = current_snapshot[eid]
        else:
            previous_snapshot.pop(eid, None)

    had_error = False
    errors = []
    google_token = None
    if _google_sync_enabled(env):
        # 1回の実行内で token を使い回し、外部呼び出し回数を抑える。
        google_token = await get_google_access_token(env, state)

    # 一覧に一度も現れていない初回登録は、過去の指紋を作らず初出を待つ。
    absent = selected_google.keys() - current_snapshot.keys() - withdrawn - retired.keys()
    missing = {eid: selected_google[eid] for eid in absent if eid in previous_snapshot
               and _should_treat_missing_event_as_delete(previous_snapshot[eid])}
    created_ids = [eid for eid in current_snapshot.keys() if eid not in previous_snapshot]
    deleted_ids = [
        eid
        for eid in previous_snapshot.keys()
        if eid not in current_snapshot and eid not in missing
        and _should_treat_missing_event_as_delete(previous_snapshot.get(eid))
    ]
    updated_ids = [
        eid
        for eid in current_snapshot.keys()
        if eid in previous_snapshot and current_snapshot[eid] != previous_snapshot[eid]
    ]

    # 最大処理件数
    max_changes_raw = _env_text(env, "DISCORD_NOTION_MAX_CHANGES_PER_RUN", "5")
    try:
        max_changes = max(1, int(max_changes_raw))
    except Exception:
        max_changes = 5

    # キュー保存用のキーを決めて、前回の残りを state から読む
    queue_key = "sync:discord_notion_queue"
    queued_ops = []
    if state.enabled():
        raw_queue = await state.get_json(queue_key, [])
        if isinstance(raw_queue, list):
            queued_ops = raw_queue

    queued_ops = merge_retry_ops(
        [op for op in snapshot_ops if op["id"] not in withdrawn],
        # 古いdeleteで、選出中の回についてsnapshotに残る通知を隠さない。
        [op for op in queued_ops if isinstance(op, dict) and op.get("id") not in withdrawn
         and not (op.get("op") == "delete" and op.get("id") in absent)],
    )

    # 変更対象IDを重複なくまとめる
    merged_ids = []
    seen_ids = set()
    queued_by_id = {}
    held_ops = []
    # まず残りキューから探す
    for op in queued_ops:
        if not isinstance(op, dict):
            continue
        event_id = str((op or {}).get("id") or "").strip()
        if not event_id or event_id in seen_ids:
            continue
        seen_ids.add(event_id)
        if (event_id in absent and op.get("op") in ("notify", "upsert")
                and _should_treat_missing_event_as_delete(previous_snapshot.get(event_id))):
            # 一方のKVしか見えない場合も、残件をdeleteに置き換えず処理枠の外で待つ。
            missing[event_id] = selected_google[event_id]
            held_ops.append(op)
            continue
        merged_ids.append(event_id)
        queued_by_id[event_id] = op
    # 登録された全イベントIDから探す
    for event_id in created_ids + updated_ids + deleted_ids:
        if event_id in seen_ids:
            continue
        seen_ids.add(event_id)
        merged_ids.append(event_id)

    for eid in created_ids:
        meeting = rules[eid].meeting if eid in rules else None
        if (meeting and meeting.original and not meeting.reset_message
                and not queued_by_id.get(eid, {}).get("notification")):
            # 移行時に元投稿が確認済みなら、指紋消失を新規登録とみなさない。
            return {"ok": False, "error": "meeting_snapshot_missing", "processed_changes": 0}

    try:
        notion_sources = await _notion_notice_sources(env, state, current_events, previous_snapshot, selected_google)
    except (NotionScheduleError, SettingsError) as exc:
        # 通知判定に必要な対応表が不正なら、queueとsnapshotを維持する。
        error = str(exc)
        return {
            "ok": False, "error": error, "created": len(created_ids), "updated": len(updated_ids),
            "deleted": len(deleted_ids), "processed_changes": 0, "pending_changes": len(merged_ids),
            "max_changes_per_run": max_changes, "error_count": 1, "errors": [error],
        }

    merged_ops = []
    deferred = 0
    changed_ids = set(created_ids + updated_ids)
    # スナップショットを見て各イベントを作成/更新するか削除するか決める
    for event_id in merged_ids:
        op_type = "upsert" if event_id in current_snapshot else "delete"
        queued = queued_by_id.get(event_id, {})
        if (op_type == "delete" and queued.get("op") == "notify"
                and not _should_treat_missing_event_as_delete(previous_snapshot.get(event_id))):
            # 完了イベントは一覧から消えても同期先を削除せず、保留通知だけを破棄する。
            continue
        if op_type == "delete" and check_deletes and event_id not in selected_google:
            if len(merged_ops) >= max_changes:
                # 未照合のままdeleteへ変換せず、元の指紋と操作で次回も判定する。
                if event_id in saved_snapshot:
                    current_snapshot[event_id] = saved_snapshot[event_id]
                if queued:
                    held_ops.append(queued)
                else:
                    deferred += 1
                continue
            to_check.append(event_id)
        op: dict[str, Any] = {"op": op_type, "id": event_id}
        if op_type == "upsert":
            notification: dict[str, Any] | None = queued.get("notification")
            if notification is not None:
                _validate_notice(notification)
            rule = rules.get(event_id, SeriesRule())
            channel_id = creation_channel(env, rule.options)
            # 古い作成待ちより同じ宛先の投稿記録を優先し、リアクションと日程変更は区別する。
            original = creation_notices.get(event_id, {})
            obsolete = notification is not None and (
                notification.get("settings_revision", 0) != rule.notice_revision
                or (settings_enabled(env) and notification["channel_id"] != channel_id)
                or (event_id in selected_google and not notification.get("message_id")
                    and notification.get("kind") != "rescheduled" and original.get("channel_id") == channel_id)
            )
            if obsolete:
                notification = None
            if rule.meeting and rule.meeting.reset_message:
                # 別の通知先を指定しても旧回を再投稿しない。新しい宛先への投稿は次回から。
                message_id = rule.meeting.reset_message
                if MeetingDelivery.fingerprint([channel_id, message_id]) == rule.meeting.original:
                    # 再登録後に作成通知を有効にした場合も、元投稿にだけ返信する。
                    creation_notices.setdefault(event_id, {"channel_id": channel_id, "message_id": message_id})
                else:
                    channel_id = ""
                if notification and (not channel_id or notification.get("kind") != "rescheduled"):
                    notification = None
                    obsolete = True
            elif notification is None and not obsolete and event_id in created_ids and channel_id:
                notification = {"channel_id": channel_id}
            if channel_id and (event_id in selected_google or event_id in notion_sources):
                notification = _queue_schedule_notice(
                    notification, current_events[event_id], previous_snapshot.get(event_id), channel_id,
                )
            if notification is not None:
                _validate_notice(notification)
                if rule.notice_revision:
                    notification["settings_revision"] = rule.notice_revision
                    for following in notification.get("following", []):
                        following["settings_revision"] = rule.notice_revision
                op["notification"] = dict(notification)
            if queued.get("op") == "notify":
                if notification is None and not obsolete:
                    raise RuntimeError("discord_notification_state_invalid")
                # 廃止した通知は捨てるが、同時に発生したイベント変更は反映する。
                if event_id not in changed_ids:
                    if notification is None:
                        continue
                    op["op"] = "notify"
            if event_id in notion_sources:
                # Googleから反映済みなので、件数上限後の再開でも逆upsertしない。
                if notification is None:
                    continue
                op["op"] = "notify"
        merged_ops.append(op)

    # 未照合の削除候補があれば、ほかの予定の更新・送信よりも先に検査する。
    try:
        checked_deletes = await _check_discord_removals(
            env, state, google_token, to_check, known_google, by_series, previous_missing,
        )
    except SettingsError as exc:
        return {"ok": False, "error": str(exc), "processed_changes": 0}

    # 変更対象イベントを今回処理する分と残りに分ける
    target_ops = merged_ops[:max_changes]
    remaining_ops = merged_ops[max_changes:]
    processed_count = 0
    retry_ops = []
    confirmations: list[tuple[SeriesRule, str, str, str]] = []

    # 今回対象の操作を1件ずつ処理
    for op in target_ops:
        op_type = str((op or {}).get("op") or "")
        event_id = str((op or {}).get("id") or "")
        if not event_id:
            continue
        processed_count += 1
        # 作成/更新
        if op_type in ("upsert", "notify"):
            event = current_events.get(event_id)
            if not event:
                retry_ops.append({"op": "delete", "id": event_id})
                continue
            apply = upsert_runner or _sync_discord_event_upsert
            try:
                if op_type == "notify" or event_id in selected_google:
                    ok = True
                elif event_id in known_google and _only_completed_change(previous_snapshot.get(event_id), event):
                    ok = True
                elif event_id in known_google and google_token:
                    kind = await _google_event_kind(env, google_token, known_google[event_id])
                    ok = (kind in ("missing", "recurring") or (
                        kind == "single" and await apply(env, event, google_token)
                    ))
                else:
                    ok = await apply(env, event, google_token)
            except Exception:
                # 検索・適用の例外でも、snapshotを進める前に残件へ戻す。
                ok = False
            if not ok:
                had_error = True
                errors.append(f"upsert_failed:{event_id}")
                retry_ops.append(op)
            elif "notification" in op:
                delivery = op["notification"]
                original = creation_notices.get(event_id)
                is_rescheduled = delivery.get("kind") == "rescheduled"
                if (is_rescheduled and not delivery.get("reply_to")
                        and original and delivery["channel_id"] == original["channel_id"]):
                    delivery["reply_to"] = original["message_id"]
                rule = rules.get(event_id, SeriesRule())
                if notify_runner:
                    notified = await notify_runner(env, event, delivery=delivery)
                elif rule.meeting:
                    notified = await _notify_meeting(env, state, event, rule, delivery, confirmations)
                else:
                    notified = await _notify_discord_event_created(env, event, delivery=delivery, options=rule.options)
                original_id = delivery.get("reply_to" if is_rescheduled else "message_id")
                if original_id:
                    creation_notices.setdefault(event_id, {"channel_id": delivery["channel_id"], "message_id": original_id})
                if not notified:
                    had_error = True
                    errors.append(f"create_notify_failed:{event_id}")
                    retry_ops.append({**op, "op": "notify"})
                elif following := delivery.get("following"):
                    next_notice = following[0]
                    original = creation_notices.get(event_id)
                    if original and original["channel_id"] == next_notice["channel_id"]:
                        next_notice = {**next_notice, "channel_id": original["channel_id"], "reply_to": original["message_id"]}
                    retry_ops.append({**op, "op": "notify", "notification": next_notice})
        # 削除
        else:
            delete = delete_runner or _sync_discord_event_delete
            try:
                if event_id in selected_google:
                    ok = True
                elif event_id in checked_deletes:
                    ok = await delete(env, event_id, google_token, checked=checked_deletes[event_id])
                else:
                    ok = await delete(env, event_id, google_token)
            except Exception:
                ok = False
            if not ok:
                had_error = True
                errors.append(f"delete_failed:{event_id}")
                retry_ops.append({"op": "delete", "id": event_id})

    pending = retry_ops + remaining_ops + held_ops

    if state.enabled():
        # queue保存に失敗したときは旧snapshotから差分を再検出できるようにする。
        await state.put_json_if_changed(queue_key, pending)
        parents = {gid: sid for sid, gid in by_series.items() if gid}
        selections = {did: (scope, parents[gid], gid) for did, gid in selected_google.items()
                      if gid in parents and did not in withdrawn and did not in retired}
        await state.set_discord_snapshot(
            snapshot_with_pending(
                current_snapshot, previous_snapshot, pending, creation_notices=creation_notices, missing=missing,
                selections=selections,
            )
        )
        for rule, claim, original_hash, schedule_hash in confirmations:
            try:
                await state.finish_meeting_post(rule, claim, original_hash, schedule_hash)
            except SettingsError:
                had_error = True
                errors.append("meeting_delivery_unconfirmed")
        # 通知の残件はqueueとsnapshotに保存したので、元の印を取り込む必要はない。
        for key in notion_sources.values():
            await state.put_json_if_changed(key, None)

    return {
        "ok": not had_error,
        "created": len(created_ids),
        "updated": len(updated_ids),
        "deleted": len(deleted_ids),
        "processed_changes": processed_count,
        "pending_changes": len(pending) + deferred,
        "missing_selected": len(missing),
        "max_changes_per_run": max_changes,
        "error_count": len(errors),
        "errors": errors[:20],
    }
