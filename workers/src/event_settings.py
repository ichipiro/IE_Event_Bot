"""繰り返し予定の公開・通知設定。名前ではなくCalendar・Guild・シリーズIDで識別する。"""

import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace


class SettingsError(RuntimeError):
    """公開可否を確認できないときは既定の公開設定へ戻さない。"""


def settings_enabled(env) -> bool:
    return str(getattr(env, "EVENT_SETTINGS_ENABLED", "")).strip().lower() in ("1", "true", "yes", "on")


def settings_scope(env) -> str:
    calendar = str(getattr(env, "GOOGLE_CALENDAR_ID", "") or "").strip()
    guild = str(getattr(env, "DISCORD_GUILD_ID", "") or "").strip()
    if not calendar or not guild:
        raise SettingsError("event_settings_scope_missing")
    return hashlib.sha256(json.dumps([calendar, guild]).encode()).hexdigest()


@dataclass(frozen=True)
class EventOptions:
    public: bool = True
    discord: bool = True
    creation: bool = True
    reminder: bool = True
    same_day: bool = False
    hour: int = 9
    creation_channel: str = ""
    reminder_channel: str = ""

    def __post_init__(self):
        if (not all(type(value) is bool for value in (
                self.public, self.discord, self.creation, self.reminder, self.same_day))
                or type(self.hour) is not int or not 0 <= self.hour <= 23
                or not all(isinstance(value, str) and (not value or re.fullmatch(r"[1-9][0-9]{0,19}", value))
                           for value in (self.creation_channel, self.reminder_channel))):
            raise SettingsError("event_settings_invalid")


