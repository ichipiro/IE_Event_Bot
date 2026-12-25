import asyncio
import json
import math
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Any, cast

from workers import fetch as _runtime_fetch
from discord_calendar_data import CALENDAR_TIMEZONE
from discord_retry_state import split_snapshot
from event_notifications import reminder_channel
from event_settings import SeriesRule, SettingsError, discord_series, pending_meeting_ids, settings_enabled, settings_scope
from state import JobStateWriteError


_DISCORD_GET_ATTEMPTS = 4
_DISCORD_MAX_RETRY_DELAY = 10.0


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
定期ジョブ群（QA通知 / 前日・当日リマインド / Notion cleanup）を提供するモジュール。
- 失敗してもジョブ全体を停止しないよう、エラーは集計して返す
- KV キャッシュで重複通知や初回通知スパイクを抑制する
"""


def _env_text(env, key: str, default: str = "") -> str:
    """Worker env から文字列設定を取得する。"""
    value = getattr(env, key, None)
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _header_json(token: str | None) -> dict:
    """Notion API 用の共通 JSON ヘッダを返す。"""
    return {
        "Authorization": f"Bearer {token or ''}",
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


def _event_location(event: dict):
    """Discord イベントから location を抽出する。"""
    metadata = (event or {}).get("entity_metadata") or {}
    location = metadata.get("location")
    if not location:
        return None
    text = str(location).strip()
    return text or None


def _format_japanese_datetime(dt) -> str | None:
    """日時を `YYYY年M月D日 曜日 HH:MM` 形式へ整形する。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    jst = timezone(timedelta(hours=9))
    local_dt = dt.astimezone(jst)
    weekdays = ["月曜日", "火曜日", "水曜日", "木曜日", "金曜日", "土曜日", "日曜日"]
    weekday = weekdays[local_dt.weekday()]
    return (
        f"{local_dt.year}年{local_dt.month}月{local_dt.day}日 "
        f"{weekday} {local_dt.strftime('%H:%M')}"
    )


def _extract_rich_text(page: dict, prop_name: str):
    """Notion page の rich_text プロパティ先頭を文字列化して返す。"""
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


def _extract_title(page: dict, prop_name: str):
    """Notion ページの title プロパティ先頭を文字列化して返す。"""
    props = (page or {}).get("properties", {}) or {}
    nodes = ((props.get(prop_name) or {}).get("title") or [])
    if not nodes:
        return None
    node = nodes[0] or {}
    text = node.get("plain_text") or ((node.get("text") or {}).get("content"))
    if not text:
        return None
    cleaned = str(text).strip()
    return cleaned or None


def _extract_number(page: dict, prop_name: str):
    """Notion ページの number プロパティ値を返す。"""
    props = (page or {}).get("properties", {}) or {}
    return (props.get(prop_name) or {}).get("number")


def _extract_date(page: dict, prop_name: str):
    """Notion ページの date プロパティ(dict)を返す。"""
    props = (page or {}).get("properties", {}) or {}
    return (props.get(prop_name) or {}).get("date")


class _NotionQueryError(RuntimeError):
    """部分一覧を成功として適用しないための取得エラー。"""


