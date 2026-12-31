"""開始済み予定と外部 Notion の仮 ID を Discord 同期で区別する。"""

import json

import pytest

import google_apply_sync as apply
from tests.test_google_meeting_visibility import EXTERNAL_DB, INTERNAL_DB, VisibilityScenario
from tests.test_google_sync_pipeline import QUEUE, event


PAST_START = {"dateTime": "2020-02-01T12:00:00Z"}
PAST_END = {"dateTime": "2020-02-01T13:00:00Z"}
NUMERIC_GOOGLE_ID = "123456789012345678"
DISCORD_ID = "123456789012345679"


@pytest.mark.parametrize(("google_id", "has_public_page"), [
    ("google-ended", False),
    ("google-ended", True),
    (NUMERIC_GOOGLE_ID, True),
])
def test_ended_event_leaves_queue_and_allows_next_event(monkeypatch, google_id, has_public_page):
    scenario = VisibilityScenario(monkeypatch)
    scenario.env.GOOGLE_APPLY_MAX_EVENTS_PER_RUN = "1"
    if has_public_page:
        scenario.seed_page("public", EXTERNAL_DB, google_id, message_id=google_id)
    ended = event(google_id, start=PAST_START, end=PAST_END)
    upcoming = event("google-upcoming")
    scenario.env.STATE_KV.data[QUEUE] = json.dumps([ended, upcoming])

    result = scenario.run()

    assert result["ok"] is True
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == [upcoming]
    assert not scenario.discord
    assert {page["parent"]["database_id"] for page in scenario.pages.values()} == {EXTERNAL_DB}

    assert scenario.run()["ok"] is True
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == []
    assert [request for request in scenario.calls if request[0] == "discord"] == [("discord", "POST")]


def test_started_event_still_syncs_notion_without_creating_discord_event(monkeypatch):
    scenario = VisibilityScenario(monkeypatch)

    result = scenario.run(event("google-started", start=PAST_START))

    assert result["ok"] is True
    assert {page["parent"]["database_id"] for page in scenario.pages.values()} == {INTERNAL_DB, EXTERNAL_DB}
    assert not any(request[0] == "discord" for request in scenario.calls)


def test_upcoming_event_with_numeric_google_placeholder_creates_discord_event(monkeypatch):
    scenario = VisibilityScenario(monkeypatch)
    scenario.seed_page("public", EXTERNAL_DB, NUMERIC_GOOGLE_ID, message_id=NUMERIC_GOOGLE_ID)

    result = scenario.run(event(NUMERIC_GOOGLE_ID))

    assert result["ok"] is True
    assert [request for request in scenario.calls if request[0] == "discord"] == [("discord", "POST")]
    discord_id = next(iter(scenario.discord))
    assert apply._notion_extract_rich_text(scenario.pages["public"], "メッセージID") == discord_id


@pytest.mark.parametrize(("status", "method"), [("confirmed", "PATCH"), ("cancelled", "DELETE")])
def test_started_event_preserves_update_or_delete_for_existing_discord_id(monkeypatch, status, method):
    scenario = VisibilityScenario(monkeypatch)
    scenario.discord[DISCORD_ID] = {}
    scenario.env.STATE_KV.data["map:gcal_discord"] = json.dumps({"google-linked": DISCORD_ID})

    result = scenario.run(event("google-linked", start=PAST_START, end=PAST_END, status=status))

    assert result["ok"] is True
    assert [request for request in scenario.calls if request[0] == "discord"] == [("discord", method)]


def test_failed_discord_update_keeps_existing_id_on_public_page_for_retry(monkeypatch):
    scenario = VisibilityScenario(monkeypatch)
    scenario.seed_page("public", EXTERNAL_DB, "google-ended", message_id=DISCORD_ID)
    scenario.discord[DISCORD_ID] = {}
    discord_api = apply._discord_api_request

    async def reject_patch(_env, method, path, payload=None):
        assert method == "PATCH" and path.endswith(f"/{DISCORD_ID}")
        return None

    monkeypatch.setattr(apply, "_discord_api_request", reject_patch)
    source = event("google-ended", start=PAST_START, end=PAST_END)

    first = scenario.run(source)

    assert first["ok"] is False
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == [source]
    assert apply._notion_extract_rich_text(scenario.pages["public"], "メッセージID") == DISCORD_ID

    monkeypatch.setattr(apply, "_discord_api_request", discord_api)
    assert scenario.run()["ok"] is True
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == []
    assert [request for request in scenario.calls if request[0] == "discord"] == [("discord", "PATCH")]
