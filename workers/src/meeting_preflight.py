"""停止前の旧3系列の現物照合。専用入口だけで使用し、移行を承認しない。"""

import json
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import permutations

from workers import fetch

import google_apply_sync as google
import google_watch
import meeting_migration_check as checks
from discord_notion_sync import _DISCORD_USER_AGENT, _discord_event_url
from discord_retry_state import split_snapshot
from event_settings import EventOptions, SeriesRule, selected_binding, settings_enabled, settings_scope
from google_auth import request_google_inspection
from google_calendar_sync import run_google_delta_fetch
from google_recurring import RECURRING_STATE_KEY
from google_schedule_update import read_google_schedule_event, requested_schedule
from meeting_migration_check import MigrationBlocked, digest
from notion_schedule_store import read_schedule_baseline, schedule_baseline_key, schedule_confirmed_date, schedule_notice_key
from state import StateStore


_LEDGER = (RECURRING_STATE_KEY, 'map:gcal_discord', 'map:gcal_notion', 'discord:snapshot',
           'sync:discord_notion_queue', 'sync:google_apply_queue')
_KEYS = (*_LEDGER, 'sync:updated_min', 'sync:google_applied', 'reminder_cache', 'gcal_watch_state')
_SNOWFLAKE = re.compile(r'[1-9][0-9]{0,19}')
_REQUIRED = (1 << 10) | (1 << 11) | (1 << 16) | (1 << 6)  # 閲覧・送信・履歴・リアクション


def _pin(env, ledger: dict, roles: tuple[str, ...]) -> str:
    # tools.legacy_meeting_reader.load_scope / read_ledger と同じ入力。ID 自体は版に追加しない。
    return digest(['meeting-preflight-v1', settings_scope(env), env.DISCORD_APPLICATION_ID,
                   env.REGULAR_MEETING_CHANNEL_ID, env.EVENT_CREATE_CHANNEL_ID, env.NOTION_EVENT_INTERNAL_ID,
                   env.NOTION_EVENT_ID, roles, ledger])


@dataclass(frozen=True, repr=False)
class _Review:
    # 呼び出し側で事前に許可した台帳・接続先と役割の組。リクエストから受け取らない。
    snapshot: str
    deadline: int
    ordinary: str = ''
    deferred: str = ''
    meeting: str = ''

    def require_time(self):
        now = time.time()
        if type(self.deadline) is not int or not now < self.deadline <= now + 600:
            raise MigrationBlocked('review_expired')


class _Snapshot(StateStore):
    def __init__(self, env, values):
        super().__init__(env)
        self.values = values
        self.review: _Review
        self.rules: dict[str, SeriesRule] = {}

    def _kv(self):
        raise MigrationBlocked('live_binding_forbidden')

    def _sync_do(self):
        raise MigrationBlocked('live_binding_forbidden')

    async def _kv_text(self, key):
        return self.values[key]

    async def get_series_rules(self):
        return dict(self.rules)

    async def put_text(self, key, value):
        raise MigrationBlocked('write_forbidden')


