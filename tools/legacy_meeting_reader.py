"""旧定例会の診断専用。接続先・KV キー・読み取り操作をここで限定する。"""

import json
import os
import re
import subprocess
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote


ROOT = Path(__file__).resolve().parents[1]
_CONFIG = ROOT / "workers/wrangler.jsonc"
_LEGACY = "6449f3a0f9fbf52475677cd3f70f72b60d84aba8"  # v0.12.1。旧専用先は現行の vars にない。
_KEYS = ("sync:google_recurring", "map:gcal_discord", "map:gcal_notion", "discord:snapshot",
         "sync:google_apply_queue", "sync:discord_notion_queue")
_HOSTS = {"google": "www.googleapis.com", "discord": "discord.com", "notion": "api.notion.com"}
_MAX_BYTES = 8 * 1024 * 1024
HISTORY_SIZE = 100
SNOWFLAKE = r"[1-9][0-9]{0,19}"
GOOGLE_ID = r"[a-zA-Z0-9_-]+"


class ReadFailure(RuntimeError):
    """API 応答・URL・例外の詳細ではなく、診断用の固定コードだけを渡す。"""


def _unique(pairs: list) -> dict:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate_key")
    return data


def _config(text: str) -> dict:
    # 対象の両版は行コメントだけを使用。別の JSONC 構文は推測で補わない。
    return json.loads("\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//")),
                      object_pairs_hook=_unique)


def load_scope() -> SimpleNamespace:
    package = json.loads((ROOT / "node_modules/wrangler/package.json").read_text(encoding="utf-8"))
    if package["version"] != "4.127.1":
        raise ValueError("wrangler_version")
    old = subprocess.run(
        ["git", "--no-lazy-fetch", "--no-replace-objects", "cat-file", "blob", f"{_LEGACY}:workers/wrangler.jsonc"],
        cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={"PATH": os.environ["PATH"]}, check=True, timeout=10,
    )
    legacy = _config(old.stdout.decode("utf-8"))
    current = _config(_CONFIG.read_text(encoding="utf-8"))
    keys = ("GOOGLE_CALENDAR_ID", "DISCORD_GUILD_ID", "DISCORD_APPLICATION_ID", "EVENT_CREATE_CHANNEL_ID",
            "NOTION_EVENT_INTERNAL_ID", "NOTION_EVENT_ID")
    if (any(current[key] != legacy[key] for key in ("name", "account_id", "kv_namespaces"))
            or any(current["vars"][key] != legacy["vars"][key] for key in keys)):
        raise ValueError("scope_changed")
    env = SimpleNamespace(**{key: legacy["vars"][key] for key in (*keys, "REGULAR_MEETING_CHANNEL_ID")})
    if (current["vars"].get("REGULAR_MEETING_CHANNEL_ID", env.REGULAR_MEETING_CHANNEL_ID) != env.REGULAR_MEETING_CHANNEL_ID
            or env.EVENT_CREATE_CHANNEL_ID == env.REGULAR_MEETING_CHANNEL_ID
            or env.NOTION_EVENT_INTERNAL_ID.replace("-", "").lower() == env.NOTION_EVENT_ID.replace("-", "").lower()):
        raise ValueError("scope_ambiguous")
    return env


def read_ledger() -> dict:
    # 認証は固定版 Wrangler の既存セッションのみ。非対話でも更新を試みるため、
    # 更新先とその Access 探索先を無効な URL に固定し、期限切れ時には失敗させる。
    env = {key: os.environ[key] for key in ("PATH", "HOME", "XDG_CONFIG_HOME") if key in os.environ}
    # 固定版 Wrangler は起動用の子プロセスに加え、KV 取得時に Node のスレッドを使う。
    # ファイル書き込みは許可せず、異常時の npm 更新確認も一時ディレクトリの準備段階で止める。
    env.update(CI="true", WRANGLER_TOKEN_URL="disabled:", WRANGLER_AUTH_DOMAIN="invalid domain",
               NODE_OPTIONS="--permission --allow-fs-read=* --allow-child-process --allow-worker", TMPDIR=os.devnull,
               WRANGLER_WRITE_LOGS="false", WRANGLER_SEND_METRICS="false", WRANGLER_SEND_ERROR_REPORTS="false",
               WRANGLER_HIDE_BANNER="true", WRANGLER_NO_SKILLS_UPDATE_PROMPTS="true", DO_NOT_TRACK="1")
    result = {}
    for key in _KEYS:
        run = subprocess.run(
            [str(ROOT / "node_modules/.bin/wrangler"), "kv", "key", "get", key, "--remote", "--binding", "STATE_KV",
             "--config", str(_CONFIG), "--env-file", os.devnull],
            cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=True, timeout=30,
        )
        result[key] = json.loads(run.stdout, object_pairs_hook=_unique)
    return result