@dataclass(frozen=True)
class MeetingDelivery:
    """移行完了時に照合した元投稿と日程の指紋。空の指紋は次回の初回掲載待ち。"""
    uid_hash: str
    original: str = ""
    schedule: str = ""
    posting: str = ""
    reminder_started: bool = False
    registering: str = ""
    # 初期化で予定IDだけを取り替える回。指紋と宛先が一致したときだけ返信先を復元する。
    reset_message: str = ""

    def __post_init__(self):
        if (not self.uid_hash or not all(isinstance(value, str) and (not value or re.fullmatch(r"[0-9a-f]{64}", value))
                    for value in (self.uid_hash, self.original, self.schedule, self.registering))
                or bool(self.original) != bool(self.schedule)
                or not isinstance(self.reset_message, str) or (self.reset_message and not self.original)
                or not isinstance(self.posting, str) or (self.posting and not re.fullmatch(r"[0-9a-f]{32}", self.posting))
                or type(self.reminder_started) is not bool):
            raise SettingsError("meeting_delivery_invalid")

    @staticmethod
    def fingerprint(value) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class SeriesRule:
    options: EventOptions = EventOptions()
    revision: int = 0
    notice_revision: int = 0
    projection_revision: int = 0
    # KVの反映待ちでも送信先と意図的な削除を判別する。
    google_id: str = ""
    discord_id: str = ""
    all_day: bool = False
    withdrawn_id: str = ""
    binding_pending: bool = False
    meeting: MeetingDelivery | None = None
    # 移行中の切替も含め、旧回のGoogle IDとDiscord IDを対で保持する。
    retired: tuple[tuple[str, str], ...] = ()
    setup_pending: bool = False

    @classmethod
    def deferred(cls, uid_hash: str) -> "SeriesRule":
        return cls(options=EventOptions(public=False, discord=False, creation=False, reminder=False),
                   revision=1, projection_revision=1, notice_revision=1, setup_pending=True,
                   meeting=MeetingDelivery(uid_hash=uid_hash))

    def bind(self, google_id: str, discord_id: str, all_day: bool, *, migrating: bool) -> "SeriesRule":
        if self.setup_pending:
            raise SettingsError("meeting_setup_pending")
        updated = replace(self, google_id=google_id, discord_id=discord_id, all_day=all_day, binding_pending=False)
        if migrating and not self.options.discord:
            # 照合済みの公開系列。旧IDは逆同期を防ぐために残し、非公開の旧回には含めない。
            if discord_id or self.options != EventOptions(discord=False) or self.meeting or self.retired:
                raise SettingsError("meeting_settings_mismatch")
            return replace(updated, withdrawn_id=self.discord_id or self.withdrawn_id)
        if (migrating or self.meeting) and (google_id, discord_id) != (self.google_id, self.discord_id):
            if self.discord_id and self.discord_id != discord_id:
                updated = replace(updated, retired=(*self.retired, (self.google_id, self.discord_id)))
            if any(did == discord_id for _, did in updated.retired):
                raise SettingsError("meeting_delivery_invalid")
            if self.meeting and self.meeting.reset_message and self.google_id == google_id:
                updated = replace(updated, meeting=replace(self.meeting, registering=""))
            elif self.meeting:
                updated = replace(updated, meeting=MeetingDelivery(
                    uid_hash=self.meeting.uid_hash,
                    reminder_started=self.google_id == google_id and self.meeting.reminder_started,
                ))
        if not self.options.discord and discord_id:
            return replace(updated, withdrawn_id=discord_id)
        if discord_id and discord_id == self.withdrawn_id:
            # 削除失敗後に再開し、同じDiscord予定の存在を確認できた。
            return replace(updated, withdrawn_id="")
        return updated

    def resolved_discord_id(self, mapping: dict) -> str:
        """初回の照合待ちを、同期で確認済みのDiscord未登録と区別する。"""
        mapped = mapping.get(self.google_id, "")
        if self.binding_pending and not mapped:
            raise SettingsError("event_settings_binding_pending")
        if self.discord_id and mapped and mapped not in (self.discord_id, self.withdrawn_id):
            raise SettingsError("event_settings_registry_invalid")
        return self.discord_id or mapped

    @classmethod
    def decode(cls, data: dict) -> "SeriesRule":
        try:
            values = dict(data)
            options = values.pop("options")
            if set(options) != set(EventOptions.__dataclass_fields__):
                raise SettingsError("event_settings_invalid")
            if values.get("meeting") is not None:
                values["meeting"] = MeetingDelivery(**values["meeting"])
            retired = values.get("retired", ())
            if not isinstance(retired, (tuple, list)) or not all(
                isinstance(pair, (tuple, list)) and len(pair) == 2 and all(isinstance(v, str) and v.strip() for v in pair)
                for pair in retired
            ):
                raise SettingsError("meeting_delivery_invalid")
            values["retired"] = tuple((gid, did) for gid, did in retired)
            rule = cls(options=EventOptions(**options), **values)
        except (ValueError, TypeError, KeyError):
            raise SettingsError("event_settings_invalid") from None
        if type(rule.setup_pending) is not bool or (rule.setup_pending and (
                not rule.meeting or rule.meeting.registering or rule.meeting.posting or rule.binding_pending
                or rule.discord_id or rule.options.public or rule.options.discord or not rule.projection_revision)):
            raise SettingsError("event_settings_invalid")
        if (type(rule.revision) is not int or rule.revision < 1 or type(rule.all_day) is not bool
                or type(rule.notice_revision) is not int or not 0 <= rule.notice_revision <= rule.revision
                or type(rule.projection_revision) is not int or not 0 <= rule.projection_revision <= rule.revision
                or not all(isinstance(value, str) for value in (rule.google_id, rule.discord_id, rule.withdrawn_id))
                or (rule.discord_id and not rule.google_id) or type(rule.binding_pending) is not bool
                or (rule.binding_pending and (not rule.google_id or rule.discord_id or rule.withdrawn_id))):
            raise SettingsError("event_settings_invalid")
        return rule


def decode_rules(data) -> dict[str, SeriesRule]:
    if not isinstance(data, dict) or not all(isinstance(key, str) and key for key in data):
        raise SettingsError("event_settings_invalid")
    return {key: SeriesRule.decode(row) for key, row in data.items()}


