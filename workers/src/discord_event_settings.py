"""署名・サーバー照合後の /event-settings。操作ごとに権限と設定版を再確認する。"""

import hashlib
import json
import re
from dataclasses import replace
from datetime import datetime

from discord_calendar_data import CALENDAR_TIMEZONE
from event_settings import EventOptions, SeriesRule, SettingsError, selected_binding, settings_enabled, settings_scope
from google_recurring import RECURRING_STATE_KEY, _event_time
from meeting_migration import enabled as migrating
from state import StateStore


_COMMAND = "event-settings"
_PREFIX = "ieevt:"
_PAGE_SIZE = 25
_ADMINISTRATOR = 1 << 3
_CHANNEL_ACTIONS = ("creation_channel", "reminder_channel")
_CONTROL = re.compile(r"ieevt:([0-9]{1,20}):([a-z_]+):([a-f0-9]{20}|-):([0-9]{1,12})")


def is_settings_request(kind: int, data: dict) -> bool:
    return ((kind == 2 and data.get("type") == 1 and data.get("name") == _COMMAND)
            or (kind == 3 and str(data.get("custom_id") or "").startswith(_PREFIX)))


def can_manage(env, member: dict) -> bool:
    if not settings_enabled(env):
        return False
    permissions = member.get("permissions")
    if isinstance(permissions, str) and re.fullmatch(r"[0-9]{1,20}", permissions) and int(permissions) & _ADMINISTRATOR:
        return True
    roles = member.get("roles")
    if not isinstance(roles, list):
        return False

    configured = getattr(env, "EVENT_SETTINGS_ROLE_IDS", None)
    if configured is None:
        # 新設定が空のときに旧ロールの権限を復活させない。
        allowed = [str(getattr(env, "EVENT_SETTINGS_ROLE_ID", "") or "").strip()]
    elif isinstance(configured, str):
        allowed = [role.strip() for role in configured.split(",")]
    else:
        return False
    if not all(re.fullmatch(r"[1-9][0-9]{0,19}", role) for role in allowed):
        return False
    return any(role in roles for role in allowed)


def _response(text: str, *rows: list[dict]) -> dict:
    return {"content": text, "allowed_mentions": {"parse": []},
            "components": [{"type": 1, "components": row} for row in rows if row]}


def _button(custom_id: str, label: str, *, danger: bool = False) -> dict:
    return {"type": 2, "style": 4 if danger else 2, "label": label, "custom_id": custom_id}


def _title(entry: dict) -> str:
    return " ".join(str(entry.get("title") or "(タイトルなし)").split())[:100]


def _date(entry: dict) -> str:
    start = (entry.get("schedule") or {}).get("start") or {}
    if start.get("dateTime"):
        return datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00")).astimezone(
            CALENDAR_TIMEZONE,
        ).strftime("%Y-%m-%d %H:%M JST")
    return str(start.get("date") or "次回未定")


def _listing(user: str, entries: dict, page: int) -> dict:
    ordered = sorted(entries, key=lambda key: (_title(entries[key][1]), key))
    pages = (len(ordered) + _PAGE_SIZE - 1) // _PAGE_SIZE
    if not pages:
        return _response("管理できる繰り返し予定はありません。Google カレンダーとの同期後にお試しください。")
    page = min(page, pages - 1)
    options = []
    for key in ordered[page * _PAGE_SIZE:(page + 1) * _PAGE_SIZE]:
        _, entry = entries[key]
        options.append({"value": key, "label": _title(entry), "description": f"{_date(entry)} ・ {key[:8]}"})
    nav = [_button(f"ieevt:{user}:list:-:{number}", label) for number, label in (
        (page - 1, "前へ"), (page + 1, "次へ"),
    ) if 0 <= number < pages]
    return _response(f"繰り返し予定を選択してください（{page + 1}/{pages}）", [{
        "type": 3, "custom_id": f"ieevt:{user}:select:-:0", "placeholder": "シリーズを選択", "options": options,
    }], nav)


def _can_start(entry: dict, options: EventOptions) -> bool:
    return bool(entry.get("selected_id") and entry.get("schedule")
                and _event_time(entry["schedule"], "start") > datetime.now(CALENDAR_TIMEZONE)
                and (not options.creation or options.creation_channel)
                and (not options.reminder or options.reminder_channel))


