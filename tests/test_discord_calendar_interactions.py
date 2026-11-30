"""Discord の操作から月表示、日別詳細、公開範囲までを代替APIで検証する。"""

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import discord_calendar_interactions as interactions
import notion_calendar_data
from discord_calendar_data import CalendarReadError
from entry import Default
from tests.conftest import Response
from tests.fakes import Request


_NOW = int(datetime(2026, 11, 30, 16, tzinfo=timezone.utc).timestamp())
_KEY = "01" * 32
_SIGNATURE = "02" * 64
_USER = "999"
_GUILD = "100"
_CHANNEL = "200"
_MEETINGS = "201"
_URL = "https://worker.test/discord/interactions"
_INTERNAL_DB = "b" * 32


class BodyStream:
    def __init__(self, *chunks):
        self.chunks = iter(chunks)
        self.cancelled = False
        self.released = False

    def getReader(self):  # noqa: N802
        return self

    async def read(self):
        chunk = next(self.chunks, None)
        return SimpleNamespace(done=chunk is None, value=SimpleNamespace(
            byteLength=len(chunk or b""), to_bytes=lambda: chunk,
        ))

    async def cancel(self):
        self.cancelled = True

    def releaseLock(self):  # noqa: N802
        self.released = True


class Context:
    def __init__(self):
        self.tasks = []

    def waitUntil(self, coro):  # noqa: N802
        self.tasks.append(coro)

    async def finish(self):
        for task in self.tasks:
            await task
        self.tasks.clear()


class CalendarWorker(Default):
    ctx: Context
    signed_messages: list[bytes]


def _payload(*options, channel=_CHANNEL, permissions="1024"):
    return {
        "type": 2, "token": "test-interaction", "application_id": "800",
        "guild_id": _GUILD, "channel": {"id": channel},
        "member": {"user": {"id": _USER}, "permissions": permissions},
        "data": {"type": 1, "name": "calendar", "options": list(options)},
    }


def _request(payload, *, timestamp=_NOW, signature=_SIGNATURE, method="POST"):
    body = json.dumps(payload, ensure_ascii=False, indent=1).encode()
    request = Request(_URL, method=method, headers={
        "X-Signature-Timestamp": str(timestamp), "X-Signature-Ed25519": signature,
    })
    return SimpleNamespace(
        url=request.url, method=request.method, headers=request.headers, raw_body=body,
        body=BodyStream(body[:7], body[7:]),
    )


def _option(name, value):
    return {"name": name, "type": 4, "value": value}


def _component(custom_id, *, values=None, channel=_CHANNEL, permissions="1024"):
    payload = _payload(channel=channel, permissions=permissions)
    payload.update(type=3, message={"flags": 64}, data={
        "component_type": 2 if values is None else 3, "custom_id": custom_id,
    })
    if values is not None:
        payload["data"]["values"] = values
    return payload


def _controls(message):
    return [component for row in message["components"] for component in row["components"]]


@pytest.fixture
def worker(monkeypatch):
    instance = CalendarWorker()
    instance.env = SimpleNamespace(
        DISCORD_APPLICATION_PUBLIC_KEY=_KEY, DISCORD_GUILD_ID=_GUILD, REGULAR_MEETING_CHANNEL_ID=_MEETINGS,
        DISCORD_TOKEN="test-discord-token",
        NOTION_EVENT_INTERNAL_ID=_INTERNAL_DB, NOTION_TOKEN="test-notion-token",
    )
    instance.ctx = Context()
    monkeypatch.setattr(interactions.time, "time", lambda: _NOW)
    instance.signed_messages = []

    async def verify(key, signature, message):
        assert key == bytes.fromhex(_KEY)
        instance.signed_messages.append(message)
        return signature == bytes.fromhex(_SIGNATURE)

    monkeypatch.setattr(interactions, "_verify_ed25519", verify)
    return instance


def _invoke(worker, request):
    async def run():
        response = await worker.fetch(request)
        return response.status, await response.json()

    return asyncio.run(run())


