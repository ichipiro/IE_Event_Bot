"""Notion内部DBの日時の取得範囲と同期基準を検証する。"""

import asyncio
import json
from types import SimpleNamespace

import pytest

import notion_schedule_store as store
from tests.conftest import Response


DATABASE_ID = "0123456789abcdef0123456789abcdef"
SCHEDULE = {"start": {"date": "2099-01-01"}, "end": {"date": "2099-01-02"}}


def environment():
    return SimpleNamespace(NOTION_EVENT_INTERNAL_ID=DATABASE_ID, NOTION_TOKEN="test-token",
                           GOOGLE_CALENDAR_ID="calendar-one")


def page(page_id="page-one", *, archived=False, in_trash=False):
    return {
        "object": "page", "id": page_id, "archived": archived, "in_trash": in_trash,
        "parent": {"type": "database_id", "database_id": DATABASE_ID},
        "properties": {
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


def test_query_pages_without_extra_columns_and_skips_archived_or_trashed(monkeypatch):
    first = page()
    second = page("page-two")
    calls = install_fetch(monkeypatch, [
        response({"results": [first, page("archived", archived=True), page("trashed", in_trash=True)],
                  "has_more": True, "next_cursor": "second-page"}),
        response({"results": [second], "has_more": False, "next_cursor": None}),
    ])

    pages, cursor = asyncio.run(store.list_schedule_pages(environment(), 3))
    assert (pages, cursor) == ([first], "second-page")
    assert asyncio.run(store.list_schedule_pages(environment(), 3, cursor)) == ([second], None)

    url, method, body, headers = calls[0]
    assert url == f"https://api.notion.com/v1/databases/{DATABASE_ID}/query"
    assert method == "POST"
    assert body == {"page_size": 3, "sorts": [{"timestamp": "created_time", "direction": "ascending"}]}
    assert headers["Notion-Version"] == "2022-06-28"
    assert calls[1][2] == {**body, "start_cursor": "second-page"}


def test_query_caps_notion_page_size_at_one_hundred(monkeypatch):
    calls = install_fetch(monkeypatch, [response({"results": [], "has_more": False})])
    assert asyncio.run(store.list_schedule_pages(environment(), 200)) == ([], None)
    assert calls[0][2]["page_size"] == 100


def test_query_can_prioritize_recent_edits(monkeypatch):
    calls = install_fetch(monkeypatch, [response({"results": [], "has_more": False})])
    assert asyncio.run(store.list_schedule_pages(environment(), 25, recent=True)) == ([], None)
    assert calls[0][2]["sorts"] == [{"timestamp": "last_edited_time", "direction": "descending"}]


@pytest.mark.parametrize("configuration", ["NOTION_EVENT_INTERNAL_ID", "NOTION_TOKEN"])
def test_missing_configuration_is_rejected_without_http(monkeypatch, configuration):
    env = environment()
    setattr(env, configuration, " \t ")
    calls = install_fetch(monkeypatch, [])
    with pytest.raises(store.NotionScheduleError, match="notion_schedule_missing_configuration"):
        asyncio.run(store.list_schedule_pages(env, 2))
    assert calls == []


@pytest.mark.parametrize("operation", ["list", "read"])
def test_foreign_database_response_is_rejected(monkeypatch, operation):
    foreign = page()
    foreign["parent"]["database_id"] = "another-database"
    reply = {"results": [foreign], "has_more": False} if operation == "list" else foreign
    install_fetch(monkeypatch, [response(reply)])

    with pytest.raises(store.NotionScheduleError, match="notion_schedule_scope_invalid"):
        if operation == "list":
            asyncio.run(store.list_schedule_pages(environment(), 2))
        else:
            asyncio.run(store.read_schedule_page(environment(), "page-one"))


def test_read_allows_archived_internal_page_and_database_uuid_notation(monkeypatch):
    archived = page(archived=True)
    archived["parent"]["database_id"] = "01234567-89AB-CDEF-0123-456789ABCDEF"
    install_fetch(monkeypatch, [response(archived)])
    assert asyncio.run(store.read_schedule_page(environment(), "page-one")) == archived


def test_read_missing_page_returns_none(monkeypatch):
    install_fetch(monkeypatch, [Response("private response text", status=404)])
    assert asyncio.run(store.read_schedule_page(environment(), "page-one")) is None


def test_read_rejects_a_different_page_id(monkeypatch):
    install_fetch(monkeypatch, [response(page("different-page"))])
    with pytest.raises(store.NotionScheduleError, match="notion_schedule_page_invalid"):
        asyncio.run(store.read_schedule_page(environment(), "page-one"))


@pytest.mark.parametrize("reply", [
    RuntimeError("private-token private-endpoint"), Response("private-token", status=503),
    Response("private-token"), response([]),
])
def test_api_and_transport_errors_use_fixed_messages(monkeypatch, reply):
    install_fetch(monkeypatch, [reply])
    with pytest.raises(store.NotionScheduleError) as raised:
        asyncio.run(store.read_schedule_page(environment(), "page-one"))
    assert str(raised.value).startswith("notion_schedule_")
    assert "private" not in str(raised.value)


@pytest.mark.parametrize("data", [
    {},
    {"results": None},
    {"results": [{}], "has_more": False},
    {"results": [], "has_more": "yes"},
    {"results": [], "has_more": True},
    {"results": [], "has_more": True, "next_cursor": "current"},
    {"results": [], "has_more": False, "next_cursor": "extra"},
    {"results": [page("one"), page("two"), page("three")], "has_more": False},
])
def test_invalid_query_response_cannot_advance_the_scan(monkeypatch, data):
    install_fetch(monkeypatch, [response(data)])
    with pytest.raises(store.NotionScheduleError):
        asyncio.run(store.list_schedule_pages(environment(), 2, "current"))


def test_schedule_extractor_reads_custom_property_without_mutating_notion_data():
    env = environment()
    source = page()
    assert store.schedule_confirmed_date(env, source) == {"start": "2099-01-01", "end": "2099-01-02"}

    env.NOTION_PROP_DATE = "予定日時"
    source["properties"]["予定日時"] = {"date": {"start": "2099-02-01"}}
    custom_date = store.schedule_confirmed_date(env, source)
    assert custom_date == {"start": "2099-02-01"}
    assert custom_date is not None
    custom_date["start"] = "changed-by-caller"
    assert source["properties"]["予定日時"]["date"]["start"] == "2099-02-01"


def test_missing_or_empty_date_properties_return_none():
    assert store.schedule_confirmed_date(environment(), {"properties": {}}) is None
    assert store.schedule_confirmed_date(environment(), {"properties": {"日時": {"date": None}}}) is None


@pytest.mark.parametrize("value", [{"type": "rich_text", "rich_text": []}, {"date": []}, {"date": {"start": 10}}])
def test_invalid_date_property_raises_fixed_error(value):
    source = page()
    source["properties"]["日時"] = value
    with pytest.raises(store.NotionScheduleError, match="notion_schedule_property_invalid"):
        store.schedule_confirmed_date(environment(), source)


class MemoryState:
    def __init__(self):
        self.values = {}

    async def get_json(self, key):
        return self.values.get(key)

    async def put_json_if_changed(self, key, value):
        self.values[key] = value


def test_baseline_uses_canonical_page_key_and_calendar_event_identity():
    env = environment()
    state = MemoryState()
    asyncio.run(store.save_schedule_baseline(env, state, "PAGE-ONE", "event-one", SCHEDULE))

    assert state.values == {"sync:notion_schedule_baseline:pageone": {
        "calendar_id": "calendar-one", "event_id": "event-one", "schedule": SCHEDULE,
    }}
    assert asyncio.run(store.read_schedule_baseline(env, state, "page-one", "event-one")) == SCHEDULE
    assert asyncio.run(store.read_schedule_baseline(env, state, "page-one", "event-two")) is None

    env.GOOGLE_CALENDAR_ID = "calendar-two"
    assert asyncio.run(store.read_schedule_baseline(env, state, "page-one", "event-one")) is None


@pytest.mark.parametrize("saved_value", [None, [], {"schedule": SCHEDULE}, {
    "calendar_id": "calendar-one", "event_id": "event-one", "schedule": {"start": {"date": "invalid"}},
}])
def test_corrupt_baseline_is_treated_as_uninitialized(saved_value):
    state = MemoryState()
    state.values[store.schedule_baseline_key("page-one")] = saved_value
    assert asyncio.run(store.read_schedule_baseline(environment(), state, "page-one", "event-one")) is None
