"""シリーズの通知先振分けとリマインダーの再試行を外部通信なしで検証する。"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import jobs
from event_settings import EventOptions, settings_scope
from state import StateStore
from tests.fakes import MemoryKV, make_sync_coordinator_namespace


NOW_UTC = datetime(2026, 11, 27, 6, 0, tzinfo=timezone.utc)


def make_env():
    return SimpleNamespace(
        DISCORD_GUILD_ID="guild-id",
        REMINDER_CHANNEL_ID="reminder-channel",
        REMINDER_ROLE_ID="reminder-role",
        STATE_KV=MemoryKV(), GOOGLE_CALENDAR_ID="calendar", GOOGLE_RECURRING_NEXT_ONLY="true",
        EVENT_SETTINGS_ENABLED="true", SYNC_COORDINATOR=make_sync_coordinator_namespace(),
    )


def configure(env, options=EventOptions(reminder_channel="201"), *, all_day=False, event_id="meeting"):
    state = StateStore(env)
    current = asyncio.run(state.get_series_rules()).get("series")
    asyncio.run(state.save_series_rule("series", current.revision if current else 0, options))
    rule = asyncio.run(state.get_series_rules())["series"]
    event = {"id": "first", "start": {"date": "2026-11-27"} if all_day else {}}
    asyncio.run(state.bind_series_event("series", rule, event, event_id))


def make_event(event_id: str, name: str, *, minutes: int = 5) -> dict:
    return {
        "id": event_id,
        "name": name,
        "scheduled_start_time": (NOW_UTC + timedelta(hours=24, minutes=minutes)).isoformat(),
    }


def test_reminders_route_series_and_normal_events_once() -> None:
    env = make_env()
    configure(env)
    events = [make_event("meeting", "11月定例会"), make_event("normal", "交流会")]
    sent = []

    async def send_message(_env, channel_id, content, allowed_mentions=None):
        sent.append((channel_id, content, allowed_mentions))
        return True

    for _ in range(2):
        result = asyncio.run(jobs._run_reminder_events(
            env, StateStore(env), events, now_utc=NOW_UTC,
            return_detail=True, send_message=send_message,
        ))
        assert isinstance(result, dict) and result["ok"] is True

    assert [channel for channel, _, _ in sent] == ["201", "reminder-channel"]
    assert "イベント名: 11月定例会" in sent[0][1]
    assert all(mentions == {"parse": [], "roles": ["reminder-role"], "replied_user": False}
               for _, _, mentions in sent)
    assert set(json.loads(env.STATE_KV.data["reminder_cache"])) == {f"google:{settings_scope(env)}:first", "normal"}


@pytest.mark.parametrize("key,raw", [
    ("sync:google_recurring", "{}"),
    ("sync:google_recurring", '{"version":1,"calendar_id":"calendar","series":{"series":{"selected_id":1}}}'),
    ("sync:google_recurring", '{"version":1,"calendar_id":"calendar","series":{"other":null}}'),
    ("map:gcal_discord", "null"), ("map:gcal_discord", '{"first":"other"}'),
])
def test_untrusted_index_stops_reminders_before_any_post(key, raw):
    env = make_env()
    configure(env)
    env.STATE_KV.data[key] = raw
    sent = []

    async def send(_env, channel, content, **kwargs):
        sent.append(channel)
        return True

    result = asyncio.run(jobs._run_reminder_events(
        env, StateStore(env), [make_event("meeting", "勉強会"), make_event("other", "交流会")],
        now_utc=NOW_UTC, return_detail=True, send_message=send,
    ))
    assert result == {"ok": False, "error": "event_settings_registry_invalid"}
    assert not sent and "reminder_cache" not in env.STATE_KV.data


def test_missing_mapping_at_first_save_never_uses_default_reminder_channel():
    env = make_env()
    state = StateStore(env)
    asyncio.run(state.put_json("sync:google_recurring", {
        "version": 1, "calendar_id": "calendar", "series": {"series": {"selected_id": "first"}},
    }))
    asyncio.run(state.save_series_rule("series", 0, EventOptions(reminder_channel="201")))
    sent = []

    async def send(_env, channel, content, **kwargs):
        sent.append(channel)
        return True

    def remind():
        return asyncio.run(jobs._run_reminder_events(
            env, StateStore(env), [make_event("meeting", "勉強会")], now_utc=NOW_UTC, send_message=send,
        ))

    assert not remind() and not sent
    assert "reminder_cache" not in env.STATE_KV.data
    asyncio.run(state.set_gcal_discord_map({"first": "meeting"}))
    assert remind() and sent == ["201"]


def test_failed_series_reminder_retries_without_repeating_successful_event() -> None:
    env = make_env()
    configure(env)
    events = [make_event("meeting", "定例会"), make_event("normal", "交流会")]
    channels = []

    async def send_message(_env, channel_id, content, allowed_mentions=None):
        channels.append(channel_id)
        return len(channels) != 1

    first = asyncio.run(jobs._run_reminder_events(
        env, StateStore(env), events, now_utc=NOW_UTC,
        return_detail=True, send_message=send_message,
    ))
    assert first == {"ok": False, "failed_count": 1, "failed_event_ids": ["meeting"]}
    assert set(json.loads(env.STATE_KV.data["reminder_cache"])) == {"normal"}

    second = asyncio.run(jobs._run_reminder_events(
        env, StateStore(env), events, now_utc=NOW_UTC,
        return_detail=True, send_message=send_message,
    ))
    assert second == {"ok": True, "failed_count": 0, "failed_event_ids": []}
    assert channels == ["201", "reminder-channel", "201"]


@pytest.mark.parametrize("meeting_channel", [None, "", "legacy"])
def test_meeting_name_uses_normal_reminder_channel(meeting_channel) -> None:
    env = make_env()
    env.REGULAR_MEETING_CHANNEL_ID = meeting_channel
    channels = []

    async def send_message(_env, channel_id, content, allowed_mentions=None):
        channels.append(channel_id)
        return True

    result = asyncio.run(jobs._run_reminder_events(
        env, StateStore(env), [make_event("meeting", "定例会")], now_utc=NOW_UTC,
        return_detail=True, send_message=send_message,
    ))

    assert isinstance(result, dict) and result["ok"] is True
    assert channels == ["reminder-channel"]


def test_reminder_job_without_default_notifies_only_configured_series(monkeypatch) -> None:
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW_UTC

    env = make_env()
    env.REMINDER_CHANNEL_ID = ""
    configure(env)
    channels = []

    async def list_events(_env):
        return [make_event("normal", "交流会"), make_event("meeting", "定例会")]

    async def send_message(_env, channel_id, content, allowed_mentions=None):
        channels.append(channel_id)
        return True

    monkeypatch.setattr(jobs, "datetime", FixedDateTime)
    monkeypatch.setattr(jobs, "_list_discord_events", list_events)
    monkeypatch.setattr(jobs, "_discord_send_message", send_message)
    result = asyncio.run(jobs.run_day_before_reminder_job(env, StateStore(env), return_detail=True))

    assert result == {"ok": True, "failed_count": 0, "failed_event_ids": [], "listed_count": 2}
    assert channels == ["201"]
    assert set(json.loads(env.STATE_KV.data["reminder_cache"])) == {f"google:{settings_scope(env)}:first"}


def test_meeting_reminders_outside_window_are_not_sent() -> None:
    env = make_env()
    channels = []

    async def send_message(_env, channel_id, content, allowed_mentions=None):
        channels.append(channel_id)
        return True

    result = asyncio.run(jobs._run_reminder_events(
        env, StateStore(env), [make_event("meeting", "定例会", minutes=15)],
        now_utc=NOW_UTC, return_detail=True, send_message=send_message,
    ))

    assert isinstance(result, dict) and result["ok"] is True
    assert channels == []
    assert "reminder_cache" not in env.STATE_KV.data


@pytest.mark.parametrize("hour", [0, 9, 23])
@pytest.mark.parametrize("offset,expected", [(-1, False), (0, True), (14, True), (15, False)])
def test_same_day_uses_jst_window_and_deduplicates_recreated_event(hour, offset, expected):
    env = make_env()
    options = EventOptions(same_day=True, hour=hour, creation=False, reminder_channel="202")
    target = datetime(2026, 11, 27, hour, tzinfo=timezone(timedelta(hours=9)))
    now = (target + timedelta(minutes=offset)).astimezone(timezone.utc)
    sent = []

    async def send(_env, channel, content, **kwargs):
        sent.append((channel, content))
        return True

    for event_id in ("meeting", "recreated"):
        configure(env, options, event_id=event_id)
        event = {"id": event_id, "scheduled_start_time": (target + timedelta(minutes=30)).isoformat()}
        assert asyncio.run(jobs._run_reminder_events(env, StateStore(env), [event], now_utc=now, send_message=send))
    assert len(sent) == int(expected)
    if expected:
        assert sent[0][0] == "202" and "本日開催" in sent[0][1]


@pytest.mark.parametrize("options,all_day,expected", [
    (EventOptions(same_day=True), False, False), (EventOptions(same_day=True), True, True),
    (EventOptions(same_day=True, reminder=False), True, False),
    (EventOptions(same_day=True, discord=False), True, False),
])
def test_same_day_skips_started_timed_events_and_disabled_notifications(options, all_day, expected):
    env = make_env()
    configure(env, options, all_day=all_day)
    sent = []

    async def send(_env, channel, content, **kwargs):
        sent.append(channel)
        return True

    now = datetime.fromisoformat("2026-11-27T09:05:00+09:00")
    event = {"id": "meeting", "scheduled_start_time": "2026-11-27T00:00:00Z"}
    assert asyncio.run(jobs._run_reminder_events(env, StateStore(env), [event], now_utc=now, send_message=send))
    assert len(sent) == int(expected)
