"""旧定例会の移行中、選出回と各サービスの現物を読み取り専用で照合する。"""

import json
import re
import time
from datetime import datetime
from hashlib import sha256
from urllib.parse import quote

import google_apply_sync as google
from discord_notion_sync import (
    _discord_api_request, _discord_event_url, _fingerprint,
    _list_discord_scheduled_events, _only_completed_change, _snapshot_schedule,
)
from discord_retry_state import split_snapshot
from event_settings import EventOptions, MeetingDelivery, SeriesRule, selected_binding, settings_scope
from google_auth import GoogleInspection, request_google_inspection
from google_calendar_sync import DELTA_OVERLAP, ended_series_evidence
from google_event_content import google_content_hash
from google_recurring import RECURRING_STATE_KEY, check_ended_changes, prepare_recurring_state
from google_schedule_update import google_schedule, read_google_schedule_event, requested_schedule
from google_webhook_queue import MAX_PENDING, queue_name
from notion_schedule_store import read_schedule_baseline, schedule_confirmed_date, schedule_notice_key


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


def _text_matches(page: dict, column: str, expected: str, kind: str = "rich_text") -> bool:
    # 通常同期の先頭要素だけの取得では、追記された別IDと区別できない。
    prop = page["properties"][column]
    parts = prop.get(kind)
    if prop.get("type", kind) != kind or not isinstance(parts, list) or len(parts) != 1:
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
            or not _text_matches(page, google._prop(env, "NOTION_PROP_GOOGLE_EVENT_ID", "GoogleイベントID"), gid)
            or not _text_matches(page, google._prop(env, "NOTION_PROP_MESSAGE_ID", "メッセージID"), did)):
        raise MigrationBlocked("meeting_notion_mismatch")


async def check_notion(
    state, mapping: dict, gid: str, did: str, schedule: dict, *, private: bool, direct: bool = False, title: str = "",
) -> None:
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
        if title and not _text_matches(page, google._prop(env, "NOTION_PROP_TITLE", "イベント名"), title, "title"):
            raise MigrationBlocked("meeting_notion_mismatch")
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
        env, "GET", f"/channels/{channel}/messages/{quote(message_id, safe='')}", retry_rate_limit=False,
    )
    if (status != 200 or not isinstance(message, dict) or message.get("id") != message_id
            or message.get("channel_id") != channel or message.get("author", {}).get("bot") is not True
            or message["author"].get("id") != env.DISCORD_APPLICATION_ID
            or _discord_event_url(env, did) not in str(message.get("content") or "").splitlines()):
        raise MigrationBlocked("meeting_original_mismatch")


def _first_reminder_window(env, events: list, cache: dict, selected: dict) -> float:
    # 削除後の snapshot から再計算すると、点検時にあった通知窓が消えてしまう。
    start = int(env.MEETING_MIGRATION_START)
    window = int(env.REMINDER_WINDOW_MINUTES) * 60
    if window <= 0:
        raise MigrationBlocked("meeting_reminder_window")
    first = float("inf")
    for event in events:
        did = event["id"]
        if did in cache or (did in selected and f"google:{settings_scope(env)}:{selected[did]}" in cache):
            continue
        scheduled = datetime.fromisoformat(event["scheduled_start_time"].replace("Z", "+00:00"))
        if scheduled.tzinfo is None:
            raise MigrationBlocked("meeting_reminder_window")
        deadline = scheduled.timestamp() - 86400
        if start <= deadline:
            first = min(first, deadline - window)
    return first


def _check_window(env, first_reminder: float, *, projected: bool) -> None:
    now = time.time()
    elapsed = now - int(env.MEETING_MIGRATION_START)
    if elapsed < _MIN_HOLD or (not projected and elapsed > _MAX_HOLD):
        raise MigrationBlocked("meeting_hold_window")
    if first_reminder <= now + _REMINDER_MARGIN:
        raise MigrationBlocked("meeting_reminder_window")


def verify_discord(env, events: list, snapshot: dict) -> dict:
    live = {event["id"]: event for event in events}
    if (len(live) != len(events) or live.keys() != snapshot.keys()
            or any(not did or event.get("guild_id") != env.DISCORD_GUILD_ID
                   or _fingerprint(event) != snapshot[did] for did, event in live.items())):
        raise MigrationBlocked("meeting_discord_mismatch")
    return live


