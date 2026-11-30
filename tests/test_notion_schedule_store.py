"""Notion日程変更申請の取得範囲・状態更新・固定エラーを検証する。"""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

import notion_schedule_store as store
from tests.conftest import Response


DATABASE_ID = "0123456789abcdef0123456789abcdef"


def environment():
    return SimpleNamespace(NOTION_EVENT_INTERNAL_ID=DATABASE_ID, NOTION_TOKEN="test-token")


def page(page_id="page-one", *, status=store.PENDING, archived=False):
    return {
        "object": "page", "id": page_id, "archived": archived,
        "parent": {"type": "database_id", "database_id": DATABASE_ID},
        "properties": {
            store.REQUEST_STATUS: {"type": "status", "status": {"name": status}},
            store.REQUEST_DATE: {"type": "date", "date": {
                "start": "2099-01-02T19:00:00+09:00", "end": "2099-01-02T20:00:00+09:00",
                "time_zone": None,
            }},
            "日時": {"type": "date", "date": {"start": "2099-01-01", "end": "2099-01-02"}},
        },
    }


def response(value, *, status=200):
    return Response(json.dumps(value, ensure_ascii=False), status=status)


def install_fetch(monkeypatch, replies):
    calls = []

    async def fetch(url, options=None):
        options = options or {}
        calls.append((url, options.get("method"), json.loads(options.get("body") or "{}"), options.get("headers")))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(store, "fetch", fetch)
    return calls


def test_query_reads_pending_and_in_progress_from_internal_database_only(monkeypatch):
    pending, progressing = page(), page("page-two", status=store.IN_PROGRESS)
    archived = page("archived", archived=True)
    trashed = page("trashed")
    trashed["in_trash"] = True
    calls = install_fetch(monkeypatch, [response({
        "results": [pending, progressing, archived, trashed, page("done", status=store.DONE)],
        "has_more": True, "next_cursor": "not-followed",
    })])

    result = asyncio.run(store.list_schedule_requests(environment(), 2))

    assert result == [pending, progressing]
    assert len(calls) == 1
    url, method, body, headers = calls[0]
    assert url == f"https://api.notion.com/v1/databases/{DATABASE_ID}/query"
    assert method == "POST"
    assert body == {"page_size": 2, "filter": {"or": [
        {"property": store.REQUEST_STATUS, "status": {"equals": store.PENDING}},
        {"property": store.REQUEST_STATUS, "status": {"equals": store.IN_PROGRESS}},
    ]}}
    assert headers["Notion-Version"] == "2022-06-28"


def test_query_caps_notion_page_size_at_one_hundred(monkeypatch):
    calls = install_fetch(monkeypatch, [response({"results": [], "has_more": False})])
    assert asyncio.run(store.list_schedule_requests(environment(), 200)) == []
    assert calls[0][2]["page_size"] == 100


@pytest.mark.parametrize("configuration", ["NOTION_EVENT_INTERNAL_ID", "NOTION_TOKEN"])
def test_missing_configuration_is_rejected_without_http(monkeypatch, configuration):
    env = environment()
    setattr(env, configuration, " \t ")
    calls = install_fetch(monkeypatch, [])
    with pytest.raises(store.NotionScheduleError, match="notion_schedule_missing_configuration"):
        asyncio.run(store.list_schedule_requests(env, 2))
    assert calls == []


@pytest.mark.parametrize("operation", ["list", "read"])
def test_foreign_database_response_is_rejected_before_status_write(monkeypatch, operation):
    foreign = page()
    foreign["parent"]["database_id"] = "another-database"
    reply = {"results": [foreign], "has_more": False} if operation == "list" else foreign
    calls = install_fetch(monkeypatch, [response(reply)])

    with pytest.raises(store.NotionScheduleError, match="notion_schedule_scope_invalid"):
        if operation == "list":
            asyncio.run(store.list_schedule_requests(environment(), 2))
        else:
            asyncio.run(store.read_schedule_request(environment(), "page-one"))
    assert len(calls) == 1 and calls[0][1] != "PATCH"


def test_read_allows_archived_internal_page_and_database_uuid_notation(monkeypatch):
    archived = page(archived=True)
    archived["parent"]["database_id"] = "01234567-89AB-CDEF-0123-456789ABCDEF"
    install_fetch(monkeypatch, [response(archived)])
    assert asyncio.run(store.read_schedule_request(environment(), "page-one")) == archived


