import importlib
import json
import re
import time
import base64
from dataclasses import dataclass
from urllib.parse import quote
from uuid import uuid4
from typing import Any, Literal

from workers import fetch as _runtime_fetch


async def fetch(url: str, options: dict[str, Any] | None = None) -> Any:
    opts = options or {}
    try:
        return await _runtime_fetch(
            url,
            method=opts.get("method"),
            headers=opts.get("headers"),
            body=opts.get("body"),
        )
    except TypeError:
        return await _runtime_fetch(url, opts)

"""
Google API アクセストークン解決モジュール。

通常同期の解決優先順（旧定例会の点検は専用の読み取り認可のみ）:
1) 直接 env (`GOOGLE_API_BEARER_TOKEN`)
2) KV キャッシュ (`google:access_token`)
3) 外部トークンブローカー
4) Service Account JWT assertion
"""

_last_service_account_error = None
_last_assertion_error = None
_last_sign_error = None

_TOKEN_URL = "https://oauth2.googleapis.com/token"
_INSPECTION_SCOPE = "https://www.googleapis.com/auth/calendar.events.readonly"
_INSPECTION_SECONDS = 600
_GOOGLE_CALENDAR_SCOPES = " ".join(
    (
        "https://www.googleapis.com/auth/calendar.events",
        "https://www.googleapis.com/auth/calendar.calendars.readonly",
    )
)


def _b64url(data: bytes) -> str:
    """
    JWT 用 Base64URL エンコード（パディングなし）。
    """
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _env_text(env, key: str, default: str = "") -> str:
    """
    Worker env から文字列を安全に取得する。
    """
    value = getattr(env, key, None)
    if value is None:
        return default
    text = str(value).strip()
    return text or default


async def _get_cached_token(state):
    """
    KV からキャッシュ済みGoogleアクセストークンを取得する。
    - `expires_at - 60秒` を有効期限として扱い、失効直前の利用を避ける。
    """
    if not state.enabled():
        return None
    token = await state.get_text("google:access_token")
    expires_at_raw = await state.get_text("google:expires_at")
    if not token:
        return None
    try:
        expires_at = float(expires_at_raw or "0")
    except Exception:
        expires_at = 0.0
    # 期限の60秒前までなら使う
    if expires_at > 0 and time.time() < (expires_at - 60):
        return token
    return None


async def _get_cached_token_meta(state):
    """
    キャッシュトークンの存在・有効性メタ情報(健康度)を返す。
    可観測データとして利用する。
    """
    if not state.enabled():
        return {
            "present": False, # 存在
            "valid": False, # 有効性
            "expires_at": None, # 期限
            "ttl_seconds": None, # 残り秒数
        }
    token = await state.get_text("google:access_token")
    expires_at_raw = await state.get_text("google:expires_at")
    if not token:
        return {
            "present": False,
            "valid": False,
            "expires_at": None,
            "ttl_seconds": None,
        }
    try:
        expires_at = float(expires_at_raw or "0")
    except Exception:
        expires_at = 0.0
    now = time.time()
    ttl = (expires_at - now) if expires_at > 0 else None
    valid = bool(ttl is None or ttl > 60)
    return {
        "present": True,
        "valid": valid,
        "expires_at": expires_at if expires_at > 0 else None,
        "ttl_seconds": ttl,
    }


async def _save_cached_token(state, token: str, expires_at: float | None):
    """
    token と任意の有効期限(epoch)を KV に保存する。
    """
    if not state.enabled():
        return
    await state.put_text_if_changed("google:access_token", token)
    if expires_at is not None and expires_at > 0:
        await state.put_text_if_changed("google:expires_at", str(expires_at))


