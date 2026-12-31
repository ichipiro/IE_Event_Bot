"""架空の3系列で、Discord停止の確認から初期化・手動開始・次回通知までを通す。"""

import asyncio
import base64
import json
import shutil
import subprocess
import sys
import time
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
import rsa

import discord_calendar_interactions as interactions
import discord_event_settings
import discord_notion_sync
import google_apply_sync
import google_auth
import google_calendar_sync
import jobs
import notion_schedule_requests
from event_settings import EventOptions
from google_recurring import RECURRING_STATE_KEY
from tests import test_discord_calendar_interactions as ui
from tests import test_google_recurring_end_to_end as recurring
from tests import test_meeting_migration as migration
from tests import test_meeting_reset as reset
from tests.test_event_settings import active
from tests.test_google_webcrypto_auth import NativeArray, NativeCrypto, signing_key as signing_key
from tests.test_meeting_migration_auth import _observe_inspection
from tests.test_meeting_migration_discord_off import _page, _rules


# 署名用の鍵はこのプロセス内で生成・破棄し、検証にはWorkerが渡した公開鍵だけを使う。
_DISCORD_CRYPTO = """
import { generateKeyPairSync, sign, webcrypto } from 'node:crypto';
import { createInterface } from 'node:readline';
const deadline = setTimeout(() => process.exit(1), 30000);
const { publicKey, privateKey } = generateKeyPairSync('ed25519');
console.log(Buffer.from(publicKey.export({format: 'jwk'}).x, 'base64url').toString('hex'));
for await (const line of createInterface({ input: process.stdin })) {
  const data = JSON.parse(line);
  const message = Buffer.from(data.message, 'hex');
  if (data.operation === 'sign') {
    console.log(sign(null, message, privateKey).toString('hex'));
  } else {
    const key = await webcrypto.subtle.importKey('raw', Buffer.from(data.key, 'hex'), 'Ed25519', false, ['verify']);
    console.log(await webcrypto.subtle.verify('Ed25519', key, Buffer.from(data.signature, 'hex'), message));
  }
}
clearTimeout(deadline);
"""


class _Buffer(bytearray):
    def assign(self, data):
        assert len(data) == len(self)
        self[:] = data


