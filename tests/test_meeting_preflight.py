"""停止前の Worker 内部照合の境界。実認証・外部通信なし。"""

import asyncio
import json
import time
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest

import meeting_preflight as probe
import meeting_preflight_entry as route
from tests.fakes import Request, make_sync_coordinator_namespace
from tests.test_google_recurring_end_to_end import response
from tests import test_meeting_migration_defer as legacy
from tools import meeting_preflight_review as client


deferred = legacy.deferred
_URL = 'https://12345678-bot.example.workers.dev/admin/meeting-preflight'


def _review(seconds=60):
    return probe._Review('unused', int(time.time()) + seconds)


def test_expired_review_stops_before_bindings(monkeypatch):
    inspect = AsyncMock()
    monkeypatch.setattr(probe, '_inspect', inspect)
    with pytest.raises(probe.MigrationBlocked, match='review_expired'):
        asyncio.run(probe._load(None, _review(-1)))
    assert asyncio.run(probe._preflight(None, _review(-1))) == {'observed': False, 'migration_ready': False}
    inspect.assert_not_awaited()


@pytest.mark.parametrize('status', [302, 401, 429, 503])
def test_read_never_follows_redirects_or_retries(monkeypatch, status):
    fetch = AsyncMock(return_value=response({'private': 'hidden'}, status))
    monkeypatch.setattr(probe, 'fetch', fetch)
    with pytest.raises(probe.MigrationBlocked, match='^unexpected_response$'):
        asyncio.run(probe._get(_review(), 'https://example.test/read', {}))
    fetch.assert_awaited_once_with('https://example.test/read', method='GET', headers={}, redirect='manual')


def test_snapshot_cannot_fall_back_to_auth_cache_or_save_cursor():
    state = probe._Snapshot(None, {'sync:updated_min': 'old'})
    with pytest.raises(KeyError):
        asyncio.run(state.get_text('google:access_token'))
    with pytest.raises(probe.MigrationBlocked, match='write_forbidden'):
        asyncio.run(state.set_sync_updated_min('new'))


@pytest.mark.parametrize('changed', [False, True])
def test_even_consistent_observations_do_not_authorize_migration(monkeypatch, changed):
    before = probe._Snapshot(None, {'ledger': 'old'})
    after = probe._Snapshot(None, {'ledger': 'new' if changed else 'old'})
    monkeypatch.setattr(probe, '_load', AsyncMock(side_effect=[before, after]))
    monkeypatch.setattr(probe, '_inspect', AsyncMock())
    result = asyncio.run(probe._preflight(None, _review()))
    assert result == {'observed': not changed, 'migration_ready': False,
                      **({} if changed else {'notion_sharing': 'unverified'})}


def test_auth_and_single_use(monkeypatch):
    worker = route.Default()
    version = '12345678-1234-1234-1234-123456789abc'
    token = 'a' * 64
    worker.env = SimpleNamespace(
        GCAL_WEBHOOK_URL='https://bot.example.workers.dev/gcal/webhook', MEETING_PREFLIGHT_VERSION=SimpleNamespace(id=version),
        MEETING_PREFLIGHT_PIN='b' * 64, MEETING_PREFLIGHT_EXPIRES_AT=str(int(time.time()) + 120),
        MEETING_PREFLIGHT_AUTH_SHA256=sha256(token.encode()).hexdigest(),
        SYNC_COORDINATOR=make_sync_coordinator_namespace(),
    )
    inspect = AsyncMock(side_effect=RuntimeError('private'))
    monkeypatch.setattr(route, '_preflight', inspect)

    def call(auth=token, target=version, method='POST', body='', suffix='', url=_URL):
        request = Request(url + suffix, method=method, body=body,
                          headers={'Authorization': 'Bearer ' + auth, 'X-IE-Preflight-Version': target})
        result = asyncio.run(worker.fetch(request))
        assert getattr(result, 'headers')['cache-control'] == 'no-store' and 'private' not in asyncio.run(result.text())
        return result.status

    for kwargs in ({'auth': 'f' * 64}, {'target': ''}, {'method': 'GET'}, {'suffix': '?a'}, {'body': 'x'}):
        assert call(**kwargs) == 404
    assert call(url=_URL.replace('12345678-', '')) == 404
    inspect.assert_not_awaited()
    assert call() == 503
    assert call() == 409
    inspect.assert_awaited_once()


