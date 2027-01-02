"""通常系列の停止・未選出の個別保留・選出中の定例会の引き継ぎを併用する。"""

import asyncio
import json
import time

import pytest

import meeting_migration
from event_settings import EventOptions, settings_scope
from google_recurring import RECURRING_STATE_KEY, _changes_hash
from meeting_migration_check import digest
from tests import test_meeting_migration as migration
from tests.test_google_recurring_end_to_end import CALENDAR_PATH, response
from tests.test_meeting_migration_discord_off import _rules
from tests.test_meeting_reset import ResetScenario, _before_window_closes, _DID, _IDLE, _PREVIEW, _RESET, _SERIES, _UID


@pytest.fixture
def deferred(monkeypatch):
    s = ResetScenario(monkeypatch)
    s.configure()
    env = s.worker.env
    env.MEETING_MIGRATION_DEFER = digest(["defer", settings_scope(env), _IDLE, digest(_UID)])
    parent = {"id": _IDLE, "iCalUID": _UID, "status": "confirmed", "summary": "過去の定例会",
              "recurrence": ["RRULE:FREQ=WEEKLY"], "etag": '"before"'}
    api = s.google_api

    def google(method, path, query, body):
        if path == f"{CALENDAR_PATH}/{_IDLE}":
            assert method == "GET"
            return response(parent)
        return api(method, path, query, body)

    monkeypatch.setattr(s, "google_api", google)
    return s, parent


def _check(s):
    before = migration._observed(s), _rules(s)
    result = migration._request(s.worker, migration._CHECK)
    body = asyncio.run(result.json())
    assert result.status == 200, body
    assert (body["selected"], body["private"], body["discord_off"], body["waiting"], body["ended"]) == (2, 1, 1, 1, 0)
    assert not any(value in str(body) for value in (_IDLE, _UID, _DID, "定例会"))
    assert (migration._observed(s), _rules(s)) == before
    return body["digest"]


def _record_delta(s, *events, sid=_SERIES):
    s.worker.env.STATE_KV.data["sync:updated_min"] = "2099-04-10T12:00:00Z"
    s.google_changes = list(events)
    migration._change_json(s, RECURRING_STATE_KEY, lambda obj: obj["series"][sid].update(
        change_hash=_changes_hash(s.google_changes)))


def _cancellation(s):
    return {"id": "past", "status": "cancelled", "recurringEventId": _SERIES,
            "iCalUID": s.instances["first"]["iCalUID"], "updated": "2099-04-10T11:58:00Z"}


@pytest.mark.parametrize("updated", ["2099-04-10T11:58:00Z", "2099-04-10T12:00:00Z"])
def test_recorded_nonselected_cancellation_survives_handover(deferred, updated):
    s, _ = deferred
    _record_delta(s, s.instances["first"], {**_cancellation(s), "updated": updated})
    before = migration._observed(s)
    assert s.resume(_check(s)).status == 200
    s.run_manual()
    assert s.phase() == "running" and s.resume(_check(s), migration._COMPLETE).status == 200
    assert migration._observed(s)[1:-1] == before[1:-1]
    assert _rules(s)[_SERIES].discord_id == _DID and _rules(s)[_IDLE].setup_pending
    assert all(method == "GET" or url.endswith("/query") for method, url in s.calls)


@pytest.mark.parametrize("change", [
    {"id": "first"}, {"id": "public"}, {"id": "course"}, {"recurrence": []}, {"iCalUID": "wrong"},
    {"updated": "2099-04-10T11:57:59Z"}, {"updated": "2099-04-10T12:00:01Z"},
    {"extendedProperties": {"private": {"ie_origin": "discord", "ie_discord_event_id": "123"}}},
])
def test_matching_hash_alone_does_not_allow_cancellation(deferred, change):
    s, _ = deferred
    _record_delta(s, {**_cancellation(s), **change})
    before = migration._observed(s)
    assert migration._request(s.worker, migration._CHECK).status == 409 and s.phase() == "hold"
    assert migration._observed(s) == before and not s.worker.env.STATE_KV.put_calls


@pytest.mark.parametrize("sid", ["course", _IDLE])
def test_recorded_cancellation_rejected_for_other_series(deferred, sid):
    s, _ = deferred
    uid = _UID if sid == _IDLE else s.instances["public"]["iCalUID"]
    _record_delta(s, {**_cancellation(s), "recurringEventId": sid, "iCalUID": uid}, sid=sid)
    before = migration._observed(s)
    assert migration._request(s.worker, migration._CHECK).status == 409 and s.phase() == "hold"
    assert migration._observed(s) == before