def check_projection(env, event: dict, current: dict) -> None:
    if not google._matches_discord_projection(env, event, current):
        raise MigrationBlocked("meeting_discord_mismatch")


async def _get_discord_event(env, did: str):
    return await _discord_api_request(
        env, "GET", f"/guilds/{env.DISCORD_GUILD_ID}/scheduled-events/{quote(did, safe='')}", retry_rate_limit=False,
    )


async def check_discord_absence(env, did: str) -> None:
    # 一覧・snapshotの欠落だけでは取り下げ済みと判断しない。
    _, status = await _get_discord_event(env, did)
    if status != 404:
        raise MigrationBlocked("meeting_discord_mismatch" if status == 200 else "meeting_discord_unavailable")


async def read_discord_event(env, did: str) -> dict:
    current, status = await _get_discord_event(env, did)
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
    mapping = await state.get_gcal_discord_map()
    rules = await state.get_series_rules()
    private, retired = set(), set()
    for sid, row in series.items():
        gid = row["selected_id"]
        rule = rules.get(sid)
        if rule and not rule.options.discord:
            if (rule.discord_id in live or rule.withdrawn_id in live
                    or (gid and (gid != rule.google_id or mapping.get(gid, "") != rule.discord_id))):
                raise MigrationBlocked("meeting_discord_mismatch")
            continue
        if gid and mapping.get(gid) not in live:
            raise MigrationBlocked("meeting_discord_mismatch")
    for sid, rule in rules.items():
        if not rule.options.discord:
            continue
        retired.update(did for _, did in rule.retired)
        if series.get(sid, {}).get("selected_id") != rule.google_id:
            # 次回がないと設定の紐付けは最終回に残るが、通知対象には戻さない。
            retired.add(rule.discord_id)
            continue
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
        if did in retired or notices.get(did, {}).get("channel_id") == channel:
            # Discordだけ延期済みなら差分がなくても、未完了の旧回が共通リマインダーに回る。
            if not _only_completed_change(snapshot.get(did), event):
                raise MigrationBlocked("meeting_discord_mismatch")
        elif "定例会" in str(event.get("name") or ""):
            raise MigrationBlocked("meeting_unclassified_series")
    return events


async def check_discord(env, snapshot: dict) -> dict:
    # 削除などの承認に使う照合では部分応答を認めず、レート制限もその場で停止する。
    events, error = await _list_discord_scheduled_events(env, strict=True)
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


def _legacy_options(channel: str) -> EventOptions:
    return EventOptions(public=False, creation_channel=channel, reminder_channel=channel)


def _check_raw_delta(
    events: list[dict], previous: dict, current: dict, *, meetings: set[str], cursor: datetime | None,
) -> None:
    seen = set()
    selected = {row["selected_id"] for row in previous.values()} | {row["selected_id"] for row in current.values()}
    for event in events:
        gid = event.get("id")
        updated = google._parse_rfc3339(event.get("updated"))
        if not isinstance(gid, str) or not gid.strip() or gid in seen or not updated or updated.tzinfo is None:
            raise MigrationBlocked("meeting_delta_invalid")
        if event.get("status") == "cancelled":
            # 取消も下のUID・系列差分の照合に含める。今回進む予定のカーソルは根拠にしない。
            sid = event.get("recurringEventId")
            if (not isinstance(sid, str) or sid not in meetings or sid not in previous
                    or "recurrence" in event or gid in previous or gid in selected
                    or not previous[sid]["selected_id"] or not previous[sid].get("change_hash")
                    or google._google_origin_discord_event_id(event)
                    or cursor is None or cursor.tzinfo is None or not cursor - DELTA_OVERLAP <= updated <= cursor):
                raise MigrationBlocked("meeting_delta_invalid")
        elif event.get("status") != "confirmed":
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
            # 再選出時に親・例外回をまとめて再計算した指紋。外部への反映完了は示さない。
            raise MigrationBlocked("meeting_delta_changed")


