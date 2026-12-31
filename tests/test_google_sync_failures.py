"""HTTP失敗後も通常Google同期の残件と対応IDを保持する。外部APIは代替する。"""

import asyncio
import json
from copy import deepcopy
from urllib.parse import urlparse

import pytest

import google_apply_sync as apply
from entry import Default
from state import StateStore
from tests.conftest import Response
from tests.test_e2e_google_sync_probe import Scenario
from tests.test_google_sync_pipeline import CURSOR, QUEUE, event


EXTERNAL_DB = "22222222-2222-4222-8222-222222222222"
NOTION_FAILURE_EVENT = "google_apply_notion_request_failed"


def dispatch(scenario):
    async def invoke():
        worker = Default()
        worker.env = scenario.env
        response = await worker._run_sync_dispatch(None, StateStore(scenario.env), "manual")
        return response.status, json.loads(await response.text())

    return asyncio.run(invoke())


@pytest.mark.parametrize("operation", ["create", "archive", "delete", "writeback", "query", "read"])
@pytest.mark.parametrize("http_status", [403, 429, 503])
def test_http_failure_keeps_queue_cursor_and_recovers(monkeypatch, capsys, operation, http_status):
    scenario = Scenario(monkeypatch)
    source = event("first")
    scenario.google[source["id"]] = source
    if operation not in ("create", "query"):
        assert dispatch(scenario)[0] == 200
    previous = dict(scenario.env.STATE_KV.data)
    previous_epoch = asyncio.run(scenario.store.get_sync_last_epoch())
    if operation in ("archive", "delete"):
        source = event("first", status="cancelled", updated="2099-01-01T12:05:00Z")
    else:
        source = event("first", description="changed", updated="2099-01-01T12:05:00Z")
    scenario.google[source["id"]] = source
    original = apply.fetch
    failures = []

    async def failing(url, options=None):
        options = options or {}
        method = options.get("method", "GET")
        body = json.loads(options.get("body") or "{}")
        props = body.get("properties", {})
        match = {
            "create": "notion.com" in url and url.endswith("/pages") and method == "POST",
            "archive": "notion.com" in url and body.get("archived") is True,
            "delete": "discord.com" in url and method == "DELETE",
            "writeback": "notion.com" in url and set(props) == {"メッセージID"},
            "query": "notion.com" in url and url.endswith("/query"),
            "read": "notion.com" in url and method == "GET",
        }[operation]
        if match:
            failures.append(method)
            return Response('{"error":"private failure details"}', status=http_status)
        return await original(url, options)

    monkeypatch.setattr(apply, "fetch", failing)
    status, result = dispatch(scenario)
    assert failures
    assert status == 500
    assert result["google_apply"]["pending_events"] == 1
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == [source]
    assert scenario.env.STATE_KV.data.get(CURSOR) == previous.get(CURSOR)
    assert asyncio.run(scenario.store.get_sync_last_epoch()) == previous_epoch
    assert "private failure details" not in json.dumps(result)
    log_output = capsys.readouterr().out
    assert "private failure details" not in log_output
    diagnostic_operation = {
        "archive": "page_archive",
        "query": "query_by_google_id",
        "read": "page_read",
    }.get(operation)
    if diagnostic_operation:
        assert notion_failure_logs(log_output) == [{
            "event": NOTION_FAILURE_EVENT,
            "operation": diagnostic_operation,
            "http_status": http_status,
        }]
    if operation in ("delete", "writeback", "read"):
        assert scenario.env.STATE_KV.data["map:gcal_discord"] == previous["map:gcal_discord"]
    if operation in ("archive", "read"):
        assert scenario.env.STATE_KV.data["map:gcal_notion"] == previous["map:gcal_notion"]
    if operation in ("create", "query"):
        assert not scenario.pages and not scenario.discord
    # Googleから再取得しなくても、永続化したqueueだけで回復できる。
    scenario.google.clear()
    monkeypatch.setattr(apply, "fetch", original)
    assert dispatch(scenario)[0] == 200
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == []
    assert len(scenario.pages) == 1
    page = next(iter(scenario.pages.values()))
    if operation in ("archive", "delete"):
        assert page["archived"] and not scenario.discord
    else:
        assert len(scenario.discord) == 1
        assert page["properties"]["内容"]["rich_text"][0]["text"]["content"] == "changed"


