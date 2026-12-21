"""Googleのシリーズ設定で外部Notionから除外し、対応IDを保持する。"""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

import google_apply_sync as apply
from event_settings import EventOptions
from state import StateStore
from tests.fakes import MemoryKV, make_sync_coordinator_namespace
from tests.test_google_sync_pipeline import QUEUE, event


INTERNAL_DB = "11111111-1111-4111-8111-111111111111"
EXTERNAL_DB = "22222222-2222-4222-8222-222222222222"


class VisibilityScenario:
    def __init__(self, monkeypatch):
        self.env = SimpleNamespace(
            STATE_KV=MemoryKV(), NOTION_TOKEN="test-notion",
            NOTION_EVENT_INTERNAL_ID=INTERNAL_DB, NOTION_EVENT_ID=EXTERNAL_DB,
            DISCORD_TOKEN="test-discord", DISCORD_GUILD_ID="test-guild",
        )
        self.pages = {}
        self.discord = {}
        self.calls = []
        self.fail_archive = False
        self.fail_external_query = False
        self.fail_internal_create = False
        self.fail_internal_update = False

        async def get_page(_env, page_id):
            return deepcopy(self.pages.get(page_id))

        async def query(_env, database, value, *, message=False):
            self.calls.append(("query", database))
            if database == EXTERNAL_DB and self.fail_external_query:
                raise RuntimeError("fixed_external_query_failure")
            for page in self.pages.values():
                if page["parent"]["database_id"].replace("-", "") != database.replace("-", "") or page.get("archived"):
                    continue
                actual = apply._notion_extract_rich_text(page, "メッセージID") if message else page.get("google_id")
                if actual == value:
                    return deepcopy(page)
            return None

        async def query_message(env, database, value):
            return await query(env, database, value, message=True)

        async def create(_env, database, **fields):
            self.calls.append(("create", database))
            if database == INTERNAL_DB and self.fail_internal_create:
                return None
            page_id = f"page-{len(self.pages)}"
            self.seed_page(page_id, database, fields["google_event_id"])
            self.pages[page_id].update(fields)
            return page_id

        async def update(_env, page_id, **fields):
            self.calls.append(("update", page_id))
            if self.pages[page_id]["parent"]["database_id"] == INTERNAL_DB and self.fail_internal_update:
                return False
            self.pages[page_id].update(fields)
            if fields.get("message_id"):
                self.pages[page_id]["properties"]["メッセージID"] = {
                    "rich_text": [{"plain_text": fields["message_id"]}],
                }
            return True

        async def archive(_env, page):
            self.calls.append(("archive", page["id"]))
            if self.fail_archive:
                return False
            self.pages[page["id"]]["archived"] = True
            return True

        async def discord_api(_env, method, path, payload=None):
            self.calls.append(("discord", method))
            if method == "POST":
                discord_id = f"discord-{len(self.discord)}"
                self.discord[discord_id] = deepcopy(payload)
                return {"id": discord_id}
            discord_id = path.rsplit("/", 1)[-1]
            assert discord_id in self.discord
            if method == "DELETE":
                del self.discord[discord_id]
                return {}
            self.discord[discord_id] = deepcopy(payload)
            return {"id": discord_id}

        for name, callback in {
            "_notion_get_page": get_page, "_notion_query_by_google_event_id": query,
            "_notion_query_by_message_id": query_message, "_notion_create_event": create,
            "_notion_update_event": update, "_notion_archive_page": archive,
            "_discord_api_request": discord_api,
        }.items():
            monkeypatch.setattr(apply, name, callback)

    def private_series(self):
        self.env.EVENT_SETTINGS_ENABLED = self.env.GOOGLE_RECURRING_NEXT_ONLY = "true"
        self.env.GOOGLE_CALENDAR_ID = "test-calendar"
        self.env.SYNC_COORDINATOR = make_sync_coordinator_namespace()
        asyncio.run(StateStore(self.env).save_series_rule("private", 0, EventOptions(public=False)))

    def seed_page(self, page_id, database, google_id="google-event", *, message_id=""):
        self.pages[page_id] = {
            "id": page_id, "parent": {"database_id": database}, "google_id": google_id,
            "properties": {
                "メッセージID": {"rich_text": [{"plain_text": message_id}]},
                "GoogleイベントID": {"rich_text": [{"plain_text": google_id}]},
            },
        }

    def seed_external_map(self, page_id):
        self.env.STATE_KV.data["map:gcal_notion"] = json.dumps({
            "internal": {}, "external": {"google-event": page_id},
        })

    def run(self, *events):
        return asyncio.run(apply.apply_google_events(self.env, StateStore(self.env), list(events)))


