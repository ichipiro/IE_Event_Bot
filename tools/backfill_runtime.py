"""単発の履歴取り込みから既存 Workers の Notion ヘルパーを呼ぶ。"""

import asyncio
import sys
from dataclasses import dataclass
from email.message import Message
from http.client import HTTPException
from pathlib import Path
from types import ModuleType
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


_TIMEOUT_SECONDS = 10
_ALLOWED_METHODS = {
    "www.googleapis.com": {"GET"},
    "api.notion.com": {"GET", "POST", "PATCH"},
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass
class _Response:
    status: int
    headers: Message
    body: bytes

    async def text(self) -> str:
        return self.body.decode("utf-8")


def _request(url: str, method: str, headers: dict[str, str], body: str | None) -> _Response:
    parts = urlsplit(url)
    if parts.scheme != "https" or method not in _ALLOWED_METHODS.get(parts.netloc, set()):
        raise ValueError("history_request_denied")

    request = Request(url, data=body.encode("utf-8") if body is not None else None,
                      headers=headers, method=method)
    opener = build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=_TIMEOUT_SECONDS) as response:
            return _Response(response.status, response.headers, response.read())
    except HTTPError as error:
        with error:
            return _Response(error.code, error.headers, b"")
    except (HTTPException, ValueError, OSError):
        raise OSError("history_request_failed") from None


async def fetch(url: str, options: dict | None = None, *, method: str | None = None,
                headers: dict[str, str] | None = None, body: str | None = None,
                redirect: str | None = None) -> _Response:
    """既存ヘルパーが使う呼び出し形式に合わせる。転送先への再送は常に拒否する。"""
    options = options or {}
    return await asyncio.to_thread(
        _request, url, method or options.get("method") or "GET", headers or options.get("headers") or {},
        body if body is not None else options.get("body"),
    )


def install_worker_fetch() -> None:
    """コマンドのプロセス内でのみ Workers の fetch を利用可能にする。"""
    source_path = Path(__file__).resolve().parents[1] / "workers" / "src"
    if str(source_path) not in sys.path:
        sys.path.insert(0, str(source_path))
    runtime = ModuleType("workers")
    setattr(runtime, "fetch", fetch)
    sys.modules["workers"] = runtime
