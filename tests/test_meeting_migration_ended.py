"""終了を確認した通常系列だけを旧定例会の開催回照合から外す。"""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from event_settings import EventOptions, settings_scope
from google_recurring import RECURRING_STATE_KEY
from meeting_migration_check import digest
from state import StateStore
from tests import test_meeting_migration as migration
from tests.test_google_recurring_end_to_end import CALENDAR_PATH, response


_SID = "old-course"
_UID = "course-ended@example.test"
_PARENT = f"{CALENDAR_PATH}/{_SID}"
_UNTIL = "RRULE:FREQ=WEEKLY;UNTIL=20200408T010000Z"
_COUNT = "RRULE:FREQ=WEEKLY;COUNT=2"


def _course(day):
    start = {"dateTime": f"2020-04-{day:02d}T01:00:00Z"}
    return {"id": f"course-{day}", "iCalUID": _UID, "recurringEventId": _SID, "status": "confirmed",
            "summary": "春の連続講座", "originalStartTime": dict(start), "start": start,
            "end": {"dateTime": f"2020-04-{day:02d}T02:00:00Z"}}


@pytest.fixture
def ended(monkeypatch):
    return _add_ended(migration.MigrationScenario(monkeypatch), monkeypatch)


def _add_ended(s, monkeypatch):
    s.configure()
    env = s.worker.env
    total = len(json.loads(env.STATE_KV.data[RECURRING_STATE_KEY])["series"]) + 1
    env.MEETING_MIGRATION_EXPECTED = f"{total}:1"
    env.MEETING_MIGRATION_ENDED = digest([settings_scope(env), [[_SID, _UID]]])
    env.SYNC_DO_LOCK_TTL_SECONDS = "120"
    row = {"ical_uid": _UID, "selected_id": "", "schedule": None, "content_hash": "",
           "change_hash": "old", "advance_at": "2099-04-14T00:00:00Z"}
    migration._change_json(s, RECURRING_STATE_KEY, lambda obj: obj["series"].update({_SID: row}))
    parent = {**_course(1), "id": _SID, "recurrence": [_UNTIL], "etag": '"v1"'}
    del parent["recurringEventId"], parent["originalStartTime"]
    mock = SimpleNamespace(s=s, env=env, parent=parent, status=200, page_status=200, expansion=[],
                           pages=[{"items": [_course(1)], "nextPageToken": "1"}, {"items": [_course(8)]}])
    api = s.google_api

    def google(method, path, query, body):
        if path == _PARENT:
            assert method == "GET"
            return response(mock.parent, mock.status)
        if path == _PARENT + "/instances":
            assert method == "GET" and query["showDeleted"] == ["true"]
            assert "timeMin" not in query and "timeMax" not in query
            return response(mock.pages[int(query.get("pageToken", [0])[0])], mock.page_status)
        if path == CALENDAR_PATH and query.get("iCalUID") == [_UID]:
            return response({"items": mock.expansion})
        return api(method, path, query, body)

    monkeypatch.setattr(s, "google_api", google)
    return mock


def _check(mock):
    before = migration._observed(mock.s)
    result = migration._request(mock.s.worker, migration._CHECK)
    body = asyncio.run(result.json())
    assert result.status == 200, body
    assert body["selected"] == body["ended"] == body["private"] == 1
    assert all(word not in str(body) for word in (_SID, _UID, "連続講座", "course-1"))
    assert migration._observed(mock.s) == before
    return body["digest"]


def _row(mock):
    return json.loads(mock.env.STATE_KV.data[RECURRING_STATE_KEY])["series"][_SID]


def test_ended_review_cannot_exempt_missing_active_selection(monkeypatch):
    s = migration.MigrationScenario(monkeypatch, mixed=True)
    mock = _add_ended(s, monkeypatch)
    kv = mock.env.STATE_KV.data
    original = kv[migration._SNAPSHOT]
    did = json.loads(kv["map:gcal_discord"])["public"]
    migration._change_json(s, migration._SNAPSHOT, lambda rows: rows.pop(did))
    result = migration._request(s.worker, migration._CHECK)
    assert result.status == 409 and asyncio.run(result.json())["error"] == "meeting_binding_missing"
    kv[migration._SNAPSHOT] = original
    result = migration._request(s.worker, migration._CHECK)
    data = asyncio.run(result.json())
    assert result.status == 200 and data["selected"] == 2 and data["private"] == data["ended"] == 1
    assert s.resume(data["digest"]).status == 200
    s.calls.clear()
    s.run_manual()
    assert s.phase() == "running" and len(s.calls) < 50
    assert all(method == "GET" or url.endswith("/query") for method, url in s.calls)


