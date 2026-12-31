"""Discord単発は名称を問わず公開し、Googleの選出回は逆同期しない。"""

import asyncio
import json
from copy import deepcopy

import pytest

import discord_notion_sync as sync
from event_settings import EventOptions
from state import StateStore
from tests.conftest import Response
from tests.fakes import make_sync_coordinator_namespace
from tests.test_discord_sync_failures import DiscordAPI


class VisibilityAPI(DiscordAPI):
    def __init__(self, monkeypatch):
        super().__init__(monkeypatch)
        self.env.NOTION_EVENT_ID = "public-database"
        self.env.EVENT_CREATE_CHANNEL_ID = "notification-channel"
        self.events[0]["name"] = "11月定例会"
        self.query_failure_db = ""
        self.query_failure_status = 503
        self.archive_failure = False
        self.google_failure = False
        self.requests = []
        self.notifications = []

        async def notify(env, event, **kwargs):
            self.notifications.append(deepcopy(event))
            return True

        monkeypatch.setattr(sync, "_notify_discord_event_created", notify)

    def seed_page(self, page_id, db_id, message_id, google_id=""):
        self.pages[page_id] = {
            "id": page_id,
            "parent": {"database_id": db_id},
            "properties": {
                "メッセージID": {"rich_text": [{"text": {"content": message_id}}]},
                "GoogleイベントID": {"rich_text": [{"text": {"content": google_id}}]},
            },
        }

    async def fetch(self, url, options=None):
        options = options or {}
        method = options.get("method", "GET")
        body = json.loads(options.get("body") or "{}")
        self.requests.append((method, url, deepcopy(body)))
        if "api.notion.com" in url and url.endswith("/query"):
            db_id = url.split("/databases/", 1)[1].split("/", 1)[0]
            if db_id == self.query_failure_db:
                return Response("{}", status=self.query_failure_status)
            filters = body["filter"].get("or", [body["filter"]])
            matches = []
            for page in self.pages.values():
                if page.get("archived") or page["parent"]["database_id"] != db_id:
                    continue
                if any(sync._notion_extract_rich_text(page, item["property"])
                       == item["rich_text"]["equals"] for item in filters):
                    matches.append(deepcopy(page))
            return Response(json.dumps({"results": matches}))
        if "api.notion.com" in url and body.get("archived") and self.archive_failure:
            return Response("{}", status=503)
        if "googleapis.com" in url and self.google_failure:
            return Response("{}", status=503)
        return await super().fetch(url, options)

    def public_pages(self):
        return [page for page in self.pages.values()
                if page["parent"]["database_id"] == self.env.NOTION_EVENT_ID
                and not page.get("archived")]


@pytest.mark.parametrize("name", ["定例会", "交流会"])
def test_creation_syncs_both_databases_google_and_notification(monkeypatch, name):
    api = VisibilityAPI(monkeypatch)
    api.events[0]["name"] = name
    assert api.poll()["ok"] is True
    assert len(api.google) == len(api.notifications) == len(api.public_pages()) == 1
    internal = [page for page in api.pages.values()
                if page["parent"]["database_id"] == api.env.NOTION_EVENT_INTERNAL_ID]
    assert len(internal) == 1 and not internal[0].get("archived")


def test_renaming_to_meeting_updates_public_page_in_place(monkeypatch):
    api = VisibilityAPI(monkeypatch)
    api.events[0]["name"] = "交流会"
    assert api.poll()["ok"] is True
    public_id = api.public_pages()[0]["id"]
    api.requests.clear()
    api.events[0]["name"] = "定例会へ変更"
    assert api.poll()["ok"] is True
    assert [page["id"] for page in api.public_pages()] == [public_id]
    assert len(api.pages) == 2 and len(api.google) == 1
    assert api.google["google-1"]["summary"] == "定例会へ変更"
    assert not any(body.get("archived") for _, _, body in api.requests)


