"""Google と Notion のループバック HTTP fixture で履歴取り込み CLI を検証する。"""

import json
import os
import subprocess
import sys
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPSHandler, Request, urlopen

import pytest

from tools.backfill_event_history import main


_ROOT = Path(__file__).resolve().parents[1]
_DATABASE = "1" * 32
_SOURCE = "2" * 32
_ACTIVE = "3" * 32
_TRASHED = "4" * 32
_CREATED = "5" * 32
_TRASH_ONLY = "6" * 32
_ENV = {
    "GOOGLE_API_BEARER_TOKEN": "fixture-google-token",
    "GOOGLE_CALENDAR_ID": "fixture-calendar",
    "NOTION_TOKEN": "fixture-notion-token",
    "NOTION_EVENT_INTERNAL_ID": _DATABASE,
}


def _notion_page(page_id, title, start, *, trashed=False, properties=None):
    return {
        "object": "page",
        "id": page_id,
        "parent": {"type": "data_source_id", "data_source_id": _SOURCE, "database_id": _DATABASE},
        "properties": properties if properties is not None else {
            "イベント名": {"title": [{"plain_text": title}]},
            "日時": {"date": {"start": start}},
            "GoogleイベントID": {"rich_text": [{"plain_text": "old-" + page_id}]},
        },
        "last_edited_time": "2025-11-30T00:00:00Z",
        "in_trash": trashed,
        "is_archived": False,
    }


def _event(event_id, title, day, hour):
    return {
        "id": event_id, "summary": title,
        "start": {"dateTime": f"2025-11-{day:02}T{hour:02}:00:00+09:00"},
        "end": {"dateTime": f"2025-11-{day:02}T{hour + 1:02}:00:00+09:00"},
    }


def _plain_properties(properties):
    for prop in properties.values():
        for kind in ("title", "rich_text"):
            for part in prop.get(kind, []):
                part["plain_text"] = part["text"]["content"]
    return properties


class _Apis:
    def __init__(self):
        self.pages = {
            _ACTIVE: _notion_page(_ACTIVE, "既存の会", "2025-11-10T21:00:00+09:00"),
            _TRASHED: _notion_page(_TRASHED, "アーカイブされた会", "2025-11-11T15:00:00+09:00", trashed=True),
            _TRASH_ONLY: _notion_page(_TRASH_ONLY, "Notion だけにある会", "2025-11-13T15:00:00+09:00", trashed=True),
        }
        self.writes = []

    def google(self, method, path, query, headers):
        assert method == "GET" and path == "/calendar/v3/calendars/fixture-calendar/events"
        assert headers["Authorization"] == "Bearer fixture-google-token"
        token = query.pop("pageToken", None)
        assert query == {
            "maxResults": ["2500"], "singleEvents": ["true"], "showDeleted": ["true"],
            "timeMin": ["2025-10-31T15:00:00Z"], "timeMax": ["2025-11-30T15:00:00Z"],
        }
        if token is None:
            return {
                "items": [_event("active-google", "既存の会", 10, 7), _event("late-google", "追加する会", 12, 18)],
                "nextPageToken": "local-next",
            }
        assert token == ["local-next"]
        return {"items": [
            _event("archived-google", "アーカイブされた会", 11, 8), _event("early-google", "追加する会", 12, 9),
        ]}

    def notion(self, method, path, payload, headers):
        assert headers["Authorization"] == "Bearer fixture-notion-token"
        if (method, path) == ("GET", f"/v1/databases/{_DATABASE}"):
            return {"object": "database", "id": _DATABASE, "data_sources": [{"id": _SOURCE}]}
        if (method, path) == ("POST", f"/v1/data_sources/{_SOURCE}/query"):
            title = payload.get("filter", {}).get("title", {}).get("contains", "")
            results = [page for page in self.pages.values() if not page["in_trash"]
                       and title in page["properties"]["イベント名"]["title"][0]["plain_text"]]
            return {"results": results, "has_more": False}
        if (method, path) == ("POST", "/v1/search"):
            assert payload["filter"]["in_trash"] is True
            return {"results": [page for page in self.pages.values() if page["in_trash"]], "has_more": False}
        if (method, path) == ("POST", "/v1/pages"):
            assert headers["Notion-Version"] == "2022-06-28"
            assert payload["parent"] == {"database_id": _DATABASE}
            assert _CREATED not in self.pages
            self.writes.append((method, path))
            self.pages[_CREATED] = _notion_page(_CREATED, "", "", properties=_plain_properties(payload["properties"]))
            return self.pages[_CREATED]
        assert path.startswith("/v1/pages/")
        page_id = path.rsplit("/", 1)[1]
        page = self.pages[page_id]
        if method == "PATCH":
            assert page_id == _CREATED
            assert set(payload["properties"]) == {"ページID"}
            self.writes.append((method, path))
            page["properties"].update(_plain_properties(payload["properties"]))
        else:
            assert method == "GET"
        return page