def validate_registry(registry: dict) -> None:
    """設定・通知に使う項目を検証する。旧台帳には日程や反映版がない。"""
    if (type(registry.get("version")) is not int or registry["version"] != 1
            or not isinstance(registry.get("calendar_id"), str) or not registry["calendar_id"].strip()
            or not isinstance(registry.get("series"), dict)):
        raise SettingsError("event_settings_registry_invalid")
    selected = set()
    for sid, entry in registry["series"].items():
        if not sid.strip() or not isinstance(entry, dict):
            raise SettingsError("event_settings_registry_invalid")
        google_id = entry.get("selected_id")
        if not isinstance(google_id, str) or google_id.strip() != google_id or google_id in selected:
            raise SettingsError("event_settings_registry_invalid")
        if google_id:
            selected.add(google_id)
        schedule = entry.get("schedule")
        if schedule is not None and (not isinstance(schedule, dict) or not isinstance(schedule.get("start"), dict)):
            raise SettingsError("event_settings_registry_invalid")
        if "apply_pending" in entry and type(entry["apply_pending"]) is not bool:
            raise SettingsError("event_settings_registry_invalid")
        if "projection" in entry:
            projection = entry["projection"]
            if (not isinstance(projection, list) or len(projection) != 3
                    or type(projection[0]) is not bool or type(projection[1]) is not bool
                    or type(projection[2]) is not int or projection[2] < 0):
                raise SettingsError("event_settings_registry_invalid")


def selected_binding(entry: dict, mapping: dict) -> dict:
    """同期台帳と対応表に記録済みの開催回だけを設定に結び付ける。"""
    google_id = entry["selected_id"]
    discord_id = mapping.get(google_id, "") if google_id else ""
    start = (entry.get("schedule") or {}).get("start", {})
    if discord_id and any(gid != google_id and did == discord_id for gid, did in mapping.items()):
        raise SettingsError("event_settings_registry_invalid")
    return {"google_id": google_id, "discord_id": discord_id, "all_day": bool(start.get("date"))}


async def protect_meetings(storage, scope: str, records: dict) -> None:
    """移行終了のロック内で、確認済みの設定と開催回だけに送信保護を付ける。"""
    key = f"event-settings:{scope}"
    data = json.loads(await storage.get(key))
    rules = decode_rules(data)
    if records.keys() != rules.keys() or not any(not rule.options.public and not rule.setup_pending for rule in rules.values()):
        raise SettingsError("meeting_settings_mismatch")
    for sid, rule in rules.items():
        record = records[sid]
        if SeriesRule.decode(record["rule"]) != rule:
            raise SettingsError("meeting_settings_mismatch")
        if rule.setup_pending:
            if not rule.meeting or rule != SeriesRule.deferred(rule.meeting.uid_hash) or record["delivery"] is not None:
                raise SettingsError("meeting_settings_mismatch")
            continue  # 未選出の保留には、選出中の回の送信記録を付けない。
        if rule.meeting is not None:
            raise SettingsError("meeting_settings_mismatch")
        if rule.options.public:
            if (rule.options.discord or record["delivery"] is not None or rule.binding_pending
                    or not rule.google_id or not (rule.discord_id or rule.withdrawn_id)):
                raise SettingsError("meeting_settings_mismatch")
            data[sid] = asdict(rule.bind(rule.google_id, "", rule.all_day, migrating=True))
            continue
        data[sid]["meeting"] = asdict(MeetingDelivery(**record["delivery"]))
    await storage.put(key, json.dumps(data, separators=(",", ":")))


def _delivery_update(rule: SeriesRule, payload: dict) -> SeriesRule:
    # 読み取り後に設定・開催回が変わった呼出元や、前の実行からの遅れた確定を拒否する。
    meeting = rule.meeting
    if (meeting is None or not rule.discord_id or rule.discord_id != payload["discord_id"]
            or rule.google_id != payload["google_id"] or not rule.options.discord or rule.binding_pending):
        raise SettingsError("meeting_delivery_invalid")
    action = payload["action"]
    if action == "start_meeting_reminder":
        if meeting.reminder_started or not rule.options.reminder:
            raise SettingsError("meeting_delivery_pending")
        return replace(rule, meeting=replace(meeting, reminder_started=True))
    claim = payload["claim"]
    if not claim or not rule.options.creation:
        raise SettingsError("meeting_delivery_invalid")
    if action == "start_meeting_post":
        if (meeting.posting or meeting.original != payload["original"] or meeting.schedule == payload["schedule"]):
            raise SettingsError("meeting_delivery_pending")
        return replace(rule, meeting=replace(meeting, posting=claim))
    if meeting.posting != claim or not payload["original"] or not payload["schedule"]:
        raise SettingsError("meeting_delivery_invalid")
    return replace(rule, meeting=replace(meeting, posting="", original=payload["original"], schedule=payload["schedule"]))