async def _load(env, review):
    review.require_time()
    ids = (env.DISCORD_GUILD_ID, env.DISCORD_APPLICATION_ID, env.REGULAR_MEETING_CHANNEL_ID)
    if (not all(_SNOWFLAKE.fullmatch(value) for value in ids)
            or not env.DISCORD_TOKEN or not env.NOTION_TOKEN
            or checks._canonical(env.NOTION_EVENT_INTERNAL_ID) == checks._canonical(env.NOTION_EVENT_ID)):
        raise MigrationBlocked('scope_invalid')
    source = StateStore(env)
    values = {}
    for key in _KEYS:
        review.require_time()
        text = await source._kv_text(key)
        if key == 'reminder_cache' and text is None:
            values[key] = None
            continue
        if not text:
            raise MigrationBlocked('state_missing')
        if key == 'sync:updated_min':
            if datetime.fromisoformat(text.replace('Z', '+00:00')).tzinfo is None:
                raise MigrationBlocked('cursor_invalid')
        elif not isinstance(json.loads(text), list if key.endswith('_queue') else dict):
            raise MigrationBlocked('state_invalid')
        values[key] = text
    if not settings_enabled(env) or str(env.GOOGLE_RECURRING_NEXT_ONLY).lower() != 'true':
        raise MigrationBlocked('review_changed')
    state = _Snapshot(env, values)
    registry = await state.get_json(RECURRING_STATE_KEY)
    if not isinstance(registry, dict):
        raise MigrationBlocked('registry_invalid')
    series = registry['series']
    if (registry['calendar_id'] != env.GOOGLE_CALENDAR_ID or len(series) != 3
            or not all(re.fullmatch(r'[a-zA-Z0-9_-]+', sid) for sid in series)
            or len(series) > int(env.GOOGLE_APPLY_MAX_EVENTS_PER_RUN)
            or any(row.get('apply_pending') or 'projection' in row or 'ended_proof' in row for row in series.values())
            or any(json.loads(values[key]) for key in _KEYS if key.endswith('_queue'))):
        raise MigrationBlocked('review_changed')
    ledger = {key: json.loads(values[key]) for key in _LEDGER}
    matches = [roles for roles in permutations(series) if _pin(env, ledger, roles) == review.snapshot]
    if len(matches) != 1:
        raise MigrationBlocked('review_changed')
    state.review = review = _Review(review.snapshot, review.deadline, *matches[0])
    watch = await state.get_json('gcal_watch_state')
    if not isinstance(watch, dict) or watch.get('calendar_id') != env.GOOGLE_CALENDAR_ID:
        raise MigrationBlocked('watch_invalid')
    scope = google._applied_scope(env, recurring=True, track_notion_schedule=True)
    applied = await state.get_json('sync:google_applied')
    if (not isinstance(applied, dict) or applied.get('scope') != scope
            or applied.get('events') != google._read_applied(applied, scope)
            or not google._env_bool(env, 'NOTION_SCHEDULE_REQUESTS_ENABLED', False)):
        raise MigrationBlocked('applied_invalid')
    expires = google_watch._parse_expiration_epoch_seconds(watch.get('expiration'))
    token = google_watch._channel_token(env)
    threshold = int(env.GCAL_WATCH_RENEW_THRESHOLD_SECONDS)
    if (threshold <= 0 or not watch.get('channel_id') or not watch.get('resource_id') or google_watch._channel_token_error(token)
            or watch.get('webhook_token_sha256') != google_watch._token_fingerprint(token)
            or not math.isfinite(expires) or expires <= review.deadline + max(3600, threshold)):
        raise MigrationBlocked('watch_invalid')
    channel = env.REGULAR_MEETING_CHANNEL_ID
    if channel in (env.EVENT_CREATE_CHANNEL_ID, env.REMINDER_CHANNEL_ID):
        raise MigrationBlocked('channel_invalid')
    mapping = await state.get_gcal_discord_map()
    for sid, options in ((review.ordinary, EventOptions(discord=False)),
                         (review.meeting, EventOptions(public=False, creation_channel=channel, reminder_channel=channel))):
        binding = selected_binding(series[sid], mapping)
        if not binding['google_id'] or not _SNOWFLAKE.fullmatch(binding['discord_id']):
            raise MigrationBlocked('binding_invalid')
        state.rules[sid] = SeriesRule(options=options, revision=1, projection_revision=1, **binding)
    state.rules[review.deferred] = SeriesRule.deferred(digest(series[review.deferred]['ical_uid']))
    if review.deferred in mapping or checks._ended_candidates(env, series, state.rules, False):
        raise MigrationBlocked('defer_invalid')
    notion = await state.get_gcal_notion_map()
    pages = notion['internal']
    ids = [checks._canonical(page) for kind in ('internal', 'external') for page in notion[kind].values()]
    if len(set(ids)) != len(ids) or not all(re.fullmatch('[a-f0-9]{32}', page) for page in ids):
        raise MigrationBlocked('page_invalid')
    for page in set(pages.values()):
        review.require_time()
        key = schedule_notice_key(page)
        values[key] = await source._kv_text(key)
        if values[key] not in (None, 'null'):
            raise MigrationBlocked('notice_pending')
    for sid in (review.ordinary, review.meeting):
        review.require_time()
        key = schedule_baseline_key(pages[state.rules[sid].google_id])
        values[key] = await source._kv_text(key)
    return state