async def _notion_query_all_pages(env, db_id: str):
    """全ページが正常に取得できた場合だけ一覧を返す。"""
    if not db_id or not getattr(env, "NOTION_TOKEN", None):
        raise _NotionQueryError("notion_query_missing_configuration")
    headers = _header_json(env.NOTION_TOKEN)
    url = f"https://api.notion.com/v1/databases/{db_id}/query"
    pages = []
    cursor = None
    seen_cursors = set()
    injected_fetch = getattr(env, "_job_notion_query_fetch", None)
    query_fetch = cast(Callable[..., Awaitable[Any]], injected_fetch) if callable(injected_fetch) else fetch
    while True:
        body = {"start_cursor": cursor} if cursor else {}
        try:
            response = await query_fetch(url, {
                "method": "POST", "headers": headers,
                "body": json.dumps(body, ensure_ascii=False),
            })
            status = int(response.status)
            if status != 200:
                raise _NotionQueryError(f"notion_query_failed_{status}")
            text = await response.text()
        except _NotionQueryError:
            raise
        except Exception:
            # 外部応答・例外の本文には機密情報が含まれ得るため固定コードだけを返す。
            raise _NotionQueryError("notion_query_transport_failed") from None
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            raise _NotionQueryError("notion_query_invalid_response") from None
        if (not isinstance(data, dict) or not isinstance(data.get("results"), list)
                or not isinstance(data.get("has_more"), bool)
                or any(not isinstance(p, dict) or not isinstance(p.get("id"), str)
                       or not p["id"] or not isinstance(p.get("properties"), dict)
                       for p in data["results"])):
            raise _NotionQueryError("notion_query_invalid_response")
        pages.extend(data["results"])
        if not data["has_more"]:
            return pages
        cursor = data.get("next_cursor")
        if not isinstance(cursor, str) or not cursor.strip() or cursor in seen_cursors:
            raise _NotionQueryError("notion_query_invalid_response")
        seen_cursors.add(cursor)


async def _notion_patch_page_number(env, page_id: str, number_value: int) -> bool:
    """Q&A ページの `質問番号` を更新する。"""
    token = getattr(env, "NOTION_TOKEN", None)
    if not token:
        return False
    # Notion API ページ更新リクエスト
    response = await fetch(
        f"https://api.notion.com/v1/pages/{page_id}",
        {
            "method": "PATCH",
            "headers": _header_json(token),
            "body": json.dumps(
                {"properties": {"質問番号": {"number": number_value}}},
                ensure_ascii=False,
            ),
        },
    )
    return int(response.status) in (200, 201)


async def _discord_api_request(env, method: str, path: str, payload=None):
    """
    Discord REST API 共通ラッパー。
    返り値: (response_json_or_none, status_code)
    """
    token = str(getattr(env, "DISCORD_TOKEN", "") or "").strip()
    if not token:
        return None, 401
    url = f"https://discord.com/api/v10{path}"
    body = None if payload is None else json.dumps(payload, ensure_ascii=False)
    for attempt in range(_DISCORD_GET_ATTEMPTS):
        # Discord REST APIリクエスト
        response = await fetch(
            url,
            {
                "method": method.upper(),
                "headers": {
                    "Authorization": f"Bot {token}",
                    "Content-Type": "application/json",
                    "User-Agent": "DiscordBot (https://github.com/lycanthr0pes/IE_Event_Bot_fork, 1.0)",
                },
                "body": body,
            },
        )
        # 読み取り
        status = int(response.status)
        text = await response.text()
        # GETのみを再試行し、通知POSTの二重送信を避ける。
        if status == 429 and method.upper() == "GET" and attempt + 1 < _DISCORD_GET_ATTEMPTS:
            try:
                delay = float(json.loads(text).get("retry_after"))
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


async def _discord_send_message(env, channel_id: str, content: str, allowed_mentions=None, *, require_id: bool = False) -> bool:
    """Discord チャンネルへメッセージ送信する。"""
    if not channel_id or not content:
        return False
    payload = {"content": content}
    if allowed_mentions is not None:
        payload["allowed_mentions"] = allowed_mentions
    # 
    # Discord REST API メッセージ送信リクエスト
    res, _status = await _discord_api_request(
        env,
        "POST",
        f"/channels/{channel_id}/messages",
        payload=payload,
    )
    if require_id:
        return (200 <= _status < 300 and isinstance(res, dict) and res.get("channel_id", channel_id) == channel_id
                and isinstance(res.get("id"), str) and bool(res["id"].strip()))
    return res is not None


async def ensure_qa_question_numbers(env):
    """
    Q&A DB の `質問番号` 欠番を埋める。
    既存最大番号の次から、作成順で連番を付与する。
    次に使う番号 = 今ある最大番号 + 1
    """
    db_id = str(getattr(env, "NOTION_QA_ID", "") or "").strip()
    if not db_id:
        return
    # DB の全ページを取得
    pages = await _notion_query_all_pages(env, db_id)
    existing = [] # すでに質問番号が付いている番号を入れるリスト
    missing = [] # 質問番号が無いページを入れるリスト
    for page in pages:
        n = _extract_number(page, "質問番号")
        if n is None:
            missing.append(page)
            continue
        try:
            existing.append(int(n))
        except Exception:
            pass
    next_num = (max(existing) + 1) if existing else 1
    missing.sort(key=lambda p: str((p or {}).get("created_time") or ""))
    for page in missing:
        page_id = (page or {}).get("id")
        if not page_id:
            continue
        ok = await _notion_patch_page_number(env, page_id, next_num)
        if ok:
            next_num += 1


