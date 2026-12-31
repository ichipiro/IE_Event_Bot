"""カレンダーに渡す Notion 内部・公開予定の取得を検証する。"""

import asyncio
import json
from datetime import date
from types import SimpleNamespace

import pytest
from workers import Response

import notion_calendar_data as calendar


_PUBLIC_DB = "cccccccccccccccccccccccccccccccc"
_INTERNAL_DB = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
_DISCORD_DB = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


@pytest.fixture
def env():
    return SimpleNamespace(
        NOTION_EVENT_ID="CCCCCCCC-CCCC-CCCC-CCCC-CCCCCCCCCCCC",
        NOTION_EVENT_INTERNAL_ID="AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA",
        NOTION_TOKEN="fixture-token",
        DISCORD_GUILD_ID="123",
    )


def _page(number, title, start, end=None, *, database_id=_PUBLIC_DB, zone=None, location="", **metadata):
    return {
        "object": "page", "id": f"{number:032x}",
        "parent": {"type": "database_id", "database_id": database_id},
        "properties": {
            "イベント名": {"type": "title", "title": [{"plain_text": title}]},
            "日時": {"type": "date", "date": {"start": start, "end": end, "time_zone": zone}},
            "場所": {"type": "rich_text", "rich_text": [{"plain_text": location}]},
            "内容": {"type": "rich_text", "rich_text": [{"plain_text": "表示対象外の説明"}]},
            "イベントURL": {"type": "url", "url": "https://discord.com/events/12/34"},
        },
        **metadata,
    }


def _mock_pages(monkeypatch, *pages):
    pending = iter(pages)
    requests = []

    async def fetch(url, **options):
        requests.append((url, options))
        result = next(pending)
        return result if isinstance(result, Response) else Response(json.dumps(result))

    monkeypatch.setattr(calendar, "fetch", fetch)
    return requests


def _read(env, year=2028, month=2):
    return asyncio.run(calendar.read_public_month(env, year, month))


def test_lists_only_active_rows_belonging_to_external_database(monkeypatch, env):
    public = _page(1, "外部公開イベント", "2028-02-18T06:00:00Z", "2028-02-18T07:00:00Z", location="公開会場")
    public["properties"]["場所"]["rich_text"].append({"type": "mention", "plain_text": "内部ページの表示名"})
    public["properties"]["メッセージID"] = {"rich_text": [{"plain_text": "456"}]}
    requests = _mock_pages(monkeypatch, {
        "results": [
            public,
            _page(2, "内部だけのイベント", "2028-02-18", database_id=_INTERNAL_DB),
            _page(3, "保存済みの定例会", "2028-02-18"),
            _page(4, "アーカイブ済み", "2028-02-18", archived=True),
            _page(5, "ゴミ箱へ移動済み", "2028-02-18", in_trash=True),
            _page(6, "日時が未入力", None),
            _page(7, "所属不明", "2028-02-18", parent={"type": "page_id", "database_id": _PUBLIC_DB}),
        ],
        "has_more": True, "next_cursor": "next",
    }, {
        "results": [_page(8, "次ページの公開イベント", "2028-02-20")], "has_more": False,
    })

    assert calendar.public_calendar_configured(env)
    result = _read(env)
    assert {day: [event.title for event in events] for day, events in result.items()} == {
        18: ["保存済みの定例会", "外部公開イベント"], 20: ["次ページの公開イベント"],
    }
    event = result[18][1]
    assert event.location == "公開会場" and event.discord_url is None
    assert event.start.isoformat() == "2028-02-18T15:00:00+09:00"
    assert result[20][0].end == date(2028, 2, 21)
    assert [url for url, _ in requests] == [f"https://api.notion.com/v1/databases/{_PUBLIC_DB}/query"] * 2
    assert [json.loads(options["body"]) for _, options in requests] == [
        {"page_size": 100}, {"page_size": 100, "start_cursor": "next"},
    ]
    assert requests[0][1]["method"] == "POST" and requests[0][1]["redirect"] == "manual"
    assert requests[0][1]["headers"]["Notion-Version"] == "2022-06-28"


def test_month_includes_overlap_and_respects_the_stored_all_day_end(monkeypatch, env):
    env.NOTION_PROP_TITLE = "件名"
    env.NOTION_PROP_DATE = "開催日時"
    notion = _page(1, "Notion の終日", "2028-01-31", "2028-02-02")
    google = _page(2, "同期した Google の終日", "2028-01-31", "2028-02-02")
    google["properties"]["GoogleイベントID"] = {"rich_text": [{"plain_text": "synced-event"}]}
    timed = _page(3, "月をまたぐ時刻付き", "2028-01-31T14:30:00", "2028-01-31T15:30:00", zone="UTC")
    for page in (notion, google, timed):
        properties = page["properties"]
        properties["件名"] = properties.pop("イベント名")
        properties["開催日時"] = properties.pop("日時")
    _mock_pages(monkeypatch, {"results": [notion, google, timed], "has_more": False})

    result = _read(env)
    assert [event.title for event in result[1]] == ["Notion の終日", "同期した Google の終日", "月をまたぐ時刻付き"]
    assert [event.title for event in result[2]] == ["Notion の終日"]
    assert result[1][2].end.isoformat() == "2028-02-01T00:30:00+09:00"