def test_ping_verifies_original_utf8_and_releases_stream(worker):
    request = _request({"type": 1, "example": "予定"})
    assert _invoke(worker, request) == (200, {"type": 1})
    assert worker.signed_messages == [str(_NOW).encode() + request.raw_body]
    assert request.body.released
    assert not worker.ctx.tasks


@pytest.mark.parametrize(
    ("timestamp_offset", "signature", "body_size", "expected_status"),
    [(0, "03" * 64, None, 401), (301, _SIGNATURE, None, 401),
     (0, "wrong", None, 401), (0, _SIGNATURE, 65537, 413)],
)
def test_unauthenticated_or_oversized_requests_schedule_no_work(
    worker, timestamp_offset, signature, body_size, expected_status,
):
    request = _request(_payload(), timestamp=_NOW + timestamp_offset, signature=signature)
    if body_size:
        request.body = BodyStream(b"x" * body_size)
    status, _ = _invoke(worker, request)
    assert status == expected_status
    assert not worker.ctx.tasks
    if body_size:
        assert request.body.cancelled and request.body.released


def test_disabled_and_wrong_method_requests(worker):
    assert _invoke(worker, _request(_payload(), method="GET"))[0] == 405
    worker.env.DISCORD_APPLICATION_PUBLIC_KEY = ""
    assert _invoke(worker, _request(_payload()))[0] == 404
    assert not worker.signed_messages


@pytest.mark.parametrize("problem", ["guild", "direct_message", "bad_month", "owner", "public_message", "bad_day"])
def test_ineligible_interactions_return_a_private_reply(worker, problem):
    payload = _payload()
    if problem == "guild":
        payload["guild_id"] = "123"
    elif problem == "direct_message":
        del payload["guild_id"]
    elif problem == "bad_month":
        payload = _payload(_option("month", 13))
    elif problem == "owner":
        payload = _component("iecal:show:2026-12:123:0:0:next")
    elif problem == "public_message":
        payload = _component("iecal:show:2026-12:999:0:0:next")
        payload["message"]["flags"] = 0
    else:
        payload = _component("iecal:pick:2026-11:999:0:0:pick1", values=["31"])
    status, reply = _invoke(worker, _request(payload))
    assert status == 200
    assert reply["type"] == 4 and reply["data"]["flags"] == 64
    assert not worker.ctx.tasks


def test_calendar_reads_internal_notion_and_updates_same_private_message(worker, monkeypatch):
    requests = []
    edits = []

    async def notion_fetch(url, **options):
        assert url == f"https://api.notion.com/v1/databases/{_INTERNAL_DB}/query"
        requests.append(options["method"])
        results = [
            {
                "object": "page", "id": f"{number:032x}",
                "parent": {"type": "database_id", "database_id": _INTERNAL_DB},
                "properties": {
                    "イベント名": {"type": "title", "title": [{"plain_text": title}]},
                    "日時": {"type": "date", "date": {"start": "2026-12-03"}},
                    "場所": {"type": "rich_text", "rich_text": [{"plain_text": "部室"}]},
                    "メッセージID": {"type": "rich_text", "rich_text": [{"plain_text": "321"}]},
                },
            }
            for number, title in ((1, "見学会"), (2, "定例会"))
        ]
        return Response(json.dumps({"object": "list", "results": results, "has_more": False}))

    async def discord_fetch(url, **options):
        assert url == "https://discord.com/api/v10/webhooks/800/test-interaction/messages/@original"
        assert options["method"] == "PATCH" and "Authorization" not in options["headers"]
        assert options["redirect"] == "manual"
        edits.append(json.loads(options["body"]))
        return Response("{}")

    monkeypatch.setattr(notion_calendar_data, "fetch", notion_fetch)
    monkeypatch.setattr(interactions, "fetch", discord_fetch)

    async def deliver(payload, expected_callback):
        response = await worker.fetch(_request(payload))
        callback = await response.json()
        assert response.status == 200 and callback["type"] == expected_callback
        if expected_callback == 5:
            assert callback["data"]["flags"] == 64
        assert len(worker.ctx.tasks) == 1
        before = len(edits)
        await worker.ctx.finish()
        assert len(edits) == before + 1
        assert edits[-1]["allowed_mentions"] == {"parse": []}
        return edits[-1]

    async def run():
        initial = await deliver(_payload(), 5)
        assert initial["embeds"][0]["title"] == "2026年12月"
        assert all(control.get("style") != 5 for control in _controls(initial))
        picker = next(control for control in _controls(initial) if control["type"] == 3)
        assert [choice["label"] for choice in picker["options"]] == ["12/3（木）・2件"]
        day = await deliver(_component(picker["custom_id"], values=["3"]), 6)
        description = day["embeds"][0]["description"]
        assert "見学会" in description and "部室" in description and "https://discord.com/events/100/321" in description
        assert "定例会" in description

        following = next(control for control in _controls(day) if control.get("label") == "翌月")
        january = await deliver(_component(following["custom_id"]), 6)
        assert january["embeds"][0]["title"] == "2027年1月"
        assert "予定はありません" in january["embeds"][0]["description"]
        stale_today = _component("iecal:show:2026-11:999:0:0:today")
        assert (await deliver(stale_today, 6))["embeds"][0]["title"] == "2026年12月"

        meeting_channel = await deliver(_payload(channel=_MEETINGS), 5)
        picker = next(control for control in _controls(meeting_channel) if control["type"] == 3)
        assert [choice["label"] for choice in picker["options"]] == ["12/3（木）・2件"]
        assert requests == ["POST"] * 5

    asyncio.run(run())