async def _run_qa_notification_pages(
    env,
    state,
    pages: list[dict],
    return_detail: bool = False,
):
    """取得済みQ&Aページへ初回抑止と更新通知を適用する。"""
    channel_id = str(getattr(env, "QA_CHANNEL_ID", "") or "").strip()
    cache = await state.get_json("qa_cache", {}) if state.enabled() else {}
    if not isinstance(cache, dict):
        cache = {}
    # 旧形式や別DBのキャッシュでは、既存の未回答を一斉通知せず基準を作り直す。
    database_id = _env_text(env, "NOTION_QA_ID").lower().replace("-", "")
    db_hash = sha256(database_id.encode("utf-8")).hexdigest()
    first_run = cache.get("_first_qa_run") is not False or cache.get("_qa_db_sha256") != db_hash
    new_cache: dict[str, str | bool] = {"_first_qa_run": False, "_qa_db_sha256": db_hash}
    had_error = False
    failed_page_ids = []

    for page in pages:
        page_id_raw = (page or {}).get("id")
        if not page_id_raw:
            continue
        page_id = str(page_id_raw)
        last = str((page or {}).get("last_edited_time") or "")
        new_cache[page_id] = last
        if first_run:
            continue
        if str(cache.get(page_id) or "") == last:
            continue
        question = _extract_title(page, "質問") or "(質問なし)"
        answer = _extract_rich_text(page, "回答") or "(回答なし)"
        if answer != "(回答なし)":
            continue
        q_number = _extract_number(page, "質問番号")
        display = q_number if q_number is not None else "?"
        msg = (
            f"❓ 質問番号 #{display} に更新があります\n"
            f"質問: {question}\n"
            f"回答: {answer}"
        )
        sender = getattr(env, "_job_send_message", None)
        sender = cast(Callable[..., Awaitable[bool]], sender) if callable(sender) else _discord_send_message
        sent = await sender(env, channel_id, msg)
        if not sent:
            had_error = True
            failed_page_ids.append(page_id)
            # 送信失敗を既読にせず、次のジョブで同じ更新を再判定する。
            if page_id in cache:
                new_cache[page_id] = cache[page_id]
            else:
                new_cache.pop(page_id, None)

    if state.enabled():
        try:
            await state.put_json_if_changed("qa_cache", new_cache)
        except JobStateWriteError as exc:
            return {"ok": False, "error": str(exc)} if return_detail else False
    if return_detail:
        return {
            "ok": not had_error,
            "first_run": first_run,
            "failed_count": len(failed_page_ids),
            "failed_page_ids": failed_page_ids[:20],
        }
    return not had_error


async def run_qa_notification_job(env, state, return_detail: bool = False):
    """
    QA通知ジョブ本体。
    - 初回・参照DB変更時は採番後に通知せずキャッシュを初期化
    - 最終更新時刻が変わったページのみ判定
    - 回答が空の質問だけ Discord 通知
    """
    db_id = str(getattr(env, "NOTION_QA_ID", "") or "").strip()
    channel_id = str(getattr(env, "QA_CHANNEL_ID", "") or "").strip()
    if not db_id or not channel_id:
        if return_detail:
            return {
                "ok": True,
                "skipped": True,
                "reason": "missing_notion_qa_id_or_qa_channel_id",
            }
        return True

    try:
        await ensure_qa_question_numbers(env)
        pages = await _notion_query_all_pages(env, db_id)
    except _NotionQueryError as exc:
        return {"ok": False, "error": str(exc)} if return_detail else False
    return await _run_qa_notification_pages(
        env,
        state,
        pages,
        return_detail=return_detail,
    )