async def settings_action(storage, payload: dict, *, locked: bool, migrating: bool = False) -> tuple[dict, int]:
    """global DO内の同期ロックと版を確認してから、対象シリーズだけを更新する。"""
    scope = payload.get("scope")
    if not isinstance(scope, str) or not re.fullmatch(r"[0-9a-f]{64}", scope):
        return {"ok": False, "error": "event_settings_scope_invalid"}, 400
    key = f"event-settings:{scope}"
    raw = await storage.get(key)
    if not isinstance(raw, str) and str(raw) in ("jsundefined", "jsnull"):
        raw = None
    try:
        if raw is not None and not isinstance(raw, str):
            raise SettingsError("event_settings_invalid")
        data = json.loads(raw) if raw is not None else {}
        rules = decode_rules(data)
        if payload["action"] == "get_event_settings":
            # 作成済みかもしれない未照合の予定を、通常予定として扱わせない。
            if any(rule.meeting and rule.meeting.registering for rule in rules.values()):
                return {"ok": False, "error": "meeting_registration_pending"}, 409
            return {"ok": True, "rules": data}, 200
        delivery_action = payload["action"] in ("start_meeting_post", "finish_meeting_post", "start_meeting_reminder")
        if delivery_action:
            series_id, = (sid for sid, rule in rules.items() if rule.discord_id == payload["discord_id"])
        else:
            series_id = payload["series_id"]
        if not isinstance(series_id, str) or not series_id or len(series_id) > 1024:
            raise SettingsError("event_settings_invalid")
        old = rules.get(series_id, SeriesRule())
        if type(payload.get("revision")) is not int or old.revision != payload["revision"]:
            return {"ok": False, "error": "event_settings_conflict"}, 409
        registration_key = f"event-registration:{scope}:{hashlib.sha256(series_id.encode()).hexdigest()}"
        if payload["action"] == "record_event_registration":
            google_id = payload["google_id"]
            if old.revision or not isinstance(google_id, str) or not google_id or type(payload["skipped"]) is not bool:
                raise SettingsError("event_settings_invalid")
            # 登録試行後はKVが古くても、その回を再び「未登録」とは認定しない。
            previous = await storage.get(registration_key)
            status = ("skipped:" if payload["skipped"] else "attempted:") + google_id
            if previous != status and previous != "attempted:" + google_id:
                await storage.put(registration_key, status)
            return {"ok": True}, 200
        meeting = old.meeting
        registration = payload.get("registration")
        if registration or (meeting and meeting.registering):
            if (not meeting or payload["action"] != "bind_event_settings" or not registration or not payload["discord_id"]
                    or meeting.registering != MeetingDelivery.fingerprint([payload["google_id"], registration])):
                return {"ok": False, "error": "meeting_registration_pending"}, 409
        if payload["action"] == "start_meeting_registration":
            if (not meeting or not old.options.discord or old.binding_pending or not payload["google_id"]
                    or [old.google_id, old.discord_id] != payload["previous"] or not payload["claim"]):
                raise SettingsError("meeting_delivery_invalid")
            fingerprint = MeetingDelivery.fingerprint([payload["google_id"], payload["claim"]])
            updated = replace(old, meeting=replace(meeting, registering=fingerprint))
        elif delivery_action:
            updated = _delivery_update(old, payload)
        elif payload["action"] == "save_event_settings":
            if locked:
                return {"ok": False, "error": "sync_in_progress"}, 409
            if set(payload["options"]) != set(EventOptions.__dataclass_fields__):
                raise SettingsError("event_settings_invalid")
            updated = replace(old, options=EventOptions(**payload["options"]), revision=old.revision + 1)
            if "setup_uid" in payload:
                options = old.options
                if (migrating or not old.setup_pending or not meeting or meeting.uid_hash != payload["setup_uid"]
                        or payload.get("setup_projection") != old.projection_revision
                        or updated.options != replace(options, discord=True)
                        or (options.creation and not options.creation_channel)
                        or (options.reminder and not options.reminder_channel)):
                    raise SettingsError("meeting_setup_invalid")
                updated = replace(updated, setup_pending=False)
            if not old.revision and "binding" in payload:
                binding = payload["binding"]
                pending = bool(binding["google_id"] and not binding["discord_id"])
                if pending:
                    pending = await storage.get(registration_key) != "skipped:" + binding["google_id"]
                updated = replace(updated, google_id=binding["google_id"], discord_id=binding["discord_id"],
                                  all_day=binding["all_day"], binding_pending=pending)
            if not old.revision or old.options.public != updated.options.public or old.options.discord != updated.options.discord:
                updated = replace(updated, projection_revision=updated.revision)
            if any(getattr(old.options, field) != getattr(updated.options, field)
                   for field in ("discord", "creation", "creation_channel")):
                updated = replace(updated, notice_revision=updated.revision)
        else:
            if not old.revision:
                raise SettingsError("event_settings_invalid")
            updated = old.bind(payload["google_id"], payload["discord_id"], payload["all_day"], migrating=migrating)
        data[series_id] = asdict(updated)
        SeriesRule.decode(data[series_id])
    except (SettingsError, TypeError, ValueError, KeyError):
        return {"ok": False, "error": "event_settings_invalid"}, 400
    if old != updated:
        await storage.put(key, json.dumps(data, separators=(",", ":")))
    if payload["action"] == "save_event_settings":
        return {"ok": True, "rule": data[series_id]}, 200
    return {"ok": True}, 200


