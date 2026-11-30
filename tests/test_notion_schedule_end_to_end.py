"""内部Notionの日時編集をGoogle・Discordへ反映する経路を代替APIで検証する。"""

import asyncio
import json
from datetime import datetime
from urllib.parse import urlparse

from notion_schedule_store import schedule_baseline_key
from tests.fakes import Request, make_sync_coordinator_namespace
from tests.test_google_recurring_end_to_end import CALENDAR_PATH, RecurringScenario, response


INTERNAL_DB = "11111111-1111-4111-8111-111111111111"
REQUESTED_START = "2099-04-13T12:00:00+09:00"
REQUESTED_END = "2099-04-13T13:00:00+09:00"


class ScheduleScenario(RecurringScenario):
    def __init__(self, monkeypatch):
        super().__init__(monkeypatch)
        import google_schedule_update
        import notion_schedule_requests
        import notion_schedule_store

        self.worker.env.NOTION_EVENT_INTERNAL_ID = INTERNAL_DB
        self.worker.env.NOTION_SCHEDULE_REQUESTS_ENABLED = "true"
        self.worker.env.SYNC_COORDINATOR = make_sync_coordinator_namespace()
        self.instances["first"]["etag"] = '"original-version"'
        self.schedule_patches = []
        self.fail_next_notification = False
        self.request_queries = 0

        async def google_token(*_args):
            return "test-google"

        monkeypatch.setattr(google_schedule_update, "fetch", self.fetch)
        monkeypatch.setattr(notion_schedule_store, "fetch", self.fetch)
        monkeypatch.setattr(notion_schedule_requests, "get_google_access_token", google_token)

    @property
    def page(self):
        return self.notion["page-1"]

    def edit_date(self, start=REQUESTED_START, end=REQUESTED_END):
        self.page["properties"]["日時"] = {"date": {"start": start, "end": end}}
        self.google_changes = []

    async def fetch(self, url, options):
        body = json.loads(options.get("body") or "{}")
        target = urlparse(url)
        if target.hostname == "api.notion.com" and target.path.endswith("/query"):
            if "sorts" in body:
                assert target.path == f"/v1/databases/{INTERNAL_DB}/query"
                assert body["sorts"] == [{"timestamp": "last_edited_time", "direction": "descending"}]
                assert "filter" not in body
                self.request_queries += 1
                await self.assert_lock_held()
                return response({"results": [
                    page for page in self.notion.values()
                    if page["parent"]["database_id"] == INTERNAL_DB
                ], "has_more": False})
        if target.hostname == "www.googleapis.com" and options.get("method") == "PATCH" and "start" in body:
            assert target.path == CALENDAR_PATH + "/first" and set(body) == {"start", "end"}
            await self.assert_lock_held()
            instance = self.instances["first"]
            assert options["headers"]["If-Match"] == instance["etag"]
            self.schedule_patches.append(body)
            instance.update(body, etag='"changed-version"', updated="2099-04-13T00:30:00Z")
            self.google_changes = [instance]
            return response(instance)
        if (self.fail_next_notification and target.hostname == "discord.com"
                and options.get("method") == "POST" and target.path.endswith("/messages")):
            self.fail_next_notification = False
            return response({}, status=503)
        return await super().fetch(url, options)

    async def assert_lock_held(self):
        status = await self.worker._sync_lock_status()
        assert status["ok"] is True and status["lock"]["owner"]

    def manual(self):
        async def invoke():
            result = await self.worker.fetch(Request(
                "https://example.test/sync/all", method="POST",
                headers={"Authorization": "Bearer test-worker"},
            ))
            return result.status, json.loads(await result.text())

        return asyncio.run(invoke())

def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_failed_notification_retries_without_reapplying_notion_calendar_edit(monkeypatch):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.edit_date()
    scenario.fail_next_notification = True

    failed_status, failed_result = scenario.manual()
    assert failed_status == 500, failed_result
    assert failed_result["notion_schedule"]["completed"] == 1
    assert len(scenario.schedule_patches) == 1
    assert len(scenario.messages) == 1

    scenario.run_cron()

    expected_start = instant(REQUESTED_START)
    assert instant(scenario.instances["first"]["start"]["dateTime"]) == expected_start
    assert instant(scenario.discord["discord-1"]["scheduled_start_time"]) == expected_start
    assert instant(scenario.page["properties"]["日時"]["date"]["start"]) == expected_start
    assert scenario.request_queries >= 2
    assert len(scenario.schedule_patches) == 1
    assert len(scenario.messages) == 2 and scenario.messages[-1]["channel"] == "meeting-channel"
    assert "日程が変更" in scenario.messages[-1]["content"]


def test_notion_edit_does_not_overwrite_a_newer_google_schedule(monkeypatch):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.edit_date()
    first = scenario.instances["first"]
    first.update(
        start={"dateTime": "2099-04-13T14:00:00+09:00"},
        end={"dateTime": "2099-04-13T15:00:00+09:00"},
        etag='"different-version"', updated="2099-04-13T00:30:00Z",
    )
    # Google差分が先に消化されていても、Googleの現在値で復元する。
    scenario.google_changes = []
    status, result = scenario.manual()

    assert status == 200, result
    assert result["notion_schedule"]["conflicts"] == 1
    assert scenario.schedule_patches == []
    google_start = instant(first["start"]["dateTime"])
    assert google_start != instant(REQUESTED_START)
    assert instant(scenario.discord["discord-1"]["scheduled_start_time"]) == google_start
    assert instant(scenario.page["properties"]["日時"]["date"]["start"]) == google_start


def test_legacy_notion_row_is_seeded_from_google_before_accepting_edits(monkeypatch):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    state = scenario.worker.env.STATE_KV.data
    key = schedule_baseline_key("page-1")
    del state[key]

    scenario.edit_date()
    status, result = scenario.manual()

    google_start = instant(scenario.instances["first"]["start"]["dateTime"])
    assert status == 200, result
    assert result["notion_schedule"]["conflicts"] == 1
    assert scenario.schedule_patches == []
    assert key in state
    assert instant(scenario.page["properties"]["日時"]["date"]["start"]) == google_start
    assert len(scenario.messages) == 1

    scenario.edit_date()
    scenario.run_manual()
    assert len(scenario.schedule_patches) == 1
    assert instant(scenario.instances["first"]["start"]["dateTime"]) == instant(REQUESTED_START)