def check_origin(event: dict, series: dict, rules: dict[str, SeriesRule]) -> None:
    # 単発化・系列分割で件名やIDが変わっても、旧対応と矛盾する予定を通常扱いしない。
    sid = event.get("recurringEventId")
    origin = google._google_origin_discord_event_id(event)
    for configured_sid, rule in rules.items():
        uid = series[configured_sid]["ical_uid"]
        if sid == configured_sid:
            if origin or (event.get("status") != "cancelled" and event.get("iCalUID") != uid):
                raise MigrationBlocked("meeting_google_mismatch")
            if not rule.options.discord and not rule.setup_pending and event.get("status") != "cancelled":
                _check_ordinary(event)
        elif (event["id"] in (configured_sid, rule.google_id) or origin in (rule.discord_id, rule.withdrawn_id)
              or event.get("iCalUID") == uid
              or any(event["id"] == gid or origin == did for gid, did in rule.retired)):
            raise MigrationBlocked("meeting_selection_changed")
    if sid not in rules and "定例会" in str(event.get("summary") or ""):
        raise MigrationBlocked("meeting_unclassified_series")


async def check_batch(
    state, result: dict, ended: dict[str, tuple[str, str]], *, waiting: dict[str, SeriesRule] | None = None,
) -> list[dict]:
    """再選出前の差分を照合し、引き継ぐ選出回だけを返す。"""
    previous = (await state.get_json(RECURRING_STATE_KEY))["series"]
    current = (result.get("recurring_state") or {}).get("series", {})
    if not result.get("ok") or not result.get("next_updated_min") or current.keys() != previous.keys():
        raise MigrationBlocked("meeting_selection_changed")
    rules = await state.get_series_rules()
    # 削除を伴う初期化や設定待ちには、旧定例会の引き継ぎ用の例外を適用しない。
    meetings: set[str] = set()
    cursor = None
    if waiting is None and any(event.get("status") == "cancelled" for event in result["raw_items"]):
        expected = _legacy_options(state.env.REGULAR_MEETING_CHANNEL_ID)
        meetings = {sid for sid, rule in rules.items() if not rule.setup_pending and rule.options == expected}
        cursor = google._parse_rfc3339(await state.get_sync_updated_min())
    _check_raw_delta(result["raw_items"], previous, current, meetings=meetings, cursor=cursor)
    for sid, (proof, title) in ended.items():
        entry = current[sid]
        if (entry["selected_id"] or entry["ical_uid"] != previous[sid]["ical_uid"]
                or entry.get("projection") != [True, True, 0]):
            raise MigrationBlocked("meeting_selection_changed")
        # 初回と保存中断からの復旧で、同じ台帳を構築する。過去の対応表は変更しない。
        entry.update(ended_proof=proof, title=title)
    check_ended_changes(current, result["raw_items"])
    scope = google._applied_scope(
        state.env, recurring=True, track_notion_schedule=google._env_bool(state.env, "NOTION_SCHEDULE_REQUESTS_ENABLED", False),
    )
    applied = google._read_applied(await state.get_json("sync:google_applied"), scope)
    idle = set()
    for sid, rule in rules.items():
        if not rule.setup_pending:
            continue
        entry = current[sid]
        if (entry["selected_id"] or entry["ical_uid"] != previous[sid]["ical_uid"]
                or entry.get("projection") != [False, False, rule.projection_revision]):
            raise MigrationBlocked("meeting_selection_changed")
        idle.add(sid)
    for sid, rule in (waiting or {}).items():
        entry = current[sid]
        if entry["selected_id"] != rule.google_id or entry["ical_uid"] != previous[sid]["ical_uid"]:
            raise MigrationBlocked("meeting_selection_changed")
        if not rule.google_id:
            idle.add(sid)
        # 点検は既存の設定を使って再選出したため、保存計画にだけ停止版を反映する。
        entry["projection"] = [False, False, rule.projection_revision]
        rules[sid] = rule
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
    active = previous.keys() - ended.keys() - idle
    if len(selected) != len(active) or {event["recurringEventId"] for event in selected} != active:
        raise MigrationBlocked("meeting_selection_changed")
    return selected


async def deferred_parent_proof(state, inspection: GoogleInspection, sid: str) -> str:
    """終了は推定せず、保留を指定された親の同一性と版だけを固定する。"""
    registry = await state.get_json(RECURRING_STATE_KEY)
    row = registry["series"][sid]
    response = await inspection.fetch(f"{inspection.events_url}/{quote(sid, safe='')}", {
        "method": "GET", "headers": {"Authorization": f"Bearer {inspection.token}", "Accept": "application/json"},
    })
    if int(response.status) != 200:
        raise MigrationBlocked("meeting_google_unavailable")
    parent = json.loads(await response.text())
    title = parent.get("summary")
    recurrence = parent.get("recurrence")
    private = parent.get("extendedProperties", {}).get("private", {})
    if (parent.get("id") != sid or parent.get("iCalUID") != row["ical_uid"] or parent.get("status") != "confirmed"
            or "recurringEventId" in parent or "originalStartTime" in parent or parent.get("eventType", "default") != "default"
            or not isinstance(title, str) or "定例会" not in title
            or not isinstance(parent.get("etag"), str) or not parent["etag"].strip()
            or not isinstance(recurrence, list) or not all(isinstance(line, str) and line.strip() for line in recurrence)
            or not any(line.startswith("RRULE:") and line[6:].strip() for line in recurrence)
            or not isinstance(private, dict) or "ie_origin" in private or "ie_discord_event_id" in private):
        raise MigrationBlocked("meeting_google_mismatch")
    return digest(parent)