@pytest.mark.parametrize("target", ["internal", "external"])
@pytest.mark.parametrize("failure", ["rejected", "timeout"])
def test_page_id_failure_keeps_created_page_and_repairs_it_on_retry(monkeypatch, target, failure):
    scenario = Scenario(monkeypatch)
    if target == "external":
        scenario.env.NOTION_EVENT_ID = EXTERNAL_DB
    target_db = EXTERNAL_DB if target == "external" else scenario.env.NOTION_EVENT_INTERNAL_ID
    scenario.google = {"first": event("first")}
    original = apply.fetch

    async def reject_page_id(url, options=None):
        props = json.loads((options or {}).get("body") or "{}").get("properties", {})
        if set(props) == {"ページID"} and scenario.pages[url.rsplit("/", 1)[1]]["parent"]["database_id"] == target_db:
            if failure == "timeout":
                raise TimeoutError("private failure details")
            return Response("{}", status=429)
        return await original(url, options)

    monkeypatch.setattr(apply, "fetch", reject_page_id)
    status, result = dispatch(scenario)
    assert status == 500 and result["google_apply"]["pending_events"] == 1
    assert CURSOR not in scenario.env.STATE_KV.data
    assert "private failure details" not in json.dumps(result)
    created = set(scenario.pages)
    page_id = json.loads(scenario.env.STATE_KV.data["map:gcal_notion"])[target]["first"]
    assert scenario.pages[page_id]["parent"]["database_id"] == target_db
    scenario.hide_lists = True
    scenario.google.clear()
    monkeypatch.setattr(apply, "fetch", original)
    assert dispatch(scenario)[0] == 200
    assert set(scenario.pages) == created
    assert scenario.pages[page_id]["properties"]["ページID"]["rich_text"][0]["text"]["content"] == page_id
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == []
    assert len(scenario.discord) == 1


def test_subrequest_limit_keeps_unattempted_events(monkeypatch):
    scenario = Scenario(monkeypatch)
    scenario.env.GOOGLE_APPLY_MAX_EVENTS_PER_RUN = "3"
    sources = [event(name) for name in ("first", "second", "third", "fourth")]
    scenario.google = {source["id"]: source for source in sources}
    original = apply.fetch

    async def failing(url, options=None):
        body = json.loads((options or {}).get("body") or "{}")
        target = body.get("filter", {}).get("rich_text", {}).get("equals")
        if url.endswith("/query") and target == sources[1]["id"]:
            raise RuntimeError("Too many subrequests")
        return await original(url, options)

    monkeypatch.setattr(apply, "fetch", failing)
    status, result = dispatch(scenario)
    assert status == 500 and result["google_apply"]["processed"] == 2
    assert result["google_apply"]["errors"] == ["subrequests_exceeded:second"]
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == [sources[2], sources[3], sources[1]]
    assert len(scenario.pages) == len(scenario.discord) == 1

    monkeypatch.setattr(apply, "fetch", original)
    scenario.google.clear()
    assert dispatch(scenario)[0] == 200
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == []
    assert len(scenario.pages) == len(scenario.discord) == 4


def test_repeated_cancellation_accepts_discord_already_deleted(monkeypatch):
    scenario = Scenario(monkeypatch)
    scenario.google = {"first": event("first")}
    assert dispatch(scenario)[0] == 200
    scenario.discord.clear()
    scenario.google = {"first": event("first", status="cancelled")}
    assert dispatch(scenario)[0] == 200
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == []
    assert json.loads(scenario.env.STATE_KV.data["map:gcal_discord"]) == {}


