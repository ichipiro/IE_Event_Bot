"""外部Notionの読み取り専用プレビューと、再掲載防止のJST年境界。"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from discord_calendar_data import CalendarReadError
from entry import Default
from event_settings import EventOptions
from google_recurring import RECURRING_STATE_KEY
from state import StateStore
from tests.fakes import MemoryKV, Request, make_sync_coordinator_namespace
from tests.test_discord_meeting_visibility import VisibilityAPI
from tests.test_google_meeting_visibility import EXTERNAL_DB, VisibilityScenario
from tests.test_google_sync_pipeline import event
from tests.test_notion_calendar_data import _INTERNAL_DB, _PUBLIC_DB, _mock_pages, _page, _read


@pytest.fixture
def worker():
    service = Default()
    service.env = SimpleNamespace(
        INTERNAL_API_TOKEN="test-admin", NOTION_TOKEN="test-notion", NOTION_EVENT_ID=_PUBLIC_DB,
        NOTION_EVENT_INTERNAL_ID=_INTERNAL_DB,
    )
    return service


def preview(worker, query="through_year=2025", *, method="POST", auth=True):
    return asyncio.run(worker.fetch(Request(
        "https://test.invalid/admin/external-events/preview?" + query, method=method,
        headers={"Authorization": "Bearer test-admin"} if auth else {},
    )))


@pytest.mark.parametrize("query,method,auth,status", [
    ("through_year=2026", "GET", False, 401), ("through_year=2026", "POST", False, 401),
    ("through_year=2026", "GET", True, 405), ("", "POST", True, 400),
    ("through_year=2027", "POST", True, 400), ("through_year=2026&apply=1", "POST", True, 400),
    ("through_year=2025&through_year=2026", "POST", True, 400),
])
def test_preview_rejects_invalid_inputs_without_notion(worker, monkeypatch, query, method, auth, status):
    requests = _mock_pages(monkeypatch)
    assert preview(worker, query, method=method, auth=auth).status == status
    assert not requests


@pytest.mark.parametrize("cutoff,status", [("2025", 400), ("invalid", 503)])
def test_preview_cannot_include_2026_beyond_configured_cutoff(worker, monkeypatch, cutoff, status):
    worker.env.EXTERNAL_EVENT_EXCLUDE_THROUGH_YEAR = cutoff
    requests = _mock_pages(monkeypatch)
    response = preview(worker, "through_year=2026")
    assert response.status == status and not requests
    assert "targets" not in asyncio.run(response.json())


@pytest.mark.parametrize("year,ids", [(2025, [1]), (2026, [1, 2, 3])])
def test_preview_only_queries_external_and_uses_start_date_in_jst(worker, monkeypatch, year, ids):
    worker.env.EXTERNAL_EVENT_EXCLUDE_THROUGH_YEAR = str(year)
    requests = _mock_pages(monkeypatch, {
        "results": [_page(1, "名称は返さない", "2025-12-31T14:59:59Z"), _page(2, "会", "2025-12-31T15:00:00Z"),
                    _page(3, "会", "2026-12-31", "2027-01-02"), _page(4, "会", "2026-12-31T15:00:00Z")],
        "has_more": True, "next_cursor": "next",
    }, {"results": [_page(5, "不明", "invalid"), _page(6, "除外", "2025-01-01", archived=True),
                    _page(7, "空欄", None)], "has_more": False})
    response = preview(worker, f"through_year={year}")
    assert response.status == 200 and response.headers["cache-control"] == "no-store"
    result = asyncio.run(response.json())
    assert result["preview_only"] and result["count"] == len(ids)
    assert [item["page_id"] for item in result["targets"]] == [f"{number:032x}" for number in ids]
    assert result["targets"][0]["start_jst"] == "2025-12-31T23:59:59+09:00"
    assert result["invalid_dates"] == [f"{number:032x}" for number in (5, 7)]
    assert "名称は返さない" not in str(result)
    assert [url for url, _ in requests] == [f"https://api.notion.com/v1/databases/{_PUBLIC_DB}/query"] * 2
    assert [json.loads(options["body"]) for _, options in requests] == [
        {"page_size": 100}, {"page_size": 100, "start_cursor": "next"},
    ]


def test_preview_does_not_return_partial_or_cross_database_results(worker, monkeypatch):
    calls = _mock_pages(monkeypatch, {"results": [_page(1, "会", "2024-06-01"),
                         _page(2, "内部", "2024-06-01", database_id=_INTERNAL_DB)], "has_more": False})
    response = preview(worker)
    assert response.status == 502 and "targets" not in asyncio.run(response.json())
    worker.env.NOTION_EVENT_ID = _INTERNAL_DB.upper()
    assert preview(worker).status == 503
    assert len(calls) == 1


@pytest.mark.parametrize("cutoff", ["2025", "2026"])
@pytest.mark.parametrize("time,allowed", [("14:59:59Z", False), ("15:00:00Z", True)])
def test_cutoff_blocks_only_external_writes_in_both_directions(monkeypatch, cutoff, time, allowed):
    start = f"{cutoff}-12-31T{time}"
    scenario = VisibilityScenario(monkeypatch)
    scenario.env.EXTERNAL_EVENT_EXCLUDE_THROUGH_YEAR = cutoff
    scenario.seed_page("internal", scenario.env.NOTION_EVENT_INTERNAL_ID)
    assert scenario.run(event("google-event", start={"dateTime": start}))["ok"]
    assert (("create", EXTERNAL_DB) in scenario.calls) == allowed
    assert ("update", "internal") in scenario.calls
    api = VisibilityAPI(monkeypatch)
    api.env.EXTERNAL_EVENT_EXCLUDE_THROUGH_YEAR = cutoff
    api.events[0]["scheduled_start_time"] = start
    assert api.poll()["ok"] and len(api.google) == 1
    assert len(api.public_pages()) == int(allowed)
    assert len(api.pages) == 1 + int(allowed)


def test_public_calendar_keeps_events_starting_in_2026_jst(worker, monkeypatch):
    worker.env.EXTERNAL_EVENT_EXCLUDE_THROUGH_YEAR = "2025"
    _mock_pages(monkeypatch, {"results": [
        _page(1, "前年から継続", "2025-12-31", "2026-01-02"),
        _page(2, "元日午前零時", "2025-12-31T15:00:00Z"), _page(3, "終日", "2026-01-02"),
    ], "has_more": False})
    days = _read(worker.env, 2026, 1)
    assert {day: [item.title for item in rows] for day, rows in days.items()} == {1: ["元日午前零時"], 2: ["終日"]}


@pytest.mark.parametrize("mapping_delayed", [False, True])
def test_public_calendar_hides_pending_private_occurrence_and_closed_year(worker, monkeypatch, mapping_delayed):
    env = worker.env
    env.STATE_KV = MemoryKV()
    env.DISCORD_GUILD_ID = "123"
    env.SYNC_COORDINATOR = make_sync_coordinator_namespace()
    env.EVENT_SETTINGS_ENABLED = env.GOOGLE_RECURRING_NEXT_ONLY = "true"
    env.GOOGLE_CALENDAR_ID = "calendar"
    env.EXTERNAL_EVENT_EXCLUDE_THROUGH_YEAR = "2026"
    state = StateStore(env)
    asyncio.run(state.put_json(RECURRING_STATE_KEY, {
        "version": 1, "calendar_id": "calendar", "series": {"series": {"selected_id": "first"}},
    }))
    if not mapping_delayed:
        asyncio.run(state.set_gcal_discord_map({"first": "12345"}))
    asyncio.run(state.save_series_rule("series", 0, EventOptions(public=False)))
    private = _page(1, "内部", "2027-01-02")
    private["properties"]["GoogleイベントID"] = {"rich_text": [{"plain_text": "first"}]}
    legacy = _page(4, "内部・旧形式", "2027-01-02")
    legacy["properties"]["メッセージID"] = {"rich_text": [{"plain_text": "12345"}]}
    requests = _mock_pages(monkeypatch, {"results": [private, legacy, _page(2, "公開定例会", "2027-01-02"),
                            _page(3, "除外", "2026-12-30", "2027-01-02")], "has_more": False})
    if mapping_delayed:
        # ID未確認の間は旧形式の行を安全に判定できない。
        with pytest.raises(CalendarReadError, match="settings_unavailable"):
            _read(env, 2027, 1)
        assert not requests
        asyncio.run(state.set_gcal_discord_map({"first": "12345"}))
    days = _read(env, 2027, 1)
    assert {day: [item.title for item in rows] for day, rows in days.items()} == {2: ["公開定例会"]}
    for key in (RECURRING_STATE_KEY, "map:gcal_discord"):
        saved = env.STATE_KV.data[key]
        env.STATE_KV.data[key] = "null"
        with pytest.raises(CalendarReadError, match="settings_unavailable"):
            _read(env, 2027, 1)
        env.STATE_KV.data[key] = saved
    env.SYNC_COORDINATOR = None
    with pytest.raises(CalendarReadError, match="settings_unavailable"):
        _read(env, 2027, 1)
    assert len(requests) == 1
