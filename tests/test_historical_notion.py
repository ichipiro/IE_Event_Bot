"""履歴取り込みの Notion 照会範囲と書き込み前の照合を確認する。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from workers import Response

from tools import historical_notion as notion


_DATABASE = "1" * 32
_SOURCE = "2" * 32
_PAGE = "3" * 32
_TRASH = "4" * 32
_KNOWN = "5" * 32
_FOREIGN = "6" * 32


def _store():
    return notion.HistoricalNotion(SimpleNamespace(NOTION_EVENT_INTERNAL_ID=_DATABASE, NOTION_TOKEN="fixture"))


def _page(page_id, *, in_trash=False, is_archived=False, database_id=_DATABASE,
          title="定例会", start="2026-11-05", google_id="fixture-event"):
    return {
        "object": "page",
        "id": page_id,
        "parent": {"type": "data_source_id", "data_source_id": _SOURCE, "database_id": database_id},
        "properties": {
            "イベント名": {"title": [{"plain_text": title}]},
            "日時": {"date": {"start": start}},
            "GoogleイベントID": {"rich_text": [{"plain_text": google_id}]},
            "ページID": {"rich_text": [{"plain_text": page_id}]},
        },
        "last_edited_time": "2026-12-02T12:00:00Z",
        "in_trash": in_trash,
        "is_archived": is_archived,
    }


def _database():
    return {"object": "database", "id": _DATABASE, "data_sources": [{"id": _SOURCE}]}


def _listing(*results, next_cursor=None, **extra):
    return {"results": list(results), "next_cursor": next_cursor, "has_more": bool(next_cursor), **extra}


def _response(body):
    return Response(json.dumps(body), status=200)


def test_read_pages_combines_source_trash_and_known_ids(monkeypatch):
    async def fetch(url, *, method, headers, body, redirect):
        assert headers["Notion-Version"] == "2026-12-01"
        assert redirect == "manual"
        path = urlsplit(url).path
        if path == f"/v1/databases/{_DATABASE}":
            return _response(_database())
        assert {"GoogleイベントID", "ページID"} <= set(parse_qs(urlsplit(url).query)["filter_properties"])
        if path == f"/v1/data_sources/{_SOURCE}/query":
            assert method == "POST" and json.loads(body)["archive_status"] == "all"
            return _response(_listing(_page(_PAGE, is_archived=True)))
        if path == "/v1/search":
            payload = json.loads(body)
            assert payload["filter"] == {"property": "object", "value": "page", "in_trash": True}
            if "start_cursor" not in payload:
                foreign = _page(_FOREIGN, in_trash=True, database_id="7" * 32)
                return _response(_listing(foreign, next_cursor="trash-next"))
            assert payload["start_cursor"] == "trash-next"
            return _response(_listing(_page(_TRASH, in_trash=True)))
        assert path == f"/v1/pages/{_KNOWN}" and method == "GET"
        return _response(_page(_KNOWN, in_trash=True))

    monkeypatch.setattr(notion, "fetch", fetch)

    pages = asyncio.run(_store().read_pages([_TRASH, _KNOWN]))

    assert [page["id"] for page in pages] == [_PAGE, _TRASH, _KNOWN]


def test_incomplete_notion_query_is_an_error(monkeypatch):
    replies = [_database(), _listing(request_status={"type": "incomplete"})]
    monkeypatch.setattr(notion, "fetch", AsyncMock(side_effect=map(_response, replies)))

    with pytest.raises(notion.HistoricalNotionError, match="historical_notion_list_incomplete"):
        asyncio.run(_store().read_pages([]))


def test_in_scope_page_without_properties_is_an_error(monkeypatch):
    page = _page(_PAGE)
    del page["properties"]
    replies = [_database(), _listing(page)]
    monkeypatch.setattr(notion, "fetch", AsyncMock(side_effect=map(_response, replies)))

    with pytest.raises(notion.HistoricalNotionError, match="historical_notion_page_properties_invalid"):
        asyncio.run(_store().read_pages([]))


def test_create_rechecks_title_and_jst_start_date_without_creating_a_second_page(monkeypatch):
    pages = [_database(), _listing(_page(_PAGE, google_id="different", start="2026-11-04T17:00:00Z"))]
    fetch = AsyncMock(side_effect=map(_response, pages))
    create = AsyncMock()
    monkeypatch.setattr(notion, "fetch", fetch)
    monkeypatch.setattr(notion, "_notion_create_event", create)

    with pytest.raises(notion.HistoricalNotionError, match="historical_notion_duplicate_conflict"):
        asyncio.run(_store().create({
            "id": "fixture-event", "summary": "定例会", "start": {"date": "2026-11-05"},
            "end": {"date": "2026-11-06"},
        }))

    create.assert_not_awaited()
    assert json.loads(fetch.await_args_list[1].kwargs["body"])["filter"] == {
        "property": "イベント名", "title": {"contains": "定例会"},
    }


def test_restore_patches_only_the_hidden_status(monkeypatch):
    hidden = _page(_TRASH, in_trash=True)
    replies = [_database(), hidden, _listing(), _page(_TRASH)]
    fetch = AsyncMock(side_effect=map(_response, replies))
    monkeypatch.setattr(notion, "fetch", fetch)

    async def before_write():
        assert fetch.await_count == 3

    asyncio.run(_store().restore(hidden, before_write=before_write))

    args, kwargs = fetch.await_args_list[-1]
    assert urlsplit(args[0]).path == f"/v1/pages/{_TRASH}"
    assert kwargs["method"] == "PATCH"
    assert json.loads(kwargs["body"]) == {"in_trash": False}


def test_restore_refuses_replaced_google_id_even_when_edited_time_is_unchanged(monkeypatch):
    hidden = _page(_TRASH, in_trash=True)
    current = _page(_TRASH, in_trash=True, google_id="cancelled-event")
    replies = [_database(), current, _listing(), _page(_TRASH)]
    fetch = AsyncMock(side_effect=map(_response, replies))
    monkeypatch.setattr(notion, "fetch", fetch)
    with pytest.raises(notion.HistoricalNotionError, match="historical_notion_restore_target_changed"):
        asyncio.run(_store().restore(hidden))
    assert all(call.kwargs["method"] == "GET" for call in fetch.await_args_list)


def test_create_hook_runs_after_checking_same_title_events_on_other_days(monkeypatch):
    class LockLost(RuntimeError):
        pass

    fetch = AsyncMock(side_effect=map(_response, [_database(), _listing(_page(_PAGE, start="2026-11-04"))]))
    create = AsyncMock()
    monkeypatch.setattr(notion, "fetch", fetch)
    monkeypatch.setattr(notion, "_notion_create_event", create)

    async def before_write():
        assert fetch.await_count == 2
        raise LockLost()

    with pytest.raises(LockLost):
        asyncio.run(_store().create(
            {"id": "fixture-event", "summary": "定例会", "start": {"date": "2026-11-05"}},
            discord_id="fixture-discord-id", before_write=before_write,
        ))

    create.assert_not_awaited()
    assert json.loads(fetch.await_args_list[1].kwargs["body"])["filter"] == {
        "property": "イベント名", "title": {"contains": "定例会"},
    }


@pytest.mark.parametrize("stored_id", ["", _FOREIGN])
def test_create_rejects_missing_or_wrong_page_id_on_readback(monkeypatch, stored_id):
    page = _page(_PAGE)
    page["properties"]["ページID"] = {"rich_text": [{"plain_text": stored_id}]}
    monkeypatch.setattr(notion, "fetch", AsyncMock(side_effect=map(_response, [_database(), _listing(), page])))
    monkeypatch.setattr(notion, "_notion_create_event", AsyncMock(return_value=_PAGE))

    with pytest.raises(notion.HistoricalNotionError, match="historical_notion_create_unverified"):
        asyncio.run(_store().create({"id": "fixture-event", "summary": "定例会", "start": {"date": "2026-11-05"}}))


@pytest.mark.parametrize("change", ["other_id", "other_event", "edited", "hidden", "unknown", "malformed"])
def test_repair_refuses_changed_or_uncertain_target(monkeypatch, change):
    page, current = _page(_PAGE), _page(_PAGE)
    page["properties"]["ページID"] = {"rich_text": []}
    if change != "other_id":
        current["properties"]["ページID"] = {"rich_text": []}
    if change == "other_event":
        current["properties"]["GoogleイベントID"] = {"rich_text": [{"plain_text": "other"}]}
    elif change == "edited":
        current["last_edited_time"] = "2026-12-02T13:00:00Z"
    elif change == "hidden":
        current["in_trash"] = True
    elif change == "unknown":
        del current["properties"]["ページID"]
    elif change == "malformed":
        current["properties"]["ページID"] = {"rich_text": [{"text": "invalid"}]}
    monkeypatch.setattr(notion, "fetch", AsyncMock(side_effect=map(_response, [_database(), current])))
    update = AsyncMock()
    monkeypatch.setattr(notion, "_notion_update_event", update)
    with pytest.raises(notion.HistoricalNotionError, match="historical_notion_repair_target_changed"):
        asyncio.run(_store().repair(page))
    update.assert_not_awaited()


def test_repair_refuses_another_active_page_created_after_preview(monkeypatch):
    page = _page(_PAGE)
    page["properties"]["ページID"] = {"rich_text": []}
    replies = [_database(), page, _listing(page, _page(_KNOWN))]
    monkeypatch.setattr(notion, "fetch", AsyncMock(side_effect=map(_response, replies)))
    update = AsyncMock(return_value=True)
    monkeypatch.setattr(notion, "_notion_update_event", update)
    with pytest.raises(notion.HistoricalNotionError, match="historical_notion_duplicate_conflict"):
        asyncio.run(_store().repair(page))
    update.assert_not_awaited()


def test_create_keeps_google_id_and_all_day_end_in_internal_database(monkeypatch):
    replies = [_database(), _listing(), _page(_PAGE)]
    fetch = AsyncMock(side_effect=map(_response, replies))
    create = AsyncMock(return_value=_PAGE)
    monkeypatch.setattr(notion, "fetch", fetch)
    monkeypatch.setattr(notion, "_notion_create_event", create)

    asyncio.run(_store().create(
        {"id": "fixture-event", "summary": "定例会", "start": {"date": "2026-11-05"},
         "end": {"date": "2026-11-06"}},
        discord_id="fixture-discord-id",
    ))

    [call] = create.await_args_list
    assert call.args[1] == _DATABASE
    assert call.kwargs["google_event_id"] == "fixture-event"
    assert call.kwargs["message_id"] == "fixture-discord-id"
    assert call.kwargs["date_prop"] == {"start": "2026-11-05", "end": "2026-11-06"}
