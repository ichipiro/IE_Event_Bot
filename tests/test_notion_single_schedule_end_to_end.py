"""Google起点の単発予定に対するNotion日程申請を同期経路全体で検証する。"""

import json
from copy import deepcopy
from urllib.parse import urlparse

import pytest

from tests.test_google_recurring_end_to_end import CALENDAR_PATH, response
from tests.test_google_sync_pipeline import QUEUE
from tests.test_notion_schedule_end_to_end import (
    CONFLICT,
    DONE,
    IN_PROGRESS,
    REQUEST_STATUS,
    REQUESTED_START,
    ScheduleScenario,
    instant,
)


class SingleScheduleScenario(ScheduleScenario):
    def __init__(self, monkeypatch):
        super().__init__(monkeypatch)
        self.source = self.instances["first"]
        self.source.pop("recurringEventId")
        self.source.pop("originalStartTime")
        self.source["summary"] = "個別打合せ"
        self.instances = {"first": self.source}
        self.google_changes = [self.source]
        self.ordinary_google_writes = 0

    async def fetch(self, url, options):
        # 申請のCASと、既存の通常Discord逆同期の書込みを別々に数える。
        target = urlparse(url)
        if (target.hostname == "www.googleapis.com" and target.path == CALENDAR_PATH + "/first"
                and options.get("method") == "PATCH" and "If-Match" not in options.get("headers", {})):
            body = json.loads(options.get("body") or "{}")
            if "start" in body:
                assert "extendedProperties" in body
                self.source.update(body)
                self.ordinary_google_writes += 1
                return response(self.source)
        return await super().fetch(url, options)

    def google_api(self, method, path, query, body):
        if method == "GET" and path == CALENDAR_PATH and query.get("singleEvents") == ["true"]:
            assert "iCalUID" not in query
            return response({"items": self.google_changes})
        return super().google_api(method, path, query, body)

    def edit_on_google(self):
        self.source.update(
            start={"dateTime": "2099-04-13T14:00:00+09:00"},
            end={"dateTime": "2099-04-13T15:00:00+09:00"},
            etag='"manual-version"', updated="2099-04-13T00:30:00Z",
        )
        self.google_changes = [self.source]


@pytest.mark.parametrize("next_only", ["true", "false"])
def test_single_notion_request_retries_notification_without_repatching_google(monkeypatch, next_only):
    scenario = SingleScheduleScenario(monkeypatch)
    scenario.worker.env.GOOGLE_RECURRING_NEXT_ONLY = next_only
    scenario.run_manual()
    prior_ordinary_writes = scenario.ordinary_google_writes
    assert prior_ordinary_writes == 1
    scenario.submit()
    scenario.fail_next_notification = True

    status, result = scenario.manual()
    assert status == 500, result
    assert scenario.request_status() == IN_PROGRESS
    assert len(scenario.schedule_patches) == len(scenario.messages) == 1

    scenario.run_cron()

    expected_start = instant(REQUESTED_START)
    assert scenario.request_status() == DONE
    assert len(scenario.schedule_patches) == 1
    assert scenario.ordinary_google_writes == prior_ordinary_writes
    assert instant(scenario.source["start"]["dateTime"]) == expected_start
    assert list(scenario.discord) == ["discord-1"]
    assert instant(scenario.discord["discord-1"]["scheduled_start_time"]) == expected_start
    assert instant(scenario.page["properties"]["日時"]["date"]["start"]) == expected_start
    assert instant(scenario.notion["page-2"]["properties"]["日時"]["date"]["start"]) == expected_start
    assert REQUEST_STATUS not in scenario.notion["page-2"]["properties"]
    assert [message["channel"] for message in scenario.messages] == ["default-channel", "default-channel"]
    assert "日程が変更" in scenario.messages[-1]["content"]
    assert f"<t:{int(expected_start.timestamp())}:F>" in scenario.messages[-1]["content"]


def test_single_google_edit_without_notion_request_keeps_existing_notification_behavior(monkeypatch):
    scenario = SingleScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.edit_on_google()

    scenario.run_cron()

    assert instant(scenario.discord["discord-1"]["scheduled_start_time"]) == instant(scenario.source["start"]["dateTime"])
    assert len(scenario.messages) == 1
    assert scenario.schedule_patches == []


@pytest.mark.parametrize("listing", ["latest", "missing", "stale"])
def test_single_notion_request_replaces_queued_old_date(monkeypatch, listing):
    scenario = SingleScheduleScenario(monkeypatch)
    scenario.run_manual()
    prior_ordinary_writes = scenario.ordinary_google_writes
    old_event = deepcopy(scenario.source)
    scenario.worker.env.STATE_KV.data[QUEUE] = json.dumps([old_event])
    scenario.submit()
    if listing != "latest":
        original_google_api = scenario.google_api

        def delayed_listing(method, path, query, body):
            if method == "GET" and path == CALENDAR_PATH:
                return response({"items": [old_event] if listing == "stale" else []})
            return original_google_api(method, path, query, body)

        monkeypatch.setattr(scenario, "google_api", delayed_listing)

    scenario.run_manual()

    expected_start = instant(REQUESTED_START)
    assert scenario.request_status() == DONE
    assert json.loads(scenario.worker.env.STATE_KV.data[QUEUE]) == []
    assert len(scenario.schedule_patches) == 1
    assert scenario.ordinary_google_writes == prior_ordinary_writes
    assert instant(scenario.source["start"]["dateTime"]) == expected_start
    assert instant(scenario.discord["discord-1"]["scheduled_start_time"]) == expected_start
    assert instant(scenario.page["properties"]["日時"]["date"]["start"]) == expected_start
    assert len(scenario.messages) == 2
    assert "日程が変更" in scenario.messages[-1]["content"]
    assert f"<t:{int(expected_start.timestamp())}:F>" in scenario.messages[-1]["content"]


@pytest.mark.parametrize("untrusted", ["discord_origin", "missing_discord_map"])
def test_single_notion_request_cannot_change_untrusted_google_event(monkeypatch, untrusted):
    scenario = SingleScheduleScenario(monkeypatch)
    scenario.run_manual()
    if untrusted == "discord_origin":
        scenario.source["extendedProperties"] = {"private": {
            "ie_origin": "discord", "ie_discord_event_id": "discord-1",
        }}
    else:
        scenario.worker.env.STATE_KV.data["map:gcal_discord"] = "{}"
    scenario.submit()

    scenario.run_cron()

    assert scenario.request_status() == CONFLICT
    assert scenario.schedule_patches == []
    assert len(scenario.messages) == 1