async def pending_meeting_ids(env, state, *, internal_pages: set[str] | None = None) -> tuple[set[str], set[str]]:
    """履歴取り込み・期限整理で保護する設定待ちの紐付けと系列UIDの指紋を返す。"""
    rules = await state.get_series_rules() if settings_enabled(env) else {}
    waiting = {sid: rule for sid, rule in rules.items() if rule.setup_pending}
    if not waiting:
        return set(), set()
    registry = await state.get_json("sync:google_recurring")
    if not registry or registry.get("calendar_id") != str(env.GOOGLE_CALENDAR_ID).strip():
        raise SettingsError("event_settings_registry_invalid")
    links = set(waiting)
    uids = set()
    for sid, rule in waiting.items():
        if not rule.meeting:
            raise SettingsError("meeting_delivery_invalid")
        uids.add(rule.meeting.uid_hash)
        links.update((rule.google_id, rule.withdrawn_id, registry["series"].get(sid, {}).get("selected_id", "")))
        links.update(link for pair in rule.retired for link in pair)
    if internal_pages is not None:
        # 手編集でリンク欄が消えても、初期化時に照合した内部ページを期限整理から守る。
        try:
            mapping = await state.get_json("map:gcal_notion")
        except Exception:
            raise SettingsError("event_settings_unavailable") from None
        pages = mapping.get("internal") if isinstance(mapping, dict) else None
        if not isinstance(pages, dict) or any(rule.google_id and rule.google_id not in pages for rule in waiting.values()):
            raise SettingsError("event_settings_registry_invalid")
        for gid in links & pages.keys():
            page = pages[gid]
            if not isinstance(page, str) or not page.strip():
                raise SettingsError("event_settings_registry_invalid")
            internal_pages.add(page.replace("-", "").lower())
    return links - {""}, uids