def test_recorded_cancellation_rejected_in_reset_preview(monkeypatch):
    s = ResetScenario(monkeypatch)
    _record_delta(s, _cancellation(s))
    before = migration._observed(s)
    assert migration._request(s.worker, _PREVIEW).status == 409 and s.phase() == "hold"
    assert migration._observed(s) == before and not s.deletes


@pytest.mark.parametrize("stage", ["check", "resume", "first", "complete"])
def test_changed_cancellation_stops_before_writes(deferred, stage):
    s, _ = deferred
    _record_delta(s, _cancellation(s))
    if stage in ("first", "complete"):
        assert s.resume(_check(s)).status == 200
    if stage == "complete":
        s.run_manual()
    approval = _check(s) if stage in ("resume", "complete") else None
    s.google_changes[0]["etag"] = '"new"'
    before = migration._observed(s), _rules(s)
    if stage == "first":
        assert s.manual()[0] == 503 and s.phase() == "ready"
    elif stage == "check":
        assert migration._request(s.worker, migration._CHECK).status == 409
    else:
        assert s.resume(approval, migration._RESUME if stage == "resume" else migration._COMPLETE).status == 409
    assert (migration._observed(s), _rules(s)) == before


def _returning(s):
    s.instances["extra"] = {**s.instances["second"], "id": "extra", "recurringEventId": _IDLE, "iCalUID": _UID}
    s.google_changes = [s.instances["extra"]]


def test_only_reviewed_idle_meeting_waits_without_deleting_or_reposting(deferred):
    s, _ = deferred
    env = s.worker.env
    before = migration._observed(s)
    assert s.resume(_check(s)).status == 200
    pending = _rules(s)[_IDLE]
    assert pending.setup_pending and pending.meeting and pending.meeting.uid_hash == digest(_UID)
    assert pending.options == EventOptions(public=False, discord=False, creation=False, reminder=False)
    s.restart()
    s.run_manual()
    assert s.phase() == "running"
    row = json.loads(env.STATE_KV.data[RECURRING_STATE_KEY])["series"][_IDLE]
    assert row["projection"] == [False, False, 1] and "ended_proof" not in row
    assert s.resume(_check(s), migration._COMPLETE).status == 200
    rules = _rules(s)
    assert rules[_IDLE] == pending and rules["course"].withdrawn_id == s.removed["id"]
    meeting = rules[_SERIES].meeting
    assert rules[_SERIES].discord_id == _DID and meeting and meeting.original
    assert rules[_SERIES].options == EventOptions(public=False, creation_channel=migration._PRIVATE,
                                                  reminder_channel=migration._PRIVATE)
    assert migration._observed(s)[1:-1] == before[1:-1]
    assert all(method == "GET" or url.endswith("/query") for method, url in s.calls)
    del env.MEETING_MIGRATION_DEFER
    s.normal()
    _returning(s)
    s.run_manual()
    assert json.loads(env.STATE_KV.data[RECURRING_STATE_KEY])["series"][_IDLE]["selected_id"] == "extra"
    assert _rules(s)[_IDLE] == pending and _DID in s.discord and not s.deletes
    assert s.messages == before[4] and "extra" not in json.loads(env.STATE_KV.data["map:gcal_discord"])
    assert "extra" not in json.loads(env.STATE_KV.data["map:gcal_notion"])["internal"]
    s.start(_IDLE)
    s.run_manual()
    assert _rules(s)[_IDLE].discord_id in s.discord and _DID in s.discord and s.messages == before[4]


@pytest.mark.parametrize("problem", ["wrong_review", "selected", "uid", "title", "parent", "origin", "dirty",
                                     "extra", "original", "absence", "ended", "reset"])
def test_defer_cannot_bypass_other_checks(deferred, problem):
    s, parent = deferred
    env = s.worker.env
    if problem == "wrong_review":
        env.MEETING_MIGRATION_DEFER = "0" * 64
    elif problem == "selected":
        _returning(s)
    elif problem == "uid":
        parent["iCalUID"] = "other"
    elif problem == "title":
        parent["summary"] = "通常講座"
    elif problem == "parent":
        del parent["recurrence"]
    elif problem == "origin":
        parent["extendedProperties"] = {"private": {"ie_origin": "discord"}}
    elif problem == "dirty":
        migration._change_json(s, RECURRING_STATE_KEY, lambda data: data["series"][_IDLE].update(content_hash="old"))
    elif problem == "extra":
        env.MEETING_MIGRATION_EXPECTED = "4:1"
        migration._change_json(s, RECURRING_STATE_KEY, lambda data: data["series"].update(
            other={**data["series"][_IDLE], "ical_uid": "other@example.test"}))
    elif problem == "original":
        s.original["content"] = "missing link"
    elif problem == "absence":
        s.discord[s.removed["id"]] = s.removed
    elif problem == "ended":
        env.MEETING_MIGRATION_ENDED = digest([settings_scope(env), [[_IDLE, _UID]]])
    before = migration._observed(s), _rules(s)
    if problem == "reset":
        assert migration._request(s.worker, _PREVIEW).status == 409
        assert s.resume(_check(s), _RESET).status == 409
    else:
        assert migration._request(s.worker, migration._CHECK).status in (409, 503)
    assert (migration._observed(s), _rules(s)) == before and s.phase() == "hold"