async def _fetch_token_from_broker(env, state):
    """
    外部トークンブローカーからトークンを取得する。
    - `access_token` (必須)
    - `expires_at` または `expires_in` (任意)
    """
    broker_url = _env_text(env, "GOOGLE_TOKEN_BROKER_URL", "")
    if not broker_url:
        return None

    # トークン取得用の認証情報を作成
    broker_auth = _env_text(env, "GOOGLE_TOKEN_BROKER_AUTH", "")
    headers = {"Content-Type": "application/json"}
    if broker_auth:
        headers["Authorization"] = f"Bearer {broker_auth}"

    # トークン取得リクエスト
    response = await fetch(
        broker_url,
        {
            "method": "POST",
            "headers": headers,
            "body": json.dumps({"scope": _GOOGLE_CALENDAR_SCOPES}),
        },
    )
    # 読み取り
    if int(response.status) >= 400:
        return None
    text = await response.text()
    try:
        data = json.loads(text or "{}")
    except Exception:
        return None
    
    # Google API アクセストークン取得
    access_token = str(data.get("access_token") or "").strip()
    if not access_token:
        return None

    expires_at = None
    if data.get("expires_at") is not None:
        try:
            expires_at = float(data.get("expires_at"))
        except Exception:
            expires_at = None
    elif data.get("expires_in") is not None:
        try:
            expires_at = time.time() + float(data.get("expires_in"))
        except Exception:
            expires_at = None

    await _save_cached_token(state, access_token, expires_at)
    return access_token


def _load_service_account_info_from_env(env):
    """
    Service Account JSON を env から読み込む。
    - `GOOGLE_SERVICE_ACCOUNT_JSON` (生JSON)
    - `GOOGLE_SERVICE_ACCOUNT_JSON_B64` (base64)
    """
    raw = _env_text(env, "GOOGLE_SERVICE_ACCOUNT_JSON", "")
    if raw:
        try:
            return json.loads(raw)
        except Exception:
            return None
    raw_b64 = _env_text(env, "GOOGLE_SERVICE_ACCOUNT_JSON_B64", "")
    if raw_b64:
        try:
            decoded = base64.b64decode(raw_b64).decode("utf-8")
            return json.loads(decoded)
        except Exception:
            return None
    return None


def _pem_pkcs8_to_der(private_key_pem: str):
    """
    PEM 形式の PKCS8 秘密鍵を DER(bytes) に変換する。
    """
    lines = [line.strip() for line in str(private_key_pem or "").splitlines()]
    body = [
        line for line in lines
        if line and not line.startswith("-----BEGIN") and not line.startswith("-----END")
    ]
    if not body:
        return None
    try:
        return base64.b64decode("".join(body))
    except Exception:
        return None


def _js_uint8_array(data: bytes):
    """
    Python bytes を JS Uint8Array に変換する。
    """
    try:
        js = __import__("js")
        arr = js.Uint8Array.new(len(data))
        for i, b in enumerate(data):
            arr[i] = int(b)
        return arr
    except Exception:
        return None


def _uint8_array_to_bytes(js_arr):
    """
    JS Uint8Array を Python bytes に変換する。
    """
    if js_arr is None:
        return None
    try:
        return bytes(js_arr.to_py())
    except Exception:
        pass
    try:
        length = int(getattr(js_arr, "length", 0) or 0)
        out = bytearray(length)
        for i in range(length):
            out[i] = int(js_arr[i])
        return bytes(out)
    except Exception:
        return None


async def _sign_rs256(
    message: bytes, private_key_pem: str,
) -> tuple[bytes | None, Literal["python", "webcrypto"]]:
    global _last_sign_error
    _last_sign_error = None
    """
    RS256 秘密鍵署名を行う。
    署名と、実際に成功したbackendを返す。
    - `cryptography` 優先（PKCS8 対応）
    - 失敗時 `rsa` パッケージへフォールバック（PKCS1 対応）
    """
    # cryptography
    try:
        crypto_hashes = importlib.import_module("cryptography.hazmat.primitives.hashes")
        crypto_padding = importlib.import_module(
            "cryptography.hazmat.primitives.asymmetric.padding"
        )
        crypto_serialization = importlib.import_module(
            "cryptography.hazmat.primitives.serialization"
        )

        key: Any = crypto_serialization.load_pem_private_key(
            private_key_pem.encode("utf-8"),
            password=None,
        )
        sig = key.sign(message, crypto_padding.PKCS1v15(), crypto_hashes.SHA256())
        return sig, "python"
    # 例外 -> exc
    # 失敗した署名方法 : 例外の型 : メッセージ
    except Exception as exc:
        _last_sign_error = f"cryptography_failed:{type(exc).__name__}:{str(exc)[:160]}"
        pass

    # RSA
    try:
        rsa: Any = importlib.import_module("rsa")

        key = rsa.PrivateKey.load_pkcs1(private_key_pem.encode("utf-8"))
        return rsa.sign(message, key, "SHA-256"), "python"
    except Exception as exc:
        _last_sign_error = f"rsa_failed:{type(exc).__name__}:{str(exc)[:160]}"
        pass

    return await _sign_webcrypto(message, private_key_pem), "webcrypto"