async def _get(review, url, headers, *, expected=200):
    review.require_time()
    response = await fetch(url, method='GET', headers=headers, redirect='manual')
    review.require_time()
    if int(response.status) != expected:
        raise MigrationBlocked('unexpected_response')
    if expected != 200:
        return {}
    data = json.loads(await response.text())
    if not isinstance(data, (dict, list)):
        raise MigrationBlocked('unexpected_response')
    return data


async def _object(review, url, headers) -> dict:
    data = await _get(review, url, headers)
    if not isinstance(data, dict):
        raise MigrationBlocked('unexpected_response')
    return data


async def _inspect(state):
    review = state.review
    env = state.env
    series = (await state.get_json(RECURRING_STATE_KEY))['series']
    notices, missing, selections = {}, {}, {}
    snapshot, pending = split_snapshot(
        await state.get_discord_snapshot(), creation_notices=notices, missing=missing, selections=selections,
    )
    mapping = await state.get_gcal_discord_map()
    for did, (scope, sid, gid) in selections.items():
        if (scope != settings_scope(env) or series.get(sid, {}).get('selected_id') != gid
                or mapping.get(gid) != did):
            raise MigrationBlocked('selection_changed')
    a, c = state.rules[review.ordinary], state.rules[review.meeting]
    channel = env.REGULAR_MEETING_CHANNEL_ID
    checks._stopped_id(a, series[review.ordinary], snapshot, projected=False)
    if (missing or pending or c.discord_id not in snapshot or notices[c.discord_id]['channel_id'] != channel
            or '定例会' not in json.loads(snapshot[c.discord_id])['name']
            or any(did != c.discord_id and ('定例会' in json.loads(value)['name']
                                            or notices.get(did, {}).get('channel_id') == channel)
                   for did, value in snapshot.items())):
        raise MigrationBlocked('snapshot_changed')
    review.require_time()
    grant = await request_google_inspection(env, deadline=review.deadline)
    if not grant:
        raise MigrationBlocked('inspection_unavailable')
    await checks.deferred_parent_proof(state, grant, review.deferred)
    delta = await run_google_delta_fetch(env, state, commit_cursor=False, strict_delta=True, inspection=grant)
    selected = await checks.check_batch(state, delta, {})
    titles = {}
    for event in selected:
        sid = event['recurringEventId']
        current = await read_google_schedule_event(env, grant.token, event['id'], sid, fetch_impl=grant.fetch)
        checks.verify_google(current, sid, series[sid])
        if not current or ('定例会' in current['summary']) != (sid == review.meeting):
            raise MigrationBlocked('selection_changed')
        if sid == review.ordinary:
            checks._check_ordinary(current)
        titles[sid] = current['summary']

    await _discord(state, review, a, c, snapshot, notices[c.discord_id]['message_id'], selected)
    await _notion(state, review, series, titles)
    grant.require_valid()


