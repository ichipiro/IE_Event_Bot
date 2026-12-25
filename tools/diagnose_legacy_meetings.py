"""旧版で観測した欠落回 A と未選出系列 B の現物を匿名で診断する。移行の可否は決めない。"""

import asyncio
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from types import ModuleType, SimpleNamespace

from tools import legacy_meeting_reader as source
from tools.legacy_meeting_reader import ReadFailure, Reader


_USAGE = """使い方: python -m tools.diagnose_legacy_meetings --read-kv [--google] [--discord] [--notion]
--read-kv は本番 KV を参照する。別途承認後、照合するサービスだけを明示する。
認証値や ID は引数に指定しない。結果は要確認であり、終了認定・移行許可ではない。"""
_MAX_HISTORY_PAGES = 4
_STATUSES = {1: "scheduled", 2: "active", 3: "completed", 4: "cancelled"}
_INVALID = (AttributeError, KeyError, TypeError, ValueError, OverflowError)


def _install_offline_runtime() -> None:
    """純粋な照合関数だけを使い、Worker の通常の通信・認証・同期経路を開かない。"""
    async def blocked(*args, **kwargs):
        raise ReadFailure("request_denied")

    sys.path.insert(0, str(source.ROOT / "workers/src"))
    runtime = ModuleType("workers")
    setattr(runtime, "fetch", blocked)
    setattr(runtime, "Response", object)
    sys.modules["workers"] = runtime


@dataclass(repr=False)
class Targets:
    sid_a: str
    sid_b: str
    series: dict
    mapping: dict
    pages: dict

    @property
    def gid(self) -> str:
        return self.series[self.sid_a]["selected_id"]

    @property
    def did(self) -> str:
        return self.mapping[self.gid]


def _targets(env: SimpleNamespace, kv: dict) -> Targets:
    from discord_retry_state import split_snapshot
    from event_settings import selected_binding
    from google_recurring import prepare_recurring_state
    from google_schedule_update import google_schedule

    registry, bootstrap = prepare_recurring_state(env.GOOGLE_CALENDAR_ID, kv["sync:google_recurring"])
    series = registry["series"]
    mapping, pages = kv["map:gcal_discord"], kv["map:gcal_notion"]
    notices, missing, selections = {}, {}, {}
    snapshot, pending = split_snapshot(
        kv["discord:snapshot"], creation_notices=notices, missing=missing, selections=selections,
    )
    # 現行の台帳から対象を広げない。前回観測した 3 系列の構成が変わったら選び直さず停止。
    if (bootstrap or len(series) != 3 or len({row["ical_uid"] for row in series.values()}) != len(series)
            or len(snapshot) != 1 or pending or missing or selections
            or kv["sync:google_apply_queue"] != [] or kv["sync:discord_notion_queue"] != []
            or not isinstance(mapping, dict) or any(not re.fullmatch(source.SNOWFLAKE, v) for v in mapping.values())):
        raise ValueError("registry")
    gaps, unselected, selected = [], [], set()
    for sid, row in series.items():
        if (not re.fullmatch(source.GOOGLE_ID, sid) or not row["ical_uid"].strip() or row.get("apply_pending")
                or "projection" in row or "ended_proof" in row):
            raise ValueError("series")
        gid = row["selected_id"]
        if not gid:
            if row.get("schedule", {}) is not None or row["content_hash"] or "定例会" in str(row.get("title", "")):
                raise ValueError("unselected")
            unselected.append(sid)
            continue
        did = selected_binding(row, mapping)["discord_id"]
        if (not did or not re.fullmatch(source.GOOGLE_ID, gid) or gid in selected or gid in series
                or not re.fullmatch(r"[a-f0-9]{64}", row["content_hash"])
                or google_schedule(row["schedule"]) != row["schedule"]):
            raise ValueError("selection")
        selected.add(gid)
        if did not in snapshot:
            gaps.append(sid)
        elif (notices.get(did, {}).get("channel_id") != env.REGULAR_MEETING_CHANNEL_ID
              or not re.fullmatch(source.SNOWFLAKE, notices[did]["message_id"])
              or not pages["internal"].get(gid) or gid in pages["external"]):
            raise ValueError("dedicated_selection")
    if len(gaps) != 1 or len(unselected) != 1:
        raise ValueError("ambiguous")
    targets = Targets(gaps[0], unselected[0], series, mapping, pages)
    # 別の回やもう一方の DB と共用されたページは、個別取得の前に拒否する。
    all_pages = [value.replace("-", "").lower() for kind in ("internal", "external") for value in pages[kind].values()]
    for kind in ("internal", "external"):
        page = pages[kind][targets.gid].replace("-", "").lower()
        if not re.fullmatch(r"[a-f0-9]{32}", page) or all_pages.count(page) != 1:
            raise ValueError("page")
    return targets


