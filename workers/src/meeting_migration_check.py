"""旧定例会の移行中、選出回と各サービスの現物を読み取り専用で照合する。"""

import json
import time
from datetime import datetime
from hashlib import sha256
from urllib.parse import quote

import google_apply_sync as google
from discord_notion_sync import (
    _discord_api_request, _discord_event_url, _event_location, _fingerprint,
    _list_discord_scheduled_events, _only_completed_change,
)
from discord_retry_state import split_snapshot
from event_settings import EventOptions, SeriesRule, selected_binding, settings_scope
from google_auth import get_google_access_token
from google_event_content import google_content_hash
from google_recurring import RECURRING_STATE_KEY, prepare_recurring_state
from google_schedule_update import google_schedule, read_google_schedule_event, requested_schedule
from google_webhook_queue import MAX_PENDING, queue_name
from notion_schedule_store import read_schedule_baseline, schedule_confirmed_date, schedule_notice_key
from state import StateStore


# 旧処理の終了・KV伝播を待つ下限。時間の経過だけを完了証明には使わない。
_MIN_HOLD = 180
_MAX_HOLD = 3600
_REMINDER_MARGIN = 600


class MigrationBlocked(RuntimeError):
    """利用者に返せる固定コードだけを持つ。"""


def digest(value) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _canonical(value: str) -> str:
    return value.replace("-", "").lower()


async def _notion_rows(env, database: str, query: dict) -> list:
    # 本体の検索は先頭1行を返すが、移行時は旧形式のリンク・重複も検出する。
    response = await google.fetch(f"https://api.notion.com/v1/databases/{quote(database, safe='')}/query", {
        "method": "POST", "headers": google._notion_headers(env),
        "body": json.dumps({"filter": query, "page_size": 2}),
    })
    if int(response.status) != 200:
        raise MigrationBlocked("meeting_notion_unavailable")
    data = json.loads(await response.text())
    if data.get("has_more") is not False or data.get("next_cursor") is not None or not isinstance(data.get("results"), list):
        raise MigrationBlocked("meeting_notion_ambiguous")
    return data["results"]


async def check_external_titles(env) -> None:
    # 旧公開画面で除外していた、IDが欠落した過去行も未分類のまま公開させない。
    title = google._prop(env, "NOTION_PROP_TITLE", "イベント名")
    if await _notion_rows(env, env.NOTION_EVENT_ID, {"property": title, "title": {"contains": "定例会"}}):
        raise MigrationBlocked("meeting_external_row")


def _link_matches(page: dict, column: str, expected: str) -> bool:
    # 通常同期の先頭要素だけの取得では、追記された別IDと区別できない。
    prop = page["properties"][column]
    parts = prop.get("rich_text")
    if prop.get("type", "rich_text") != "rich_text" or not isinstance(parts, list) or len(parts) != 1:
        return False
    part = parts[0]
    return (part.get("type", "text") == "text" and part.get("plain_text", expected) == expected
            and part.get("text", {}).get("content", part.get("plain_text")) == expected)


