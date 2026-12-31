"""Googleの繰り返し予定を取得からDiscord通知まで外部通信なしで検証する。"""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

import discord_notion_sync
import google_apply_sync
import google_calendar_sync
from entry import Default
from google_recurring import RECURRING_STATE_KEY
from tests.conftest import Response
from tests.fakes import MemoryKV, Request, make_sync_coordinator_namespace


CALENDAR_PATH = "/calendar/v3/calendars/test-calendar/events"
SERIES_UID = "test-series@example.test"
DISCORD_EVENTS_PATH = "/api/v10/guilds/test-guild/scheduled-events"


def occurrence(event_id, start, end):
    return {
        "id": event_id, "status": "confirmed", "summary": "運営定例会",
        "iCalUID": SERIES_UID, "recurringEventId": "test-series",
        "originalStartTime": {"dateTime": start},
        "start": {"dateTime": start}, "end": {"dateTime": end},
        "updated": "2099-04-10T12:00:00Z",
    }


def response(data, status=200):
    return Response(json.dumps(data), status=status)


class RecurringScenario:
    def __init__(self, monkeypatch):
        self.worker = Default()
        self.worker.env = SimpleNamespace(
            STATE_KV=MemoryKV(), GOOGLE_CALENDAR_ID="test-calendar",
            GOOGLE_RECURRING_NEXT_ONLY="true", KV_SYNC_COOLDOWN_ENABLED="false",
            SYNC_ALL_INCLUDE_DISCORD_NOTION="true", DISCORD_TO_GOOGLE_SYNC_ENABLED="true",
            DISCORD_TOKEN="test-discord", DISCORD_GUILD_ID="test-guild",
            NOTION_TOKEN="test-notion", NOTION_EVENT_INTERNAL_ID="internal-db",
            NOTION_EVENT_ID="public-db", INTERNAL_API_TOKEN="test-worker",
            EVENT_CREATE_CHANNEL_ID="default-channel", EVENT_CREATE_ROLE_ID="test-role",
            EVENT_SETTINGS_ENABLED="true", SYNC_COORDINATOR=make_sync_coordinator_namespace(),
            CRON_ENABLE_QA="false", CRON_ENABLE_REMINDER="false", CRON_ENABLE_AUTO_CLEAN="false",
        )
        self.now = datetime.fromisoformat("2099-04-13T09:00:00+09:00")
        self.instances = {
            "first": occurrence("first", "2099-04-13T10:00:00+09:00", "2099-04-13T11:00:00+09:00"),
            "second": occurrence("second", "2099-04-20T10:00:00+09:00", "2099-04-20T11:00:00+09:00"),
            "third": occurrence("third", "2099-04-27T10:00:00+09:00", "2099-04-27T11:00:00+09:00"),
        }
        self.google_changes = [{
            "id": "test-series", "iCalUID": SERIES_UID, "status": "confirmed",
            "recurrence": ["RRULE:FREQ=WEEKLY"], "updated": "2099-04-10T12:00:00Z",
        }]
        self.notion = {}
        self.discord = {}
        self.discord_serial = 0
        self.deletes = []
        self.delete_status = 204
        self.messages = []

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return self.now.astimezone(tz) if tz else self.now.replace(tzinfo=None)

        async def google_token(*_args):
            return "test-google"

        monkeypatch.setattr(google_calendar_sync, "datetime", Clock)
        for module in (google_calendar_sync, google_apply_sync, discord_notion_sync):
            monkeypatch.setattr(module, "fetch", self.fetch)
            monkeypatch.setattr(module, "get_google_access_token", google_token)

    async def fetch(self, url, options):
        target = urlparse(url)
        method = options.get("method")
        body = json.loads(options.get("body") or "{}")
        if target.hostname == "www.googleapis.com":
            return self.google_api(method, target.path, parse_qs(target.query), body)
        if target.hostname == "api.notion.com":
            return self.notion_api(method, target.path, body)
        if target.hostname == "discord.com":
            return self.discord_api(method, target.path, body)
        raise AssertionError((method, url))

    def google_api(self, method, path, query, body):
        if method == "GET" and path == CALENDAR_PATH:
            if query.get("singleEvents") == ["false"]:
                return response({"items": self.google_changes})
            assert query["singleEvents"] == ["true"]
            assert query.get("iCalUID") == [SERIES_UID] and query.get("orderBy") == ["startTime"]
            cutoff = datetime.fromisoformat(query["timeMin"][0].replace("Z", "+00:00"))
            instances = sorted(self.instances.values(), key=lambda event: event["start"]["dateTime"])
            return response({"items": [
                event for event in instances if datetime.fromisoformat(event["end"]["dateTime"]) > cutoff
            ]})
        if path.startswith(CALENDAR_PATH + "/"):
            instance = self.instances[path.rsplit("/", 1)[1]]
            if method == "GET":
                return response(instance)
            if method == "PATCH":
                assert set(body) == {"extendedProperties"}
                instance.update(body)
                return response(instance)
        raise AssertionError((method, path))

    def notion_api(self, method, path, body):
        if path.startswith("/v1/databases/") and path.endswith("/query"):
            database = path.split("/")[3]
            query = body["filter"]
            return response({"results": [
                page for page in self.notion.values() if page["parent"]["database_id"] == database
                and not page.get("archived")
                and google_apply_sync._notion_extract_rich_text(page, query["property"]) == query["rich_text"]["equals"]
            ]})
        if path == "/v1/pages" and method == "POST":
            page_id = f"page-{len(self.notion) + 1}"
            self.notion[page_id] = {"id": page_id, **body}
            return response(self.notion[page_id], status=201)
        if path.startswith("/v1/pages/"):
            page = self.notion[path.rsplit("/", 1)[1]]
            if method == "PATCH":
                page["properties"].update(body.pop("properties", {}))
                page.update(body)
            else:
                assert method == "GET"
            return response(page)
        raise AssertionError((method, path))

    def discord_api(self, method, path, body):
        if path == DISCORD_EVENTS_PATH:
            if method == "GET":
                return response(list(self.discord.values()))
            assert method == "POST"
            self.discord_serial += 1
            discord_id = f"discord-{self.discord_serial}"
            self.discord[discord_id] = {"id": discord_id, "status": 1, **body}
            return response(self.discord[discord_id])
        if path.startswith(DISCORD_EVENTS_PATH + "/") and method == "GET":
            event = self.discord.get(path.rsplit("/", 1)[1])
            return response(event or {}, 200 if event else 404)
        if path.startswith(DISCORD_EVENTS_PATH + "/") and method == "DELETE":
            event_id = path.rsplit("/", 1)[1]
            self.deletes.append(event_id)
            if self.delete_status in (204, 404):
                self.discord.pop(event_id, None)
            return response({}, self.delete_status)
        if path.startswith(DISCORD_EVENTS_PATH + "/") and method == "PATCH":
            event = self.discord[path.rsplit("/", 1)[1]]
            event.update(body)
            return response(event)
        if path.startswith("/api/v10/channels/") and path.endswith("/messages") and method == "POST":
            self.messages.append({"channel": path.split("/")[4], **body})
            return response({"id": f"message-{len(self.messages)}"})
        if "/reactions/" in path and method == "PUT":
            return Response("", status=204)
        raise AssertionError((method, path))

    def run_manual(self):
        async def invoke():
            result = await self.worker.fetch(Request(
                "https://example.test/sync/all", method="POST",
                headers={"Authorization": "Bearer test-worker"},
            ))
            assert result.status == 200, await result.text()

        asyncio.run(invoke())

    def run_cron(self):
        result = asyncio.run(self.worker.scheduled(None, self.worker.env, None))
        assert result == [{"path": "/sync/all", "ok": True, "status": 200}]

    def notion_google_ids(self):
        def ids(database):
            return [google_apply_sync._notion_extract_rich_text(page, "GoogleイベントID") for page in self.notion.values()
                    if page["parent"]["database_id"] == database and not page.get("archived")]

        assert ids("internal-db") == ids("public-db")
        return ids("internal-db")