def _google_a(api: Reader, targets: Targets) -> tuple[str, dict | None]:
    from meeting_migration_check import MigrationBlocked, verify_google

    try:
        event = api.google_event(targets.gid)
        row = targets.series[targets.sid_a]
        if event.get("status") == "cancelled":
            # 取消の墓標には識別情報が揃わない場合がある。
            if (event.get("id") == targets.gid and event.get("recurringEventId") == targets.sid_a
                    and event.get("iCalUID") == row["ical_uid"]):
                return "cancelled", None
            return "unverified", None
        verify_google(event, targets.sid_a, row)
        return "match", event
    except ReadFailure as exc:
        return str(exc), None
    except MigrationBlocked:
        return "mismatch", None
    except _INVALID:
        return "unverified", None


@dataclass(repr=False)
class _GoogleResponse:
    data: dict
    status = 200

    async def text(self) -> str:
        return json.dumps(self.data)


async def _series_b(api: Reader, targets: Targets, live: dict | None) -> dict:
    from google_recurring import RecurringError
    from google_recurring_end import _instant, read_series_end

    sid = targets.sid_b
    uid = targets.series[sid]["ical_uid"]
    now = datetime.now(timezone.utc)
    stage = "parent"
    result = {"discord_links": "unverified", "parent_status": "unverified", "pages_read": 0}

    async def fetch(url, options):
        nonlocal stage
        stage = "instances" if "/instances?" in url else "parent"
        data = api.google_evidence(sid, url, options)
        # 途中で照合が止まった場合も、同一系列で実際に見た事実だけを残す。
        if stage == "parent":
            if (data.get("id") == sid and data.get("iCalUID") == uid and "recurringEventId" not in data
                    and data.get("status") in ("confirmed", "tentative", "cancelled")):
                result["parent_status"] = data["status"]
        elif isinstance(data.get("items"), list):
            result["pages_read"] += 1
            for event in data["items"]:
                if event.get("recurringEventId") != sid or event.get("iCalUID") != uid:
                    continue
                if event.get("status") == "cancelled":
                    result["cancelled_seen"] = True
                elif event.get("status") == "confirmed" and _instant(event["end"]) > now:
                    result["not_ended_seen"] = True
        return _GoogleResponse(data)

    try:
        # 認証は専用アダプターだけで付与。確認値・件名・個別 ID は結果に含めない。
        _, _, occurrences = await read_series_end(
            api.env.GOOGLE_CALENDAR_ID, "", sid, uid, now=now, fetch_impl=fetch,
        )
    except ReadFailure as exc:
        return {**result, "google": str(exc), "stage": stage}
    except (RecurringError, *_INVALID):
        return {**result, "google": f"{stage}_unconfirmed"}
    ids = occurrences | {sid}
    if any(row["selected_id"] in ids for row in targets.series.values()):
        return {**result, "google": "selection_conflict"}
    if live is not None:
        linked = {targets.mapping[gid] for gid in ids if gid in targets.mapping}
        result["discord_links"] = "no_mapping"
        if linked:
            result["discord_links"] = "listed" if linked.intersection(live) else "not_listed"
    return {**result, "google": "evidence_matched", "occurrences": len(occurrences)}