def _check_page(env, page: dict | None, database: str, pages: dict, gid: str, did: str) -> None:
    if not page or not did:
        raise MigrationBlocked("meeting_notion_mismatch")
    page_id = _canonical(page["id"])
    if (not page_id or page_id != _canonical(pages.get(gid, ""))
            or sum(_canonical(v) == page_id for v in pages.values()) != 1
            or page.get("archived") or page.get("in_trash") or not google._page_in_database(page, database)
            or not _link_matches(page, google._prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID"), gid)
            or not _link_matches(page, google._prop(env, "NOTION_PROP_MESSAGE_ID", "メッセージID"), did)):
        raise MigrationBlocked("meeting_notion_mismatch")


async def check_notion(state, mapping: dict, gid: str, did: str, schedule: dict, *, private: bool, direct: bool = False) -> None:
    env = state.env
    event = google._prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID")
    message = google._prop(env, "NOTION_PROP_MESSAGE_ID", "メッセージID")
    filters = [{"property": prop, "rich_text": {"equals": value}}
               for prop, value in ((event, gid), (message, gid), (message, did))]
    for kind, database in (("internal", env.NOTION_EVENT_INTERNAL_ID), ("external", env.NOTION_EVENT_ID)):
        pages = mapping[kind]
        if direct and gid in pages:
            # 初回反映では対応先の消失・移動を別ページの検索や作成で補わない。
            page = await google._notion_get_page(env, quote(pages[gid], safe=""))
            if not page:
                raise MigrationBlocked("meeting_notion_mismatch")
            rows = [page]
        else:
            rows = await _notion_rows(env, database, {"or": filters})
        if kind == "external" and private:
            if gid in pages or rows:
                raise MigrationBlocked("meeting_external_row")
            continue
        if len(rows) != 1 or not pages.get(gid):
            raise MigrationBlocked("meeting_notion_ambiguous")
        page = rows[0]
        _check_page(env, page, database, pages, gid, did)
        if requested_schedule(schedule_confirmed_date(env, page), end_exclusive=True) != schedule:
            raise MigrationBlocked("meeting_notion_mismatch")
        if kind == "internal" and await read_schedule_baseline(env, state, page["id"], gid) != schedule:
            raise MigrationBlocked("meeting_baseline_mismatch")


async def check_reverse_links(state, did: str, internal: dict | None, external: dict | None) -> None:
    """通常予定の逆同期でも手入力された Google ID や別のページを更新・削除しない。"""
    env = state.env
    mapping = await state.get_gcal_discord_map()
    gid = next((gid for gid, linked in mapping.items() if linked == did), None)
    if not gid and internal is None and external is None:
        return  # Discord に新規作成された予定、または既に両側で削除済み。
    if not gid or internal is None:
        raise MigrationBlocked("meeting_notion_mismatch")
    notices = {}
    split_snapshot(await state.get_discord_snapshot(), creation_notices=notices)
    if notices.get(did, {}).get("channel_id") == env.REGULAR_MEETING_CHANNEL_ID:
        raise MigrationBlocked("meeting_discord_mismatch")
    pages = await state.get_gcal_notion_map()
    _check_page(env, internal, env.NOTION_EVENT_INTERNAL_ID, pages["internal"], gid, did)
    if external is not None:
        _check_page(env, external, env.NOTION_EVENT_ID, pages["external"], gid, did)


async def _check_original(env, notice: dict, did: str, channel: str) -> None:
    if notice.get("channel_id") != channel:
        raise MigrationBlocked("meeting_original_mismatch")
    message_id = notice["message_id"]
    message, status = await _discord_api_request(
        env, "GET", f"/channels/{channel}/messages/{quote(message_id, safe='')}",
    )
    if (status != 200 or not isinstance(message, dict) or message.get("id") != message_id
            or message.get("channel_id") != channel or message.get("author", {}).get("bot") is not True
            or message["author"].get("id") != env.DISCORD_APPLICATION_ID
            or _discord_event_url(env, did) not in str(message.get("content") or "").splitlines()):
        raise MigrationBlocked("meeting_original_mismatch")


def _check_window(env, events: list, cache: dict, selected: dict, *, projected: bool) -> None:
    now = time.time()
    start = int(env.MEETING_MIGRATION_START)
    if now - start < _MIN_HOLD or (not projected and now - start > _MAX_HOLD):
        raise MigrationBlocked("meeting_hold_window")
    window = int(env.REMINDER_WINDOW_MINUTES) * 60
    if window <= 0:
        raise MigrationBlocked("meeting_reminder_window")
    for event in events:
        did = event["id"]
        if did in cache or (did in selected and f"google:{settings_scope(env)}:{selected[did]}" in cache):
            continue
        scheduled = datetime.fromisoformat(event["scheduled_start_time"].replace("Z", "+00:00"))
        deadline = scheduled.timestamp() - 86400
        if scheduled.tzinfo is None or (start <= deadline and deadline - window <= now + _REMINDER_MARGIN):
            raise MigrationBlocked("meeting_reminder_window")


def verify_discord(env, events: list, snapshot: dict) -> dict:
    live = {event["id"]: event for event in events}
    if (len(live) != len(events) or live.keys() != snapshot.keys()
            or any(not did or event.get("guild_id") != env.DISCORD_GUILD_ID
                   or _fingerprint(event) != snapshot[did] for did, event in live.items())):
        raise MigrationBlocked("meeting_discord_mismatch")
    return live


def check_projection(env, event: dict, current: dict) -> None:
    payload = google._build_discord_payload(env, event)
    # 通常の差分判定は終了不明を開始の1時間後で補うが、移行では現物の両端が必要。
    if (not payload or str(current.get("status")) != "1"
            or any(google._parse_rfc3339(current.get(key)) != google._parse_rfc3339(payload[key])
                   for key in ("scheduled_start_time", "scheduled_end_time"))
            or payload["name"] != current["name"] or payload["description"] != (current.get("description") or "")
            or _event_location(payload) != _event_location(current)):
        raise MigrationBlocked("meeting_discord_mismatch")


async def read_discord_event(env, did: str) -> dict:
    current, status = await _discord_api_request(
        env, "GET", f"/guilds/{env.DISCORD_GUILD_ID}/scheduled-events/{quote(did, safe='')}",
    )
    if (status != 200 or not isinstance(current, dict) or current.get("id") != did
            or current.get("guild_id") != env.DISCORD_GUILD_ID):
        raise MigrationBlocked("meeting_discord_unavailable")
    return current


async def check_poll(state, events: list[dict]) -> list[dict]:
    live = {event["id"]: event for event in events}
    if (len(live) != len(events) or any(not did or event.get("guild_id") != state.env.DISCORD_GUILD_ID
                                        for did, event in live.items())):
        raise MigrationBlocked("meeting_discord_mismatch")
    series = (await state.get_json(RECURRING_STATE_KEY))["series"]
    private = set()
    for sid, rule in (await state.get_series_rules()).items():
        if series.get(sid, {}).get("selected_id") == rule.google_id:
            # 一覧の一時欠落を削除とみなすと、復帰時に作成通知と返信先を失う。
            if rule.discord_id not in live:
                raise MigrationBlocked("meeting_discord_mismatch")
        private.add(rule.discord_id)
    notices = {}
    snapshot, pending = split_snapshot(await state.get_discord_snapshot(), creation_notices=notices)
    channel = state.env.REGULAR_MEETING_CHANNEL_ID
    for op in pending:
        if op["id"] not in private and (op.get("notification") or {}).get("channel_id") == channel:
            raise MigrationBlocked("meeting_sync_pending")
    for did, event in live.items():
        if did in private:
            continue
        if notices.get(did, {}).get("channel_id") == channel:
            # Discordだけ延期済みなら差分がなくても、未完了の旧回が共通リマインダーに回る。
            if not _only_completed_change(snapshot[did], event):
                raise MigrationBlocked("meeting_discord_mismatch")
        elif "定例会" in str(event.get("name") or ""):
            raise MigrationBlocked("meeting_unclassified_series")
    return events


async def check_discord(env, snapshot: dict) -> dict:
    events, error = await _list_discord_scheduled_events(env)
    if error or events is None:
        raise MigrationBlocked("meeting_discord_unavailable")
    return verify_discord(env, events, snapshot)


async def queue_size(state, *, require_space: bool = True) -> int:
    stub = state.env.SYNC_COORDINATOR.getByName(queue_name())
    result = await state._sync_do_rpc(stub, "google_webhook_capacity")
    if not result or result.get("ok") is not True or type(result.get("pending")) is not int:
        raise MigrationBlocked("meeting_webhook_unavailable")
    if not 0 <= result["pending"] <= MAX_PENDING or (require_space and result["pending"] == MAX_PENDING):
        raise MigrationBlocked("meeting_webhook_full")
    return result["pending"]


def verify_google(event: dict | None, sid: str, entry: dict) -> None:
    if (not event or event.get("id") != entry["selected_id"] or event.get("recurringEventId") != sid
            or event.get("status") != "confirmed" or event.get("iCalUID") != entry["ical_uid"]
            or not isinstance(event.get("summary"), str) or not event["summary"].strip()
            or google_content_hash(event) != entry["content_hash"] or google_schedule(event) != entry["schedule"]
            or google._google_origin_discord_event_id(event)):
        raise MigrationBlocked("meeting_google_mismatch")


def _check_raw_delta(events: list[dict], previous: dict, current: dict) -> None:
    seen = set()
    for event in events:
        gid = event.get("id")
        updated = google._parse_rfc3339(event.get("updated"))
        if (not isinstance(gid, str) or not gid.strip() or gid in seen or not updated or updated.tzinfo is None
                or event.get("status") != "confirmed"):
            raise MigrationBlocked("meeting_delta_invalid")
        seen.add(gid)
        if "recurringEventId" not in event and "recurrence" not in event:
            continue  # 単発の反映済み版は再選出後も一覧に残る。
        sid = event.get("recurringEventId", gid)
        if not isinstance(sid, str) or sid not in previous or event.get("iCalUID") != previous[sid]["ical_uid"]:
            raise MigrationBlocked("meeting_selection_changed")
        if gid == previous[sid]["selected_id"]:
            verify_google(event, sid, previous[sid])
        elif current[sid].get("change_hash") != previous[sid].get("change_hash"):
            # 選出回に現れない親・別の回は旧版でも同じ差分を処理した場合に限る。
            raise MigrationBlocked("meeting_delta_changed")


def check_origin(event: dict, series: dict, rules: dict[str, SeriesRule]) -> None:
    # 単発化・系列分割で件名やIDが変わっても、旧対応と矛盾する予定を通常扱いしない。
    sid = event.get("recurringEventId")
    origin = google._google_origin_discord_event_id(event)
    for private_sid, rule in rules.items():
        uid = series[private_sid]["ical_uid"]
        if sid == private_sid:
            if origin or (event.get("status") != "cancelled" and event.get("iCalUID") != uid):
                raise MigrationBlocked("meeting_google_mismatch")
        elif event["id"] == rule.google_id or origin == rule.discord_id or event.get("iCalUID") == uid:
            raise MigrationBlocked("meeting_selection_changed")
    if sid not in rules and "定例会" in str(event.get("summary") or ""):
        raise MigrationBlocked("meeting_unclassified_series")


async def check_batch(state, result: dict) -> list[dict]:
    """選出回以外で除外できるのは、同じ同期先に同じ版を反映済みの単発だけ。"""
    previous = (await state.get_json(RECURRING_STATE_KEY))["series"]
    current = (result.get("recurring_state") or {}).get("series", {})
    if not result.get("ok") or not result.get("next_updated_min") or current.keys() != previous.keys():
        raise MigrationBlocked("meeting_selection_changed")
    _check_raw_delta(result["raw_items"], previous, current)
    scope = google._applied_scope(
        state.env, recurring=True, track_notion_schedule=google._env_bool(state.env, "NOTION_SCHEDULE_REQUESTS_ENABLED", False),
    )
    applied = google._read_applied(await state.get_json("sync:google_applied"), scope)
    rules = await state.get_series_rules()
    selected = []
    for event in result["items"]:
        check_origin(event, previous, rules)
        sid = event.get("recurringEventId")
        if ("recurringEventId" not in event and "recurrence" not in event and event.get("id")
                and event.get("status") == "confirmed" and event.get("updated")
                and applied.get(event["id"]) == google._event_version(event)):
            continue
        if sid not in previous:
            raise MigrationBlocked("meeting_selection_changed")
        verify_google(event, sid, previous[sid])
        if any(current[sid].get(key) != previous[sid][key] for key in ("selected_id", "content_hash", "ical_uid")):
            raise MigrationBlocked("meeting_selection_changed")
        selected.append(event)
    if len(selected) != len(previous) or {event["recurringEventId"] for event in selected} != previous.keys():
        raise MigrationBlocked("meeting_selection_changed")
    return selected


async def inspect_legacy(state, *, projected: bool = False) -> dict:
    env = state.env
    registry = await state.get_json(RECURRING_STATE_KEY)
    calendar = env.GOOGLE_CALENDAR_ID
    _, bootstrap = prepare_recurring_state(calendar, registry)
    if bootstrap or not registry["series"] or _canonical(env.NOTION_EVENT_INTERNAL_ID) == _canonical(env.NOTION_EVENT_ID):
        raise MigrationBlocked("meeting_scope_invalid")
    series = registry["series"]
    if len(series) > int(getattr(env, "GOOGLE_APPLY_MAX_EVENTS_PER_RUN", "10")):
        raise MigrationBlocked("meeting_batch_limit")
    notices = {}
    snapshot, pending = split_snapshot(await state.get_discord_snapshot(), creation_notices=notices)
    if (pending or any(entry.get("apply_pending") for entry in series.values())
            or await state.get_json("sync:discord_notion_queue") != [] or await state.get_json("sync:google_apply_queue") != []):
        raise MigrationBlocked("meeting_sync_pending")
    if any(("projection" in row) != projected or not row["selected_id"] for row in series.values()):
        raise MigrationBlocked("meeting_unclassified_series")
    rules = await state.get_series_rules()
    mapping = await state.get_gcal_discord_map()
    notion = await state.get_gcal_notion_map()
    for page in notion["internal"].values():
        # 単発予定の日時変更には、queueやsnapshotとは別の通知引継ぎがある。
        if await state.get_text(schedule_notice_key(page)) not in (None, "null"):
            raise MigrationBlocked("meeting_sync_pending")
    cache = await state.get_json("reminder_cache", {})
    channel = env.REGULAR_MEETING_CHANNEL_ID
    expected = EventOptions(public=False, creation_channel=channel, reminder_channel=channel)
    if not channel or channel in (env.EVENT_CREATE_CHANNEL_ID, env.REMINDER_CHANNEL_ID):
        raise MigrationBlocked("meeting_channel_invalid")
    selected = {}
    private = set(rules)
    for sid, entry in series.items():
        binding = selected_binding(entry, mapping)
        did = binding["discord_id"]
        if not did or did not in snapshot:
            raise MigrationBlocked("meeting_binding_missing")
        selected[did] = binding["google_id"]
        # 設定のキーを正本とし、旧版の件名判定は移行漏れの検出だけに使う。
        rule = rules.get(sid)
        if not projected and ("定例会" in json.loads(snapshot[did])["name"]) != (sid in private):
            raise MigrationBlocked("meeting_unclassified_series")
        projection = [rule is None, True, rule.projection_revision if rule else 0]
        if projected and entry.get("projection") != projection:
            raise MigrationBlocked("meeting_settings_mismatch")
        if not rule:
            if notices.get(did, {}).get("channel_id") != env.EVENT_CREATE_CHANNEL_ID:
                raise MigrationBlocked("meeting_original_mismatch")
            continue
        if (rule.binding_pending or rule.withdrawn_id or rule.options != expected
                or any(getattr(rule, key) != value for key, value in binding.items())):
            raise MigrationBlocked("meeting_settings_mismatch")
    if (not private or not private <= series.keys() or f"{len(series)}:{len(private)}" != env.MEETING_MIGRATION_EXPECTED
            or any(did not in selected and ("定例会" in json.loads(value)["name"]
                   or notices.get(did, {}).get("channel_id") == channel) for did, value in snapshot.items())):
        raise MigrationBlocked("meeting_unclassified_series")
    await check_external_titles(env)
    live = await check_discord(env, snapshot)
    # 診断で取得した短期トークンをKVへ保存しない。
    token = await get_google_access_token(env, StateStore(None))
    if not token:
        raise MigrationBlocked("meeting_google_unavailable")
    for sid, entry in series.items():
        gid = entry["selected_id"]
        did = mapping[gid]
        event = await read_google_schedule_event(env, token, gid, sid)
        verify_google(event, sid, entry)
        if not event or (not projected and ("定例会" in event["summary"]) != (sid in private)):
            raise MigrationBlocked("meeting_google_mismatch")
        check_projection(env, event, live[did])
        await _check_original(env, notices.get(did, {}), did, channel if sid in private else env.EVENT_CREATE_CHANNEL_ID)
        await check_notion(state, notion, gid, did, entry["schedule"], private=sid in private)
    _check_window(env, list(live.values()), cache, selected, projected=projected)
    return {"selected": len(series), "private": len(private)}