class Reader:
    def __init__(self, env: SimpleNamespace, services: set[str]):
        self.env = env
        self.services = services
        self.google_base = f"/calendar/v3/calendars/{quote(env.GOOGLE_CALENDAR_ID, safe='')}/events/"
        self.events = f"/api/v10/guilds/{env.DISCORD_GUILD_ID}/scheduled-events"
        self.channels = {"normal": env.EVENT_CREATE_CHANNEL_ID, "dedicated": env.REGULAR_MEETING_CHANNEL_ID}
        self.databases = {"internal": env.NOTION_EVENT_INTERNAL_ID, "external": env.NOTION_EVENT_ID}

    def _request(self, service: str, path: str, *, filters: list | None = None):
        if service not in self.services:
            raise ReadFailure("not_requested")
        token = os.environ.get(f"IE_DIAG_{service.upper()}_TOKEN", "")
        if not re.fullmatch(r"[!-~]+", token):
            raise ReadFailure("auth_missing")
        scheme = "Bot" if service == "discord" else "Bearer"
        headers = {"Authorization": f"{scheme} {token}", "Accept": "application/json"}
        body = None
        if service == "discord":
            from discord_notion_sync import _DISCORD_USER_AGENT

            headers["User-Agent"] = _DISCORD_USER_AGENT
        if service == "notion":
            headers["Notion-Version"] = "2022-06-28"
        if filters is not None:
            if service != "notion" or path not in {f"/v1/databases/{db}/query" for db in self.databases.values()}:
                raise ReadFailure("request_denied")
            headers["Content-Type"] = "application/json"
            body = json.dumps({"page_size": 2, "filter": {"or": filters}}).encode()
        # HTTPSConnection はリダイレクト・環境のプロキシ・自動再試行を使わない。
        connection = HTTPSConnection(_HOSTS[service], timeout=10)
        try:
            connection.request("POST" if body else "GET", path, body=body, headers=headers)
            response = connection.getresponse()
            if response.status != 200:
                raise ReadFailure(f"http_{response.status}")
            raw = response.read(_MAX_BYTES + 1)
            if len(raw) > _MAX_BYTES:
                raise ReadFailure("response_too_large")
            return json.loads(raw, object_pairs_hook=_unique)
        except (HTTPException, OSError, ValueError, RecursionError):
            raise ReadFailure("unverified") from None
        finally:
            connection.close()

    def google_event(self, gid: str):
        if not re.fullmatch(GOOGLE_ID, gid):
            raise ReadFailure("request_denied")
        return self._request("google", self.google_base + gid)

    def google_evidence(self, sid: str, url: str, options: dict):
        # Worker の fetch 引数から任意の宛先・ヘッダー・本文を引き継がない。
        base = f"https://{_HOSTS['google']}{self.google_base}{sid}"
        suffix = url.removeprefix(base)
        if (not re.fullmatch(GOOGLE_ID, sid) or not url.startswith(base) or options.get("method") != "GET"
                or options.get("body") is not None or (suffix and not re.fullmatch(
                    r"/instances\?showDeleted=true&maxResults=250(?:&pageToken=[a-zA-Z0-9._~%+-]+)?", suffix))):
            raise ReadFailure("request_denied")
        return self._request("google", self.google_base + sid + suffix)

    def discord_list(self):
        return self._request("discord", self.events + "?with_user_count=false")

    def discord_detail(self, did: str):
        if not re.fullmatch(SNOWFLAKE, did):
            raise ReadFailure("request_denied")
        return self._request("discord", f"{self.events}/{did}")

    def history(self, kind: str, before: str):
        if before and not re.fullmatch(SNOWFLAKE, before):
            raise ReadFailure("request_denied")
        path = f"/api/v10/channels/{self.channels[kind]}/messages?limit={HISTORY_SIZE}"
        return self._request("discord", path + (f"&before={before}" if before else ""))

    def page(self, page_id: str):
        if not re.fullmatch(r"[0-9a-fA-F]{32}", page_id.replace("-", "")):
            raise ReadFailure("request_denied")
        return self._request("notion", f"/v1/pages/{page_id}")

    def related(self, kind: str, gid: str, did: str):
        filters = [{"property": prop, "rich_text": {"equals": value}}
                   for prop, value in (("GoogleイベントID", gid), ("メッセージID", gid), ("メッセージID", did))]
        return self._request("notion", f"/v1/databases/{self.databases[kind]}/query", filters=filters)