def _discord_event(api: Reader, event: dict) -> str:
    if (not re.fullmatch(source.SNOWFLAKE, event["id"]) or event["guild_id"] != api.env.DISCORD_GUILD_ID
            or type(event["status"]) is not int or event["status"] not in _STATUSES):
        raise ValueError("event")
    return event["id"]


def _comparable(event: dict) -> bool:
    from google_apply_sync import _parse_rfc3339

    start = _parse_rfc3339(event.get("scheduled_start_time"))
    end = _parse_rfc3339(event.get("scheduled_end_time"))
    location = (event.get("entity_metadata") or {}).get("location")
    return bool(start and end and start.tzinfo and end.tzinfo and start < end
                and isinstance(event.get("name"), str) and event["name"].strip()
                and isinstance(location, str) and location.strip())


def _discord(api: Reader, did: str, google: dict | None) -> tuple[dict, dict | None]:
    from discord_notion_sync import _fingerprint
    from google_apply_sync import _matches_discord_projection

    result = dict.fromkeys(("discord_list", "discord_detail", "discord_comparison", "projection"), "unverified")
    live = None
    try:
        events = api.discord_list()
        index = {_discord_event(api, item): item for item in events}
        if isinstance(events, list) and len(index) == len(events):
            live = index
            result["discord_list"] = "listed" if did in live else "not_listed"
    except ReadFailure as exc:
        result["discord_list"] = str(exc)
    except _INVALID:
        result["discord_list"] = "unverified"
    try:
        event = api.discord_detail(did)
        if _discord_event(api, event) != did:
            return result, live
        result["discord_detail"] = _STATUSES[event["status"]]
        if not _comparable(event):
            return result, live
        if live is not None and did in live and _comparable(live[did]):
            result["discord_comparison"] = "match" if _fingerprint(live[did]) == _fingerprint(event) else "mismatch"
        if google is not None:
            result["projection"] = "match" if _matches_discord_projection(api.env, google, event) else "mismatch"
    except ReadFailure as exc:
        result["discord_detail"] = str(exc)
    except _INVALID:
        result["discord_detail"] = "unverified"
    return result, live


def _creation(api: Reader, kind: str, did: str) -> dict:
    from discord_notion_sync import _discord_event_url

    link = _discord_event_url(api.env, did)
    before, count, hidden = "", 0, False
    try:
        for _ in range(_MAX_HISTORY_PAGES):
            messages = api.history(kind, before)
            if not isinstance(messages, list) or len(messages) > source.HISTORY_SIZE:
                raise ValueError("history")
            for message in messages:
                mid = message["id"]
                if (message["channel_id"] != api.channels[kind] or not re.fullmatch(source.SNOWFLAKE, mid)
                        or (before and int(mid) >= int(before))):
                    raise ValueError("history")
                before = mid
                author = message["author"]
                if (author["id"] != api.env.DISCORD_APPLICATION_ID or author.get("bot") is not True
                        or message.get("webhook_id") or message.get("type") != 0 or message.get("message_reference")):
                    continue
                content = message.get("content")
                if not isinstance(content, str) or not content.strip():
                    hidden = True
                    continue
                lines = content.splitlines()
                if re.fullmatch(r"<@&[0-9]+>", lines[0]):
                    lines = lines[1:]
                if len(lines) >= 2 and lines[0] == "📢 新しいイベントが作成されました" and lines[-1] == link:
                    count += 1
            if len(messages) < source.HISTORY_SIZE:
                if not before:
                    return {"scan": "empty_or_denied"}
                return {"scan": "content_unavailable" if hidden else "read", "candidates": count}
        return {"scan": "limited", "candidates": count}
    except ReadFailure as exc:
        return {"scan": str(exc)}
    except _INVALID:
        return {"scan": "unverified"}


