"""Googleからの反映とNotionの日時直接編集が競合する場合の投影を検証する。"""

import asyncio
from types import SimpleNamespace

import pytest

import google_apply_sync as apply
from google_schedule_update import google_schedule
from notion_schedule_store import read_schedule_baseline, save_schedule_baseline
from state import StateStore
from tests.fakes import MemoryKV


BASELINE = {
    "start": {"dateTime": "2099-02-01T10:00:00Z"},
    "end": {"dateTime": "2099-02-01T11:00:00Z"},
}
GOOGLE_EDIT = {
    "start": {"dateTime": "2099-02-01T12:00:00Z"},
    "end": {"dateTime": "2099-02-01T13:00:00Z"},
}
NOTION_EDIT = {"start": "2099-02-01T19:30:00+09:00", "end": "2099-02-01T20:30:00+09:00"}
EVENT = {"id": "event-1", "summary": "打ち合わせ", **BASELINE}


@pytest.fixture
def projection(monkeypatch):
    env = SimpleNamespace(
        STATE_KV=MemoryKV(), GOOGLE_CALENDAR_ID="calendar-1", NOTION_TOKEN="test-token",
        NOTION_EVENT_INTERNAL_ID="internal-db", NOTION_SCHEDULE_REQUESTS_ENABLED="true",
    )
    state = StateStore(env)
    page = {
        "id": "internal-page", "parent": {"database_id": "internal-db"},
        "properties": {"日時": {"type": "date", "date": NOTION_EDIT.copy()}},
    }
    updates = []

    async def query(_env, _db_id, event_id):
        return page if event_id == EVENT["id"] else None

    async def get_page(_env, page_id):
        assert page_id == page["id"]
        return page

    async def update(_env, page_id, **fields):
        assert page_id == page["id"]
        if fields.get("name"):
            updates.append(fields)
            if fields.get("date_prop") is not None:
                page["properties"]["日時"]["date"] = fields["date_prop"]
        return True

    monkeypatch.setattr(apply, "_notion_query_by_google_event_id", query)
    monkeypatch.setattr(apply, "_notion_get_page", get_page)
    monkeypatch.setattr(apply, "_notion_update_event", update)
    return env, state, page, updates


@pytest.mark.parametrize("date", [NOTION_EDIT, {"start": "2099-02-01T10:00:00Z", "end": "2099-02-01T11:00:00Z"}])
def test_unchanged_google_date_does_not_write_notion_date(projection, date):
    env, state, page, updates = projection
    page["properties"]["日時"]["date"] = date.copy()
    asyncio.run(save_schedule_baseline(env, state, page["id"], EVENT["id"], google_schedule(EVENT)))

    result = asyncio.run(apply.apply_google_events(env, state, [{**EVENT, "summary": "件名を編集"}]))

    assert result["ok"] is True
    assert len(updates) == 1 and updates[0]["name"] == "件名を編集"
    assert updates[0]["date_prop"] is None
    assert page["properties"]["日時"]["date"] == date


@pytest.mark.parametrize("have_baseline", [False, True])
def test_google_projection_records_baseline_and_writes_changed_date(projection, have_baseline):
    env, state, page, updates = projection
    if have_baseline:
        asyncio.run(save_schedule_baseline(env, state, page["id"], EVENT["id"], google_schedule(EVENT)))
    current = {**EVENT, **GOOGLE_EDIT}

    result = asyncio.run(apply.apply_google_events(env, state, [current]))

    assert result["ok"] is True
    expected = {"start": GOOGLE_EDIT["start"]["dateTime"], "end": GOOGLE_EDIT["end"]["dateTime"]}
    assert updates[0]["date_prop"] == expected
    assert page["properties"]["日時"]["date"] == expected
    assert asyncio.run(read_schedule_baseline(env, state, page["id"], EVENT["id"])) == google_schedule(current)


def test_failed_internal_write_keeps_previous_baseline(projection):
    env, state, page, _updates = projection
    asyncio.run(save_schedule_baseline(env, state, page["id"], EVENT["id"], google_schedule(EVENT)))

    async def fail_update(*_args, **_fields):
        return False

    result = asyncio.run(apply.apply_google_events(
        env, state, [{**EVENT, **GOOGLE_EDIT}], notion_updater=fail_update,
    ))

    assert result["ok"] is False
    assert asyncio.run(read_schedule_baseline(env, state, page["id"], EVENT["id"])) == google_schedule(EVENT)