def _ended_candidates(env, series: dict, rules: dict, projected: bool) -> list[str]:
    """未選出は原則停止。通常系列と個別確認した集合だけを現物照合へ進める。"""
    candidates = []
    for sid, row in series.items():
        if sid in rules and rules[sid].setup_pending:
            if (row["selected_id"] or row["content_hash"] or row.get("schedule", {}) is not None or "ended_proof" in row
                    or not sid.strip() or not row["ical_uid"].strip() or ("projection" in row) != projected
                    or (projected and row["projection"] != [False, False, rules[sid].projection_revision])
                    or len({entry["ical_uid"] for entry in series.values()}) != len(series)
                    or any(entry["selected_id"] == sid for entry in series.values())):
                raise MigrationBlocked("meeting_unclassified_series")
            continue
        if ("projection" in row) != projected or ("ended_proof" in row) != (projected and not row["selected_id"]):
            raise MigrationBlocked("meeting_unclassified_series")
        if row["selected_id"]:
            continue
        if (sid in rules or row.get("schedule", {}) is not None or row["content_hash"]
                or "定例会" in str(row.get("title") or "") or not row["ical_uid"].strip()
                or (projected and row["projection"] != [True, True, 0])):
            raise MigrationBlocked("meeting_unclassified_series")
        candidates.append(sid)
    review = getattr(env, "MEETING_MIGRATION_ENDED", None)
    if candidates:
        identities = [[sid, series[sid]["ical_uid"]] for sid in sorted(candidates)]
        if (len({row["ical_uid"] for row in series.values()}) != len(series)
                or review != digest([settings_scope(env), identities])):
            raise MigrationBlocked("meeting_unclassified_series")
    elif isinstance(review, str):
        raise MigrationBlocked("meeting_unclassified_series")
    return candidates


def _check_ordinary(event: dict) -> None:
    title = event.get("summary")
    private = event.get("extendedProperties", {}).get("private", {})
    if (event.get("status") != "confirmed" or not isinstance(title, str) or not title.strip() or "定例会" in title
            or event.get("visibility", "default") not in ("default", "public")
            or event.get("eventType", "default") != "default" or event.get("endTimeUnspecified", False) is not False
            or not isinstance(private, dict) or "ie_origin" in private or "ie_discord_event_id" in private):
        raise MigrationBlocked("meeting_google_mismatch")


def _stopped_id(rule: SeriesRule, entry: dict, snapshot: dict, *, projected: bool) -> str:
    if (rule.options != EventOptions(discord=False) or rule.retired or not rule.projection_revision
            or (rule.withdrawn_id and (not projected or rule.discord_id))):
        raise MigrationBlocked("meeting_settings_mismatch")
    if "定例会" in str(entry.get("title") or ""):
        raise MigrationBlocked("meeting_unclassified_series")
    # 404では応答からIDを照合できない。検索用のGoogle IDや形式不正な値は事前に拒否する。
    did = rule.discord_id or rule.withdrawn_id
    if not re.fullmatch(r"[1-9][0-9]{0,19}", did) or did == rule.google_id or did in snapshot:
        raise MigrationBlocked("meeting_discord_mismatch")
    return did