def _detail(user: str, key: str, entry: dict, rule: SeriesRule, action: str) -> dict:
    def control(name: str) -> str:
        return f"ieevt:{user}:{name}:{key}:{rule.revision}"

    def status(enabled: bool) -> str:
        return "ON" if enabled else "OFF"

    def destination(channel: str) -> str:
        return f"<#{channel}>" if channel else ("未指定" if rule.setup_pending else "既定の通知先")

    options = rule.options
    title = _title(entry).replace("`", "｀")
    header = f"`{title}`  {_date(entry)} ・ {key[:8]}"
    confirmations = {
        "stop": ("登録済みのDiscord予定イベントを削除し、今後の登録と全通知を停止します。Googleと内部DBは残ります。", "削除して停止"),
        "hide": ("選出中の回の外部Notionページをアーカイブします。Discordの設定は変わりません。", "内部公開に変更"),
        "reset": ("外部公開・Discord登録・両通知をON、通知先を既定、リマインダーを前日に戻します。", "初期化"),
    }
    if rule.setup_pending and not entry.get("selected_id"):
        return _response(f"{header}\n設定待ち：次回が見つかっても、設定を確定するまで登録・通知は停止します。",
                         [_button(f"ieevt:{user}:list:-:0", "一覧")])
    if action in confirmations:
        prompt, label = confirmations[action]
        return _response(f"{header}\n{prompt}", [
            _button(control(f"confirm_{action}"), label, danger=True), _button(control("show"), "キャンセル"),
        ])
    when = f"当日 {options.hour}:00 JST" if options.same_day else "前日（開始24時間前）"
    visibility = "外部公開" if options.public else "内部公開"
    text = (f"{header}\n{visibility} ／ Discord登録：{status(options.discord)}\n"
            f"作成・日程変更：{status(options.creation)} → {destination(options.creation_channel)}\n"
            f"リマインダー：{status(options.reminder)} → {destination(options.reminder_channel)} ／ {when}")
    if rule.setup_pending:
        text = (f"{header}\n設定待ち：Notion・Discordの登録と全通知は停止中です。\n"
                f"開始後：Notion内部のみ ／ Discord登録：ON\n"
                f"作成・日程変更：{status(options.creation)} → {destination(options.creation_channel)}\n"
                f"リマインダー：{status(options.reminder)} → {destination(options.reminder_channel)} ／ {when}\n"
                "ONにした通知の宛先を選んでください。確定すると次回以降にも適用されます。")
        if rule.meeting and rule.meeting.reset_message and rule.google_id == entry["selected_id"]:
            text += "\nこの回の作成通知は再投稿しません。日程変更は元投稿と同じ通知先にだけ返信します。"
    elif not options.discord:
        text += "\nDiscord登録がOFFの間、下記の通知設定は保持されますが送信されません。"
    if not rule.setup_pending and action not in ("show", "select"):
        text += "\n保存しました。"
        if not rule.binding_pending:
            text += "登録・公開の変更は次回同期で反映されます。"
    if rule.binding_pending:
        text += "\nDiscord予定との照合待ちです。同期で対応を確認するまで変更の反映を保留します。"
    toggles = [
        _button(control("hide" if options.public else "publish"), "内部公開にする" if options.public else "外部公開にする"),
        _button(control("stop" if options.discord else "start"), "Discord停止" if options.discord else "Discord登録"),
        _button(control("creation"), f"作成通知を{status(not options.creation)}"),
        _button(control("reminder"), f"リマインダーを{status(not options.reminder)}"),
    ]
    channels = [[{"type": 8, "custom_id": control(name), "channel_types": [0, 5], "placeholder": label}]
                for name, label in zip(_CHANNEL_ACTIONS, ("作成・日程変更の通知先", "リマインダーの通知先"), strict=True)]
    hours = [{"label": f"当日 {hour}:00 JST", "value": str(hour), "default": hour == options.hour} for hour in range(24)]
    timing = [{"type": 3, "custom_id": control("hour"), "placeholder": "当日通知に変更（日本時間）", "options": hours}]
    if rule.setup_pending:
        actions = [_button(control("timing"), "前日に変更" if options.same_day else f"当日{options.hour}時に変更")]
        if _can_start(entry, options):
            actions.append(_button(control("confirm_setup"), "設定を確定して開始"))
        actions.append(_button(f"ieevt:{user}:list:-:0", "一覧"))
        return _response(text, toggles[2:], *channels, timing, actions)
    return _response(text, toggles, *channels, timing, [
        _button(control("timing"), "前日に変更" if options.same_day else f"当日{options.hour}時に変更"),
        _button(control("default_creation"), "作成先を既定に"), _button(control("default_reminder"), "リマインド先を既定に"),
        _button(control("reset"), "初期化"), _button(f"ieevt:{user}:list:-:0", "一覧"),
    ])


def _selected(data: dict) -> str:
    values = data.get("values")
    if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], str):
        raise SettingsError("invalid_selection")
    return values[0]