async def _list_discord_events(env):
    """Discord ギルド(サーバ)のイベント一覧を取得する。"""
    guild_id = str(getattr(env, "DISCORD_GUILD_ID", "") or "").strip()
    if not guild_id:
        return []
    # Discord REST API イベント情報リクエスト
    result, status = await _discord_api_request(
        env,
        "GET",
        f"/guilds/{guild_id}/scheduled-events?with_user_count=false",
    )
    if not 200 <= status < 300 or not isinstance(result, list):
        raise RuntimeError(f"discord_event_list_failed_{status}")
    return result


def _discord_event_url(env, event_id: str):
    """Discord event URL を組み立てる。"""
    guild_id = str(getattr(env, "DISCORD_GUILD_ID", "") or "").strip()
    if not guild_id or not event_id:
        return None
    return f"https://discord.com/events/{guild_id}/{event_id}"


def _reminder_window_minutes(env) -> int:
    """リマインドの通知ウィンドウ幅を返す。"""
    raw = str(getattr(env, "REMINDER_WINDOW_MINUTES", "15") or "15")
    try:
        return max(1, int(raw))
    except Exception:
        return 15


def _reminder_due(rule: SeriesRule, now: datetime, start: datetime, window: timedelta) -> bool:
    if not rule.options.same_day:
        # 前日指定は既存の開始24時間前までの窓を保つ。
        return now + timedelta(days=1) <= start < now + timedelta(days=1) + window
    target = start.astimezone(CALENDAR_TIMEZONE).replace(hour=rule.options.hour, minute=0, second=0, microsecond=0)
    if not rule.all_day and now >= start:
        return False
    return target <= now < target + window


async def _run_reminder_events(
    env,
    state,
    events: list[dict],
    *,
    now_utc: datetime | None = None,
    return_detail: bool = False,
    send_message: Any | None = None,
):
    """Discordに存在する予定だけを通知し、繰り返しは開催回単位で重複を防ぐ。"""
    role_id = _env_text(env, "REMINDER_ROLE_ID")
    if not (_env_text(env, "REMINDER_CHANNEL_ID") or settings_enabled(env)) or not role_id:
        if return_detail:
            return {
                "ok": True,
                "skipped": True,
                "reason": "missing_reminder_channel_id_or_role_id",
            }
        return True

    window_minutes = _reminder_window_minutes(env)
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    else:
        now_utc = now_utc.astimezone(timezone.utc)
    window = timedelta(minutes=window_minutes)
    selected, rules = {}, {}
    if settings_enabled(env):
        try:
            selected, _, rules = await discord_series(env, state)
        except SettingsError as exc:
            return {"ok": False, "error": str(exc)} if return_detail else False

    # リマインダー側の一覧だけで復帰を確定しない。差分同期が照合するまで通知印も付けない。
    missing: dict[str, str] = {}
    observed = {}
    if state.enabled() and _env_text(env, "GOOGLE_RECURRING_NEXT_ONLY").lower() in ("1", "true", "yes", "on"):
        observed, _ = split_snapshot(await state.get_discord_snapshot(), missing=missing)

    # 通知済みイベントIDのキャッシュ
    cache = await state.get_json("reminder_cache", {}) if state.enabled() else {}
    if not isinstance(cache, dict):
        cache = {}
    cache_changed = False
    had_error = False
    failed_event_ids = []

    for event in events:
        event_id = str((event or {}).get("id") or "")
        if not event_id or event_id in missing:
            continue
        start_dt = _parse_rfc3339((event or {}).get("scheduled_start_time"))
        if not start_dt:
            continue
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)
        else:
            start_dt = start_dt.astimezone(timezone.utc)
        rule = rules.get(event_id, SeriesRule())
        if rule.meeting and str(event.get("status")) != "1":
            continue
        channel_id = reminder_channel(env, rule.options)
        if not channel_id or not _reminder_due(rule, now_utc, start_dt, window):
            continue
        cache_key = f"google:{settings_scope(env)}:{selected[event_id]}" if event_id in selected else event_id
        if cache_key in cache or event_id in cache:
            continue
        if (rule.meeting and rule.meeting.reminder_started
                and any(gid == rule.google_id and old_id in cache for gid, old_id in rule.retired)):
            # 再登録前に同じ回を送信済み。DOの着手印だけでは送信成功と判断しない。
            continue
        if rule.meeting and rule.meeting.original and event_id not in observed:
            had_error = True
            failed_event_ids.append(event_id)
            continue
        event_url = _discord_event_url(env, event_id) or ""
        event_name = str((event or {}).get("name") or "(タイトルなし)").strip() or "(タイトルなし)"
        location = _event_location(event) or "(場所未設定)"
        start_text = _format_japanese_datetime(start_dt) or str((event or {}).get("scheduled_start_time") or "")
        day = "本日" if rule.options.same_day else "明日"
        msg = (
            f"<@&{role_id}>\n"
            f"🔔 {day}開催のイベントがあります\n"
            f"イベント名: {event_name}\n"
            f"開始日時: {start_text}\n"
            f"場所: {location}\n"
            f"{event_url}"
        )
        # Discord REST API メッセージ送信リクエスト
        injected_sender = getattr(env, "_job_send_message", None)
        sender = send_message or (cast(Callable[..., Awaitable[bool]], injected_sender) if callable(injected_sender) else _discord_send_message)
        mentions = {"parse": [], "roles": [role_id], "replied_user": False}
        if rule.meeting:
            # 移行完了後は通常ジョブも同じ開催回の着手をDOで一度だけ許可する。
            try:
                await state.start_meeting_reminder(rule)
                sent = await _discord_send_message(env, channel_id, msg, mentions, require_id=True)
            except Exception:
                sent = False
        else:
            sent = await sender(env, channel_id, msg, allowed_mentions=mentions)
        # 読み取り
        if sent:
            cache[cache_key] = now_utc.isoformat()
            cache_changed = True
        else:
            had_error = True
            failed_event_ids.append(event_id)

    if cache_changed and state.enabled():
        try:
            await state.put_json_if_changed("reminder_cache", cache)
        except JobStateWriteError as exc:
            return {"ok": False, "error": str(exc)} if return_detail else False
    if return_detail:
        return {
            "ok": not had_error,
            "failed_count": len(failed_event_ids),
            "failed_event_ids": failed_event_ids[:20],
        }
    return not had_error