def _plan_waiting(env, series: dict, rules: dict, mapping: dict, snapshot: dict, notices: dict, cache: dict) -> dict[str, SeriesRule]:
    """未選出は終了とみなさず保留する。選出回の削除はこの後で現物を照合する。"""
    if (len({row["ical_uid"] for row in series.values()}) != len(series)
            or any(rule.options.discord or not rule.options.public for rule in rules.values())):
        raise MigrationBlocked("meeting_settings_mismatch")
    waiting = {}
    for sid, row in series.items():
        if "projection" in row or "ended_proof" in row or not row["ical_uid"].strip():
            raise MigrationBlocked("meeting_unclassified_series")
        gid = row["selected_id"]
        did = mapping.get(gid, "")
        delivery = MeetingDelivery(uid_hash=digest(row["ical_uid"]))
        if gid:
            if did not in snapshot or "定例会" not in json.loads(snapshot[did])["name"]:
                continue
            notice = notices.get(did, {})
            if (not re.fullmatch(r"[1-9][0-9]{0,19}", did) or did == gid
                    or notice.get("channel_id") != env.REGULAR_MEETING_CHANNEL_ID):
                raise MigrationBlocked("meeting_original_mismatch")
            delivery = MeetingDelivery(
                uid_hash=delivery.uid_hash, reset_message=notice["message_id"],
                original=digest([notice["channel_id"], notice["message_id"]]),
                schedule=digest(_snapshot_schedule(snapshot[did])),
                reminder_started=did in cache or f"google:{settings_scope(env)}:{gid}" in cache,
            )
        elif row.get("schedule", {}) is not None or row["content_hash"]:
            raise MigrationBlocked("meeting_unclassified_series")
        if sid in rules:
            raise MigrationBlocked("meeting_settings_mismatch")
        waiting[sid] = SeriesRule(
            options=EventOptions(public=False, discord=False, creation=False, reminder=False),
            revision=1, projection_revision=1, notice_revision=1, setup_pending=True, meeting=delivery,
            google_id=gid, withdrawn_id=did, retired=((gid, did),) if did else (),
            all_day=bool((row.get("schedule") or {}).get("start", {}).get("date")),
        )
    return waiting


def check_reset_target(env, event: dict, fingerprint: str) -> None:
    """旧Botが作った開催前の単一イベントに限る。Discordのネイティブ系列は削除しない。"""
    start = google._parse_rfc3339(event.get("scheduled_start_time"))
    if (not start or start.tzinfo is None or start.timestamp() <= time.time()
            or event.get("creator_id") != env.DISCORD_APPLICATION_ID or event.get("entity_type") != 3
            or event.get("recurrence_rule") is not None or event.get("status") != 1
            or _fingerprint(event) != fingerprint):
        raise MigrationBlocked("meeting_discord_mismatch")