def test_failed_notion_read_returns_retry_controls(worker, monkeypatch):
    edits = []

    async def failed_read(url, **options):
        return Response('{"error":"private upstream error"}', status=503)

    async def discord_fetch(url, **options):
        edits.append(json.loads(options["body"]))
        return Response("{}")

    monkeypatch.setattr(notion_calendar_data, "fetch", failed_read)
    monkeypatch.setattr(interactions, "fetch", discord_fetch)
    assert _invoke(worker, _request(_payload())) == (200, {"type": 5, "data": {"flags": 64}})
    asyncio.run(worker.ctx.finish())
    [edit] = edits
    description = edit["embeds"][0]["description"]
    assert "取得できませんでした" in description
    assert "private upstream error" not in description
    assert any(control.get("label") == "更新" for control in _controls(edit))


@pytest.mark.parametrize(
    ("payload", "expected_type", "year", "month", "day", "notion_failed"),
    [
        (_payload(), 5, 2026, 12, None, False),
        (_component("iecal:show:2027-01:999:0:0:next", channel=_MEETINGS), 6, 2027, 1, None, False),
        (
            _component("iecal:pick:2026-12:999:0:0:pick1", values=["3"], channel=_MEETINGS, permissions="0"),
            6, 2026, 12, 3, False,
        ),
        (_payload(channel=_MEETINGS), 5, 2026, 12, None, True),
    ],
)
def test_calendar_web_link_uses_selected_date_and_public_scope(
    worker, monkeypatch, payload, expected_type, year, month, day, notion_failed,
):
    worker.env.DISCORD_CALENDAR_ORIGIN = "https://calendar.test"
    worker.env.NOTION_EVENT_ID = "a" * 32
    worker.env.NOTION_TOKEN = "test-notion-token"
    edits = []

    async def read_internal_month(env, selected_year, selected_month):
        assert (selected_year, selected_month) == (year, month)
        if notion_failed:
            raise CalendarReadError("test_read_failure")
        return {}

    async def edit_response(application_id, token, response):
        edits.append(response)

    monkeypatch.setattr(interactions, "read_internal_month", read_internal_month)
    monkeypatch.setattr(interactions, "_edit_response", edit_response)
    status, callback = _invoke(worker, _request(payload))
    assert status == 200 and callback["type"] == expected_type
    if expected_type == 5:
        assert callback["data"]["flags"] == 64
    asyncio.run(worker.ctx.finish())
    assert ("取得できませんでした" in edits[0]["embeds"][0]["description"]) is notion_failed
    navigation = edits[0]["components"][0]["components"]
    assert [button["label"] for button in navigation] == ["前月", "今月", "翌月", "更新", "カレンダーを開く"]
    date_url = f"https://calendar.test/calendar?year={year}&month={month}"
    if day is not None:
        date_url += f"&day={day}"
    assert navigation[-1] == {"type": 2, "style": 5, "label": "カレンダーを開く", "url": date_url}


