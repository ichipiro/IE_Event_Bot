"""定例会の外部公開取り下げと通常同期の継続を外部通信なしで検証する。"""

import asyncio
import json
from copy import deepcopy

import pytest

import discord_notion_sync as sync
from tests.conftest import Response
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
        self.include_archived = False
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
                if (page.get("archived") and not self.include_archived
                        or page["parent"]["database_id"] != db_id):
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


@pytest.mark.parametrize("meeting", [False, True])
def test_creation_keeps_internal_google_and_notification_but_hides_meetings(monkeypatch, meeting):
    api = VisibilityAPI(monkeypatch)
    api.events[0]["name"] = "定例会" if meeting else "交流会"

    assert api.poll()["ok"] is True

    assert len(api.google) == 1
    assert len(api.notifications) == 1
    assert len(api.public_pages()) == (0 if meeting else 1)
    internal = [page for page in api.pages.values()
                if page["parent"]["database_id"] == api.env.NOTION_EVENT_INTERNAL_ID]
    assert len(internal) == 1 and not internal[0].get("archived")


def test_renaming_to_meeting_archives_public_page_without_recreating_it(monkeypatch):
    api = VisibilityAPI(monkeypatch)
    api.events[0]["name"] = "交流会"
    assert api.poll()["ok"] is True
    public_id = api.public_pages()[0]["id"]
    api.requests.clear()
    api.events[0]["name"] = "定例会へ変更"

    assert api.poll()["ok"] is True

    assert api.pages[public_id]["archived"] is True
    assert api.public_pages() == []
    assert len(api.pages) == 2 and len(api.google) == 1
    assert api.google["google-1"]["summary"] == "定例会へ変更"
    public_writes = [body for method, url, body in api.requests
                     if method == "PATCH" and url.endswith(f"/pages/{public_id}")]
    assert public_writes == [{"archived": True}]


@pytest.mark.parametrize("failure", ["public_query", "invalid_public_query", "archive"])
def test_failed_public_withdrawal_retries_before_internal_google_or_notification(monkeypatch, failure):
    api = VisibilityAPI(monkeypatch)
    api.seed_page("public-existing", api.env.NOTION_EVENT_ID, "discord-one")
    if failure == "archive":
        api.archive_failure = True
    else:
        api.query_failure_db = api.env.NOTION_EVENT_ID
        if failure == "invalid_public_query":
            api.query_failure_status = 200

    first = api.poll()

    assert first["ok"] is False and first["pending_changes"] == 1
    assert len(api.public_pages()) == 1
    assert api.google == {} and api.notifications == []
    api.archive_failure = False
    api.query_failure_db = ""
    assert api.poll()["ok"] is True
    assert api.public_pages() == []
    assert len(api.google) == 1 and len(api.notifications) == 1
    assert api.queue() == []


@pytest.mark.parametrize("failure", ["token", "google", "internal_query"])
def test_public_withdrawal_precedes_other_service_failures(monkeypatch, failure):
    api = VisibilityAPI(monkeypatch)
    api.seed_page("public-existing", api.env.NOTION_EVENT_ID, "discord-one")
    if failure == "token":
        api.token = None
    elif failure == "google":
        api.google_failure = True
    else:
        api.query_failure_db = api.env.NOTION_EVENT_INTERNAL_ID

    failed = api.poll()

    assert failed["ok"] is False and failed["pending_changes"] == 1
    assert api.pages["public-existing"]["archived"] is True
    assert api.public_pages() == []
    api.token = "test-google-token"
    api.google_failure = False
    api.query_failure_db = ""
    assert api.poll()["ok"] is True
    assert len(api.notifications) == 1