async def discord_series(
    env, state, *, retired: dict[str, str] | None = None, missing: dict[str, str] | None = None,
    previous: dict[str, tuple[str, str]] | None = None, by_series: dict[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, str], dict[str, SeriesRule]]:
    """現在の選出回・既知の対応・設定をDiscord予定IDで引く。"""
    rules = await state.get_series_rules() if settings_enabled(env) else {}
    if (str(getattr(env, "GOOGLE_RECURRING_NEXT_ONLY", "")).strip().lower() not in ("1", "true", "yes", "on")
            or not state.enabled()):
        if missing:
            raise SettingsError("event_settings_registry_invalid")
        return {}, {}, {}
    registry = await state.get_json("sync:google_recurring", {})
    selected, by_discord = {}, {}
    calendar = str(getattr(env, "GOOGLE_CALENDAR_ID", "")).strip()
    current = (isinstance(registry, dict) and registry.get("version") == 1
               and registry.get("calendar_id") == calendar and isinstance(registry.get("series"), dict))
    # 台帳だけが未反映でも、対応表とDOの矛盾を見落とさない。
    mapping = await state.get_gcal_discord_map() if current or settings_enabled(env) else {}
    known = {str(did): str(gid) for gid, did in mapping.items() if gid and did}
    if settings_enabled(env) and len(known) != len(mapping):
        raise SettingsError("event_settings_registry_invalid")
    if current:
        for series_id, entry in registry["series"].items():
            if not isinstance(entry, dict) or not isinstance(entry.get("selected_id"), str):
                if series_id in rules:
                    raise SettingsError("event_settings_registry_invalid")
                continue
            google_id = entry["selected_id"]
            if by_series is not None:
                # 登録OFFの開催回は、対応表未到着の候補に含めない。
                rule = rules.get(series_id)
                by_series[series_id] = google_id if not rule or rule.options.discord else ""
            discord_id = mapping.get(google_id) if google_id else None
            if discord_id:
                selected[discord_id] = google_id
                if series_id in rules:
                    by_discord[discord_id] = replace(rules[series_id], **selected_binding(entry, mapping))
    elif any(not rule.google_id for rule in rules.values()):
        raise SettingsError("event_settings_registry_invalid")
    for sid, rule in rules.items():
        discord_id = rule.resolved_discord_id(mapping)
        if discord_id and rule.google_id:
            if known.get(discord_id, rule.google_id) != rule.google_id:
                raise SettingsError("event_settings_registry_invalid")
            # 旧回の逆同期抑止は維持するが、取消・選出終了済みの旧紐付けは一覧待ちにしない。
            selected_id = registry["series"].get(sid, {}).get("selected_id") if current else None
            ended = current and selected_id != rule.google_id
            if ended and any(gid == selected_id for gid, _ in rule.retired):
                # DOより古い台帳で新しい回を取り下げ扱いにすると、初回の作成通知が消える。
                raise SettingsError("event_settings_registry_invalid")
            if retired is not None and ended:
                retired[discord_id] = sid
            selected[discord_id] = rule.google_id
            by_discord[discord_id] = rule
            if rule.meeting and ended:
                # 最終回の履歴が対応表に残っても、選出終了後は通知しない。
                by_discord[discord_id] = replace(rule, options=replace(rule.options, discord=False))
        for _, did in rule.retired:
            by_discord[did] = replace(rule, options=replace(rule.options, discord=False))
        if rule.withdrawn_id:
            by_discord[rule.withdrawn_id] = replace(rule, options=replace(rule.options, discord=False))
    if isinstance(registry, dict) and registry.get("calendar_id", calendar) != calendar:
        previous = None  # 別Calendarの選出履歴は新しい台帳と照合しない。
    if missing or previous:
        # 初回の一覧欠落でも、索引の片方だけが古い状態を取消や選出切替と区別する。
        if not current:
            raise SettingsError("event_settings_registry_invalid")
        validate_registry(registry)
        active = {entry["selected_id"]: sid for sid, entry in registry["series"].items() if entry["selected_id"]}
        observed = dict(missing or {})
        for did, (sid, gid) in (previous or {}).items():
            if active.get(gid, sid) != sid:
                raise SettingsError("event_settings_registry_invalid")
            observed[did] = gid
        for did, gid in observed.items():
            if known.get(did, gid) != gid or selected.get(did, gid) != gid:
                raise SettingsError("event_settings_registry_invalid")
            if did in by_discord and not by_discord[did].options.discord:
                continue  # 取り下げが確定した旧IDには対応表が残らない。
            if gid in active and did not in selected:
                raise SettingsError("event_settings_registry_invalid")
    return selected, known, by_discord