@pytest.mark.parametrize("refresh", ["none", "parent_change", "legacy_schedule"])
def test_meeting_advances_at_start_time_next_day(monkeypatch, refresh):
    scenario = RecurringScenario(monkeypatch)
    scenario.run_manual()
    assert scenario.notion_google_ids() == ["first"]
    assert list(scenario.discord) == ["discord-1"]

    kv = scenario.worker.env.STATE_KV.data
    if refresh == "parent_change":
        scenario.google_changes[0]["updated"] = "2099-04-13T15:10:00Z"
    else:
        scenario.google_changes = []
    if refresh == "legacy_schedule":
        legacy = json.loads(kv[RECURRING_STATE_KEY])
        selected = legacy["series"]["test-series"]
        selected.pop("schedule")
        selected["advance_at"] = "2099-04-13T15:00:00Z"
        kv[RECURRING_STATE_KEY] = json.dumps(legacy)

    scenario.now = datetime.fromisoformat("2099-04-14T09:59:59+09:00")
    scenario.run_cron()
    assert scenario.notion_google_ids() == ["first"]
    assert list(scenario.discord) == ["discord-1"]
    assert len(scenario.messages) == 1
    assert json.loads(kv[RECURRING_STATE_KEY])["series"]["test-series"]["advance_at"] == "2099-04-14T01:00:00Z"

    # 次の回へ進むポーリングで旧回が完了を返しても、Google側の日程を書き換えない。
    scenario.google_changes = []
    scenario.discord["discord-1"]["status"] = 3
    scenario.now = datetime.fromisoformat("2099-04-14T10:00:00+09:00")
    scenario.run_cron()
    assert scenario.notion_google_ids() == ["first", "second"]
    assert [event["status"] for event in scenario.discord.values()] == [3, 1]
    assert [message["channel"] for message in scenario.messages] == ["default-channel", "default-channel"]


