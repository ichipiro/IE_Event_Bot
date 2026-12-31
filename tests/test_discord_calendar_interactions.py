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
from event_settings import EventOptions
from google_recurring import RECURRING_STATE_KEY
from state import StateStore
from tests.fakes import MemoryKV, Request, make_sync_coordinator_namespace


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
        DISCORD_APPLICATION_PUBLIC_KEY=_KEY, DISCORD_GUILD_ID=_GUILD,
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


@pytest.fixture
def settings(worker, monkeypatch):
    env = worker.env
    env.DISCORD_APPLICATION_ID = "800"
    env.EVENT_SETTINGS_ENABLED = env.GOOGLE_RECURRING_NEXT_ONLY = "true"
    env.EVENT_SETTINGS_ROLE_IDS = "123, 456"
    env.STATE_KV = MemoryKV()
    env.GOOGLE_CALENDAR_ID = "calendar"
    env.SYNC_COORDINATOR = make_sync_coordinator_namespace()
    asyncio.run(StateStore(env).put_json(RECURRING_STATE_KEY, {
        "version": 1, "calendar_id": "calendar", "series": {"private-id": {
            "title": "運営会 @everyone", "selected_id": "instance",
            "schedule": {"start": {"dateTime": "2026-12-01T00:00:00Z"}},
        }},
    }))
    edits = []

    async def edit(url, **kwargs):
        assert url.endswith("/webhooks/800/test-interaction/messages/@original") and kwargs["method"] == "PATCH"
        edits.append(json.loads(kwargs["body"]))
        return Response("{}")

    monkeypatch.setattr(interactions, "fetch", edit)
    return edits


def _settings_command():
    payload = _payload(permissions="8")
    payload["data"] = {"type": 1, "name": "event-settings"}
    return payload


def _settings_click(view, action, value=None):
    [control] = [item for item in _controls(view) if item["custom_id"].split(":")[2] == action]
    payload = _component(control["custom_id"], permissions="8", values=[value] if value is not None else None)
    if control["type"] == 8:
        payload["data"].update(component_type=8, resolved={"channels": {
            value: {"id": value, "type": 0, "guild_id": _GUILD},
        }})
    return payload


def _deliver_settings(worker, edits, payload):
    expected = {"type": 5, "data": {"flags": 64}} if payload["type"] == 2 else {"type": 6}
    request = _request(payload)
    assert _invoke(worker, request) == (200, expected)
    assert worker.signed_messages[-1] == str(_NOW).encode() + request.raw_body
    asyncio.run(worker.ctx.finish())
    assert len(edits) == 1
    message = edits.pop()
    assert len(message["components"]) <= 5
    assert all(len(row["components"]) <= 5 for row in message["components"])
    assert all(len(item["custom_id"]) <= 100 for item in _controls(message))
    assert "private-id" not in str(message)
    return message


def _settings_detail(worker, edits):
    view = _deliver_settings(worker, edits, _settings_command())
    [choice] = _controls(view)[0]["options"]
    assert "2026-12-01 09:00 JST" in choice["description"]
    return _deliver_settings(worker, edits, _settings_click(view, "select", choice["value"]))


def test_settings_changes_are_private_confirmed_and_versioned(worker, settings):
    detail = _settings_detail(worker, settings)
    assert detail["allowed_mentions"] == {"parse": []}
    assert "外部公開" in detail["content"] and "前日" in detail["content"]
    [hours] = [item["options"] for item in _controls(detail) if item["type"] == 3]
    assert [int(item["value"]) for item in hours] == list(range(24)) and hours[9]["default"]
    stop = _deliver_settings(worker, settings, _settings_click(detail, "stop"))
    assert "削除" in stop["content"] and not asyncio.run(StateStore(worker.env).get_series_rules())
    assert _deliver_settings(worker, settings, _settings_click(stop, "show")) == detail
    view = _deliver_settings(worker, settings, _settings_click(stop, "confirm_stop"))
    assert "登録：OFF" in view["content"]
    stale = _deliver_settings(worker, settings, _settings_click(detail, "creation"))
    assert "既に変更" in stale["content"] and not stale["components"]
    for action, value in [
        ("hide", None), ("confirm_hide", None), ("creation", None), ("reminder", None),
        ("creation_channel", "444"), ("reminder_channel", "555"), ("hour", "23"), ("start", None),
    ]:
        view = _deliver_settings(worker, settings, _settings_click(view, action, value))
    rule = asyncio.run(StateStore(worker.env).get_series_rules())["private-id"]
    assert rule.options == EventOptions(public=False, creation=False, reminder=False, creation_channel="444",
                                        reminder_channel="555", same_day=True, hour=23)
    assert "当日 23:00 JST" in view["content"]
    for action in ("timing", "default_creation", "default_reminder", "publish", "reset", "confirm_reset"):
        view = _deliver_settings(worker, settings, _settings_click(view, action))
    assert asyncio.run(StateStore(worker.env).get_series_rules())["private-id"].options == EventOptions()