def test_discord_origin_cancel_does_not_delete_original(monkeypatch):
    scenario = Scenario(monkeypatch)
    scenario.google = {"first": event("first")}
    assert dispatch(scenario)[0] == 200
    original_discord = deepcopy(scenario.discord)
    discord_id = next(iter(original_discord))
    scenario.google = {"first": event("first", status="cancelled", extendedProperties={
        "private": {"ie_origin": "discord", "ie_discord_event_id": discord_id},
    })}
    assert dispatch(scenario)[0] == 200
    assert scenario.discord == original_discord
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == []


def notion_failure_logs(output):
    return [json.loads(line) for line in output.splitlines() if NOTION_FAILURE_EVENT in line]


def discord_cancel_fixture(monkeypatch):
    scenario = Scenario(monkeypatch)
    scenario.env.NOTION_EVENT_ID = EXTERNAL_DB
    discord_id = "123456789012345678"
    source = event("existing-cancelled-event", status="cancelled", updated="2099-01-01T12:05:00Z",
                   extendedProperties={"private": {"ie_origin": "discord", "ie_discord_event_id": discord_id}})
    scenario.google[source["id"]] = source
    scenario.env.STATE_KV.data.update({
        CURSOR: "2099-01-01T12:00:00Z",
        QUEUE: json.dumps([source]),
        "map:gcal_notion": json.dumps({
            "internal": {source["id"]: "internal-page"},
            "external": {source["id"]: "external-page"},
        }),
        "map:gcal_discord": json.dumps({source["id"]: discord_id}),
    })
    for page_id, db_id in (("internal-page", scenario.env.NOTION_EVENT_INTERNAL_ID), ("external-page", EXTERNAL_DB)):
        scenario.pages[page_id] = {
            "id": page_id,
            "parent": {"database_id": db_id},
            "properties": {
                "GoogleイベントID": {"rich_text": [{"plain_text": source["id"]}]},
                "メッセージID": {"rich_text": [{"plain_text": discord_id}]},
            },
        }
    return scenario, source


@pytest.mark.parametrize("internal_flag,external_flag", [
    ("archived", "in_trash"),
    ("in_trash", "archived"),
])
def test_discord_cancel_retry_completes_when_notion_pages_are_already_trashed(
    monkeypatch, internal_flag, external_flag,
):
    scenario, source = discord_cancel_fixture(monkeypatch)
    scenario.pages["internal-page"][internal_flag] = True
    scenario.pages["external-page"][external_flag] = True
    original = apply.fetch
    archive_attempts = []

    async def reject_duplicate_archive(url, options=None):
        if "notion.com" in url and options and options.get("method") == "PATCH":
            archive_attempts.append(urlparse(url).path)
            return Response("{}", status=400)
        return await original(url, options)

    monkeypatch.setattr(apply, "fetch", reject_duplicate_archive)
    status, result = dispatch(scenario)

    assert status == 200, result
    assert not archive_attempts
    assert not any(service == "discord" for service, _ in scenario.calls)
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == []
    assert json.loads(scenario.env.STATE_KV.data["map:gcal_notion"]) == {"internal": {}, "external": {}}
    assert scenario.env.STATE_KV.data[CURSOR] == source["updated"]