def _permissions(env, member, roles, channel):
    guild = env.DISCORD_GUILD_ID
    bot = env.DISCORD_APPLICATION_ID
    if (channel['id'] != env.REGULAR_MEETING_CHANNEL_ID or channel['guild_id'] != guild
            or type(channel['type']) is not int or channel['type'] not in (0, 5)
            or member['user']['id'] != bot or member['user']['bot'] is not True or member.get('pending')
            or not isinstance(member['roles'], list) or not isinstance(roles, list)):
        raise MigrationBlocked('member_invalid')
    until = member.get('communication_disabled_until')
    if until is not None and datetime.fromisoformat(until.replace('Z', '+00:00')) > datetime.now(timezone.utc):
        raise MigrationBlocked('member_timeout')
    available = {role['id']: role for role in roles}
    assigned = set(member['roles'])
    if len(available) != len(roles) or guild in assigned or not (assigned | {guild}) <= available.keys():
        raise MigrationBlocked('roles_invalid')
    permissions = 0
    for rid in assigned | {guild}:
        permissions |= _bits(available[rid]['permissions'])
    if permissions & (1 << 3):  # Administrator は上書き対象外。
        return
    # @everyone → 該当ロールの合算 → 本人。ロールごとに順に適用しない。
    overwrites = channel['permission_overwrites']
    if not isinstance(overwrites, list):
        raise MigrationBlocked('overwrites_invalid')
    seen = set()
    allow, deny = [0] * 3, [0] * 3
    for item in overwrites:
        kind, target = item['type'], item['id']
        if (type(kind) is not int or kind not in (0, 1) or not _SNOWFLAKE.fullmatch(target)
                or target in seen or (kind == 0 and target not in available)
                or (kind == 1 and target in available)):
            raise MigrationBlocked('overwrites_invalid')
        seen.add(target)
        if kind == 0 and target in assigned | {guild}:
            level = 0 if target == guild else 1
        elif kind == 1 and target == bot:
            level = 2
        else:
            continue
        positive, negative = _bits(item['allow']), _bits(item['deny'])
        if positive & negative:
            raise MigrationBlocked('overwrites_invalid')
        allow[level] |= positive
        deny[level] |= negative
    for level in range(3):
        permissions = (permissions & ~deny[level]) | allow[level]
    if permissions & _REQUIRED != _REQUIRED:
        raise MigrationBlocked('permission_missing')


def _bits(value):
    if not re.fullmatch(r'[0-9]{1,20}', value):
        raise MigrationBlocked('permissions_invalid')
    return int(value)


async def _discord(state, review, a, c, snapshot, mid, selected):
    env = state.env
    channel = env.REGULAR_MEETING_CHANNEL_ID
    discord = {'Authorization': f'Bot {env.DISCORD_TOKEN}', 'User-Agent': _DISCORD_USER_AGENT}
    base = 'https://discord.com/api/v10'
    guild = f'{base}/guilds/{env.DISCORD_GUILD_ID}'
    member = await _get(review, f'{guild}/members/{env.DISCORD_APPLICATION_ID}', discord)
    roles = await _get(review, f'{guild}/roles', discord)
    _permissions(env, member, roles, await _get(review, f'{base}/channels/{channel}', discord))
    events = f'{guild}/scheduled-events'
    rows = await _get(review, events, discord)
    if not isinstance(rows, list):
        raise MigrationBlocked('event_invalid')
    live = checks.verify_discord(env, rows, snapshot)
    cache = await state.get_json('reminder_cache', {})
    window = int(env.REMINDER_WINDOW_MINUTES) * 60
    if window <= 0:
        raise MigrationBlocked('reminder_window')
    for did, event in live.items():
        if did in cache or (did == c.discord_id and f'google:{settings_scope(env)}:{c.google_id}' in cache):
            continue
        start = datetime.fromisoformat(event['scheduled_start_time'].replace('Z', '+00:00'))
        if start.tzinfo is None:
            raise MigrationBlocked('reminder_window')
        deadline = start.timestamp() - 86400
        if time.time() <= deadline <= review.deadline + 600 + window:
            raise MigrationBlocked('reminder_window')
    await _get(review, f'{events}/{a.discord_id}', discord, expected=404)
    detail = await _object(review, f'{events}/{c.discord_id}', discord)
    checks.verify_discord(env, [detail], {c.discord_id: snapshot[c.discord_id]})
    if (detail.get('creator_id') != env.DISCORD_APPLICATION_ID or detail.get('recurrence_rule') is not None
            or detail.get('status') != 1 or detail.get('entity_type') != 3):
        raise MigrationBlocked('event_invalid')
    occurrence = next(e for e in selected if e['id'] == c.google_id)
    checks.check_projection(env, occurrence, detail)
    checks.check_projection(env, occurrence, live[c.discord_id])
    if not _SNOWFLAKE.fullmatch(mid):
        raise MigrationBlocked('message_invalid')
    message = await _object(review, f'{base}/channels/{channel}/messages/{mid}', discord)
    if (message['id'] != mid or message['channel_id'] != channel or message['author']['bot'] is not True
            or message['author']['id'] != env.DISCORD_APPLICATION_ID
            or _discord_event_url(env, c.discord_id) not in message['content'].splitlines()):
        raise MigrationBlocked('original_changed')


