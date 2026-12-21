"""Google起点の単発予定のNotion日時編集を同期経路全体で検証する。"""

import json
from copy import deepcopy
from urllib.parse import urlparse

import pytest

import google_schedule_update
from tests.test_google_recurring_end_to_end import CALENDAR_PATH, response
from tests.test_google_sync_pipeline import QUEUE
from tests.test_notion_schedule_end_to_end import REQUESTED_START, ScheduleScenario, instant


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
def test_single_notion_edit_retries_notification_without_repatching_google(monkeypatch, next_only):
    scenario = SingleScheduleScenario(monkeypatch)
    scenario.worker.env.GOOGLE_RECURRING_NEXT_ONLY = next_only
    # 全回展開の旧構成では、選出台帳を使うシリーズ設定も無効にする。
    scenario.worker.env.EVENT_SETTINGS_ENABLED = next_only
    scenario.run_manual()
    prior_ordinary_writes = scenario.ordinary_google_writes
    assert prior_ordinary_writes == 1
    scenario.edit_date()
    scenario.fail_next_notification = True

    status, result = scenario.manual()
    assert status == 500, result
    assert result["notion_schedule"]["completed"] == 1
    assert len(scenario.schedule_patches) == len(scenario.messages) == 1

    scenario.run_cron()

    expected_start = instant(REQUESTED_START)
    assert len(scenario.schedule_patches) == 1
    assert scenario.ordinary_google_writes == prior_ordinary_writes
    assert instant(scenario.source["start"]["dateTime"]) == expected_start
    assert list(scenario.discord) == ["discord-1"]
    assert instant(scenario.discord["discord-1"]["scheduled_start_time"]) == expected_start
    assert instant(scenario.page["properties"]["日時"]["date"]["start"]) == expected_start
    assert instant(scenario.notion["page-2"]["properties"]["日時"]["date"]["start"]) == expected_start
    assert "変更後の日時" not in scenario.page["properties"]
    assert "反映状態" not in scenario.page["properties"]
    assert [message["channel"] for message in scenario.messages] == ["default-channel", "default-channel"]
    assert "日程が変更" in scenario.messages[-1]["content"]
    assert f"<t:{int(expected_start.timestamp())}:F>" in scenario.messages[-1]["content"]


def test_single_google_only_edit_keeps_existing_notification_behavior(monkeypatch):
    scenario = SingleScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.edit_on_google()

    scenario.run_cron()

    assert instant(scenario.discord["discord-1"]["scheduled_start_time"]) == instant(scenario.source["start"]["dateTime"])
    assert len(scenario.messages) == 1
    assert scenario.schedule_patches == []


@pytest.mark.parametrize("listing", ["latest", "missing", "stale"])
def test_single_notion_edit_replaces_queued_old_date(monkeypatch, listing):
    scenario = SingleScheduleScenario(monkeypatch)
    scenario.run_manual()
    prior_ordinary_writes = scenario.ordinary_google_writes
    old_event = deepcopy(scenario.source)
    scenario.worker.env.STATE_KV.data[QUEUE] = json.dumps([old_event])
    scenario.edit_date()
    if listing != "latest":
        original_google_api = scenario.google_api

        def delayed_listing(method, path, query, body):
            if method == "GET" and path == CALENDAR_PATH:
                return response({"items": [old_event] if listing == "stale" else []})
            return original_google_api(method, path, query, body)

        monkeypatch.setattr(scenario, "google_api", delayed_listing)

    scenario.run_manual()

    expected_start = instant(REQUESTED_START)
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
def test_single_notion_edit_cannot_change_untrusted_google_event(monkeypatch, untrusted):
    scenario = SingleScheduleScenario(monkeypatch)
    scenario.run_manual()
    if untrusted == "discord_origin":
        scenario.source["extendedProperties"] = {"private": {
            "ie_origin": "discord", "ie_discord_event_id": "discord-1",
        }}
    else:
        scenario.worker.env.STATE_KV.data["map:gcal_discord"] = "{}"
    scenario.edit_date()

    scenario.run_cron()

    assert scenario.schedule_patches == []
    assert len(scenario.messages) == 1


def test_blank_notion_date_is_restored_without_changing_google(monkeypatch):
    scenario = SingleScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.page["properties"]["日時"] = {"date": None}
    scenario.google_changes = []

    status, result = scenario.manual()

    assert status == 200, result
    assert result["notion_schedule"]["invalid"] == 1
    assert instant(scenario.page["properties"]["日時"]["date"]["start"]) == instant(
        scenario.source["start"]["dateTime"],
    )
    assert scenario.schedule_patches == []
    assert len(scenario.messages) == 1


def test_second_notion_edit_during_google_write_survives_projection(monkeypatch):
    scenario = SingleScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.edit_date()
    newer_start = "2099-04-13T15:00:00+09:00"
    newer_end = "2099-04-13T16:00:00+09:00"
    original_fetch = google_schedule_update.fetch

    async def edit_while_google_writes(url, options):
        result = await original_fetch(url, options)
        if options["method"] == "PATCH" and len(scenario.schedule_patches) == 1:
            scenario.edit_date(newer_start, newer_end)
        return result

    monkeypatch.setattr(google_schedule_update, "fetch", edit_while_google_writes)
    scenario.run_manual()

    assert len(scenario.schedule_patches) == 1
    assert instant(scenario.source["start"]["dateTime"]) == instant(REQUESTED_START)
    assert instant(scenario.page["properties"]["日時"]["date"]["start"]) == instant(newer_start)

    scenario.run_manual()

    assert len(scenario.schedule_patches) == 2
    assert instant(scenario.source["start"]["dateTime"]) == instant(newer_start)
    assert instant(scenario.discord["discord-1"]["scheduled_start_time"]) == instant(newer_start)
    assert len(scenario.messages) == 3


def test_external_notion_date_does_not_update_google(monkeypatch):
    scenario = SingleScheduleScenario(monkeypatch)
    scenario.run_manual()
    scenario.notion["page-2"]["properties"]["日時"] = {
        "date": {"start": REQUESTED_START, "end": "2099-04-13T13:00:00+09:00"},
    }
    scenario.google_changes = []

    scenario.run_manual()

    assert scenario.schedule_patches == []
    assert instant(scenario.source["start"]["dateTime"]) != instant(REQUESTED_START)
    assert len(scenario.messages) == 1