@pytest.fixture
def discord_crypto():
    node = shutil.which("node")
    if not node:
        pytest.skip("Discord署名の通し試験にはNode.jsが必要")
    with subprocess.Popen([node, "--input-type=module", "-e", _DISCORD_CRYPTO], env={},
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
        reader, writer = process.stdout, process.stdin
        assert reader and writer
        public_key = reader.readline().strip()
        assert len(public_key) == 64

        def send(operation, message, **fields):
            print(json.dumps({"operation": operation, "message": message.hex(), **fields}), file=writer, flush=True)
            return reader.readline().strip()

        async def import_key(fmt, key, algorithm, extractable, usages):
            assert (fmt, algorithm, extractable, usages) == ("raw", "Ed25519", False, ["verify"])
            return key

        async def verify(algorithm, key, signature, message):
            assert algorithm == "Ed25519"
            return send("verify", message, key=key.hex(), signature=signature.hex()) == "true"

        js = SimpleNamespace(crypto=SimpleNamespace(subtle=SimpleNamespace(importKey=import_key, verify=verify)),
                             Array=SimpleNamespace(new=NativeArray), Uint8Array=SimpleNamespace(new=_Buffer))
        try:
            yield public_key, send, js
        finally:
            writer.close()
            assert process.wait(timeout=5) == 0


class _Settings:
    def __init__(self, worker, crypto, monkeypatch):
        self.worker = worker
        self.worker.ctx = ui.Context()
        worker.env.DISCORD_APPLICATION_PUBLIC_KEY, self.send, self.js = crypto
        worker.env.EVENT_SETTINGS_ROLE_IDS = "456"
        self.edits = []

        async def edit(url, **options):
            assert url.endswith("/webhooks/800/test-interaction/messages/@original") and options["method"] == "PATCH"
            self.edits.append(json.loads(options["body"]))
            return recurring.response({})

        monkeypatch.setattr(interactions, "fetch", edit)

    def invoke(self, payload, *, tampered=False):
        payload["member"].update(permissions="0", roles=["456"])
        stamp = int(time.time())
        body = ui._request(payload).raw_body
        signature = self.send("sign", str(stamp).encode() + body)
        request = ui._request(payload, timestamp=stamp, signature=signature)
        if tampered:
            request.body = ui.BodyStream(body + b" ")
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(sys.modules, "js", self.js)
            status, ack = ui._invoke(self.worker, request)
        assert request.body.released
        return status, ack

    def deliver(self, payload) -> dict:
        status, ack = self.invoke(payload)
        assert status == 200 and ack == ({"type": 5, "data": {"flags": 64}} if payload["type"] == 2 else {"type": 6})
        asyncio.run(self.worker.ctx.finish())
        assert len(self.edits) == 1
        return self.edits.pop()

    def select(self, title, date):
        listing = self.deliver(ui._settings_command())
        choices = ui._controls(listing)[0]["options"]
        assert len(choices) == 3
        choice, = [row for row in choices if row["label"] == title and row["description"].startswith(date)]
        return self.deliver(ui._settings_click(listing, "select", choice["value"]))


def _reset_from_hold(s, settings, public_key):
    before = migration._observed(s)
    assert s.phase() == "hold" and not _rules(s)
    assert s.manual()[0] == 503 and migration._request(s.worker, "/jobs/reminder").status == 503
    assert asyncio.run(s.worker.scheduled(None, s.worker.env, None)) == []
    # AとBは旧台帳に件名がない。次回未定のBは選ばない。
    course = settings.select("(タイトルなし)", "2099-04-13 10:00 JST")
    prompt = settings.deliver(ui._settings_click(course, "stop"))
    confirm = ui._settings_click(prompt, "confirm_stop")
    assert settings.invoke(confirm, tampered=True)[0] == 401
    assert not s.worker.ctx.tasks and not settings.edits
    assert not _rules(s) and migration._request(s.worker, reset._PREVIEW).status == 409
    assert not s.oauth.await_count
    settings.deliver(confirm)
    s.restart()
    assert set(_rules(s)) == {"course"} and _rules(s)["course"].options == EventOptions(discord=False)
    assert migration._observed(s) == before

    approval = s.preview()
    assert s.oauth.await_count == 1 and not s.worker.env.STATE_KV.put_calls
    assert s.resume(approval, reset._RESET).status == 200 and s.phase() == "closed"
    assert s.oauth.await_count == 2
    for request in s.oauth.await_args_list:
        assertion = parse_qs(request.kwargs["body"])["assertion"][0]
        message, signature = assertion.rsplit(".", 1)
        assert rsa.verify(message.encode(), base64.urlsafe_b64decode(signature + "=="), public_key) == "SHA-256"
    assert s.deletes == [reset._DID] and set(s.discord) == set(before[3]) - {reset._DID}
    assert (s.notion, s.instances, s.messages) == (before[1], before[2], before[4])
    assert [(method, url) for method, url in s.calls if method != "GET" and not url.endswith("/query")] == [
        ("DELETE", "https://discord.com" + recurring.DISCORD_EVENTS_PATH + "/" + reset._DID),
    ]
    assert s.manual()[0] == 503
    s.normal()
    assert {sid for sid, rule in _rules(s).items() if rule.setup_pending} == {reset._IDLE, reset._SERIES}


def _prepare_scenario(monkeypatch, signing_key, discord_crypto):
    signer = google_auth._sign_webcrypto
    s = reset.ResetScenario(monkeypatch, stop_course=False)
    env = s.worker.env
    # 旧状態の準備に使った署名・通常認証スタブを外し、本体の認証選択を通す。
    monkeypatch.setattr(google_auth, "_sign_webcrypto", signer)
    for module in (google_apply_sync, discord_notion_sync, notion_schedule_requests):
        monkeypatch.setattr(module, "get_google_access_token", google_auth.get_google_access_token)
    env.GOOGLE_SERVICE_ACCOUNT_JSON = json.dumps({
        "type": "service_account", "client_email": "bot@example.test", "private_key": signing_key.pkcs8,
    })
    native = NativeCrypto()
    monkeypatch.setitem(sys.modules, "js", native.js)
    for module in (jobs, discord_event_settings):
        monkeypatch.setattr(module, "datetime", google_calendar_sync.datetime)
    return s, _Settings(s.worker, discord_crypto, monkeypatch), native


def _confirm_series(s, settings, rollover):
    original = deepcopy((s.notion, s.discord, s.messages))
    s.calls.clear()
    detail = settings.select("運営定例会", "2099-04-13")
    assert "設定待ち" in detail["content"] and "再投稿しません" in detail["content"]
    for action, value in [("creation", None), ("reminder", None), ("creation_channel", "201"), ("reminder_channel", "202")]:
        detail = settings.deliver(ui._settings_click(detail, action, value))
        s.run_cron()
        assert _rules(s)[reset._SERIES].setup_pending
    activate = ui._settings_click(detail, "confirm_setup")

    # Bに次回が現れる。Cも次の回へ進む場合は、切替前の確認画面を使えない。
    s.instances["extra"] = {**s.instances["second"], "id": "extra", "recurringEventId": reset._IDLE,
                            "iCalUID": reset._UID, "summary": "未選出だった系列"}
    s.google_changes = [s.instances["extra"]]
    if rollover:
        s.now = datetime.fromisoformat("2099-04-14T11:00:00+09:00")
    s.run_manual()
    s.google_changes = []
    s.restart()
    series = json.loads(s.worker.env.STATE_KV.data[RECURRING_STATE_KEY])["series"]
    current = "second" if rollover else "first"
    assert series[reset._IDLE]["selected_id"] == "extra" and series[reset._SERIES]["selected_id"] == current
    if rollover:
        assert "既に変更" in settings.deliver(activate)["content"]
        detail = settings.select("運営定例会", "2099-04-20")
        activate = ui._settings_click(detail, "confirm_setup")
        s.now = datetime.fromisoformat("2099-04-19T09:55:00+09:00")
        assert migration._request(s.worker, "/jobs/reminder").status == 200
    assert (s.notion, s.discord, s.messages) == original
    assert all(method == "GET" or url.endswith("/query") for method, url in s.calls)
    assert "Discord登録：ON" in settings.deliver(activate)["content"]
    assert (s.notion, s.discord, s.messages) == original
    s.run_manual()
    s.restart()
    s.run_cron()
    rule = _rules(s)[reset._SERIES]
    assert not rule.setup_pending and rule.google_id == current and rule.discord_id in s.discord
    assert set(s.discord) - set(original[1]) == {rule.discord_id}
    assert len(s.messages) == len(original[2]) + int(rollover)
    if not rollover:
        s.discord[rule.discord_id]["status"] = 3
        s.now = datetime.fromisoformat("2099-04-14T11:00:00+09:00")
        s.run_cron()


@pytest.mark.parametrize("rollover", [False, True], ids=["same-occurrence", "next-occurrence"])
def test_three_series_reset_and_signed_start(monkeypatch, signing_key, discord_crypto, rollover):
    s, settings, native = _prepare_scenario(monkeypatch, signing_key, discord_crypto)
    keys, reads = _observe_inspection(s, monkeypatch)
    pages = deepcopy([_page(s, kind) for kind in ("internal", "external")])
    original = deepcopy(s.messages)
    _reset_from_hold(s, settings, signing_key.public)
    assert native.calls == ["importKey", "sign"] * 2
    assert reads.count((recurring.CALENDAR_PATH, ["true"])) == 6  # 点検と再点検で各3系列。
    assert not {"google:access_token", "google:expires_at"}.intersection(keys)
    _confirm_series(s, settings, rollover)

    # A・B・Cの次回を同じ通知窓に揃える。Aの内外掲載は継続し、通知はCだけ。
    scheduled = set(s.discord)
    s.instances["course-next"] = {**s.instances["public"], "id": "course-next",
                                  **{k: s.instances["second"][k] for k in ("start", "end", "originalStartTime")}}
    s.google_changes = [s.instances["course-next"]]
    s.now = datetime.fromisoformat("2099-04-19T09:55:00+09:00")
    s.run_manual()
    for _ in range(2):
        s.restart()
        assert migration._request(s.worker, "/jobs/reminder").status == 200
    rules = _rules(s)
    assert rules[reset._IDLE].setup_pending and not rules["course"].options.discord
    meeting = rules[reset._SERIES]
    assert meeting.google_id == "second" and meeting.discord_id in scheduled
    assert set(s.discord) == scheduled and s.discord[meeting.discord_id]["status"] == 1
    assert s.messages[:len(original)] == original
    notices = s.messages[len(original):]
    assert [post["channel"] for post in notices] == ["201", "202"]
    assert all(meeting.discord_id in post["content"] for post in notices)
    env = s.worker.env
    notion = json.loads(env.STATE_KV.data["map:gcal_notion"])
    public = ["public", "course-next", "single"]
    for kind, db, expected in [("internal", env.NOTION_EVENT_INTERNAL_ID, [*public, "first", "second"]),
                               ("external", env.NOTION_EVENT_ID, public)]:
        actual = active(s, db)
        assert len(actual) == len(expected)
        assert {page["id"]: google_apply_sync._notion_extract_rich_text(page, "GoogleイベントID") for page in actual} == {
            notion[kind][gid]: gid for gid in expected
        }
    assert [_page(s, kind) for kind in ("internal", "external")] == pages
    assert all(method == "GET" for method, url in s.calls if "googleapis.com" in url)
    assert s.deletes == [reset._DID] and not s.schedule_patches and s.oauth.await_count == 2