def test_member_deny_overrides_combined_roles():
    env = SimpleNamespace(DISCORD_GUILD_ID='1', DISCORD_APPLICATION_ID='2', REGULAR_MEETING_CHANNEL_ID='3')
    member = {'user': {'id': '2', 'bot': True}, 'roles': ['4', '5']}
    roles = [{'id': rid, 'permissions': '0'} for rid in ('1', '4', '5')]
    bits = str(probe._REQUIRED)
    overrides = [{'type': 0, 'id': '4', 'allow': bits, 'deny': '0'},
                 {'type': 0, 'id': '5', 'allow': '0', 'deny': bits}]
    channel = {'id': '3', 'guild_id': '1', 'type': 0, 'permission_overwrites': overrides}
    probe._permissions(env, member, roles, channel)
    overrides.append({'type': 1, 'id': '2', 'allow': '0', 'deny': '2048'})
    with pytest.raises(probe.MigrationBlocked, match='permission_missing'):
        probe._permissions(env, member, roles, channel)


def _old_ledger(s):
    # 既存の3系列スタブを停止前の形式に戻す。単発なし、専用先の投稿だけが残る。
    env = s.worker.env
    del env.MEETING_MIGRATION_START, env.MEETING_MIGRATION_EXPECTED, env.MEETING_MIGRATION_DEFER
    env.GOOGLE_APPLY_MAX_EVENTS_PER_RUN = 5
    env.GCAL_WATCH_RENEW_THRESHOLD_SECONDS = '86400'
    env.NOTION_EVENT_ID = '2' * 32
    kv = env.STATE_KV.data
    kv['gcal_watch_state'] = json.dumps({
        'calendar_id': env.GOOGLE_CALENDAR_ID, 'channel_id': 'watch', 'resource_id': 'resource',
        'expiration': time.time() + 86400 * 5,
        'webhook_token_sha256': probe.google_watch._token_fingerprint(env.GCAL_WEBHOOK_TOKEN),
    })
    kv['sync:google_applied'] = json.dumps({
        'scope': probe.google._applied_scope(env, recurring=True, track_notion_schedule=True), 'events': {},
    })
    mapping = json.loads(kv['map:gcal_discord'])
    s.discord.pop(mapping.pop('single'))
    kv['map:gcal_discord'] = json.dumps(mapping)
    did = mapping['first']
    snap = json.loads(json.loads(kv['discord:snapshot'])[did])
    snap.pop('_selected_occurrence', None)
    s.original['id'] = snap['_creation_notice']['message_id'] = '901'
    kv['discord:snapshot'] = json.dumps({did: json.dumps(snap)})
    pages = json.loads(kv['map:gcal_notion'])
    for kind, index in pages.items():
        s.notion.pop(index.pop('single'))
        for gid, old in index.items():
            new = index[gid] = sha256(old.encode()).hexdigest()[:32]
            page = s.notion[new] = s.notion.pop(old)
            page.update(id=new, public_url=None)
            if kind == 'internal':
                kv[probe.schedule_baseline_key(new)] = kv.pop(probe.schedule_baseline_key(old))
            else:
                page['parent']['database_id'] = env.NOTION_EVENT_ID
    kv['map:gcal_notion'] = json.dumps(pages)
    legacy._record_delta(s, legacy._cancellation(s))
    ledger = {key: json.loads(kv[key]) for key in probe._LEDGER}
    return probe._Review(client.review_pin(env, ledger, deepcopy(ledger)), int(time.time()) + 120)


@pytest.mark.parametrize('failure', ['', 'timeout', 'redirect', 'version', 'expired'])
def test_single_use_client_and_endpoint(deferred, monkeypatch, failure):
    s, _ = deferred
    _old_ledger(s)
    env = s.worker.env
    env.GCAL_WEBHOOK_URL = 'https://bot.example.workers.dev/gcal/webhook'
    version = '12345678-1234-1234-1234-123456789abc'
    env.MEETING_PREFLIGHT_VERSION = SimpleNamespace(id=version)
    # 移行シナリオの既定 stub は global・Webhook の2つしか受け付けない。
    env.SYNC_COORDINATOR = make_sync_coordinator_namespace()
    ledger = {key: json.loads(env.STATE_KV.data[key]) for key in probe._LEDGER}
    with pytest.raises(ValueError, match='ledger_changed'):
        client.prepare_review(env, ledger, {}, env.GCAL_WEBHOOK_URL)
    variables, observe = client.prepare_review(env, ledger, deepcopy(ledger), env.GCAL_WEBHOOK_URL)
    for key, value in variables.items():
        setattr(env, key, value)
    worker = route.Default()
    worker.env = env
    report = {'observed': True, 'migration_ready': False, 'notion_sharing': 'unverified'}
    inspect = AsyncMock(return_value=report)
    monkeypatch.setattr(route, '_preflight', inspect)
    calls = []

    class Connection:
        def __init__(self, host, *, timeout):
            self.host = host

        def request(self, method, path, body, headers):
            assert body == b''
            url = f'https://{self.host}{path}'
            calls.append(url)
            self.result = asyncio.run(worker.fetch(Request(url, method=method, body='', headers=headers)))

        def getresponse(self):
            if failure == 'timeout':
                raise TimeoutError
            headers = dict(getattr(self.result, 'headers'))
            if failure == 'version':
                headers['x-ie-preflight-version'] = 'other'
            return SimpleNamespace(status=302 if failure == 'redirect' else self.result.status,
                                   getheader=headers.get, read=lambda n: asyncio.run(self.result.text()).encode()[:n])

        def close(self):
            pass

    monkeypatch.setattr(client, 'HTTPSConnection', Connection)
    if failure == 'expired':
        monkeypatch.setattr(client.time, 'time', lambda: int(variables['MEETING_PREFLIGHT_EXPIRES_AT']))
    assert observe(version) is (not failure)
    assert not observe(version)
    assert calls == ([] if failure == 'expired' else [_URL])
    assert inspect.await_count == len(calls)
    assert env.SYNC_COORDINATOR.requested_names == ['meeting-preflight:' + variables['MEETING_PREFLIGHT_AUTH_SHA256']] * len(calls)