def _run_cli(*extra, expected_status=0):
    stdout = StringIO()
    argv = ["backfill_event_history", "--start-date", "2025-11-01", "--end-date", "2025-12-01", *extra]
    with patch.object(sys, "argv", argv), redirect_stdout(stdout):
        status = main()
    payload = json.loads(stdout.getvalue())
    assert status == expected_status, payload
    return payload


def _local_scenario():
    apis = _Apis()
    reject_writeback = False

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self._respond()

        do_POST = do_PATCH = do_GET

        def _respond(self):
            path = urlsplit(self.path)
            origin = self.headers["X-Fixture-Origin"]
            if origin == "www.googleapis.com":
                result = apis.google(self.command, path.path, parse_qs(path.query), self.headers)
            else:
                assert origin == "api.notion.com"
                size = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(size)) if size else {}
                if path.path == f"/v1/data_sources/{_SOURCE}/query" and "filter" not in payload:
                    assert {"GoogleイベントID", "ページID"} <= set(parse_qs(path.query)["filter_properties"])
                if (reject_writeback and self.command == "PATCH" and path.path == f"/v1/pages/{_CREATED}"
                        and set(payload.get("properties", {})) == {"ページID"}):
                    self.send_error(429)
                    return
                result = apis.notion(self.command, path.path, payload, self.headers)
            body = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        def open_on_loopback(_handler, original):
            parts = urlsplit(original.full_url)
            headers = dict(original.header_items())
            headers["X-Fixture-Origin"] = parts.netloc
            target = f"http://127.0.0.1:{server.server_port}{parts.path}"
            if parts.query:
                target += "?" + parts.query
            request = Request(target, data=original.data, headers=headers, method=original.get_method())
            return urlopen(request, timeout=5)

        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # 外部への HTTPS は常に fixture のループバック接続に差し替える。
            with patch.object(HTTPSHandler, "https_open", open_on_loopback), patch.dict(os.environ, _ENV, clear=True):
                preview = _run_cli()
                assert preview["counts"] == {"create": 1, "existing": 1, "archived": 1}
                assert {row["google_event_id"] for row in preview["items"]} == {
                    "active-google", "archived-google", "early-google",
                }
                assert apis.writes == []
                assert _run_cli("--apply-digest", preview["apply_digest"]) == {"ok": True, "created": 1}
                assert apis.writes == [("POST", "/v1/pages"), ("PATCH", f"/v1/pages/{_CREATED}")]
                assert apis.pages[_TRASHED]["in_trash"]
                assert apis.pages[_TRASH_ONLY]["in_trash"]
                created = apis.pages[_CREATED]["properties"]
                assert created["日時"]["date"]["start"] == "2025-11-12T09:00:00+09:00"
                assert created["GoogleイベントID"]["rich_text"][0]["plain_text"] == "early-google"

                after = _run_cli()
                assert after["counts"] == {"existing": 2, "archived": 1}
                apis.writes.clear()
                assert _run_cli("--apply-digest", after["apply_digest"]) == {"ok": True, "created": 0}
                assert apis.writes == []

                # ページ作成だけが成功した場合、プレビューし直して同じページの空欄だけを直す。
                del apis.pages[_CREATED]
                reject_writeback = True
                preview = _run_cli()
                failed = _run_cli("--apply-digest", preview["apply_digest"], expected_status=1)
                assert not failed["ok"] and failed["created"] == 0
                assert apis.writes == [("POST", "/v1/pages")]
                reject_writeback = False
                retry = _run_cli()
                assert retry["counts"] == {"existing": 1, "repair": 1, "archived": 1}
                assert retry["apply_digest"] != preview["apply_digest"]
                stale = _run_cli("--apply-digest", preview["apply_digest"], expected_status=1)
                assert stale["error"] == "history_plan_changed"
                assert len(apis.writes) == 1
                assert _run_cli("--apply-digest", retry["apply_digest"])["repaired"] == 1
                assert apis.writes[1:] == [("PATCH", f"/v1/pages/{_CREATED}")]
                assert apis.pages[_CREATED]["properties"]["ページID"]["rich_text"][0]["plain_text"] == _CREATED
                assert _run_cli()["counts"] == {"existing": 2, "archived": 1}
                assert apis.pages[_TRASHED]["in_trash"] and apis.pages[_TRASH_ONLY]["in_trash"]
        finally:
            server.shutdown()
            thread.join()


def test_history_cli_e2e():
    # Workers の fetch 登録を他の pytest モジュールから分離する。
    result = subprocess.run(
        [sys.executable, "-c", "import runpy; runpy.run_path('tests/test_history_cli_e2e.py', run_name='__main__')"],
        cwd=_ROOT, env={"PATH": os.defpath}, text=True, capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_history_cli_rejects_obsolete_restore_option(capsys):
    argv = [
        "backfill_event_history", "--start-date", "2025-11-01", "--end-date", "2025-12-01",
        "--restore-page-id", _TRASHED,
    ]
    with patch.object(sys, "argv", argv), pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert "--restore-page-id" in capsys.readouterr().err


if __name__ == "__main__":
    _local_scenario()