async def _sign_webcrypto(message: bytes, private_key_pem: str):
    """Workerのネイティブ署名を使い、未対応の環境・鍵は従来経路へ戻す。"""
    global _last_sign_error
    try:
        js = __import__("js")
        subtle = js.crypto.subtle
        if not callable(getattr(subtle, "importKey", None)) or not callable(getattr(subtle, "sign", None)):
            return None
    except Exception:
        # JsProxyの機能探索が失敗した場合も、従来の署名経路へ戻す。
        return None
    if not private_key_pem.strip().startswith("-----BEGIN PRIVATE KEY-----"):
        return None
    try:
        # PEM文字列を PKCS#8 DER バイト列に変換
        der = _pem_pkcs8_to_der(private_key_pem)
        if not der:
            return None
        # Python の bytes を JS 用の Uint8Array に変換
        key_bytes = _js_uint8_array(der)
        msg_bytes = _js_uint8_array(message)
        if key_bytes is None or msg_bytes is None:
            return None
        """
        鍵の目的指定。
        Python 配列は不可なので JS 配列を渡す。
        """
        usages = js.Array.new()
        usages.push("sign")
        algorithm = js.JSON.parse(json.dumps({
            "name": "RSASSA-PKCS1-v1_5", "hash": {"name": "SHA-256"},
        }))
        key = await subtle.importKey(
            "pkcs8",
            key_bytes,
            algorithm,
            False,
            usages,
        )
        # 署名
        sig_buffer = await subtle.sign("RSASSA-PKCS1-v1_5", key, msg_bytes)
        sig_arr = js.Uint8Array.new(sig_buffer)
        return _uint8_array_to_bytes(sig_arr)
    except Exception as exc:
        _last_sign_error = f"webcrypto_failed:{type(exc).__name__}"
        return None


async def _build_service_account_assertion(sa_info: dict, scope: str):
    """
    OAuth JWT Bearer 用 JWT を生成する。
    """
    global _last_assertion_error
    _last_assertion_error = None
    private_key = str(sa_info.get("private_key") or "").strip()
    client_email = str(sa_info.get("client_email") or "").strip()
    private_key_id = str(sa_info.get("private_key_id") or "").strip()
    if not private_key or not client_email:
        _last_assertion_error = "missing_private_key_or_client_email"
        return None

    # ヘッダ作成
    now = int(time.time())
    header = {"alg": "RS256", "typ": "JWT"}
    if private_key_id:
        header["kid"] = private_key_id
    # JWT ペイロード作成
    payload = {
        "iss": client_email,
        "scope": scope,
        "aud": _TOKEN_URL,
        "iat": now,
        "exp": now + (_INSPECTION_SECONDS if scope == _INSPECTION_SCOPE else 3600),
        "jti": str(uuid4()),
    }
    header_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("utf-8")
    # PythonのRSA計算より先に試す。Workerで実際に署名できた場合だけ置き換える。
    native_signature = await _sign_webcrypto(signing_input, private_key)
    if native_signature:
        token = f"{header_b64}.{payload_b64}.{_b64url(native_signature)}"
        print(json.dumps({"event": "google_auth_signer", "backend": "webcrypto"}))
        return token
    if scope == _INSPECTION_SCOPE:
        # 移行点検では署名をやり直さず、Python署名のエラー詳細も保存しない。
        return None
    # google-auth が使える場合は RSA signer 実装に委譲する
    try:
        gcrypt: Any = importlib.import_module("google.auth.crypt")
        gjwt: Any = importlib.import_module("google.auth.jwt")

        signer = gcrypt.RSASigner.from_service_account_info(sa_info)
        token = gjwt.encode(
            signer,
            payload,
            header=header,
        )
        token = token.decode("utf-8") if isinstance(token, bytes) else str(token)
        print(json.dumps({"event": "google_auth_signer", "backend": "python"}))
        return token
    # 無理なら自前で作る
    except Exception as exc:
        _last_assertion_error = f"google_auth_signer_failed:{type(exc).__name__}:{str(exc)[:160]}"
        pass

    signature, backend = await _sign_rs256(signing_input, private_key)
    # エラー箇所確認用( signer 不可 + 鍵署名失敗)
    if not signature:
        global _last_sign_error
        if _last_assertion_error:
            _last_assertion_error = (
                f"{_last_assertion_error};fallback_sign_failed"
                + (f":{_last_sign_error}" if _last_sign_error else "")
            )
        else:
            _last_assertion_error = "fallback_sign_failed" + (
                f":{_last_sign_error}" if _last_sign_error else ""
            )
        return None
    token = f"{header_b64}.{payload_b64}.{_b64url(signature)}"
    print(json.dumps({"event": "google_auth_signer", "backend": backend}))
    return token