@pytest.mark.parametrize("rrule", [_UNTIL, _COUNT])
def test_ended_ordinary_series_is_preserved_but_not_projected(ended, rrule):
    s = ended.s
    ended.parent["recurrence"] = [rrule]
    before = migration._observed(s)
    assert s.resume(_check(ended)).status == 200
    s.calls.clear()
    s.run_manual()
    assert s.phase() == "running" and migration._observed(s)[1:-1] == before[1:-1]
    assert all(method == "GET" or url.endswith("/query") for method, url in s.calls)
    assert sum("/instances?" in url for _, url in s.calls) == 2
    assert len(s.calls) < 50  # このfixtureの初回外部HTTP数。実環境の枠・待ち時間とは別。
    entry = _row(ended)
    assert entry["selected_id"] == "" and entry["schedule"] is None and entry["content_hash"] == ""
    assert len(entry["ended_proof"]) == 64
    assert entry["title"] == "春の連続講座"
    assert s.resume(_check(ended), migration._COMPLETE).status == 200 and s.phase() == "closed"
    assert _row(ended) == entry


@pytest.mark.parametrize("problem", [
    "no_review", "other_review", "wrong_total", "private", "uid", "id", "missing_title", "meeting",
    "parent_cancelled", "missing_parent", "denied", "no_end", "future_until", "unsupported", "invalid_rule",
    "short_count", "duplicate", "foreign", "postponed", "ongoing", "future_original", "no_items", "empty",
    "loop", "empty_token", "too_many_pages", "page_error", "unknown_status", "invalid_time", "old_meeting",
    "pending", "dirty_row", "new_selection", "expired_lock", "unspecified_end", "special_event", "ambiguous_original",
    "fractional_end", "invalid_original_offset",
])
def test_unresolved_series_stops_before_writes(ended, problem, monkeypatch):
    s, env, parent = ended.s, ended.env, ended.parent
    last = ended.pages[-1]["items"][0]
    if problem == "no_review":
        del env.MEETING_MIGRATION_ENDED
    elif problem == "other_review":
        env.MEETING_MIGRATION_ENDED = digest([settings_scope(env), [["other", _UID]]])
    elif problem == "wrong_total":
        env.MEETING_MIGRATION_EXPECTED = "1:1"
    elif problem == "private":
        asyncio.run(StateStore(env).save_series_rule(_SID, 0, EventOptions(public=False)))
    elif problem in ("uid", "id"):
        parent["id" if problem == "id" else "iCalUID"] = "other"
    elif problem in ("missing_title", "meeting"):
        parent["summary"] = "  " if problem == "missing_title" else "旧定例会"
    elif problem == "parent_cancelled":
        parent["status"] = "cancelled"
    elif problem in ("missing_parent", "denied"):
        ended.status = 404 if problem == "missing_parent" else 403
    elif problem == "no_end":
        parent["recurrence"] = ["RRULE:FREQ=WEEKLY"]
    elif problem == "future_until":
        parent["recurrence"] = [_UNTIL.replace("2020", "2199")]
    elif problem == "unsupported":
        parent["recurrence"].append("RDATE:21990408T010000Z")
    elif problem == "invalid_rule":
        parent["recurrence"] = [_COUNT + ";COUNT=2"]
    elif problem == "short_count":
        parent["recurrence"] = [_COUNT.replace("2", "3")]
    elif problem == "duplicate":
        parent["recurrence"] = [_COUNT]
        last["originalStartTime"] = _course(1)["originalStartTime"]
    elif problem == "foreign":
        last["recurringEventId"] = "other"
    elif problem in ("postponed", "ongoing"):
        last["end"] = {"dateTime": "2199-01-01T02:00:00Z"}
        if problem == "postponed":
            last["start"] = {"dateTime": "2199-01-01T01:00:00Z"}
    elif problem == "future_original":
        last["originalStartTime"] = {"dateTime": "2199-01-01T01:00:00Z"}
    elif problem == "no_items":
        ended.pages[-1] = {}
    elif problem == "empty":
        ended.pages = [{"items": []}]
    elif problem in ("loop", "empty_token"):
        ended.pages[-1]["nextPageToken"] = "1" if problem == "loop" else ""
    elif problem == "too_many_pages":
        ended.pages = [{"items": [], "nextPageToken": str(i + 1)} for i in range(5)] + [{"items": [last]}]
    elif problem == "page_error":
        ended.page_status = 503
    elif problem == "unknown_status":
        last["status"] = "tentative"
    elif problem == "invalid_time":
        last["end"] = last["start"]
    elif problem == "unspecified_end":
        last["endTimeUnspecified"] = True
    elif problem == "special_event":
        parent["eventType"] = "outOfOffice"
    elif problem == "ambiguous_original":
        last["originalStartTime"]["dateTime"] = "2020-04-08T01:00:00-00:00"
    elif problem == "fractional_end":
        last["end"] = {"dateTime": "2099-04-13T00:00:00.001Z"}
    elif problem == "invalid_original_offset":
        last["originalStartTime"]["dateTime"] = "2020-04-08T01:00:00+00:60"
    elif problem == "old_meeting":
        last["summary"] = "運営定例会"
    elif problem == "pending":
        migration._legacy_pending(s, "snapshot")
    elif problem == "dirty_row":
        migration._change_json(s, RECURRING_STATE_KEY, lambda obj: obj["series"][_SID].update(content_hash="stale"))
    elif problem == "new_selection":
        ended.expansion = [{**last, "start": {"dateTime": "2199-01-01T01:00:00Z"},
                            "end": {"dateTime": "2199-01-01T02:00:00Z"}}]
    elif problem == "expired_lock":
        api = s.google_api

        def expire(method, path, query, body):
            if path == _PARENT + "/instances" and "pageToken" in query:
                lock = json.loads(s.global_storage.data["lock"])
                lock["expires_at"] -= 121
                s.global_storage.data["lock"] = json.dumps(lock)
            return api(method, path, query, body)

        monkeypatch.setattr(s, "google_api", expire)
    else:
        pytest.fail(problem)
    before = migration._observed(s)
    result = migration._request(s.worker, migration._CHECK)
    assert result.status in (409, 503) and s.phase() == "hold"
    assert _UID not in asyncio.run(result.text()) and migration._observed(s) == before
    if problem == "too_many_pages":
        assert 0 < sum("/instances?" in url for _, url in s.calls) <= 4
    if problem == "expired_lock":
        assert any("/instances?" in url for _, url in s.calls)