def _change(options: EventOptions, action: str, data: dict, guild: str) -> EventOptions:
    if action in _CHANNEL_ACTIONS:
        value = _selected(data)
        channel = data.get("resolved", {}).get("channels", {}).get(value, {})
        if (not value or channel.get("id") != value or channel.get("type") not in (0, 5)
                or channel.get("guild_id", guild) != guild):
            raise SettingsError("invalid_channel")
        return replace(options, **{action: value})
    if action == "hour":
        value = _selected(data)
        if value not in {str(hour) for hour in range(24)}:
            raise SettingsError("invalid_hour")
        return replace(options, same_day=True, hour=int(value))
    if action == "confirm_reset":
        return EventOptions()
    changes = {
        "confirm_hide": {"public": False}, "publish": {"public": True},
        "confirm_stop": {"discord": False}, "start": {"discord": True},
        "creation": {"creation": not options.creation}, "reminder": {"reminder": not options.reminder},
        "timing": {"same_day": not options.same_day}, "default_creation": {"creation_channel": ""},
        "default_reminder": {"reminder_channel": ""},
    }
    if action not in changes:
        raise SettingsError("invalid_action")
    return replace(options, **changes[action])


async def settings_view(env, user: str, data: dict) -> dict:
    state = StateStore(env)
    scope = settings_scope(env)
    action, key, revision = "list", "-", 0
    if "custom_id" in data:
        match = _CONTROL.fullmatch(str(data["custom_id"]))
        if not match or match[1] != user:
            raise SettingsError("invalid_owner")
        action, key, revision = match[2], match[3], int(match[4])
        expected_type = 8 if action in _CHANNEL_ACTIONS else 3 if action in ("select", "hour") else 2
        if data.get("component_type") != expected_type:
            raise SettingsError("invalid_component")
    registry = await state.get_json(RECURRING_STATE_KEY, {})
    if not registry:
        return _listing(user, {}, 0)
    if (registry.get("version") != 1 or registry.get("calendar_id") != str(env.GOOGLE_CALENDAR_ID).strip()
            or not isinstance(registry.get("series"), dict)):
        raise SettingsError("invalid_registry")
    entries = {}
    rules = await state.get_series_rules()
    legacy = migrating(env) and any(not row.get("title") for row in registry["series"].values())
    mapping = await state.get_gcal_discord_map() if legacy else {}
    snapshot = await state.get_discord_snapshot() if legacy else {}
    for sid, entry in registry["series"].items():
        if legacy and not entry.get("title"):
            # 旧台帳の件名は選出回に一意に対応するsnapshotから表示だけ補い、KVへ書き戻さない。
            did = selected_binding(entry, mapping)["discord_id"]
            if did and did in snapshot:
                row = json.loads(snapshot[did])
                if row.get("id") == did and isinstance(row.get("name"), str):
                    entry = {**entry, "title": row["name"]}
        # Discordの100文字制限内に収め、一覧の並び替えで操作対象を変えない。
        identity = f"{scope}:{sid}"
        if sid in rules and rules[sid].setup_pending:
            identity += json.dumps([entry["selected_id"], entry.get("schedule"), entry.get("title")], sort_keys=True)
        digest = hashlib.sha256(identity.encode()).hexdigest()[:20]
        if digest in entries:
            raise SettingsError("ambiguous_series")
        entries[digest] = (sid, entry)
    if action == "list":
        return _listing(user, entries, revision)
    if action == "select":
        key = _selected(data)
    if key not in entries:
        raise SettingsError("event_settings_conflict" if action == "confirm_setup" else "series_missing")
    sid, entry = entries[key]
    rule = rules.get(sid, SeriesRule())
    if action != "select" and revision != rule.revision:
        raise SettingsError("event_settings_conflict")
    if rule.setup_pending and action not in ("show", "select") and (
            not entry.get("selected_id") or action not in (*_CHANNEL_ACTIONS, "creation", "reminder", "hour", "timing", "confirm_setup")):
        raise SettingsError("invalid_action")
    if action == "confirm_setup":
        if not rule.setup_pending or not _can_start(entry, rule.options):
            raise SettingsError("event_settings_conflict")
        rule = await state.save_series_rule(sid, revision, replace(rule.options, discord=True), setup_entry=entry)
        key = hashlib.sha256(f"{scope}:{sid}".encode()).hexdigest()[:20]
    elif action not in ("show", "select", "stop", "hide", "reset"):
        options = _change(rule.options, action, data, str(env.DISCORD_GUILD_ID).strip())
        rule = await state.save_series_rule(sid, revision, options)
    return _detail(user, key, entry, rule, action)