async def inspect_legacy(
    state, *, projected: bool = False, waiting: dict[str, SeriesRule] | None = None,
) -> tuple[dict, dict[str, tuple[str, str]], float, GoogleInspection]:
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
    missing: dict[str, str] = {}
    selections: dict[str, tuple[str, str, str]] = {}
    snapshot, pending = split_snapshot(
        await state.get_discord_snapshot(), creation_notices=notices, missing=missing, selections=selections,
    )
    if (missing or pending or any(entry.get("apply_pending") for entry in series.values())
            or await state.get_json("sync:discord_notion_queue") != [] or await state.get_json("sync:google_apply_queue") != []):
        raise MigrationBlocked("meeting_sync_pending")
    rules = await state.get_series_rules()
    candidates = _ended_candidates(env, series, rules, projected) if waiting is None else []
    mapping = await state.get_gcal_discord_map()
    # 旧形式には選出記録がない。記録があれば、指紋から分離した後も矛盾を見逃さない。
    for did, (scope, sid, gid) in selections.items():
        if (scope != settings_scope(env) or series.get(sid, {}).get("selected_id") != gid
                or mapping.get(gid) != did):
            raise MigrationBlocked("meeting_selection_changed")
    notion = await state.get_gcal_notion_map()
    for page in notion["internal"].values():
        # 単発予定の日時変更には、queueやsnapshotとは別の通知引継ぎがある。
        if await state.get_text(schedule_notice_key(page)) not in (None, "null"):
            raise MigrationBlocked("meeting_sync_pending")
    cache = await state.get_json("reminder_cache", {})
    channel = env.REGULAR_MEETING_CHANNEL_ID
    expected = _legacy_options(channel)
    if not channel or channel in (env.EVENT_CREATE_CHANNEL_ID, env.REMINDER_CHANNEL_ID):
        raise MigrationBlocked("meeting_channel_invalid")
    selected = {}
    deferred = {sid for sid, rule in rules.items() if rule.setup_pending}
    if deferred & mapping.keys():
        raise MigrationBlocked("meeting_discord_mismatch")
    private = {sid for sid, rule in rules.items() if not rule.options.public} - deferred
    if waiting is not None:
        waiting.update(_plan_waiting(env, series, rules, mapping, snapshot, notices, cache))
        private.update(sid for sid, rule in waiting.items() if rule.google_id)
    stopped = {sid for sid, rule in rules.items() if not rule.options.discord} - deferred
    if not rules.keys() <= series.keys():
        raise MigrationBlocked("meeting_unclassified_series")
    for sid, entry in series.items():
        if sid in candidates or sid in deferred or (waiting is not None and not entry["selected_id"]):
            continue
        binding = selected_binding(entry, mapping)
        did = binding["discord_id"]
        rule = rules.get(sid)
        if rule and (rule.binding_pending or rule.meeting or any(getattr(rule, key) != value for key, value in binding.items())):
            raise MigrationBlocked("meeting_settings_mismatch")
        projection = [sid not in private, sid not in stopped, rule.projection_revision if rule else 0]
        if projected and entry.get("projection") != projection:
            raise MigrationBlocked("meeting_settings_mismatch")
        if rule and sid in stopped:
            did = _stopped_id(rule, entry, snapshot, projected=projected)
            if did in selected:
                raise MigrationBlocked("meeting_discord_mismatch")
            selected[did] = binding["google_id"]
            continue
        if not did or did not in snapshot:
            raise MigrationBlocked("meeting_binding_missing")
        selected[did] = binding["google_id"]
        # 設定のキーを正本とし、旧版の件名判定は移行漏れの検出だけに使う。
        if not projected and ("定例会" in json.loads(snapshot[did])["name"]) != (sid in private):
            raise MigrationBlocked("meeting_unclassified_series")
        if rule and (rule.withdrawn_id or rule.options != expected):
            raise MigrationBlocked("meeting_settings_mismatch")
        if sid not in private and notices.get(did, {}).get("channel_id") != env.EVENT_CREATE_CHANNEL_ID:
            raise MigrationBlocked("meeting_original_mismatch")
    if (not private or f"{len(series)}:{len(private)}" != env.MEETING_MIGRATION_EXPECTED
            or any(did not in selected and ("定例会" in json.loads(value)["name"]
                   or notices.get(did, {}).get("channel_id") == channel) for did, value in snapshot.items())):
        raise MigrationBlocked("meeting_unclassified_series")
    await check_external_titles(env)
    live = await check_discord(env, snapshot)
    inspection = await request_google_inspection(env)
    if inspection is None:
        raise MigrationBlocked("meeting_google_unavailable")
    ended = {}
    for sid in candidates:
        entry = series[sid]
        proof, title, occurrences = await ended_series_evidence(calendar, inspection, sid, entry["ical_uid"])
        if ((projected and entry["ended_proof"] != proof)
                or any(mapping.get(gid) in live or gid in selected.values() for gid in occurrences | {sid})):
            raise MigrationBlocked("meeting_end_changed")
        ended[sid] = (proof, title)
    for sid, entry in series.items():
        if sid in ended or sid in deferred or (waiting is not None and not entry["selected_id"]):
            continue
        gid = entry["selected_id"]
        event = await read_google_schedule_event(env, inspection.token, gid, sid, fetch_impl=inspection.fetch)
        verify_google(event, sid, entry)
        if not event or (not projected and ("定例会" in event["summary"]) != (sid in private)):
            raise MigrationBlocked("meeting_google_mismatch")
        if sid in stopped:
            _check_ordinary(event)
            rule = rules[sid]
            await check_discord_absence(env, rule.discord_id or rule.withdrawn_id)
            await check_notion(state, notion, gid, rule.discord_id or gid, entry["schedule"], private=False, title=event["summary"])
            continue
        did = mapping[gid]
        check_projection(env, event, live[did])
        await _check_original(env, notices.get(did, {}), did, channel if sid in private else env.EVENT_CREATE_CHANNEL_ID)
        deleting = waiting is not None and sid in private
        if deleting:
            check_reset_target(env, live[did], snapshot[did])
            check_reset_target(env, await read_discord_event(env, did), snapshot[did])
        await check_notion(state, notion, gid, did, entry["schedule"], private=sid in private,
                           title=event["summary"] if deleting else "")
    first_reminder = _first_reminder_window(env, list(live.values()), cache, selected)
    _check_window(env, first_reminder, projected=projected)
    counts = {"selected": len(selected), "private": len(private), "ended": len(ended), "discord_off": len(stopped)}
    return counts, ended, first_reminder, inspection