@pytest.mark.parametrize("stage", ["resume", "first", "recover", "complete"])
def test_change_of_ending_evidence_invalidates_consent(ended, stage, monkeypatch):
    s = ended.s
    approved = _check(ended)
    if stage != "resume":
        assert s.resume(approved).status == 200
    if stage == "complete":
        s.run_manual()
        approved = _check(ended)
    if stage == "recover":
        kv = ended.env.STATE_KV
        put = kv.put

        async def interrupt(key, value):
            if key == "sync:updated_min":
                raise RuntimeError("interrupted")
            await put(key, value)

        with monkeypatch.context() as patch:
            patch.setattr(kv, "put", interrupt)
            assert s.manual()[0] == 503 and s.phase() == "saving"
        s.restart()
        approved = _check(ended)
    before = migration._observed(s)
    # 件数・選出結果が変わらなくても、根拠が別なら同じ承認では進めない。
    ended.parent["recurrence"] = [_COUNT]
    if stage == "first":
        assert s.manual()[0] == 503 and s.phase() == "ready"
    else:
        path = {"resume": migration._RESUME, "recover": migration._RECOVER, "complete": migration._COMPLETE}[stage]
        assert s.resume(approved, path).status == 409
    assert migration._observed(s) == before


@pytest.mark.parametrize("kind", ["reopen", "single", "split", "pending"])
def test_ended_series_cannot_reopen_with_public_defaults(ended, kind):
    s, env = ended.s, ended.env
    assert s.resume(_check(ended)).status == 200
    s.run_manual()
    assert s.resume(_check(ended), migration._COMPLETE).status == 200
    del env.MEETING_MIGRATION_START, env.MEETING_MIGRATION_EXPECTED, env.MEETING_MIGRATION_ENDED
    item = {**deepcopy(s.instances["first"]), "id": "again", "summary": "新講座", "recurringEventId": _SID,
            "iCalUID": _UID}
    if kind == "single":
        del item["recurringEventId"]
        item["id"] = _SID
    if kind == "split":
        item["recurringEventId"] = "other"
    if kind == "pending":
        env.STATE_KV.data["sync:google_apply_queue"] = json.dumps([item])
    else:
        s.google_changes = [item]
        ended.expansion = [item]
    before = migration._observed(s)
    status, _ = s.manual()
    assert status == 500 and not migration.active(s, "public-db")
    assert migration._observed(s)[1:] == before[1:]
    for key in (RECURRING_STATE_KEY, "sync:updated_min", "sync:google_apply_queue"):
        assert env.STATE_KV.data[key] == before[0][key]
    if kind == "reopen":
        asyncio.run(StateStore(env).save_series_rule(_SID, 0, EventOptions(public=False, discord=False)))
        s.run_manual()
        assert _row(ended)["selected_id"] == "again" and "ended_proof" not in _row(ended)
        assert not migration.active(s, "public-db") and len(s.discord) == len(s.messages) == 1