async def run_day_before_reminder_job(env, state, return_detail: bool = False):
    """前日または当日指定の通知。共通チャンネル未設定でも個別指定を利用する。"""
    role_id = _env_text(env, "REMINDER_ROLE_ID")
    if not (_env_text(env, "REMINDER_CHANNEL_ID") or settings_enabled(env)) or not role_id:
        if return_detail:
            return {
                "ok": True,
                "skipped": True,
                "reason": "missing_reminder_channel_id_or_role_id",
            }
        return True

    try:
        events = await _list_discord_events(env)
    except RuntimeError as exc:
        code = str(exc)
        if not code.startswith("discord_event_list_failed_"):
            raise
        if return_detail:
            return {"ok": False, "error": code}
        return False
    result = await _run_reminder_events(
        env,
        state,
        events,
        now_utc=datetime.now(timezone.utc),
        return_detail=return_detail,
    )
    if isinstance(result, dict):
        result["listed_count"] = len(events)
    return result


def _utc_now():
    """UTC 現在時刻を返す。"""
    return datetime.now(timezone.utc)


async def _notion_archive_page(env, page_id: str) -> bool:
    """Notion ページを archived=true に更新する。"""
    token = getattr(env, "NOTION_TOKEN", None)
    if not token or not page_id:
        return False
    # Notion API ページ更新リクエスト
    response = await fetch(
        f"https://api.notion.com/v1/pages/{page_id}",
        {
            "method": "PATCH",
            "headers": _header_json(token),
            "body": json.dumps({"archived": True}, ensure_ascii=False),
        },
    )
    return int(response.status) in (200, 201)


