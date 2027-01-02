"""旧定例会の停止前照合専用の入口。通常版のルーター・Cron は公開しない。"""

import json
import re
from hashlib import sha256
from hmac import compare_digest
from uuid import uuid4

from workers import Response, WorkerEntrypoint

from meeting_migration import enabled
from meeting_preflight import _Review, _preflight
from state import StateStore
from sync_lock_do import SyncCoordinator as SyncCoordinator


_PATH = '/admin/meeting-preflight'
_HEX = re.compile('[0-9a-f]{64}')


def _response(status, body, version=''):
    headers = {'cache-control': 'no-store', 'content-type': 'application/json'}
    if version:
        headers['x-ie-preflight-version'] = version
    return Response(json.dumps(body), status=status, headers=headers)


def _authorize(env, request):
    # Wrangler の版別プレビューだけで受ける。通常 URL・別名・クエリは拒否。
    origin = re.fullmatch(r'https://([a-z0-9-]+\.[a-z0-9-]+\.workers\.dev)/gcal/webhook', env.GCAL_WEBHOOK_URL)
    version = env.MEETING_PREFLIGHT_VERSION.id
    if (not origin or request.method != 'POST' or enabled(env)
            or request.url != f'https://{version[:8]}-{origin[1]}{_PATH}'):
        return None
    expiry = env.MEETING_PREFLIGHT_EXPIRES_AT
    expected = env.MEETING_PREFLIGHT_AUTH_SHA256
    pin = env.MEETING_PREFLIGHT_PIN
    if (not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', version)
            or request.headers.get('X-IE-Preflight-Version') != version
            or not re.fullmatch(r'[1-9][0-9]{9}', expiry) or not _HEX.fullmatch(expected) or not _HEX.fullmatch(pin)):
        return None
    token = re.fullmatch(r'Bearer ([a-f0-9]{64})', str(request.headers.get('Authorization') or ''))
    if not token or not compare_digest(sha256(token[1].encode('ascii')).hexdigest(), expected):
        return None
    review = _Review(pin, int(expiry))
    review.require_time()
    return review, version, expected


async def _consume(env, fingerprint, review):
    # 旧版と共通の acquire を同期・Webhook から独立した名前で使う。同じ所有者なら
    # 再取得できるため要求ごとに乱数を生成し、失敗時も期限まで解放しない。
    stub = env.SYNC_COORDINATOR.getByName('meeting-preflight:' + fingerprint)
    owner = str(uuid4())
    result = await StateStore._sync_do_rpc(stub, 'acquire', {'owner': owner, 'ttl_seconds': 900})
    review.require_time()
    return (isinstance(result, dict) and result.get('ok') is True and result.get('owner') == owner
            and result.get('expires_at', 0) > review.deadline)


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        try:
            authorized = _authorize(self.env, request)
            if not authorized or await request.text():
                return _response(404, {})
        except Exception:
            return _response(404, {})
        review, version, fingerprint = authorized
        try:
            review.require_time()
            if not await _consume(self.env, fingerprint, review):
                return _response(409, {'observed': False, 'migration_ready': False}, version)
            report = await _preflight(self.env, review)
            return _response(200 if report['observed'] else 409, report, version)
        except Exception:
            # 受領成否不明でも再送を許可しない。例外本文は外に出さない。
            return _response(503, {'observed': False, 'migration_ready': False}, version)