def test_earlier_start_advances_without_cancelling_previous_meeting(monkeypatch):
    scenario = RecurringScenario(monkeypatch)
    first = occurrence("first", "2099-04-13T15:00:00+09:00", "2099-04-13T16:00:00+09:00")
    scenario.instances["first"] = first
    scenario.run_manual()

    first.update(
        start={"dateTime": "2099-04-13T09:00:00+09:00"},
        end={"dateTime": "2099-04-13T10:00:00+09:00"},
        updated="2099-04-14T02:00:00Z",
    )
    scenario.google_changes = [first]
    scenario.discord["discord-1"]["status"] = 3
    scenario.now = datetime.fromisoformat("2099-04-14T12:00:00+09:00")
    scenario.run_cron()

    assert scenario.notion_google_ids() == ["first", "second"]
    assert not scenario.notion["page-1"].get("archived")
    assert [event["status"] for event in scenario.discord.values()] == [3, 1]


def test_google_reschedule_updates_existing_meeting_and_notifies_once(monkeypatch):
    scenario = RecurringScenario(monkeypatch)
    scenario.run_manual()
    first = scenario.instances["first"]
    first.update(
        start={"dateTime": "2099-04-13T12:00:00+09:00"},
        end={"dateTime": "2099-04-13T13:00:00+09:00"},
        updated="2099-04-13T00:30:00Z",
    )
    scenario.google_changes = [first]

    scenario.run_manual()
    scenario.run_manual()

    assert list(scenario.discord) == ["discord-1"]
    assert scenario.notion_google_ids() == ["first"]
    expected_start = datetime.fromisoformat(first["start"]["dateTime"])
    discord_start = scenario.discord["discord-1"]["scheduled_start_time"]
    notion_start = scenario.notion["page-1"]["properties"]["日時"]["date"]["start"]
    assert datetime.fromisoformat(discord_start.replace("Z", "+00:00")) == expected_start
    assert datetime.fromisoformat(notion_start.replace("Z", "+00:00")) == expected_start
    assert len(scenario.messages) == 2
    assert scenario.messages[-1]["channel"] == "default-channel"
    assert "日程が変更" in scenario.messages[-1]["content"]
    assert f"<t:{int(expected_start.timestamp())}:F>" in scenario.messages[-1]["content"]