@pytest.mark.parametrize("origin", ("", "http://calendar.test", "https://" + "x" * 512 + ".test"))
def test_calendar_web_link_with_invalid_origin_preserves_response(worker, monkeypatch, origin):
    worker.env.DISCORD_CALENDAR_ORIGIN = origin
    worker.env.NOTION_EVENT_ID = "a" * 32
    worker.env.NOTION_TOKEN = "test-notion-token"
    edits = []

    async def read_internal_month(*args):
        return {}

    async def edit_response(application_id, token, response):
        edits.append(response)

    monkeypatch.setattr(interactions, "read_internal_month", read_internal_month)
    monkeypatch.setattr(interactions, "_edit_response", edit_response)
    assert _invoke(worker, _request(_payload())) == (200, {"type": 5, "data": {"flags": 64}})
    asyncio.run(worker.ctx.finish())
    assert [button["label"] for button in _controls(edits[0])] == ["前月", "今月", "翌月", "更新"]


@pytest.mark.parametrize("location", ["channel", "channel_id"])
@pytest.mark.parametrize("options", [(), (_option("year", 2027), _option("month", 4))])
def test_calendar_command_launches_activity_in_discord(worker, monkeypatch, location, options):
    worker.env.DISCORD_APPLICATION_ID = "800"
    worker.env.DISCORD_CALENDAR_ACTIVITY_ENABLED = "true"
    months = []

    async def save_month(env, channel_id, year, month):
        assert env is worker.env
        months.append((channel_id, year, month))
        return True

    monkeypatch.setattr(interactions, "save_activity_month", save_month)
    payload = _payload(*options)
    if location == "channel_id":
        payload["channel_id"] = payload.pop("channel")["id"]
    del payload["member"]["permissions"]

    assert _invoke(worker, _request(payload)) == (200, {"type": 12})
    assert not worker.ctx.tasks
    assert months == [(_CHANNEL, 2027, 4) if options else (_CHANNEL, 2026, 12)]


def test_old_calendar_open_button_still_launches_activity(worker):
    worker.env.DISCORD_APPLICATION_ID = "800"
    worker.env.DISCORD_CALENDAR_ACTIVITY_ENABLED = "true"
    payload = _component("iecal:show:2026-12:999:0:0:activity")

    assert _invoke(worker, _request(payload)) == (200, {"type": 12})
    assert not worker.ctx.tasks


@pytest.mark.parametrize("problem", ["signature", "guild", "owner", "public_message", "disabled", "application"])
def test_activity_launch_checks_the_existing_calendar_interaction(worker, problem):
    worker.env.DISCORD_APPLICATION_ID = "801" if problem == "application" else "800"
    worker.env.DISCORD_CALENDAR_ACTIVITY_ENABLED = "false" if problem == "disabled" else "true"
    payload = _component("iecal:show:2026-12:999:0:0:activity")
    signature = _SIGNATURE
    if problem == "signature":
        signature = ""
    elif problem == "guild":
        payload["guild_id"] = "123"
    elif problem == "owner":
        payload["member"]["user"]["id"] = "123"
    elif problem == "public_message":
        payload["message"]["flags"] = 0

    status, reply = _invoke(worker, _request(payload, signature=signature))
    if problem == "signature":
        assert status == 401 and reply["error"] == "invalid_signature"
    else:
        assert status == 200 and reply["type"] == 4 and reply["data"]["flags"] == 64
    assert not worker.ctx.tasks


def test_edit_retries_same_message_after_early_404(monkeypatch):
    requests = []

    async def discord_fetch(url, **options):
        requests.append((url, options))
        return Response("{}", status=404 if len(requests) == 1 else 200)

    monkeypatch.setattr(interactions, "fetch", discord_fetch)
    asyncio.run(interactions._edit_response("800", "test-interaction", {"content": "test"}))
    assert len(requests) == 2 and requests[0] == requests[1]
