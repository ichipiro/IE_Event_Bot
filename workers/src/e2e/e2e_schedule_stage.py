"""ステージングの日程検証で所有するGoogle予定・Discord通知を管理する。"""

import re
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace
from urllib.parse import urlencode

from e2e.e2e_discord_google_probe import _verify_calendar, _verify_guild
from e2e.e2e_discord_probe import _discord_request, _env_text
from e2e.e2e_google_probe import _event_collection_url, _event_payload, _google_request
from e2e.e2e_sync_lock_probe import RUN_PATTERN
from google_auth import get_google_access_token
from google_schedule_update import google_schedule, set_google_occurrence_schedule
from state import StateStore


_JST = timezone(timedelta(hours=9))
_RECURRENCE = ["RRULE:FREQ=DAILY;COUNT=2"]
_GOOGLE_ID = re.compile(r"e2eschedule[0-9a-f]{40}(?:_[0-9]{8}T[0-9]{6}Z)?")
_SNOWFLAKE = re.compile(r"[0-9]{1,20}")
_MISSING = (404, 410)
_MESSAGE_PAGE_SIZE = 100
_MESSAGE_MAX_PAGES = 4
_DISCORD_EPOCH_MS = 1420070400000
_NOTICE_HEADINGS = {
    "📢 新しいイベントが作成されました", "📢 イベントの日程が変更されました", "🔔 明日開催のイベントがあります",
}


def _marker(run_id: str) -> str:
    return f"ie-event-bot-e2e-schedule:{run_id}"


def _title(run_id: str, *, meeting: bool) -> str:
    return ("定例会 " if meeting else "") + f"E2E schedule {run_id}"


def _fixture_id(run_id: str, index: int) -> str:
    return "e2eschedule" + sha256(f"{_marker(run_id)}:{index}".encode()).hexdigest()[:40]


def _require_stage(env, run_id: str | None = None) -> None:
    if (not _env_text(env, "E2E_STATE_SCOPE")
            or (run_id is not None and (not isinstance(run_id, str) or not RUN_PATTERN.fullmatch(run_id)))):
        raise RuntimeError("schedule_stage_scope_invalid")


def _object_id(value) -> bool:
    return isinstance(value, str) and bool(_SNOWFLAKE.fullmatch(value))


def _instant(value) -> datetime:
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed
    except (AttributeError, TypeError, ValueError):
        pass
    raise RuntimeError("schedule_stage_fixture_time_invalid")


def _times(start: datetime, end: datetime) -> dict:
    return {key: {"dateTime": instant.isoformat(), "timeZone": "Asia/Tokyo"}
            for key, instant in (("start", start), ("end", end))}


async def calendar_token(env) -> str:
    _require_stage(env)
    try:
        token = await get_google_access_token(env, StateStore(SimpleNamespace()))
    except Exception:
        token = None
    if not token:
        raise RuntimeError("schedule_stage_calendar_token_unavailable")
    return token


async def _calendar(env) -> tuple[str, str]:
    calendar = _env_text(env, "GOOGLE_CALENDAR_ID")
    if not calendar or calendar.lower() == "primary":
        raise RuntimeError("schedule_stage_calendar_required")
    return _event_collection_url(calendar), await calendar_token(env)


def _google_owned(event: dict, event_id: str, run_id: str, *, meeting: bool) -> bool:
    extended = event.get("extendedProperties")
    private = extended.get("private") if isinstance(extended, dict) else None
    return (event.get("id") == event_id and event.get("summary") == _title(run_id, meeting=meeting)
            and event.get("description") == _marker(run_id) and isinstance(private, dict)
            and private.get("ie_event_bot_e2e_run") == run_id)


def _fixture(run_id: str, index: int, start: datetime) -> dict:
    meeting = index == 0
    body = _event_payload(run_id, _fixture_id(run_id, index))
    body.update(summary=_title(run_id, meeting=meeting), description=_marker(run_id), location=_marker(run_id),
                **_times(start, start + timedelta(minutes=30)))
    if meeting:
        body["recurrence"] = _RECURRENCE
    return body