def test_google_restores_invalid_notion_date(projection):
    env, state, page, _updates = projection
    page["properties"]["日時"]["date"] = None
    asyncio.run(save_schedule_baseline(env, state, page["id"], EVENT["id"], google_schedule(EVENT)))

    result = asyncio.run(apply.apply_google_events(env, state, [EVENT]))

    assert result["ok"] is True
    assert page["properties"]["日時"]["date"] == {
        "start": BASELINE["start"]["dateTime"], "end": BASELINE["end"]["dateTime"],
    }


def test_discord_origin_projection_does_not_record_notion_edit_baseline(projection):
    env, state, page, _updates = projection
    discord_event = {
        **EVENT, "extendedProperties": {"private": {"ie_origin": "discord", "ie_discord_event_id": "discord-1"}},
    }

    result = asyncio.run(apply.apply_google_events(env, state, [discord_event]))

    assert result["ok"] is True
    assert asyncio.run(read_schedule_baseline(env, state, page["id"], EVENT["id"])) is None


@pytest.mark.parametrize("selected", [set(), {"event-1"}])
def test_only_selected_recurring_confirmation_is_projected(projection, selected):
    env, state, _page, updates = projection
    current = {**EVENT, **GOOGLE_EDIT, "recurringEventId": "recurring-1"}

    result = asyncio.run(apply.apply_google_events(
        env, state, [], recurring_selection=selected, confirmed_events={current["id"]: current},
    ))

    assert result["ok"] is True
    assert len(updates) == len(selected)


def test_confirmed_date_does_not_override_newer_google_list_or_pending_projection(projection):
    env, state, _page, updates = projection
    confirmed = {**EVENT, "updated": "2099-01-01T10:00:00Z"}
    later_event = {**EVENT, **GOOGLE_EDIT, "updated": "2099-01-01T12:00:00Z"}
    queue_key = "sync:google_apply_queue"

    for pending, listed in (([], [later_event]), ([later_event], [])):
        asyncio.run(state.put_json(queue_key, pending))
        result = asyncio.run(apply.apply_google_events(
            env, state, listed, confirmed_events={confirmed["id"]: confirmed},
        ))
        assert result["ok"] is True

    written_starts = [update["date_prop"]["start"] for update in updates if update["date_prop"] is not None]
    assert written_starts == [GOOGLE_EDIT["start"]["dateTime"]]


def test_newer_listed_restore_overrides_queued_cancel_despite_stale_confirmation(projection):
    env, state, _page, updates = projection
    cancelled = {"id": EVENT["id"], "status": "cancelled", "updated": "2099-01-01T11:00:00Z"}
    asyncio.run(state.put_json("sync:google_apply_queue", [cancelled]))
    confirmed = {**EVENT, "updated": "2099-01-01T10:00:00Z"}
    restored = {**EVENT, **GOOGLE_EDIT, "updated": "2099-01-01T12:00:00Z"}

    result = asyncio.run(apply.apply_google_events(
        env, state, [restored], confirmed_events={EVENT["id"]: confirmed},
    ))

    assert result["ok"] is True and not result["pending_events"]
    assert updates[0]["date_prop"]["start"] == GOOGLE_EDIT["start"]["dateTime"]


@pytest.mark.parametrize("from_queue", [False, True])
def test_confirmed_date_does_not_override_cancellation(projection, monkeypatch, from_queue):
    env, state, page, updates = projection
    canceled = {"id": EVENT["id"], "status": "cancelled"}
    archived = []

    async def archive(_env, current_page):
        archived.append(current_page["id"])
        return True

    monkeypatch.setattr(apply, "_notion_archive_page", archive)
    if from_queue:
        asyncio.run(state.put_json("sync:google_apply_queue", [canceled]))

    result = asyncio.run(apply.apply_google_events(
        env, state, [] if from_queue else [canceled], confirmed_events={EVENT["id"]: EVENT},
    ))

    assert result["ok"] is True
    assert archived == [page["id"]]
    assert updates == []
