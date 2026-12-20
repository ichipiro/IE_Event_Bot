import asyncio
import json
from argparse import Namespace
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tools import backfill_event_history
from tools import historical_calendar as history
from tools.historical_notion import HistoricalNotionError


_FIRST = date(2025, 11, 1)
_FOLLOWING = date(2025, 12, 1)


def _event(event_id, day=12, *, title="定例会", discord_id=None, **extra):
    event = {
        "id": event_id, "status": "confirmed", "summary": title,
        "start": {"dateTime": f"2025-11-{day:02}T10:00:00+09:00"},
        "end": {"dateTime": f"2025-11-{day:02}T11:00:00+09:00"}, **extra,
    }
    if discord_id:
        event["extendedProperties"] = {"private": {"ie_origin": "discord", "ie_discord_event_id": discord_id}}
    return event


def _page(index, event=None, *, archived=False, google_id="", discord_id=""):
    event = event or _event("unused")
    return {
        "id": f"{index:032x}", "in_trash": archived,
        "properties": {
            "イベント名": {"title": [{"plain_text": event["summary"]}]},
            "日時": {"date": {"start": event["start"]["dateTime"], "end": event["end"]["dateTime"]}},
            "GoogleイベントID": {"rich_text": [{"plain_text": google_id}]},
            "メッセージID": {"rich_text": [{"plain_text": discord_id}]},
        },
    }


@pytest.fixture
def sources(monkeypatch):
    notion = SimpleNamespace(read_pages=AsyncMock(), restore=AsyncMock(), create=AsyncMock())
    google = AsyncMock()
    monkeypatch.setattr(history, "read_google_history", google)
    monkeypatch.setattr(history, "HistoricalNotion", lambda env: notion)
    env = SimpleNamespace(NOTION_EVENT_INTERNAL_ID="internal", GOOGLE_CALENDAR_ID="calendar")
    return google, notion, env


def test_retry_reuses_restored_and_created_rows_after_lost_create_response(sources):
    google, notion, env = sources
    old = _event("repeat_12", recurringEventId="repeat", iCalUID="shared")
    new = _event("repeat_19", 19, recurringEventId="repeat", iCalUID="shared")
    current = _event("repeat_26", 26, recurringEventId="repeat", iCalUID="shared")
    old_page = _page(1, old, archived=True, google_id="previous_calendar_id")
    current_page = _page(2, current, google_id="repeat_26")
    google.return_value = [current, old, new, new.copy()]
    notion.read_pages.return_value = [old_page, current_page]
    before_write = AsyncMock()

    async def restore(page, *, before_write):
        await before_write()
        page["in_trash"] = False

    async def create(event, *, discord_id, before_write):
        await before_write()
        notion.read_pages.return_value.append(_page(3, event, google_id=event["id"]))
        raise HistoricalNotionError("response_lost")

    notion.restore.side_effect = restore
    notion.create.side_effect = create
    plan = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, ()))
    assert plan.preview()["counts"] == {"restore": 1, "create": 1, "existing": 1}
    notion.read_pages.assert_awaited_once_with(set())
    notion.restore.assert_not_called()
    notion.create.assert_not_called()
    assert asyncio.run(plan.apply(before_write)) == {
        "ok": False, "created": 0, "restored": 1, "error": "history_notion_write_failed",
    }
    assert before_write.await_count == 2

    retry = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, ()))
    assert retry.digest != plan.digest
    assert retry.preview()["counts"] == {"existing": 3}
    assert asyncio.run(retry.apply(before_write)) == {"ok": True, "created": 0, "restored": 0}
    assert notion.restore.await_count == notion.create.await_count == 1


def test_existing_row_matches_jst_date_even_with_different_time_and_ids(sources):
    google, notion, env = sources
    current = _event("new_id", discord_id="11", start={"dateTime": "2025-11-11T23:00:00Z"})
    google.return_value = [current]
    notion.read_pages.return_value = [_page(1, google_id="old_id", discord_id="10")]

    preview = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, ())).preview()
    assert preview["counts"] == {"existing": 1}
    assert preview["items"][0]["event_date"] == "2025-11-12"


def test_mismatched_nonempty_page_id_requires_review_not_overwrite(sources):
    google, notion, env = sources
    google.return_value = [_event("event")]
    page = _page(1, google_id="event")
    page["properties"]["ページID"] = {"rich_text": [{"plain_text": f"{2:032x}"}]}
    notion.read_pages.return_value = [page]
    plan = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, ()))
    assert plan.preview()["counts"] == {"conflict": 1}
    assert plan.preview()["items"][0]["reason"] == "page_id_mismatch"
    assert asyncio.run(plan.apply()) == {"ok": True, "created": 0, "restored": 0}
    notion.create.assert_not_awaited()


def test_ids_do_not_match_different_titles_or_start_dates(sources):
    google, notion, env = sources
    google.return_value = [_event("id_one", 19, discord_id="10"), _event("id_two", title="別の定例会", discord_id="20")]
    notion.read_pages.return_value = [_page(1, google_id="id_one", discord_id="10"),
                                     _page(2, google_id="id_two", discord_id="20")]

    preview = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, ())).preview()
    assert preview["counts"] == {"create": 2}


def test_multiple_google_events_on_same_title_and_date_produce_one_create(sources):
    google, notion, env = sources
    google.return_value = [_event("later"), _event("earlier", start={"dateTime": "2025-11-12T09:00:00+09:00"})]
    notion.read_pages.return_value = []

    preview = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, ())).preview()
    assert preview["counts"] == {"create": 1}
    assert preview["items"][0]["google_event_id"] == "earlier"