async def seed_calendar(env, run_id: str) -> dict:
    _require_stage(env, run_id)
    url, token = await _calendar(env)
    if await _verify_calendar(_env_text(env, "GOOGLE_CALENDAR_ID"), token, {}):
        raise RuntimeError("schedule_stage_calendar_mismatch")
    first_start = (datetime.now(_JST) + timedelta(days=2)).replace(hour=13, minute=0, second=0, microsecond=0)
    second_start = first_start + timedelta(days=1)
    single_start = first_start + timedelta(hours=1)
    for index, start in enumerate((first_start, single_start)):
        body = _fixture(run_id, index, start)
        status, _ = await _google_request("GET", f"{url}/{body['id']}", token)
        if status != 404:
            raise RuntimeError("schedule_stage_calendar_fixture_collision")
        status, created = await _google_request("POST", f"{url}?sendUpdates=none", token, body)
        if (status not in (200, 201) or not _google_owned(created, body["id"], run_id, meeting=index == 0)
                or (index == 0 and created.get("recurrence") != _RECURRENCE)):
            raise RuntimeError("schedule_stage_calendar_fixture_create_failed")

    parent = _fixture_id(run_id, 0)
    status, data = await _google_request("GET", f"{url}/{parent}/instances?maxResults=10", token)
    items = data.get("items")
    if status != 200 or not isinstance(items, list) or len(items) != 2 or data.get("nextPageToken"):
        raise RuntimeError("schedule_stage_calendar_instances_invalid")
    instances = {}
    for event in items:
        event_id = event.get("id") if isinstance(event, dict) else None
        if (not isinstance(event_id, str) or not _GOOGLE_ID.fullmatch(event_id) or not event_id.startswith(parent + "_")
                or event.get("recurringEventId") != parent or event.get("status") == "cancelled"
                or not _google_owned(event, event_id, run_id, meeting=True)):
            raise RuntimeError("schedule_stage_calendar_instances_invalid")
        original = event.get("originalStartTime")
        start = _instant(original.get("dateTime") if isinstance(original, dict) else None)
        instances[start] = event_id
    if set(instances) != {first_start, second_start}:
        raise RuntimeError("schedule_stage_calendar_instances_invalid")
    result = {"parent_id": parent, "single_id": _fixture_id(run_id, 1),
              "first_id": instances[first_start], "second_id": instances[second_start]}
    for key, start in (("first", first_start), ("second", second_start), ("single", single_start)):
        result[f"{key}_start"] = start.isoformat()
        result[f"{key}_end"] = (start + timedelta(minutes=30)).isoformat()
    return result


async def read_calendar_event(env, event_id: str) -> dict | None:
    _require_stage(env)
    if not isinstance(event_id, str) or not _GOOGLE_ID.fullmatch(event_id):
        raise RuntimeError("schedule_stage_calendar_event_invalid")
    url, token = await _calendar(env)
    status, event = await _google_request("GET", f"{url}/{event_id}", token)
    if status in _MISSING:
        return None
    if status != 200 or event.get("id") != event_id:
        raise RuntimeError("schedule_stage_calendar_event_read_failed")
    return None if event.get("status") == "cancelled" else event


async def move_calendar_single(env, run_id: str, event_id: str, start, end) -> None:
    _require_stage(env, run_id)
    if event_id != _fixture_id(run_id, 1):
        raise RuntimeError("schedule_stage_calendar_event_invalid")
    current = await read_calendar_event(env, event_id)
    if current is None or not _google_owned(current, event_id, run_id, meeting=False):
        raise RuntimeError("schedule_stage_calendar_owner_mismatch")
    _, token = await _calendar(env)
    desired = _times(_instant(start).astimezone(_JST), _instant(end).astimezone(_JST))
    confirmed = await set_google_occurrence_schedule(env, token, event_id, None, google_schedule(current), desired)
    if confirmed is None or not _google_owned(confirmed, event_id, run_id, meeting=False):
        raise RuntimeError("schedule_stage_calendar_move_failed")


async def cleanup_calendar(env, run_id: str) -> None:
    _require_stage(env, run_id)
    url, token = await _calendar(env)
    failed = False
    for index in (0, 1):
        event_id = _fixture_id(run_id, index)
        path = f"{url}/{event_id}"
        status, event = await _google_request("GET", path, token)
        if status in _MISSING or (status == 200 and event.get("id") == event_id and event.get("status") == "cancelled"):
            continue
        if status != 200 or not _google_owned(event, event_id, run_id, meeting=index == 0):
            failed = True
            continue
        status, _ = await _google_request("DELETE", f"{path}?sendUpdates=none", token)
        if status not in (204, *_MISSING):
            failed = True
            continue
        status, event = await _google_request("GET", path, token)
        if status not in _MISSING and (status != 200 or event.get("id") != event_id or event.get("status") != "cancelled"):
            failed = True
    if failed:
        raise RuntimeError("schedule_stage_calendar_cleanup_failed")


def _discord_targets(env) -> tuple[str, str, str]:
    guild = _env_text(env, "DISCORD_GUILD_ID")
    event_channel = _env_text(env, "EVENT_CREATE_CHANNEL_ID")
    meeting_channel = _env_text(env, "REMINDER_CHANNEL_ID")
    if not all(map(_object_id, (guild, event_channel, meeting_channel))) or event_channel == meeting_channel:
        raise RuntimeError("schedule_stage_discord_targets_invalid")
    return guild, event_channel, meeting_channel


async def _bot_and_channel(env, guild: str, channel_id: str) -> str:
    status, channel, _ = await _discord_request(env, "GET", f"/channels/{channel_id}")
    if (status != 200 or not isinstance(channel, dict) or channel.get("id") != channel_id
            or channel.get("guild_id") != guild or channel.get("type") != 0):
        raise RuntimeError("schedule_stage_discord_channel_invalid")
    status, bot, _ = await _discord_request(env, "GET", "/users/@me")
    if (status != 200 or not isinstance(bot, dict) or bot.get("bot") is not True or not _object_id(bot.get("id"))):
        raise RuntimeError("schedule_stage_discord_bot_invalid")
    return bot["id"]


