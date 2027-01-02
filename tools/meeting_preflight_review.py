"""照合専用版の入力を組み立てる。アップロード・設定保存・ログ出力は行わない。"""

import json
import re
import time
from hashlib import sha256
from http.client import HTTPSConnection
from secrets import token_hex

from tools.diagnose_legacy_meetings import _targets
from tools.legacy_meeting_reader import _KEYS


def review_pin(env, before: dict, after: dict) -> str:
    # load_scope() と前後2回の read_ledger() を使う。オフライン runtime の準備後に import。
    from meeting_preflight import _pin

    if set(before) != set(_KEYS) or before != after:
        raise ValueError('ledger_changed')
    targets = _targets(env, before)
    ordinary, deferred = targets.sid_a, targets.sid_b
    (meeting,) = targets.series.keys() - {ordinary, deferred}
    return _pin(env, before, (ordinary, deferred, meeting))


def prepare_review(env, before: dict, after: dict, webhook: str):
    """固定済みの接続先・台帳から追加 vars と、一度だけ使える照合関数を返す。"""
    origin = re.fullmatch(r'https://([a-z0-9-]+\.[a-z0-9-]+\.workers\.dev)/gcal/webhook', webhook)
    if not origin:
        raise ValueError('origin_invalid')
    pin = review_pin(env, before, after)
    deadline = int(time.time()) + 600
    token = token_hex(32)
    variables = {
        'REGULAR_MEETING_CHANNEL_ID': env.REGULAR_MEETING_CHANNEL_ID,
        'MEETING_PREFLIGHT_PIN': pin,
        'MEETING_PREFLIGHT_AUTH_SHA256': sha256(token.encode('ascii')).hexdigest(),
        'MEETING_PREFLIGHT_EXPIRES_AT': str(deadline),
    }

    def observe(version: str) -> bool:
        # 管理面で照合した完全な版 ID からホストを決定。応答不明でも再送しない。
        nonlocal token
        bearer, token = token, ''
        if (not bearer or time.time() >= deadline
                or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', version)):
            return False
        connection = HTTPSConnection(f'{version[:8]}-{origin[1]}', timeout=120)
        try:
            connection.request('POST', '/admin/meeting-preflight', body=b'', headers={
                'Authorization': 'Bearer ' + bearer, 'X-IE-Preflight-Version': version,
            })
            response = connection.getresponse()
            if (response.status != 200 or response.getheader('x-ie-preflight-version') != version
                    or response.getheader('cache-control') != 'no-store'):
                return False
            data = json.loads(response.read(1025))
            return (time.time() < deadline and data.get('observed') is True
                    and data.get('migration_ready') is False and data.get('notion_sharing') == 'unverified')
        except Exception:
            return False
        finally:
            connection.close()

    return variables, observe