def test_archived_without_google_match_requires_selection_and_cancelled_page_is_held(sources):
    google, notion, env = sources
    cancelled = _event("cancelled", 19, status="cancelled")
    google.return_value = [cancelled]
    manual = _page(1, archived=True, discord_id="10")
    removed = _page(2, cancelled, archived=True, google_id="different_cancelled_id")
    notion.read_pages.return_value = [removed, manual]

    preview = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, ())).preview()
    assert preview["counts"] == {"review": 1, "conflict": 1}
    selected = (manual["id"], removed["id"], f"{3:032x}")
    preview = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, selected)).preview()
    assert preview["counts"] == {"restore": 1, "conflict": 1}
    assert preview["unavailable_selected_page_ids"] == [f"{3:032x}"]
    assert preview["items"][1]["reason"] == "google_cancelled"


@pytest.mark.parametrize("live", [False, True])
def test_id_only_cancellation_blocks_even_selected_restore(sources, live):
    google, notion, env = sources
    google.return_value = [{"id": "gone", "status": "cancelled"}]
    if live:
        google.return_value.append(_event("other"))
    page = _page(1, archived=True, google_id="gone")
    notion.read_pages.return_value = [page]

    plan = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, [page["id"]]))
    assert plan.preview()["counts"] == {"conflict": 1}
    assert plan.preview()["items"][0]["reason"] == "google_cancelled"
    asyncio.run(plan.apply())
    notion.restore.assert_not_awaited()
    notion.create.assert_not_awaited()


def test_archived_match_is_restored_even_if_start_time_and_event_ids_differ(sources):
    google, notion, env = sources
    google.return_value = [_event("has_id", title="定例会 A", start={"dateTime": "2025-11-12T09:00:00+09:00"})]
    archived = _page(1, _event("unused", title=" 定例会 A  "), archived=True, google_id="old_id")
    notion.read_pages.return_value = [archived]

    preview = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, ())).preview()
    assert preview["counts"] == {"restore": 1}
    assert preview["items"][0]["notion_page_ids"] == [archived["id"]]


def test_title_case_and_width_distinguish_events(sources):
    google, notion, env = sources
    google.return_value = [_event("ascii", title="定例会 A")]
    choices = [_page(1, _event("lowercase", title="定例会 a")), _page(2, _event("fullwidth", title="定例会 Ａ"))]
    notion.read_pages.return_value = choices

    preview = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, ())).preview()
    assert preview["counts"] == {"create": 1}


def test_all_day_overlap_excludes_event_ending_at_range_start(sources):
    google, notion, env = sources
    google.return_value = [
        _event("ended", start={"date": "2025-10-31"}, end={"date": "2025-11-01"}),
        _event("overlap", start={"date": "2025-10-31"}, end={"date": "2025-11-02"}),
    ]
    notion.read_pages.return_value = []

    preview = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, ())).preview()
    assert [row["google_event_id"] for row in preview["items"]] == ["overlap"]


def test_duplicate_archives_need_one_selection_and_existing_page_prevents_restoring(sources):
    google, notion, env = sources
    google.return_value = [_event("google")]
    first = _page(1, archived=True, google_id="first_old")
    second = _page(2, archived=True, google_id="second_old")
    notion.read_pages.return_value = [first, second]

    preview = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, ())).preview()
    assert preview["counts"] == {"conflict": 1}
    assert preview["items"][0]["reason"] == "multiple_archived_notion_pages"

    plan = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, (second["id"],)))
    assert plan.preview()["counts"] == {"restore": 1}
    asyncio.run(plan.apply())
    notion.restore.assert_awaited_once_with(second, before_write=None)

    notion.read_pages.return_value.append(_page(3, google_id="active"))
    preview = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, (second["id"],))).preview()
    assert preview["counts"] == {"existing": 1}


def test_named_google_timezones_are_converted_to_notion_date_offsets(sources):
    google, notion, env = sources
    google.return_value = [_event(
        "zones", start={"dateTime": "2025-11-15T09:00:00", "timeZone": "Asia/Tokyo"},
        end={"dateTime": "2025-11-15T02:00:00", "timeZone": "UTC"},
    )]
    notion.read_pages.return_value = []
    plan = asyncio.run(history.plan_history(env, _FIRST, _FOLLOWING, ()))
    assert asyncio.run(plan.apply(AsyncMock())) == {"ok": True, "created": 1, "restored": 0}
    written = notion.create.await_args.args[0]
    assert written["start"] == {"dateTime": "2025-11-15T09:00:00+09:00"}
    assert written["end"] == {"dateTime": "2025-11-15T11:00:00+09:00"}


def test_one_time_command_applies_only_the_current_preview(sources, capsys):
    google, notion, env = sources
    google.return_value = [_event("google")]
    notion.read_pages.return_value = []
    args = Namespace(start_date=_FIRST, end_date=_FOLLOWING, restore_page_id=[], apply_digest=None)

    assert asyncio.run(backfill_event_history._run(args, env)) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["counts"] == {"create": 1}
    notion.create.assert_not_awaited()

    args.apply_digest = preview["apply_digest"]
    notion.read_pages.return_value = [_page(1, google_id="other")]
    assert asyncio.run(backfill_event_history._run(args, env)) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "history_plan_changed"
    notion.create.assert_not_awaited()

    notion.read_pages.return_value = []
    assert asyncio.run(backfill_event_history._run(args, env)) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "created": 1, "restored": 0}