@pytest.mark.parametrize(("key", "value"), [
    ("NOTION_EVENT_ID", ""),
    ("NOTION_EVENT_ID", "invalid-public-id"),
    ("NOTION_EVENT_INTERNAL_ID", "CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC"),
    ("NOTION_DISCORD_CALENDAR_ID", "cccccccccccccccccccccccccccccccc"),
    ("NOTION_TOKEN", ""),
])
def test_rejects_missing_or_conflicting_public_configuration(monkeypatch, env, key, value):
    requests = _mock_pages(monkeypatch)
    setattr(env, key, value)

    assert not calendar.public_calendar_configured(env)
    with pytest.raises(calendar.CalendarReadError, match="notion_calendar_config_missing"):
        _read(env)
    assert requests == []


@pytest.mark.parametrize(("last", "code"), [
    (Response("詳細を返さない", status=403), "notion_calendar_api_failed"),
    ({"results": [], "has_more": True, "next_cursor": "next"}, "notion_calendar_pagination_invalid"),
    ({"results": [], "has_more": "false"}, "notion_calendar_response_invalid"),
])
def test_read_failure_does_not_return_a_partial_month(monkeypatch, env, last, code):
    _mock_pages(monkeypatch, {
        "results": [_page(1, "取得済み", "2028-02-18")], "has_more": True, "next_cursor": "next",
    }, last)

    with pytest.raises(calendar.CalendarReadError, match=code):
        _read(env)


def test_internal_month_reads_regular_meetings_and_only_internal_pages(monkeypatch, env):
    env.NOTION_PROP_MESSAGE_ID = "Discord予定ID"
    meeting = _page(
        1, "月次定例会", "2028-02-18T14:00:00Z", "2028-02-18T15:00:00Z",
        database_id=_INTERNAL_DB, location="会議室",
    )
    meeting["properties"]["Discord予定ID"] = {"rich_text": [{"plain_text": "456"}]}
    walk = _page(2, "会場見学", "2028-02-19", database_id=_INTERNAL_DB)
    walk["properties"]["Discord予定ID"] = {"rich_text": [{"plain_text": "../../456"}]}
    requests = _mock_pages(monkeypatch, {
        "results": [
            meeting,
            _page(3, "公開用データベースの別予定", "2028-02-18"),
            _page(4, "アーカイブ済みの定例会", "2028-02-18", database_id=_INTERNAL_DB, archived=True),
        ],
        "has_more": True,
        "next_cursor": "next",
    }, {"results": [walk], "has_more": False})

    result = asyncio.run(calendar.read_internal_month(env, 2028, 2))
    assert {day: [event.title for event in events] for day, events in result.items()} == {
        18: ["月次定例会"], 19: ["会場見学"],
    }
    assert result[18][0].location == "会議室"
    assert result[18][0].discord_url == "https://discord.com/events/123/456"
    assert result[18][0].end.isoformat() == "2028-02-19T00:00:00+09:00"
    assert result[19][0].discord_url is None
    assert [url for url, _ in requests] == [f"https://api.notion.com/v1/databases/{_INTERNAL_DB}/query"] * 2


def test_internal_month_uses_the_configured_discord_calendar_database(monkeypatch, env):
    env.NOTION_DISCORD_CALENDAR_ID = "BBBBBBBB-BBBB-BBBB-BBBB-BBBBBBBBBBBB"
    requests = _mock_pages(monkeypatch, {
        "results": [
            _page(1, "表示テスト用定例会", "2028-02-18", database_id=_DISCORD_DB),
            _page(2, "同期用データベースの予定", "2028-02-18", database_id=_INTERNAL_DB),
        ],
        "has_more": False,
    })

    assert calendar.internal_calendar_configured(env)
    assert calendar.public_calendar_configured(env)
    result = asyncio.run(calendar.read_internal_month(env, 2028, 2))

    assert [event.title for event in result[18]] == ["表示テスト用定例会"]
    assert [url for url, _ in requests] == [f"https://api.notion.com/v1/databases/{_DISCORD_DB}/query"]


@pytest.mark.parametrize("database_id", ["invalid-discord-id", _INTERNAL_DB, _PUBLIC_DB])
def test_invalid_discord_calendar_database_does_not_read_the_sync_database(monkeypatch, env, database_id):
    env.NOTION_DISCORD_CALENDAR_ID = database_id
    requests = _mock_pages(monkeypatch)

    assert not calendar.internal_calendar_configured(env)
    with pytest.raises(calendar.CalendarReadError, match="notion_calendar_config_missing"):
        asyncio.run(calendar.read_internal_month(env, 2028, 2))
    assert requests == []


@pytest.mark.parametrize("internal_database_id", ["", "invalid"])
def test_internal_month_requires_configured_internal_database(monkeypatch, env, internal_database_id):
    env.NOTION_EVENT_INTERNAL_ID = internal_database_id
    requests = _mock_pages(monkeypatch)

    with pytest.raises(calendar.CalendarReadError, match="notion_calendar_config_missing"):
        asyncio.run(calendar.read_internal_month(env, 2028, 2))
    assert requests == []