def test_read_missing_page_returns_none(monkeypatch):
    install_fetch(monkeypatch, [Response("private response text", status=404)])
    assert asyncio.run(store.read_schedule_request(environment(), "page-one")) is None


def test_read_rejects_a_different_page_id(monkeypatch):
    install_fetch(monkeypatch, [response(page("different-page"))])
    with pytest.raises(store.NotionScheduleError, match="notion_schedule_page_invalid"):
        asyncio.run(store.read_schedule_request(environment(), "page-one"))


@pytest.mark.parametrize("status", [store.PENDING, store.IN_PROGRESS, store.DONE, store.CONFLICT, store.FAILED])
def test_status_update_changes_only_the_status_property(monkeypatch, status):
    verified = page()
    calls = install_fetch(monkeypatch, [response(verified), response(page(status=status))])
    assert asyncio.run(store.read_schedule_request(environment(), "page-one")) == verified

    asyncio.run(store.set_schedule_request_status(environment(), "page-one", status))

    url, method, body, _ = calls[-1]
    assert url == "https://api.notion.com/v1/pages/page-one"
    assert method == "PATCH"
    assert body == {"properties": {store.REQUEST_STATUS: {"status": {"name": status}}}}


def test_unknown_status_is_rejected_without_http(monkeypatch):
    calls = install_fetch(monkeypatch, [])
    with pytest.raises(store.NotionScheduleError, match="notion_schedule_status_invalid"):
        asyncio.run(store.set_schedule_request_status(environment(), "page-one", "unknown"))
    assert calls == []


@pytest.mark.parametrize("reply", [
    RuntimeError("private-token private-endpoint"), Response("private-token", status=503),
    Response("private-token"), response([]),
])
def test_api_and_transport_errors_use_fixed_messages(monkeypatch, reply):
    install_fetch(monkeypatch, [reply])
    with pytest.raises(store.NotionScheduleError) as raised:
        asyncio.run(store.read_schedule_request(environment(), "page-one"))
    assert str(raised.value).startswith("notion_schedule_")
    assert "private" not in str(raised.value)


@pytest.mark.parametrize("data", [{}, {"results": None}, {"results": [{}]}, {"results": [], "has_more": "yes"}])
def test_invalid_query_response_is_not_a_successful_empty_scan(monkeypatch, data):
    install_fetch(monkeypatch, [response(data)])
    with pytest.raises(store.NotionScheduleError):
        asyncio.run(store.list_schedule_requests(environment(), 2))


def test_extractors_preserve_notion_dates_and_custom_confirmed_property():
    env = environment()
    source = page()
    original = deepcopy(source)
    requested = store.schedule_request_date(source)
    assert requested == source["properties"][store.REQUEST_DATE]["date"]
    assert store.schedule_request_status(source) == store.PENDING
    assert store.schedule_confirmed_date(env, source) == {"start": "2099-01-01", "end": "2099-01-02"}
    env.NOTION_PROP_DATE = "確定日時"
    source["properties"]["確定日時"] = {"date": {"start": "2099-02-01"}}
    assert store.schedule_confirmed_date(env, source) == {"start": "2099-02-01"}
    assert requested is not None
    requested["start"] = "changed-by-caller"
    assert source["properties"][store.REQUEST_DATE] == original["properties"][store.REQUEST_DATE]


def test_missing_or_empty_properties_are_not_requests():
    empty = {"properties": {}}
    assert store.schedule_request_date(empty) is None
    assert store.schedule_request_status(empty) == ""
    assert store.schedule_confirmed_date(environment(), empty) is None
    empty["properties"] = {store.REQUEST_DATE: {"date": None}, store.REQUEST_STATUS: {"status": None}}
    assert store.schedule_request_date(empty) is None
    assert store.schedule_request_status(empty) == ""


@pytest.mark.parametrize("value", [{"type": "rich_text", "rich_text": []}, {"date": []}, {"date": {"start": 10}}])
def test_invalid_date_property_raises_fixed_error(value):
    source = page()
    source["properties"][store.REQUEST_DATE] = value
    with pytest.raises(store.NotionScheduleError, match="notion_schedule_property_invalid"):
        store.schedule_request_date(source)