async def _query(env, review, database, filters, expected_id=None):
    # 読み取り用のデータベース検索以外には POST しない。
    if not re.fullmatch(r'[0-9a-f]{32}', checks._canonical(database)):
        raise MigrationBlocked('database_invalid')
    review.require_time()
    response = await fetch(
        f'https://api.notion.com/v1/databases/{database}/query', method='POST', redirect='manual',
        headers=google._notion_headers(env), body=json.dumps({'filter': filters, 'page_size': 2}),
    )
    review.require_time()
    if int(response.status) != 200:
        raise MigrationBlocked('query_failed')
    result = json.loads(await response.text())
    rows = result['results']
    expected = [] if expected_id is None else [checks._canonical(expected_id)]
    if (not isinstance(rows, list) or result.get('has_more') is not False or result.get('next_cursor') is not None
            or [checks._canonical(row['id']) for row in rows] != expected):
        raise MigrationBlocked('query_ambiguous')


async def _notion(state, review, series, titles):
    env = state.env
    pages = await state.get_gcal_notion_map()
    if state.rules[review.meeting].google_id in pages['external']:
        raise MigrationBlocked('external_mapping')
    title = google._prop(env, 'NOTION_PROP_TITLE', 'イベント名')
    event = google._prop(env, 'NOTION_PROP_GOOGLE_EVENT_ID', 'GoogleイベントID')
    message = google._prop(env, 'NOTION_PROP_MESSAGE_ID', 'メッセージID')
    for database in (env.NOTION_EVENT_INTERNAL_ID, env.NOTION_EVENT_ID):
        if not re.fullmatch(r'[0-9a-f]{32}', checks._canonical(database)):
            raise MigrationBlocked('database_invalid')
        db = await _object(review, f'https://api.notion.com/v1/databases/{database}', google._notion_headers(env))
        if (db['object'] != 'database' or checks._canonical(db['id']) != checks._canonical(database)
                or db.get('archived') or db.get('in_trash')
                or (database == env.NOTION_EVENT_INTERNAL_ID and db['public_url'] is not None)):
            raise MigrationBlocked('database_invalid')
    await _query(env, review, env.NOTION_EVENT_ID, {'property': title, 'title': {'contains': '定例会'}})
    for sid, kind in ((review.ordinary, 'internal'), (review.ordinary, 'external'),
                      (review.meeting, 'internal'), (review.meeting, 'external')):
        rule = state.rules[sid]
        gid = rule.google_id
        database = env.NOTION_EVENT_INTERNAL_ID if kind == 'internal' else env.NOTION_EVENT_ID
        filters = {'or': [{'property': prop, 'rich_text': {'equals': value}}
                          for prop, value in ((event, gid), (message, gid), (message, rule.discord_id))]}
        if sid == review.meeting and kind == 'external':
            await _query(env, review, database, filters)
            continue
        page_id = pages[kind][gid]
        if not re.fullmatch(r'[0-9a-fA-F]{32}', page_id.replace('-', '')):
            raise MigrationBlocked('page_invalid')
        await _query(env, review, database, filters, page_id)
        page = await _object(review, f'https://api.notion.com/v1/pages/{page_id}', google._notion_headers(env))
        if kind == 'internal' and page['public_url'] is not None:
            raise MigrationBlocked('internal_page_public')
        checks._check_page(env, page, database, pages[kind], gid, rule.discord_id)
        schedule = requested_schedule(schedule_confirmed_date(env, page), end_exclusive=True)
        if (not checks._text_matches(page, title, titles[sid], 'title') or schedule != series[sid]['schedule']
                or (kind == 'internal' and await read_schedule_baseline(env, state, page_id, gid) != schedule)):
            raise MigrationBlocked('page_changed')


async def _preflight(env, review: _Review) -> dict:
    # Notion の公開 URL が空でも、実際の共有相手・継承権限は証明できない。
    try:
        state = await _load(env, review)
        await _inspect(state)
        if (await _load(env, review)).values != state.values:
            raise MigrationBlocked('snapshot_changed')
        review.require_time()
    except Exception:
        return {'observed': False, 'migration_ready': False}
    return {'observed': True, 'notion_sharing': 'unverified', 'migration_ready': False}