@pytest.mark.parametrize("token_available", [False, True])
def test_meeting_public_page_can_be_identified_by_linked_google_id(monkeypatch, token_available):
    api = VisibilityAPI(monkeypatch)
    api.google["google-linked"] = {"id": "google-linked"}
    api.seed_page("internal-existing", api.env.NOTION_EVENT_INTERNAL_ID,
                  "discord-one", "google-linked")
    api.seed_page("public-existing", api.env.NOTION_EVENT_ID,
                  "old-message-id", "google-linked")
    api.seed_page("public-unrelated", api.env.NOTION_EVENT_ID,
                  "other-discord", "other-google")
    if not token_available:
        api.token = None

    assert api.poll()["ok"] is token_available

    assert api.pages["public-existing"]["archived"] is True
    assert not api.pages["internal-existing"].get("archived")
    assert [page["id"] for page in api.public_pages()] == ["public-unrelated"]


def test_meeting_does_not_archive_internal_database_when_ids_differ_only_by_hyphens(monkeypatch):
    api = VisibilityAPI(monkeypatch)
    api.env.NOTION_EVENT_INTERNAL_ID = "abcdef0123456789abcdef0123456789"
    api.env.NOTION_EVENT_ID = "abcdef01-2345-6789-abcd-ef0123456789"
    api.seed_page("internal-existing", api.env.NOTION_EVENT_ID, "discord-one")

    failed = api.poll()

    assert failed["ok"] is False and failed["pending_changes"] == 1
    assert not api.pages["internal-existing"].get("archived")
    assert not any(body.get("archived") for _, _, body in api.requests)


def test_deleted_meeting_still_archives_an_existing_public_page(monkeypatch):
    api = VisibilityAPI(monkeypatch)
    assert api.poll()["ok"] is True
    api.seed_page("public-existing", api.env.NOTION_EVENT_ID, "discord-one", "google-1")
    api.events.clear()

    assert api.poll()["ok"] is True

    assert api.pages["public-existing"]["archived"] is True
    assert api.google == {}


def test_meeting_page_found_by_both_ids_is_archived_once(monkeypatch):
    api = VisibilityAPI(monkeypatch)
    api.include_archived = True
    api.google["google-linked"] = {"id": "google-linked"}
    api.seed_page("internal-existing", api.env.NOTION_EVENT_INTERNAL_ID,
                  "discord-one", "google-linked")
    api.seed_page("public-existing", api.env.NOTION_EVENT_ID,
                  "discord-one", "google-linked")

    assert api.poll()["ok"] is True

    archives = [url for _, url, body in api.requests if body.get("archived")]
    assert archives == ["https://api.notion.com/v1/pages/public-existing"]


def test_meeting_queries_all_matching_pages_before_archiving(monkeypatch):
    api = VisibilityAPI(monkeypatch)
    api.seed_page("public-first", api.env.NOTION_EVENT_ID, "discord-one")
    api.seed_page("public-second", api.env.NOTION_EVENT_ID, "discord-one")
    cursors = []

    async def fetch(url, options=None):
        body = json.loads((options or {}).get("body") or "{}")
        if url.endswith("/databases/public-database/query"):
            assert not api.pages["public-first"].get("archived")
            assert not api.pages["public-second"].get("archived")
            cursor = body.get("start_cursor")
            cursors.append(cursor)
            page_id = "public-first" if cursor is None else "public-second"
            return Response(json.dumps({
                "results": [api.pages[page_id]], "has_more": cursor is None,
                "next_cursor": "page-two" if cursor is None else None,
            }))
        return await api.fetch(url, options)

    monkeypatch.setattr(sync, "fetch", fetch)
    assert api.poll()["ok"] is True

    assert cursors == [None, "page-two"]
    assert api.public_pages() == []


@pytest.mark.parametrize("constraints", [
    {"require_new_internal_page": True},
    {"expected_internal_page_id": "internal-existing"},
])
def test_owned_page_constraints_do_not_allow_external_withdrawal(monkeypatch, constraints):
    api = VisibilityAPI(monkeypatch)
    api.seed_page("public-existing", api.env.NOTION_EVENT_ID, "discord-one")

    assert asyncio.run(sync._sync_discord_event_upsert(
        api.env, api.events[0], api.token, **constraints,
    )) is False

    assert api.requests == []
    assert not api.pages["public-existing"].get("archived")
