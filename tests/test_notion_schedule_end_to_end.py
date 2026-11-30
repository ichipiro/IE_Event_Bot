"""内部Notionの日程申請をGoogle・Discordへ反映する経路を代替APIで検証する。"""

import asyncio
import json
from datetime import datetime
from urllib.parse import urlparse

from tests.fakes import Request, make_sync_coordinator_namespace
from tests.test_google_recurring_end_to_end import CALENDAR_PATH, RecurringScenario, response


INTERNAL_DB = "11111111-1111-4111-8111-111111111111"
REQUEST_DATE = "変更後の日時"
REQUEST_STATUS = "反映状態"
PENDING = "反映待ち"
IN_PROGRESS = "反映中"
DONE = "反映済み"
CONFLICT = "競合"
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
        self.notion_statuses = []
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

    def submit(self):
        self.page["properties"].update({
            REQUEST_DATE: {"date": {"start": REQUESTED_START, "end": REQUESTED_END}},
            REQUEST_STATUS: {"status": {"name": PENDING}},
        })
        self.google_changes = []

    async def fetch(self, url, options):
        body = json.loads(options.get("body") or "{}")
        target = urlparse(url)
        if target.hostname == "api.notion.com" and target.path.endswith("/query"):
            clauses = body.get("filter", {}).get("or", [])
            if clauses and clauses[0].get("property") == REQUEST_STATUS:
                assert target.path == f"/v1/databases/{INTERNAL_DB}/query"
                accepted = {clause["status"]["equals"] for clause in clauses}
                assert accepted == {PENDING, IN_PROGRESS}
                self.request_queries += 1
                await self.assert_lock_held()
                return response({"results": [
                    page for page in self.notion.values()
                    if page["properties"].get(REQUEST_STATUS, {}).get("status", {}).get("name") in accepted
                ], "has_more": False})
        if target.hostname == "api.notion.com" and REQUEST_STATUS in body.get("properties", {}):
            assert target.path == "/v1/pages/page-1" and options["method"] == "PATCH"
            assert set(body["properties"]) == {REQUEST_STATUS}
            await self.assert_lock_held()
            self.notion_statuses.append(body["properties"][REQUEST_STATUS]["status"]["name"])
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

    def request_status(self):
        return self.page["properties"][REQUEST_STATUS]["status"]["name"]


def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_failed_notification_keeps_notion_request_in_progress_until_retry(monkeypatch):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.submit()
    scenario.fail_next_notification = True

    failed_status, failed_result = scenario.manual()
    assert failed_status == 500, failed_result
    assert scenario.request_status() == IN_PROGRESS
    assert len(scenario.schedule_patches) == 1
    assert len(scenario.messages) == 1

    scenario.run_cron()

    expected_start = instant(REQUESTED_START)
    assert instant(scenario.instances["first"]["start"]["dateTime"]) == expected_start
    assert instant(scenario.discord["discord-1"]["scheduled_start_time"]) == expected_start
    assert instant(scenario.page["properties"]["日時"]["date"]["start"]) == expected_start
    assert scenario.request_status() == DONE and scenario.request_queries >= 2
    assert len(scenario.schedule_patches) == 1
    assert len(scenario.messages) == 2 and scenario.messages[-1]["channel"] == "meeting-channel"
    assert "日程が変更" in scenario.messages[-1]["content"]
    assert scenario.notion_statuses[-1] == DONE


def test_notion_request_does_not_overwrite_a_newer_google_schedule(monkeypatch):
    scenario = ScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.submit()
    first = scenario.instances["first"]
    first.update(
        start={"dateTime": "2099-04-13T14:00:00+09:00"},
        end={"dateTime": "2099-04-13T15:00:00+09:00"},
        etag='"different-version"', updated="2099-04-13T00:30:00Z",
    )
    scenario.google_changes = [first]

    scenario.run_cron()

    assert scenario.request_status() == CONFLICT
    assert scenario.schedule_patches == []
    google_start = instant(first["start"]["dateTime"])
    assert google_start != instant(REQUESTED_START)
    assert instant(scenario.discord["discord-1"]["scheduled_start_time"]) == google_start
    assert instant(scenario.page["properties"]["日時"]["date"]["start"]) == google_start