@pytest.mark.parametrize("problem", ["no_access", "guild", "owner", "public", "disabled", "role_removed", "bad_app", "signature"])
def test_settings_reject_forbidden_commands_and_components(worker, settings, problem):
    payload = _settings_command()
    if problem in ("owner", "public", "role_removed"):
        payload = _settings_click(_settings_detail(worker, settings), "creation")
        if problem == "owner":
            payload["member"]["user"]["id"] = "888"
        elif problem == "public":
            payload["message"]["flags"] = 0
        else:
            payload["member"].update(permissions="0", roles=["999"])
    elif problem == "guild":
        payload["guild_id"] = "999"
    elif problem == "no_access":
        payload["member"].update(permissions="1024", roles=["999"])
    elif problem == "disabled":
        worker.env.EVENT_SETTINGS_ENABLED = "false"
    elif problem == "bad_app":
        payload["application_id"] = "999"
    status, result = _invoke(worker, _request(payload, signature="03" * 64 if problem == "signature" else _SIGNATURE))
    if problem in ("signature", "bad_app"):
        assert status == (401 if problem == "signature" else 400)
    else:
        assert status == 200 and result["type"] == 4 and result["data"]["flags"] == 64
    assert not settings and not worker.ctx.tasks and not asyncio.run(StateStore(worker.env).get_series_rules())


@pytest.mark.parametrize("role", ["123", "456"])
def test_each_settings_role_can_open_and_save_until_revoked(worker, settings, role):
    command = _settings_command()
    command["member"].update(permissions="0", roles=["999", role])
    listing = _deliver_settings(worker, settings, command)
    select = _settings_click(listing, "select", _controls(listing)[0]["options"][0]["value"])
    select["member"] = command["member"]
    detail = _deliver_settings(worker, settings, select)
    toggle = _settings_click(detail, "creation")
    toggle["member"] = command["member"]
    saved = _deliver_settings(worker, settings, toggle)
    assert "作成・日程変更：OFF" in saved["content"]

    revoked = _settings_click(saved, "creation")
    revoked["member"].update(permissions="0", roles=["999"])
    status, result = _invoke(worker, _request(revoked))
    assert status == 200 and "権限がありません" in result["data"]["content"]
    assert not worker.ctx.tasks and not asyncio.run(StateStore(worker.env).get_series_rules())["private-id"].options.creation


@pytest.mark.parametrize("configured,roles", [
    ("123,456", ["12", "4567"]), ("123,456", "456"), ("123,456", [123]),
    ("123,456", ["999"]), ("", ["999"]), ("123,invalid", ["123"]), ("123,", ["123"]),
])
def test_settings_role_list_rejects_invalid_or_unlisted_members(worker, settings, configured, roles):
    worker.env.EVENT_SETTINGS_ROLE_IDS = configured
    worker.env.EVENT_SETTINGS_ROLE_ID = "999"
    command = _settings_command()
    command["member"].update(permissions="0", roles=roles)
    status, result = _invoke(worker, _request(command))
    assert status == 200 and "権限がありません" in result["data"]["content"]
    assert not settings and not worker.ctx.tasks


def test_settings_do_not_save_during_sync(worker, settings):
    detail = _settings_detail(worker, settings)
    stub = worker.env.SYNC_COORDINATOR.stub
    asyncio.run(stub.sync_state(json.dumps({"action": "acquire", "owner": "test", "ttl_seconds": 120})))
    response = _deliver_settings(worker, settings, _settings_click(detail, "reminder"))
    assert "同期中" in response["content"] and response["components"] == []
    assert not asyncio.run(StateStore(worker.env).get_series_rules())


def test_settings_show_pending_binding_after_save_and_reopen(worker, settings):
    detail = _settings_detail(worker, settings)
    saved = _deliver_settings(worker, settings, _settings_click(detail, "reminder"))
    assert "保存しました" in saved["content"] and "照合待ち" in saved["content"]
    assert "照合待ち" in _settings_detail(worker, settings)["content"]
    state = StateStore(worker.env)
    rule = asyncio.run(state.get_series_rules())["private-id"]
    asyncio.run(state.bind_series_event("private-id", rule, {"id": "instance"}, "987"))
    assert "照合待ち" not in _settings_detail(worker, settings)["content"]


def test_settings_wait_for_queued_first_registration(worker, settings):
    detail = _settings_detail(worker, settings)
    worker.env.STATE_KV.data["sync:google_apply_queue"] = '[{"id":"instance"}]'
    response = _deliver_settings(worker, settings, _settings_click(detail, "reminder"))
    assert "初回同期" in response["content"] and not response["components"]
    assert not asyncio.run(StateStore(worker.env).get_series_rules())


def test_settings_role_and_invalid_selection(worker, settings):
    del worker.env.EVENT_SETTINGS_ROLE_IDS
    worker.env.EVENT_SETTINGS_ROLE_ID = "123"
    command = _settings_command()
    command["member"].update(permissions="0", roles=["123"])
    assert _controls(_deliver_settings(worker, settings, command))
    detail = _settings_detail(worker, settings)
    channel = _settings_click(detail, "creation_channel", "123")
    channel["data"]["resolved"]["channels"]["123"]["guild_id"] = "777"
    invalid = _settings_click(detail, "reminder_channel", "456")
    invalid["data"]["resolved"]["channels"]["456"]["type"] = 2
    for request in (channel, invalid, _settings_click(detail, "hour", "24")):
        assert not _deliver_settings(worker, settings, request)["components"]
    assert not asyncio.run(StateStore(worker.env).get_series_rules())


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