def test_private_series_syncs_internal_and_discord_without_public_page(monkeypatch):
    scenario = VisibilityScenario(monkeypatch)
    scenario.private_series()
    result = scenario.run(event("google-event", summary="交流会", recurringEventId="private"))

    assert result["ok"] is True
    assert ("create", EXTERNAL_DB) not in scenario.calls
    assert len(scenario.pages) == len(scenario.discord) == 1
    assert next(iter(scenario.pages.values()))["parent"]["database_id"] == INTERNAL_DB
    assert json.loads(scenario.env.STATE_KV.data["map:gcal_notion"])["external"] == {}


@pytest.mark.parametrize("name", ["定例会", "交流会"])
def test_default_publication_is_independent_of_name(monkeypatch, name):
    scenario = VisibilityScenario(monkeypatch)
    scenario.private_series()
    assert scenario.run(event("google-event", summary=name, recurringEventId="other"))["ok"] is True
    assert ("create", EXTERNAL_DB) in scenario.calls


def test_existing_public_meeting_is_archived_without_later_writeback(monkeypatch):
    scenario = VisibilityScenario(monkeypatch)
    scenario.seed_page("public", EXTERNAL_DB, message_id="discord-existing")
    scenario.seed_external_map("public")
    scenario.discord["discord-existing"] = {}

    scenario.private_series()
    assert scenario.run(event("google-event", summary="定例会", recurringEventId="private"))["ok"] is True
    assert scenario.pages["public"]["archived"] is True
    assert ("update", "public") not in scenario.calls
    assert ("discord", "POST") not in scenario.calls
    assert json.loads(scenario.env.STATE_KV.data["map:gcal_notion"])["external"] == {}


@pytest.mark.parametrize("flag", ["archived", "in_trash"])
def test_already_hidden_public_page_does_not_need_another_archive(monkeypatch, flag):
    scenario = VisibilityScenario(monkeypatch)
    scenario.seed_page("public", EXTERNAL_DB, message_id="discord-existing")
    scenario.pages["public"][flag] = True
    scenario.seed_external_map("public")
    scenario.discord["discord-existing"] = {}
    scenario.fail_archive = True

    scenario.private_series()
    assert scenario.run(event("google-event", summary="定例会", recurringEventId="private"))["ok"] is True
    assert ("archive", "public") not in scenario.calls
    assert ("update", "public") not in scenario.calls


def test_unconfigured_external_database_keeps_existing_map(monkeypatch):
    scenario = VisibilityScenario(monkeypatch)
    scenario.env.NOTION_EVENT_ID = ""
    scenario.seed_external_map("public")

    assert scenario.run(event("google-event", summary="定例会"))["ok"] is True
    assert json.loads(scenario.env.STATE_KV.data["map:gcal_notion"])["external"] == {
        "google-event": "public",
    }


@pytest.mark.parametrize("failure", ["create", "update"])
def test_public_archive_precedes_internal_failure_and_retains_discord_id(monkeypatch, failure):
    scenario = VisibilityScenario(monkeypatch)
    scenario.seed_page("public", EXTERNAL_DB, message_id="discord-existing")
    scenario.seed_external_map("public")
    scenario.discord["discord-existing"] = {}
    if failure == "create":
        scenario.fail_internal_create = True
    else:
        scenario.seed_page("internal", INTERNAL_DB)
        scenario.fail_internal_update = True
    scenario.private_series()
    source = event("google-event", summary="定例会", recurringEventId="private")

    first = scenario.run(source)
    assert first["ok"] is False and first["pending_events"] == 1
    assert scenario.pages["public"]["archived"] is True
    assert json.loads(scenario.env.STATE_KV.data["map:gcal_discord"])["google-event"] == "discord-existing"
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == [source]

    scenario.fail_internal_create = scenario.fail_internal_update = False
    assert scenario.run()["ok"] is True
    assert ("update", "public") not in scenario.calls
    assert ("discord", "POST") not in scenario.calls
    assert set(scenario.discord) == {"discord-existing"}


@pytest.mark.parametrize("failure", ["archive", "external_query"])
def test_public_failure_keeps_queue_until_recovery(monkeypatch, failure):
    scenario = VisibilityScenario(monkeypatch)
    scenario.seed_page("public", EXTERNAL_DB)
    if failure == "archive":
        scenario.fail_archive = True
    else:
        scenario.fail_external_query = True
    scenario.private_series()
    source = event("google-event", summary="定例会", recurringEventId="private")

    first = scenario.run(source)
    assert first["ok"] is False and first["pending_events"] == 1
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == [source]
    assert not scenario.pages["public"].get("archived")

    scenario.fail_archive = scenario.fail_external_query = False
    assert scenario.run()["ok"] is True
    assert scenario.pages["public"]["archived"] is True


def test_same_database_configuration_preserves_event_for_retry_without_writes(monkeypatch):
    scenario = VisibilityScenario(monkeypatch)
    scenario.env.NOTION_EVENT_ID = INTERNAL_DB.replace("-", "")
    scenario.seed_page("internal", INTERNAL_DB, message_id="discord-existing")
    scenario.seed_external_map("internal")
    scenario.discord["discord-existing"] = {}

    result = scenario.run(event("google-event", summary="定例会"))
    assert result["ok"] is False and result["pending_events"] == 1
    assert result["errors"] == ["notion_external_database_conflict:google-event"]
    assert not scenario.pages["internal"].get("archived")
    assert scenario.calls == []