def _archive_internal_due(date_obj, now_utc: datetime) -> bool:
    """
    内部DBのアーカイブ判定。
    end（なければ start）が現在時刻以下なら true。
    """
    if not isinstance(date_obj, dict):
        return False
    end = _parse_rfc3339(date_obj.get("end") or date_obj.get("start"))
    if not end:
        return False
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return end.astimezone(timezone.utc) <= now_utc


def _cleanup_interval_seconds(env) -> int:
    """cleanup ジョブ最小実行間隔（秒）を返す。"""
    raw = _env_text(env, "CLEANUP_INTERVAL_SECONDS", "86400")
    try:
        return max(300, int(raw))
    except Exception:
        return 86400


async def _run_auto_clean_pages(
    env,
    state,
    pages: list[dict] | None,
    *,
    now_utc: datetime | None = None,
    return_detail: bool = False,
    archive_page: Any | None = None,
):
    """取得済みページへ期限判定とinterval guardを適用する。"""
    date_prop = _env_text(env, "NOTION_PROP_DATE", "日時")
    if now_utc is None:
        now_utc = _utc_now()
    elif now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    else:
        now_utc = now_utc.astimezone(timezone.utc)

    # 前回実行時刻 cleanup:last_epoch を読んで、まだ十分時間が経っていなければ処理をスキップ
    if state.enabled():
        last = await state.get_text("cleanup:last_epoch")
        try:
            last_epoch = float(last or "0")
        except Exception:
            last_epoch = 0.0
        if (now_utc.timestamp() - last_epoch) < _cleanup_interval_seconds(env):
            detail = {"ok": True, "skipped": True, "reason": "interval_guard"}
            return detail if return_detail else True

    pending_pages: set[str] = set()
    try:
        pending, _ = await pending_meeting_ids(env, state, internal_pages=pending_pages)
    except SettingsError as exc:
        return {"ok": False, "error": str(exc)} if return_detail else False
    google_prop = _env_text(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID")
    message_prop = _env_text(env, "NOTION_PROP_MESSAGE_ID", "メッセージID")
    if pages is None:
        internal_db = _env_text(env, "NOTION_EVENT_INTERNAL_ID", "")
        pages = (
            await _notion_query_all_pages(env, internal_db)
            if internal_db
            else []
        )

    scanned = 0
    archived = 0
    had_error = False

    injected_archiver = getattr(env, "_job_archive_page", None)
    archiver = archive_page or (cast(Callable[..., Awaitable[bool]], injected_archiver) if callable(injected_archiver) else _notion_archive_page)
    for page in pages:
        scanned += 1
        if pending and (str(page.get("id") or "").replace("-", "").lower() in pending_pages
                        or _extract_rich_text(page, google_prop) in pending or _extract_rich_text(page, message_prop) in pending):
            continue
        if not _archive_internal_due(_extract_date(page, date_prop), now_utc):
            continue
        ok = await archiver(env, str((page or {}).get("id") or ""))
        if ok:
            archived += 1
        else:
            had_error = True

    # 失敗したページを次回のinterval guardで抑止しない。
    if not had_error and state.enabled():
        try:
            await state.put_text("cleanup:last_epoch", str(now_utc.timestamp()))
        except JobStateWriteError as exc:
            return {"ok": False, "error": str(exc)} if return_detail else False

    if return_detail:
        return {
            "ok": not had_error,
            "scanned": scanned,
            "archived": archived,
        }
    return not had_error


async def run_auto_clean_job(env, state, return_detail: bool = False):
    """
    Notion cleanup ジョブ本体。
    - interval guard を満たさない場合は skip
    - 内部DBの条件に従って対象ページをアーカイブ
    - 最終実行時刻を KV に保存
    """
    # 履歴を保持する設定は、Cronだけでなく手動実行と一括実行でも守る。
    enabled = getattr(env, "CRON_ENABLE_AUTO_CLEAN", None)
    if enabled is not None and str(enabled).strip().lower() not in ("1", "true", "yes", "on"):
        return {"ok": True, "skipped": True, "reason": "disabled"} if return_detail else True
    try:
        return await _run_auto_clean_pages(
            env,
            state,
            None,
            return_detail=return_detail,
        )
    except _NotionQueryError as exc:
        return {"ok": False, "error": str(exc)} if return_detail else False