@pytest.mark.parametrize('drift', ['', 'pin', 'watch', 'public', 'permissions', 'reselected', 'duplicate'])
def test_three_series_read_only(deferred, monkeypatch, drift):
    s, _ = deferred
    env = s.worker.env
    review = _old_ledger(s)
    if drift == 'pin':
        env.REGULAR_MEETING_CHANNEL_ID = '202'
    if drift == 'watch':
        env.GCAL_WEBHOOK_TOKEN = 'other'
    if drift == 'duplicate':
        kv = env.STATE_KV.data
        mapping = json.loads(kv['map:gcal_discord'])
        kv['map:gcal_discord'] = json.dumps({**mapping, 'other': mapping['first']})
        ledger = {key: json.loads(kv[key]) for key in probe._LEDGER}
        with pytest.raises(legacy.migration.SettingsError, match='event_settings_registry_invalid'):
            client.review_pin(env, ledger, ledger)
        # Worker 側も、重複を含む台帳の指紋が仮に一致しても外部照合しない。
        roles = ('course', legacy._IDLE, legacy._SERIES)
        review = probe._Review(probe._pin(env, ledger, roles), review.deadline)
    if drift == 'reselected':
        legacy._returning(s)
    before = legacy.migration._observed(s), deepcopy(s.global_storage.data)
    calls = []

    async def fetch(url, **options):
        target = urlsplit(url)
        path = target.path
        method = options['method']
        calls.append((method, path))
        assert options['redirect'] == 'manual'
        if target.hostname == 'discord.com':
            assert method == 'GET'
            if path == '/api/v10/guilds/100/members/800':
                return response({'user': {'id': '800', 'bot': True}, 'roles': []})
            if path == '/api/v10/guilds/100/roles':
                return response([{'id': '100', 'permissions': '0' if drift == 'permissions' else str(probe._REQUIRED)}])
            if path == '/api/v10/channels/201':
                return response({'id': '201', 'guild_id': '100', 'type': 0, 'permission_overwrites': []})
            if path == '/api/v10/channels/201/messages/901':
                return response(s.original)
            return s.discord_api(method, path, {})
        assert target.hostname == 'api.notion.com'
        if method == 'POST':
            assert path.endswith('/query')
            filters = json.loads(options['body'])['filter']
            if 'title' in filters:
                assert path == f'/v1/databases/{env.NOTION_EVENT_ID}/query'
                return response({'results': [], 'has_more': False})
            return s.notion_api(method, path, {'filter': filters})
        assert method == 'GET'
        if path.startswith('/v1/databases/'):
            return response({'object': 'database', 'id': path.split('/')[-1], 'public_url': None})
        page = s.notion[path.split('/')[-1]]
        return response({**page, 'public_url': 'https://example.test' if drift == 'public' else None})

    monkeypatch.setattr(probe, 'fetch', fetch)
    if not drift:
        # 例外を隠す HTTP 応答だけに頼らず、実装の到達点を確認する。
        state = asyncio.run(probe._load(env, review))
        asyncio.run(probe._inspect(state))
        assert len(calls) == 17
    result = asyncio.run(probe._preflight(env, review))
    assert result['observed'] is (not drift) and result['migration_ready'] is False
    assert (legacy.migration._observed(s), s.global_storage.data) == before
    assert not env.STATE_KV.put_calls and all(method == 'GET' for method, _ in s.calls)
    if drift in ('pin', 'watch', 'duplicate'):
        assert not calls and not s.calls