def test_discord_cancel_retry_recovers_after_partial_notion_archive(monkeypatch, capsys):
    scenario, source = discord_cancel_fixture(monkeypatch)
    original = apply.fetch
    archive_attempts = []

    async def lose_archive_confirmation(url, options=None):
        parsed = urlparse(url)
        if parsed.netloc != "api.notion.com":
            return await original(url, options)
        if parsed.path.endswith("/query"):
            # 通常のNotionと同じく、検索対象のDBに属する未アーカイブページだけを返す。
            db_id = parsed.path.split("/")[-2]
            response = await original(url, options)
            body = json.loads(await response.text())
            body["results"] = [page for page in body["results"] if page["parent"]["database_id"] == db_id]
            return Response(json.dumps(body), status=response.status)
        if options and options.get("method") == "PATCH":
            page_id = parsed.path.rsplit("/", 1)[-1]
            archive_attempts.append(page_id)
            if scenario.pages[page_id].get("archived"):
                return Response("{}", status=400)
            response = await original(url, options)
            if page_id == "external-page":
                return Response('{"error":"private failure details"}', status=503)
            return response
        return await original(url, options)

    monkeypatch.setattr(apply, "fetch", lose_archive_confirmation)
    status, result = dispatch(scenario)

    assert status == 500, result
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == [source]
    assert json.loads(scenario.env.STATE_KV.data["map:gcal_notion"]) == {
        "internal": {},
        "external": {source["id"]: "external-page"},
    }
    assert scenario.env.STATE_KV.data[CURSOR] == "2099-01-01T12:00:00Z"
    log_output = capsys.readouterr().out
    assert "private failure details" not in log_output
    assert notion_failure_logs(log_output) == [{
        "event": NOTION_FAILURE_EVENT,
        "operation": "page_archive",
        "http_status": 503,
    }]

    status, result = dispatch(scenario)
    assert status == 200, result
    assert archive_attempts == ["internal-page", "external-page"]
    assert not any(service == "discord" for service, _ in scenario.calls)
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == []
    assert json.loads(scenario.env.STATE_KV.data["map:gcal_notion"]) == {"internal": {}, "external": {}}
    assert scenario.env.STATE_KV.data[CURSOR] == source["updated"]


def test_discord_cancel_notion_message_query_failure_retries_without_exposing_payload(monkeypatch, capsys):
    scenario, source = discord_cancel_fixture(monkeypatch)
    scenario.pages.pop("internal-page")
    original = apply.fetch

    async def deny_message_lookup(url, options=None):
        if "notion.com" in url and url.endswith("/query"):
            body = json.loads((options or {}).get("body") or "{}")
            if body.get("filter", {}).get("property") == "メッセージID":
                return Response('{"error":"private failure details"}', status=403)
            return Response('{"results":[],"has_more":false}')
        return await original(url, options)

    monkeypatch.setattr(apply, "fetch", deny_message_lookup)
    status, result = dispatch(scenario)

    assert status == 500, result
    assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == [source]
    assert scenario.env.STATE_KV.data[CURSOR] == "2099-01-01T12:00:00Z"
    log_output = capsys.readouterr().out
    assert "private failure details" not in log_output
    assert notion_failure_logs(log_output) == [{
        "event": NOTION_FAILURE_EVENT,
        "operation": "query_by_message_id",
        "http_status": 403,
    }]


@pytest.mark.parametrize("count", [1, 2, 5, 17])
@pytest.mark.parametrize("limit", [1, 2, 5])
def test_event_counts_drain_without_loss_or_duplicate_creation(monkeypatch, count, limit):
    scenario = Scenario(monkeypatch)
    scenario.env.GOOGLE_APPLY_MAX_EVENTS_PER_RUN = str(limit)
    sources = [event(f"event-{index}") for index in range(count)]
    scenario.google = {source["id"]: source for source in sources}
    processed = 0
    while processed < count:
        status, result = dispatch(scenario)
        assert status == 200, result
        processed = min(processed + limit, count)
        assert json.loads(scenario.env.STATE_KV.data[QUEUE]) == sources[processed:]
        assert len(scenario.pages) == len(scenario.discord) == processed
        scenario.google.clear()
    assert len([call for call in scenario.calls if call == ("discord", "POST")]) == count
    assert len(json.loads(scenario.env.STATE_KV.data["map:gcal_notion"])["internal"]) == count
    assert len(json.loads(scenario.env.STATE_KV.data["map:gcal_discord"])) == count