@pytest.mark.parametrize("failure", ["public_query", "invalid_public_query", "token", "google", "internal_query"])
def test_failed_upsert_preserves_existing_public_page_and_retries(monkeypatch, failure):
    api = VisibilityAPI(monkeypatch)
    api.seed_page("public-existing", api.env.NOTION_EVENT_ID, "discord-one")
    if failure == "token":
        api.token = None
    elif failure == "google":
        api.google_failure = True
    else:
        api.query_failure_db = api.env.NOTION_EVENT_INTERNAL_ID if failure == "internal_query" else api.env.NOTION_EVENT_ID
        if failure == "invalid_public_query":
            api.query_failure_status = 200
    first = api.poll()
    assert first["ok"] is False and first["pending_changes"] == 1
    assert len(api.public_pages()) == 1
    assert api.google == {} and api.notifications == []
    api.token = "test-google-token"
    api.google_failure = False
    api.query_failure_db = ""
    assert api.poll()["ok"] is True
    assert [page["id"] for page in api.public_pages()] == ["public-existing"]
    assert len(api.google) == 1 and len(api.notifications) == 1
    assert api.queue() == []


@pytest.mark.parametrize("discord", [False, True])
@pytest.mark.parametrize("missing", [False, True])
def test_private_series_never_recreates_public_page_or_deletes_internal(monkeypatch, discord, missing):
    api = VisibilityAPI(monkeypatch)
    env = api.env
    env.EVENT_SETTINGS_ENABLED = env.GOOGLE_RECURRING_NEXT_ONLY = "true"
    env.DISCORD_GUILD_ID = "guild"
    env.GOOGLE_CALENDAR_ID = "calendar"
    env.SYNC_COORDINATOR = make_sync_coordinator_namespace()
    state = StateStore(env)
    asyncio.run(state.save_series_rule("series", 0, EventOptions(public=False, discord=discord)))
    rule = asyncio.run(state.get_series_rules())["series"]
    asyncio.run(state.bind_series_event("series", rule, {"id": "occurrence"}, "discord-one"))
    api.seed_page("internal", env.NOTION_EVENT_INTERNAL_ID, "discord-one", "occurrence")
    api.google["occurrence"] = {"id": "occurrence", "recurringEventId": "series"}
    # KVに台帳もマップもまだない状況でも、DOの対応情報から逆同期を抑止する。
    if missing:
        asyncio.run(state.set_discord_snapshot({"discord-one": sync._fingerprint(api.events[0])}))
        api.events.clear()
    assert api.poll()["ok"] is True
    assert not api.requests and not api.public_pages()
    assert not api.pages["internal"].get("archived")
    assert len(api.notifications) == int(discord and not missing)


def test_database_conflict_does_not_write_to_internal_database(monkeypatch):
    api = VisibilityAPI(monkeypatch)
    api.env.NOTION_EVENT_INTERNAL_ID = "abcdef0123456789abcdef0123456789"
    api.env.NOTION_EVENT_ID = "abcdef01-2345-6789-abcd-ef0123456789"
    api.seed_page("internal-existing", api.env.NOTION_EVENT_ID, "discord-one")
    failed = api.poll()
    assert failed["ok"] is False and failed["pending_changes"] == 1
    assert not api.requests


@pytest.mark.parametrize("retry", [False, True])
def test_deleted_single_event_archives_existing_public_page(monkeypatch, retry):
    api = VisibilityAPI(monkeypatch)
    assert api.poll()["ok"] is True
    public_id = api.public_pages()[0]["id"]
    api.events.clear()
    if retry:
        api.archive_failure = True
        assert api.poll()["pending_changes"] == 1
        api.archive_failure = False
        api.google["google-1"] = {"id": "google-1"}
    assert api.poll()["ok"] is True
    assert api.pages[public_id]["archived"] is True
    assert api.google == {}


@pytest.mark.parametrize("constraints", [
    {"require_new_internal_page": True},
    {"expected_internal_page_id": "internal-existing"},
])
def test_owned_page_constraints_do_not_allow_external_writes(monkeypatch, constraints):
    api = VisibilityAPI(monkeypatch)
    api.seed_page("public-existing", api.env.NOTION_EVENT_ID, "discord-one")
    assert asyncio.run(sync._sync_discord_event_upsert(
        api.env, api.events[0], api.token, **constraints,
    )) is False
    assert api.requests == []
    assert not api.pages["public-existing"].get("archived")