def _page_status(api: Reader, targets: Targets, kind: str, page: dict) -> str:
    from google_apply_sync import _page_in_database
    from google_schedule_update import requested_schedule
    from meeting_migration_check import MigrationBlocked, _canonical, _check_page
    from notion_schedule_store import NotionScheduleError, schedule_confirmed_date

    try:
        if page["object"] != "page" or type(page["archived"]) is not bool or type(page.get("in_trash", False)) is not bool:
            return "unverified"
        if page["archived"] or page.get("in_trash"):
            if (_canonical(page["id"]) != _canonical(targets.pages[kind][targets.gid])
                    or not _page_in_database(page, api.databases[kind])):
                return "mismatch"
            return "archived"
        _check_page(api.env, page, api.databases[kind], targets.pages[kind], targets.gid, targets.did)
        schedule = requested_schedule(schedule_confirmed_date(api.env, page), end_exclusive=True)
        return "match" if schedule == targets.series[targets.sid_a]["schedule"] else "mismatch"
    except (MigrationBlocked, NotionScheduleError, *_INVALID):
        return "mismatch"


def _notion(api: Reader, targets: Targets, kind: str) -> dict:
    result = {"page": "unverified", "query": "unverified", "public_url": "unverified"}
    try:
        page = api.page(targets.pages[kind][targets.gid])
        result["page"] = _page_status(api, targets, kind, page)
        if result["page"] == "match" and "public_url" in page:
            result["public_url"] = "present" if page["public_url"] else "not_reported"
    except ReadFailure as exc:
        result["page"] = str(exc)
    try:
        data = api.related(kind, targets.gid, targets.did)
        rows = data["results"]
        if not isinstance(rows, list):
            return result
        if data.get("has_more") is not False or data.get("next_cursor") is not None or len(rows) > 1:
            result["query"] = "ambiguous"
        else:
            result["query"] = _page_status(api, targets, kind, rows[0]) if rows else "no_match"
    except ReadFailure as exc:
        result["query"] = str(exc)
    except _INVALID:
        result["query"] = "unverified"
    return result


async def _inspect(api: Reader, targets: Targets) -> dict:
    status, event = _google_a(api, targets)
    discord, live = _discord(api, targets.did, event)
    a = {"google": status, **discord,
         "creation": {kind: _creation(api, kind, targets.did) for kind in api.channels},
         "notion": {kind: _notion(api, targets, kind) for kind in api.databases}}
    return {"decision": "manual_review_required", "A": a, "B": await _series_b(api, targets, live)}


def main(argv: list[str] | None = None) -> int:
    # 引数エラーにも入力を再掲しない。サービスごとに明示した場合だけ認証値を使う。
    args = set(sys.argv[1:] if argv is None else argv)
    if args == {"--help"}:
        print(_USAGE)
        return 0
    if "--read-kv" not in args or args - {"--read-kv", "--google", "--discord", "--notion"}:
        print(_USAGE, file=sys.stderr)
        return 2
    stage = "config_unavailable"
    try:
        env = source.load_scope()
        stage = "ledger_unavailable"
        kv = source.read_ledger()
        stage = "legacy_scope_mismatch"
        targets = _targets(env, kv)
        stage = "diagnostic_failed"
        services = {arg[2:] for arg in args - {"--read-kv"}}
        result = asyncio.run(_inspect(Reader(env, services), targets))
        stage = "ledger_unavailable"
        if kv != source.read_ledger():
            print(json.dumps({"error": "ledger_changed"}))
            return 1
    except (Exception, KeyboardInterrupt):
        # 下位例外には通信先・コマンド・非公開データが含まれ得る。
        print(json.dumps({"error": stage}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    _install_offline_runtime()
    raise SystemExit(main())