@pytest.mark.parametrize("database", [INTERNAL_DB, EXTERNAL_DB])
def test_stale_external_map_cannot_archive_another_events_page(monkeypatch, database):
    scenario = VisibilityScenario(monkeypatch)
    scenario.seed_page("unrelated", database, "other-event", message_id="discord-other")
    scenario.seed_external_map("unrelated")

    scenario.private_series()
    assert scenario.run(event("google-event", summary="定例会", recurringEventId="private"))["ok"] is True
    assert not scenario.pages["unrelated"].get("archived")
    assert ("update", "unrelated") not in scenario.calls
    assert ("archive", "unrelated") not in scenario.calls


def test_edited_internal_link_cannot_hide_unrelated_legacy_page(monkeypatch):
    scenario = VisibilityScenario(monkeypatch)
    scenario.private_series()
    scenario.seed_page("internal", INTERNAL_DB, message_id="unrelated")
    scenario.seed_page("other", EXTERNAL_DB, google_id="", message_id="unrelated")
    result = scenario.run(event("google-event", recurringEventId="private"))
    assert result["ok"] is False and result["pending_events"] == 1
    assert not scenario.pages["other"].get("archived")
    assert all(op == "query" for op, _ in scenario.calls)


def test_visibility_change_keeps_ack_and_queue_order_when_deferred(monkeypatch):
    scenario = VisibilityScenario(monkeypatch)
    scenario.env.GOOGLE_APPLY_MAX_EVENTS_PER_RUN = "1"
    stale = {**event("google-event", summary="交流会"), apply._DISCORD_ACK_PENDING: "old-hash"}
    scenario.env.STATE_KV.data[QUEUE] = json.dumps([event("first"), stale])
    source = event("google-event", summary="定例会", description="updated")

    result = scenario.run(source)

    assert result["ok"] is True and result["pending_events"] == 1
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == [{
        **source, apply._DISCORD_ACK_PENDING: "old-hash",
    }]


@pytest.mark.parametrize("old_name,new_name", [("交流会", "定例会"), ("定例会", "交流会")])
def test_rename_replaces_stale_queued_event_without_changing_visibility(monkeypatch, old_name, new_name):
    scenario = VisibilityScenario(monkeypatch)
    scenario.env.STATE_KV.data[QUEUE] = json.dumps([event("google-event", summary=old_name)])
    source = event("google-event", summary=new_name)

    assert scenario.run(source)["ok"] is True
    assert next(iter(scenario.discord.values()))["name"] == new_name
    assert ("create", EXTERNAL_DB) in scenario.calls


def test_cancellation_without_summary_supersedes_queued_meeting(monkeypatch):
    scenario = VisibilityScenario(monkeypatch)
    scenario.seed_page("internal", INTERNAL_DB, message_id="discord-existing")
    scenario.discord["discord-existing"] = {}
    scenario.env.STATE_KV.data[QUEUE] = json.dumps([event("google-event", summary="定例会")])

    assert scenario.run({"id": "google-event", "status": "cancelled"})["ok"] is True
    assert scenario.pages["internal"]["archived"] is True
    assert not scenario.discord
    assert ("create", EXTERNAL_DB) not in scenario.calls


def test_cancelled_meeting_archives_both_pages_and_deletes_discord(monkeypatch):
    scenario = VisibilityScenario(monkeypatch)
    scenario.seed_page("internal", INTERNAL_DB, message_id="discord-existing")
    scenario.seed_page("public", EXTERNAL_DB, message_id="discord-existing")
    scenario.seed_external_map("public")
    scenario.discord["discord-existing"] = {}

    assert scenario.run(event("google-event", summary="定例会", status="cancelled"))["ok"] is True
    assert scenario.pages["internal"]["archived"] is True
    assert scenario.pages["public"]["archived"] is True
    assert not scenario.discord


def test_truncated_discord_name_does_not_add_a_suffix(monkeypatch):
    scenario = VisibilityScenario(monkeypatch)
    source = event("google-event", summary="あ" * 100 + "定例会")

    assert scenario.run(source)["ok"] is True
    name = next(iter(scenario.discord.values()))["name"]
    assert name == "あ" * 100


def test_short_discord_name_limit_applies_to_all_titles(monkeypatch):
    scenario = VisibilityScenario(monkeypatch)
    scenario.env.DISCORD_NAME_LIMIT = "2"
    source = event("google-event", summary="定例会")

    assert scenario.run(source)["ok"] is True
    assert next(iter(scenario.discord.values()))["name"] == "定例"
    assert ("create", EXTERNAL_DB) in scenario.calls
