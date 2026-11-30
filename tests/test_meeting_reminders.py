"""定例会の通知先振分けと前日通知の再試行を外部通信なしで検証する。"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import jobs
from state import StateStore
from tests.fakes import MemoryKV


NOW_UTC = datetime(2026, 11, 27, 6, 0, tzinfo=timezone.utc)


def make_env():
    return SimpleNamespace(
        DISCORD_GUILD_ID="guild-id",
        REMINDER_CHANNEL_ID="reminder-channel",
        REMINDER_ROLE_ID="reminder-role",
        REGULAR_MEETING_CHANNEL_ID="meeting-channel",
        STATE_KV=MemoryKV(),
    )


def make_event(event_id: str, name: str, *, minutes: int = 5) -> dict:
    return {
        "id": event_id,
        "name": name,
        "scheduled_start_time": (NOW_UTC + timedelta(hours=24, minutes=minutes)).isoformat(),
    }


def test_reminders_route_meetings_and_normal_events_once() -> None:
    env = make_env()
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

    assert [channel for channel, _, _ in sent] == ["meeting-channel", "reminder-channel"]
    assert "イベント名: 11月定例会" in sent[0][1]
    assert all(mentions == {"parse": [], "roles": ["reminder-role"], "replied_user": False}
               for _, _, mentions in sent)
    assert set(json.loads(env.STATE_KV.data["reminder_cache"])) == {"meeting", "normal"}


def test_failed_meeting_reminder_retries_without_repeating_successful_event() -> None:
    env = make_env()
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
    assert channels == ["meeting-channel", "reminder-channel", "meeting-channel"]


@pytest.mark.parametrize("meeting_channel", [None, "", " \t "])
def test_unset_meeting_channel_uses_normal_reminder_channel(meeting_channel) -> None:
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


def test_reminder_job_with_only_meeting_channel_notifies_only_meeting(monkeypatch) -> None:
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW_UTC

    env = make_env()
    env.REMINDER_CHANNEL_ID = ""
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
    assert channels == ["meeting-channel"]
    assert set(json.loads(env.STATE_KV.data["reminder_cache"])) == {"meeting"}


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