def _token_request(assertion: str) -> dict:
    return {
        "method": "POST",
        "headers": {"Content-Type": "application/x-www-form-urlencoded"},
        "body": ("grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Ajwt-bearer"
                 f"&assertion={assertion}"),
    }


@dataclass(frozen=True, repr=False)
class GoogleInspection:
    """移行の1リクエスト内だけで、現物確認と全ページの再選出に使う。"""

    token: str
    expires_at: float
    events_url: str

    def require_valid(self) -> None:
        if time.time() >= self.expires_at:
            raise RuntimeError("google_inspection_expired")

    async def fetch(self, url: str, options: dict) -> Any:
        self.require_valid()
        # スコープだけでは対象カレンダーを限定できない。events.list/get/instances のみ通す。
        path = url.partition("?")[0]
        if (options["method"] != "GET" or options["headers"].get("Authorization") != f"Bearer {self.token}"
                or not re.fullmatch(re.escape(self.events_url) + r"(?:/[A-Za-z0-9_-]+(?:/instances)?)?", path)):
            raise RuntimeError("google_inspection_request_invalid")
        response = await _runtime_fetch(url, method="GET", headers=options["headers"], redirect="manual")
        self.require_valid()
        return response


async def request_google_inspection(env, *, deadline: int | None = None) -> GoogleInspection | None:
    """通常のBearer・KV・ブローカーや診断用のエラー保存を経由しない。"""
    calendar = _env_text(env, "GOOGLE_CALENDAR_ID")
    info = _load_service_account_info_from_env(env)
    if (calendar in ("", ".", "..") or not isinstance(info, dict) or info.get("type") != "service_account"
            or not all(isinstance(info.get(key), str) and info[key].strip() for key in ("client_email", "private_key"))):
        return None
    started = time.time()
    expires_at = started + _INSPECTION_SECONDS
    if deadline is not None:
        # 専用接続確認では署名中に操作の承認期限を越えた場合も交換を送らない。
        expires_at = min(expires_at, deadline)
        if started >= expires_at:
            return None
    assertion = await _build_service_account_assertion(info, _INSPECTION_SCOPE)
    if not assertion or time.time() >= expires_at:
        return None
    # 応答喪失やリダイレクトでJWTを再送しない。エラー本文も保持しない。
    response = await _runtime_fetch(_TOKEN_URL, **_token_request(assertion), redirect="manual")
    if int(response.status) != 200:
        return None
    data = json.loads(await response.text())
    if not isinstance(data, dict) or "error" in data:
        return None
    token, ttl = data.get("access_token"), data.get("expires_in")
    # OAuth 2.0では要求したscopeと同一なら応答のscopeは省略可能。
    if (not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token)
            or data.get("token_type") != "Bearer" or data.get("scope", _INSPECTION_SCOPE) != _INSPECTION_SCOPE
            or type(ttl) is not int or ttl <= 0):
        return None
    # JWTのexpは発行後のアクセストークンの失効時刻ではない。利用時間も別に制限する。
    events_url = f"https://www.googleapis.com/calendar/v3/calendars/{quote(calendar, safe='')}/events"
    if ttl < _INSPECTION_SECONDS:
        expires_at = min(expires_at, started + ttl)
    grant = GoogleInspection(token, expires_at, events_url)
    grant.require_valid()
    return grant


