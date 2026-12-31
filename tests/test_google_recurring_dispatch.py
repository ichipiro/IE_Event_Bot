"""繰り返し予定の選出と既存同期キューの保存境界を確認する。"""

import asyncio
import json

from state import StateStore
from tests.test_google_sync_pipeline import CURSOR, QUEUE, Pipeline, event


SERIES_KEY = "sync:google_recurring"


def dispatch(pipeline, *items):
    worker = pipeline.worker
    worker.env.SYNC_ALL_INCLUDE_DISCORD_NOTION = "true"
    store = StateStore(worker.env)
    series = {
        "version": 1, "calendar_id": "test-calendar", "series": {"series": {
            "ical_uid": "series@example.test", "selected_id": "next",
            "content_hash": "test-content-hash", "advance_at": "2099-02-02T00:00:00+09:00",
        }},
    }

    async def fetch(_env, _state, *, commit_cursor):
        assert not commit_cursor
        return {"ok": True, "items": list(items), "next_updated_min": items[0]["updated"],
                "recurring_state": series, "recurring_selected_ids": ["next"]}

    async def discord_runner(_env, state):
        assert await state.get_json(SERIES_KEY) == series
        return {"ok": True}

    async def run():
        response = await worker._run_sync_dispatch(
            None, store, "manual", google_fetcher=fetch, discord_runner=discord_runner,
        )
        return response.status, json.loads(await response.text())

    return asyncio.run(run())


def test_dispatch_discards_future_legacy_queue_and_commits_selection(monkeypatch):
    pipeline = Pipeline(monkeypatch)
    upcoming = event("next", recurringEventId="series")
    future = event("future", recurringEventId="series")
    pipeline.kv.data[QUEUE] = json.dumps([future])

    status, result = dispatch(pipeline, upcoming)

    assert status == 200
    assert set(pipeline.pages) == {"page-next"}
    assert json.loads(pipeline.kv.data[QUEUE]) == []
    writes = [key for key, _ in pipeline.kv.put_calls]
    assert writes.index(QUEUE) < writes.index(SERIES_KEY) < writes.index(CURSOR)
    assert "recurring_state" not in result["google"]


def test_dispatch_leaves_occurrence_in_retry_queue_if_apply_fails(monkeypatch):
    pipeline = Pipeline(monkeypatch)
    pipeline.fail_query = True
    upcoming = event("next", recurringEventId="series")

    status, _ = dispatch(pipeline, upcoming)

    assert status == 500
    assert json.loads(pipeline.kv.data[QUEUE]) == [upcoming]
    assert SERIES_KEY in pipeline.kv.data and CURSOR not in pipeline.kv.data