@pytest.mark.parametrize("stage", ["resume", "first", "complete"])
def test_changed_parent_stops_handover(deferred, stage):
    s, parent = deferred
    approved = _check(s)
    if stage != "resume":
        assert s.resume(approved).status == 200
    if stage == "complete":
        s.run_manual()
        approved = _check(s)
    parent["etag"] = '"changed"'
    before = migration._observed(s), _rules(s)
    if stage == "first":
        assert s.manual()[0] == 503 and s.phase() == "ready"
    else:
        path = migration._RESUME if stage == "resume" else migration._COMPLETE
        assert s.resume(approved, path).status == 409
    assert (migration._observed(s), _rules(s)) == before


@pytest.mark.parametrize("window", ["hold", "reminder"])
@pytest.mark.parametrize("stage", ["check", "resume"])
def test_final_queue_lookup_cannot_outlive_defer_window(deferred, monkeypatch, window, stage):
    s, _ = deferred
    now = _before_window_closes(s, window)
    monkeypatch.setattr(time, "time", lambda: now)
    approval = _check(s) if stage == "resume" else None
    before = migration._observed(s), _rules(s)
    lookup = meeting_migration.queue_size
    remaining = 2 if approval else 1

    async def delayed(state, **kwargs):
        nonlocal now, remaining
        count = await lookup(state, **kwargs)
        remaining -= 1
        if remaining == 0:
            now += 2
        return count

    monkeypatch.setattr(meeting_migration, "queue_size", delayed)
    result = s.resume(approval) if approval else migration._request(s.worker, migration._CHECK)
    assert result.status == 409 and asyncio.run(result.json())["error"] == f"meeting_{window}_window"
    assert s.phase() == "hold" and (migration._observed(s), _rules(s)) == before


@pytest.mark.parametrize("window", ["hold", "reminder"])
def test_expiry_during_initial_discord_recheck_stops_before_kv(deferred, monkeypatch, window):
    s, _ = deferred
    now = _before_window_closes(s, window)
    monkeypatch.setattr(time, "time", lambda: now)
    assert s.resume(_check(s)).status == 200
    before = migration._observed(s), _rules(s)
    check = meeting_migration.check_discord

    async def delayed(env, snapshot):
        nonlocal now
        result = await check(env, snapshot)
        now += 2
        return result

    monkeypatch.setattr(meeting_migration, "check_discord", delayed)
    assert s.manual()[0] == 503 and s.phase() == "busy"
    assert (migration._observed(s), _rules(s)) == before


def test_existing_rule_is_not_overwritten_or_recreated(deferred):
    s, _ = deferred
    key = "event-settings:" + settings_scope(s.worker.env)
    original = s.global_storage.data[key]
    assert s.resume(_check(s)).status == 200
    marker = "meeting-migration:" + s.worker.env.MEETING_MIGRATION_START
    armed = s.global_storage.data.pop(marker)
    before = _rules(s)
    assert migration._request(s.worker, migration._CHECK).status == 409 and _rules(s) == before
    s.global_storage.data[marker] = armed
    s.global_storage.data[key] = original
    assert s.manual()[0] == 503 and s.phase() == "ready" and _IDLE not in _rules(s)


def test_defer_alone_never_enables_normal_sync(deferred):
    s, _ = deferred
    s.normal()
    s.worker.env.MEETING_MIGRATION_DEFER = ""
    before = migration._observed(s)
    assert s.manual()[0] == 503 and migration._observed(s) == before


def test_saving_recovery_keeps_pending_rule(deferred, monkeypatch):
    s, _ = deferred
    assert s.resume(_check(s)).status == 200
    kv = s.worker.env.STATE_KV
    put = kv.put

    async def interrupt(key, value):
        if key == "sync:updated_min":
            raise RuntimeError("interrupted")
        await put(key, value)

    with monkeypatch.context() as patch:
        patch.setattr(kv, "put", interrupt)
        assert s.manual()[0] == 503 and s.phase() == "saving"
    s.restart()
    assert s.resume(_check(s), migration._RECOVER).status == 200
    assert s.resume(_check(s), migration._COMPLETE).status == 200
    assert _rules(s)[_IDLE].setup_pending and _DID in s.discord and not s.deletes