async def _fetch_token_from_service_account(env, state):
    """
    JWT アサーションを使ってGoogle の OAuth トークンエンドポイントから
    アクセストークンを取得する。
    """
    global _last_service_account_error
    _last_service_account_error = None
    sa_info = _load_service_account_info_from_env(env)
    if not sa_info:
        _last_service_account_error = "missing_service_account_json"
        return None
    assertion = await _build_service_account_assertion(
        sa_info,
        _GOOGLE_CALENDAR_SCOPES,
    )
    if not assertion:
        detail = _last_assertion_error or "unknown"
        _last_service_account_error = f"service_account_assertion_build_failed:{detail}"
        return None

    response = await fetch(_TOKEN_URL, _token_request(assertion))
    # 読み取り
    if int(response.status) >= 400:
        body = await response.text()
        _last_service_account_error = f"oauth_token_http_{int(response.status)}:{str(body or '')[:200]}"
        return None
    text = await response.text()
    try:
        data = json.loads(text or "{}")
    except Exception:
        _last_service_account_error = "oauth_token_response_json_parse_failed"
        return None
    # Google API アクセストークン取得
    access_token = str(data.get("access_token") or "").strip()
    if not access_token:
        _last_service_account_error = "oauth_token_missing_access_token"
        return None
    expires_in = data.get("expires_in")
    expires_at = None
    if expires_in is not None:
        try:
            expires_at = time.time() + float(expires_in)
        except Exception:
            expires_at = None
    await _save_cached_token(state, access_token, expires_at)
    _last_service_account_error = None
    return access_token


async def get_google_access_token(env, state):
    """
    Google API アクセストークン取得試行の順番:
    1) GOOGLE_API_BEARER_TOKEN (直接)
    2) KVキャッシュ(google:access_token / google:expires_at)
    3) GOOGLE_TOKEN_BROKER_URL
    4) サービスアカウントJWTアサーション
    """
    direct = _env_text(env, "GOOGLE_API_BEARER_TOKEN", "")
    if direct:
        return direct

    cached = await _get_cached_token(state)
    if cached:
        return cached

    broker_token = await _fetch_token_from_broker(env, state)
    if broker_token:
        return broker_token
    sa_token = await _fetch_token_from_service_account(env, state)
    if sa_token:
        return sa_token
    return None


async def describe_google_auth_sources(env, state):
    """
    現在利用可能な認証ソース状態を返す。
    運用時の診断（/admin/migration-status）で使用する。
    """
    direct = _env_text(env, "GOOGLE_API_BEARER_TOKEN", "")
    broker = _env_text(env, "GOOGLE_TOKEN_BROKER_URL", "")
    cache_meta = await _get_cached_token_meta(state)
    return {
        "direct_env": bool(direct),
        "broker_configured": bool(broker),
        "service_account_json_configured": bool(_load_service_account_info_from_env(env)),
        "service_account_last_error": _last_service_account_error,
        "cache": cache_meta,
    }


async def set_google_access_token(state, access_token: str, expires_in_seconds: int | None):
    """
    管理API経由で受け取ったトークンを KV キャッシュに保存する。
    """
    if not access_token:
        return False
    expires_at = None
    if expires_in_seconds is not None:
        try:
            # Unix Timeで比較するために絶対時刻にする
            expires_at = time.time() + max(1, int(expires_in_seconds))
        except Exception:
            expires_at = None
    await _save_cached_token(state, access_token, expires_at)
    return True