def _message_owned(message: dict, run_id: str, guild: str, channel_id: str, bot_id: str) -> bool:
    author = message.get("author")
    content = message.get("content")
    if (message.get("channel_id") != channel_id or not _object_id(message.get("id")) or not isinstance(author, dict)
            or author.get("id") != bot_id or author.get("bot") is not True or not isinstance(content, str)):
        return False
    lines = set(content.splitlines())
    event_url = re.compile(rf"https://discord\.com/events/{guild}/[0-9]{{1,20}}")
    return (bool(lines & _NOTICE_HEADINGS) and f"場所: {_marker(run_id)}" in lines
            and any(f"イベント名: {_title(run_id, meeting=meeting)}" in lines for meeting in (True, False))
            and any(event_url.fullmatch(line) for line in lines))


async def _messages(env, run_id: str, guild: str, channel_id: str, bot_id: str) -> list[dict]:
    try:
        start = datetime.strptime(run_id[4:20], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise RuntimeError("schedule_stage_scope_invalid") from None
    first_possible_id = (int(start.timestamp() * 1000) - _DISCORD_EPOCH_MS) << 22
    query = {"limit": str(_MESSAGE_PAGE_SIZE)}
    matches = []
    for _ in range(_MESSAGE_MAX_PAGES):
        status, page, _ = await _discord_request(env, "GET", f"/channels/{channel_id}/messages?{urlencode(query)}")
        if (status != 200 or not isinstance(page, list)
                or any(not isinstance(message, dict) or not _object_id(message.get("id")) for message in page)):
            raise RuntimeError("schedule_stage_discord_message_list_failed")
        matches.extend(message for message in page if _message_owned(message, run_id, guild, channel_id, bot_id))
        if len(page) < _MESSAGE_PAGE_SIZE:
            return matches
        oldest = min(int(message["id"]) for message in page)
        if oldest <= first_possible_id:
            return matches
        if "before" in query and oldest >= int(query["before"]):
            break
        query["before"] = str(oldest)
    raise RuntimeError("schedule_stage_discord_message_page_limit")


async def owned_messages(env, run_id: str, channel_id: str) -> list[dict]:
    _require_stage(env, run_id)
    guild, event_channel, meeting_channel = _discord_targets(env)
    if channel_id not in (event_channel, meeting_channel):
        raise RuntimeError("schedule_stage_discord_channel_invalid")
    bot = await _bot_and_channel(env, guild, channel_id)
    return await _messages(env, run_id, guild, channel_id, bot)


def _discord_event_owned(event: dict, run_id: str, guild: str) -> bool:
    return (event.get("guild_id") == guild and _object_id(event.get("id"))
            and event.get("name") in (_title(run_id, meeting=True), _title(run_id, meeting=False))
            and _marker(run_id) in str(event.get("description") or "").splitlines())


async def cleanup_discord(env, run_id: str) -> None:
    _require_stage(env, run_id)
    guild, event_channel, meeting_channel = _discord_targets(env)
    if await _verify_guild(env, guild, {}, {}):
        raise RuntimeError("schedule_stage_discord_guild_invalid")
    failed = False
    for channel in (event_channel, meeting_channel):
        try:
            bot = await _bot_and_channel(env, guild, channel)
            messages = await _messages(env, run_id, guild, channel, bot)
        except RuntimeError:
            failed = True
            continue
        for message in messages:
            path = f"/channels/{channel}/messages/{message['id']}"
            status, current, _ = await _discord_request(env, "GET", path)
            if status == 404:
                continue
            if (status != 200 or not isinstance(current, dict) or current.get("id") != message["id"]
                    or not _message_owned(current, run_id, guild, channel, bot)):
                failed = True
                continue
            status, _, _ = await _discord_request(env, "DELETE", path)
            if status not in (204, 404):
                failed = True
                continue
            status, _, _ = await _discord_request(env, "GET", path)
            failed |= status != 404

    collection = f"/guilds/{guild}/scheduled-events"
    status, events, _ = await _discord_request(env, "GET", f"{collection}?with_user_count=false")
    if status != 200 or not isinstance(events, list) or any(not isinstance(event, dict) for event in events):
        raise RuntimeError("schedule_stage_discord_event_list_failed")
    for event in events:
        if not _discord_event_owned(event, run_id, guild):
            continue
        path = f"{collection}/{event['id']}"
        status, current, _ = await _discord_request(env, "GET", path)
        if status == 404:
            continue
        if (status != 200 or not isinstance(current, dict) or current.get("id") != event["id"]
                or not _discord_event_owned(current, run_id, guild)):
            failed = True
            continue
        status, _, _ = await _discord_request(env, "DELETE", path)
        if status not in (204, 404):
            failed = True
            continue
        status, _, _ = await _discord_request(env, "GET", path)
        failed |= status != 404
    if failed:
        raise RuntimeError("schedule_stage_discord_cleanup_failed")
