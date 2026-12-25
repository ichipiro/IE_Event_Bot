"""旧台帳の診断を、Wrangler と HTTPS の境界で外部通信を遮断して検証する。"""

import json
import shutil
import subprocess
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from google_event_content import google_content_hash
from tools import diagnose_legacy_meetings as cli
from tools import legacy_meeting_reader as reader


_ENV = SimpleNamespace(
    GOOGLE_CALENDAR_ID="fixture@example.test", DISCORD_GUILD_ID="101", DISCORD_APPLICATION_ID="102",
    EVENT_CREATE_CHANNEL_ID="103", REGULAR_MEETING_CHANNEL_ID="104",
    NOTION_EVENT_INTERNAL_ID="1" * 32, NOTION_EVENT_ID="2" * 32,
)
_LIVE = ["--read-kv", "--google", "--discord", "--notion"]
_GOOGLE = "/calendar/v3/calendars/fixture%40example.test/events/"
_INSTANCES = _GOOGLE + "series-b/instances?showDeleted=true&maxResults=250"
_DISCORD = "/api/v10/guilds/101/scheduled-events"
_LIST = _DISCORD + "?with_user_count=false"
_DETAIL = _DISCORD + "/77112233"
_NORMAL = "/api/v10/channels/103/messages?limit=100"
_DEDICATED = "/api/v10/channels/104/messages?limit=100"
_INSIDE = "/v1/pages/" + "3" * 32
_OUTSIDE = "/v1/pages/" + "4" * 32
_QUERY = "/v1/databases/" + "2" * 32 + "/query"
_KEYS = ("sync:google_recurring", "map:gcal_discord", "map:gcal_notion", "discord:snapshot",
         "sync:google_apply_queue", "sync:discord_notion_queue")


def _event(gid, sid, day):
    start = {"dateTime": day + "T01:00:00Z"}
    return {"id": gid, "recurringEventId": sid, "iCalUID": sid + "@example.test", "summary": "架空の非公開件名",
            "status": "confirmed", "originalStartTime": start, "start": start, "end": {"dateTime": day + "T02:00:00Z"}}


def _page(page, database):
    return {"object": "page", "id": page, "parent": {"database_id": database}, "archived": False, "in_trash": False,
            "public_url": None, "properties": {
                "GoogleイベントID": {"rich_text": [{"plain_text": "selected-a"}]},
                "メッセージID": {"rich_text": [{"plain_text": "77112233"}]},
                "日時": {"date": {"start": "2099-01-01T10:00:00+09:00", "end": "2099-01-01T11:00:00+09:00"}},
            }}


def _message(channel, number):
    return {"id": str(number), "channel_id": channel, "author": {"id": "102", "bot": True}, "type": 0,
            "content": "<@&888>\n📢 新しいイベントが作成されました\n参加者は✅リアクションで参加表明してください\n"
                       "\nイベント名: 架空の非公開件名\nhttps://discord.com/events/101/77112233"}


@pytest.fixture
def api(monkeypatch):
    event = _event("selected-a", "series-a", "2099-01-01")
    first = _event("old-1", "series-b", "2020-01-01")
    last = _event("old-2", "series-b", "2020-01-08")
    parent = {**first, "id": "series-b", "recurrence": ["RRULE:FREQ=WEEKLY;COUNT=2"]}
    del parent["recurringEventId"], parent["originalStartTime"]
    entry = {"selected_id": event["id"], "ical_uid": event["iCalUID"], "content_hash": google_content_hash(event),
             "schedule": {"start": event["start"], "end": event["end"]}, "advance_at": "2099-01-02T01:00:00Z"}
    series = {"series-a": entry, "series-b": {"ical_uid": first["iCalUID"], "selected_id": "", "content_hash": "",
              "schedule": None, "advance_at": "2099-01-01T15:00:00Z"},
              "series-c": {**entry, "selected_id": "selected-c", "ical_uid": "series-c@example.test"}}
    snapshot = {"55": json.dumps({"id": "55", "_creation_notice": {"channel_id": "104", "message_id": "66"}})}
    kv = {"sync:google_recurring": {"version": 1, "calendar_id": _ENV.GOOGLE_CALENDAR_ID, "series": series},
          "map:gcal_discord": {"selected-a": "77112233", "selected-c": "55", "old-2": "77"},
          "map:gcal_notion": {"internal": {"selected-a": "3" * 32, "selected-c": "5" * 32},
                              "external": {"selected-a": "4" * 32}},
          "discord:snapshot": snapshot, "sync:google_apply_queue": [], "sync:discord_notion_queue": []}
    detail = {"id": "77112233", "guild_id": "101", "name": event["summary"], "status": 1,
              "scheduled_start_time": event["start"]["dateTime"], "scheduled_end_time": event["end"]["dateTime"],
              "entity_metadata": {"location": "Google Calendar"}}
    inside, outside = _page("3" * 32, "1" * 32), _page("4" * 32, "2" * 32)
    routes = {
        _GOOGLE + "selected-a": event, _GOOGLE + "series-b": parent,
        _INSTANCES: {"items": [first], "nextPageToken": "page&2"}, _INSTANCES + "&pageToken=page%262": {"items": [last]},
        _LIST: [{"id": "55", "guild_id": "101", "status": 1}], _DETAIL: detail,
        _NORMAL: [_message("103", 1000)], _DEDICATED: [], _INSIDE: inside, _OUTSIDE: outside,
        "/v1/databases/" + "1" * 32 + "/query": {"results": [inside], "has_more": False},
        _QUERY: {"results": [outside], "has_more": False},
    }
    mock = SimpleNamespace(kv=kv, series=series, routes=routes, status={}, calls=[], runs=[], change=False)
    for service in ("GOOGLE", "DISCORD", "NOTION"):
        monkeypatch.setenv("IE_DIAG_" + service + "_TOKEN", "synthetic-" + service)
    monkeypatch.setenv("CLOUDFLARE_API_BASE_URL", "https://unapproved.invalid")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "synthetic-CLOUDFLARE")
    monkeypatch.setenv("NODE_OPTIONS", "--allow-fs-write=* --require=private-detail")
    monkeypatch.setattr(reader, "load_scope", lambda: _ENV)

    def run(command, **kwargs):
        mock.runs.append((command, kwargs))
        key = command[4]
        value = kv[key]
        if mock.change and len(mock.runs) > len(_KEYS) and key == "discord:snapshot":
            value = {}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(value).encode())

    class Connection:
        def __init__(self, host, *, timeout):
            self.host = host

        def request(self, method, path, body=None, headers=None):
            mock.calls.append((self.host, method, path, json.loads(body) if body else None, headers))
            self.path = path

        def getresponse(self):
            value = routes[self.path]
            if isinstance(value, Exception):
                raise value
            data = json.dumps(value).encode()
            return SimpleNamespace(status=mock.status.get(self.path, 200), read=lambda size: data[:size])

        def close(self):
            pass

    monkeypatch.setattr(reader.subprocess, "run", run)
    monkeypatch.setattr(reader, "HTTPSConnection", Connection)
    return mock


def _report(capsys, args=_LIVE, *, code=0):
    assert cli.main(args) == code
    output = capsys.readouterr()
    assert not output.err
    for private in ("synthetic-", "example.test", "非公開件名", "series-", "selected-", "old-", "77112233", "page&2",
                    "discord.com", "private-detail", "3" * 32, "4" * 32, "2099-", "2020-"):
        assert private not in output.out
    return json.loads(output.out)


def test_read_only_boundaries_and_independent_findings(api, capsys):
    before = deepcopy(api.kv)
    result = _report(capsys)
    assert result["decision"] == "manual_review_required"
    a, b = result["A"], result["B"]
    assert a["google"] == a["projection"] == "match"
    assert a["discord_list"] == "not_listed" and a["discord_detail"] == "scheduled"
    assert a["creation"]["normal"]["candidates"] == 1
    assert a["creation"]["dedicated"]["scan"] == "empty_or_denied"
    assert a["notion"]["internal"]["page"] == a["notion"]["external"]["query"] == "match"
    assert a["notion"]["external"]["public_url"] == "not_reported"
    assert b["google"] == "evidence_matched" and b["occurrences"] == 2 and b["discord_links"] == "not_listed"
    assert b["parent_status"] == "confirmed" and b["pages_read"] == 2
    assert api.kv == before
    assert sorted(cmd[4] for cmd, _ in api.runs) == sorted(_KEYS * 2)
    for cmd, options in api.runs:
        assert str(cmd[0]).endswith("/node_modules/.bin/wrangler")
        assert cmd[1:4] == ["kv", "key", "get"] and "--remote" in cmd and "--preview" not in cmd
        assert cmd[cmd.index("--binding") + 1] == "STATE_KV" and cmd[cmd.index("--env-file") + 1] == "/dev/null"
        assert str(cmd[cmd.index("--config") + 1]).endswith("workers/wrangler.jsonc")
        assert options["stdin"] == options["stderr"] == subprocess.DEVNULL and options["stdout"] == subprocess.PIPE
        env = options["env"]
        assert env["WRANGLER_WRITE_LOGS"] == env["WRANGLER_SEND_METRICS"] == "false"
        assert env["WRANGLER_TOKEN_URL"] == "disabled:" and env["WRANGLER_AUTH_DOMAIN"] == "invalid domain"
        assert env["CI"] == "true" and "--temporary" not in cmd
        assert env["NODE_OPTIONS"].split() == [
            "--permission", "--allow-fs-read=*", "--allow-child-process", "--allow-worker",
        ]
        assert env["TMPDIR"] == "/dev/null" and env["WRANGLER_HIDE_BANNER"] == "true"
        assert "synthetic-" not in str(options) and "unapproved" not in str(options)
    assert sorted(call[2] for call in api.calls) == sorted(api.routes)
    for host, method, path, payload, headers in api.calls:
        if path.startswith(_GOOGLE):
            assert host == "www.googleapis.com" and headers["Authorization"] == "Bearer synthetic-GOOGLE"
        elif path.startswith("/api/v10/"):
            assert host == "discord.com" and headers["Authorization"] == "Bot synthetic-DISCORD"
            assert headers["User-Agent"].startswith("DiscordBot (")
        else:
            assert host == "api.notion.com" and headers["Authorization"] == "Bearer synthetic-NOTION"
        if path.endswith("/query"):
            assert method == "POST" and headers["Notion-Version"] == "2022-06-28"
            assert payload == {"page_size": 2, "filter": {"or": [
                {"property": column, "rich_text": {"equals": value}}
                for column, value in [("GoogleイベントID", "selected-a"), ("メッセージID", "selected-a"), ("メッセージID", "77112233")]
            ]}}
        else:
            assert method == "GET" and payload is None


@pytest.mark.parametrize("args", [[], ["--discord"], ["--read-kv", "--apply"], ["--read-kv", "private-detail"]])
def test_no_implicit_live_mode_or_argument_echo(api, capsys, args):
    assert cli.main(args) == 2
    assert "private-detail" not in str(capsys.readouterr()) and not api.calls and not api.runs


def test_kv_only_does_not_contact_services_even_when_authenticated(api, capsys):
    result = _report(capsys, ["--read-kv"])
    assert not api.calls and len(api.runs) == len(_KEYS) * 2
    assert result["A"]["google"] == result["A"]["discord_list"] == result["B"]["google"] == "not_requested"
    assert result["A"]["notion"]["external"]["query"] == "not_requested"
    assert result["decision"] == "manual_review_required"


def test_no_auth_or_unrequested_services_never_use_runtime_credentials(api, monkeypatch, capsys):
    monkeypatch.delenv("IE_DIAG_GOOGLE_TOKEN")
    monkeypatch.setenv("GOOGLE_API_BEARER_TOKEN", "private-detail")
    result = _report(capsys, ["--read-kv", "--google"])
    assert result["A"]["google"] == result["B"]["google"] == "auth_missing"
    assert result["A"]["discord_detail"] == "not_requested" and not api.calls


@pytest.mark.parametrize("problem", [
    "wrong_calendar", "second_b", "second_gap", "no_extra", "pending", "bad_schedule", "new_format",
    "duplicate_discord", "duplicate_page", "unsafe_gid", "unsafe_did", "unsafe_page",
    "extra_snapshot", "new_snapshot", "external_c", "no_internal_c",
])
def test_ambiguous_or_unsafe_scope_stops_before_service_reads(api, capsys, problem):
    if problem == "wrong_calendar":
        api.kv[_KEYS[0]]["calendar_id"] = "other"
    elif problem == "second_b":
        api.series["extra"] = {**api.series["series-b"], "ical_uid": "second"}
    elif problem == "second_gap":
        api.kv["discord:snapshot"].clear()
    elif problem == "no_extra":
        api.kv["map:gcal_notion"]["external"].clear()
    elif problem == "pending":
        api.kv["sync:google_apply_queue"].append({})
    elif problem == "bad_schedule":
        api.series["series-b"]["schedule"] = {}
    elif problem == "new_format":
        api.series["series-a"]["projection"] = [True, True, 0]
    elif problem == "duplicate_discord":
        api.kv["map:gcal_discord"]["other"] = "77112233"
    elif problem == "duplicate_page":
        api.kv["map:gcal_notion"]["external"]["other"] = "44444444-4444-4444-4444-444444444444"
    elif problem == "extra_snapshot":
        api.kv["discord:snapshot"]["77"] = json.dumps({"id": "77"})
    elif problem == "new_snapshot":
        data = json.loads(api.kv["discord:snapshot"]["55"])
        data["_selected_occurrence"] = ["a" * 64, "series-c", "selected-c"]
        api.kv["discord:snapshot"]["55"] = json.dumps(data)
    elif problem == "external_c":
        api.kv["map:gcal_notion"]["external"]["selected-c"] = "6" * 32
    elif problem == "no_internal_c":
        del api.kv["map:gcal_notion"]["internal"]["selected-c"]
    elif problem == "unsafe_gid":
        api.series[".."] = api.series.pop("series-b")
    elif problem == "unsafe_did":
        api.kv["map:gcal_discord"]["selected-a"] = "../members"
    else:
        api.kv["map:gcal_notion"]["external"]["selected-a"] = "../users/me"
    assert _report(capsys, code=1) == {"error": "legacy_scope_mismatch"}
    assert not api.calls


def test_changed_ledger_discards_report(api, capsys):
    api.change = True
    assert _report(capsys, code=1) == {"error": "ledger_changed"}
    assert api.calls


def test_wrangler_node_thread_starts_without_file_write_permission():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Wrangler のスレッド権限の検証には Node.js が必要")

    # Wrangler は実行せず、診断が設定した Node オプションだけを使う。
    with patch.object(reader.subprocess, "run", return_value=SimpleNamespace(stdout=b"{}")) as run:
        reader.read_ledger()
    options = run.call_args.kwargs["env"]["NODE_OPTIONS"]
    script = """
        const { Worker } = require("node:worker_threads");
        console.log(process.permission.has("fs.write"));
        new Worker('console.log(process.permission.has("fs.write"))', { eval: true });
    """
    result = subprocess.run(
        [node, "--no-warnings", "-e", script], env={"NODE_OPTIONS": options},
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=10, check=True,
    )
    assert result.stdout.splitlines() == [b"false", b"false"]


def test_wrangler_failure_is_not_an_empty_ledger_or_raw_error(api, capsys, monkeypatch):
    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired("private-detail", 3, output=b"private-detail")

    monkeypatch.setattr(reader.subprocess, "run", fail)
    assert _report(capsys, code=1) == {"error": "ledger_unavailable"} and not api.calls


@pytest.mark.parametrize("status", [301, 401, 403, 404, 410, 429, 503])
def test_read_failures_do_not_imply_absence_or_ending(api, capsys, status):
    for path in (_DETAIL, _LIST, _GOOGLE + "series-b", _NORMAL, _OUTSIDE):
        api.status[path] = status
        api.routes[path] = {"error": "private-detail"}
    result = _report(capsys)
    a, b = result["A"], result["B"]
    assert a["discord_detail"] == a["discord_list"] == a["creation"]["normal"]["scan"] == f"http_{status}"
    assert a["notion"]["external"]["page"] == b["google"] == f"http_{status}"
    assert b["discord_links"] == "unverified" and "occurrences" not in b
    assert not any("instances" in path for _, _, path, *_ in api.calls)
    assert all(path in api.routes for _, _, path, *_ in api.calls)


@pytest.mark.parametrize("problem", [
    "cancelled", "moved", "title", "uid", "count", "loop", "limit", "page_error", "selected",
])
def test_series_end_requires_complete_worker_evidence(api, capsys, problem):
    page = api.routes[_INSTANCES + "&pageToken=page%262"]
    item = page["items"][0]
    if problem == "cancelled":
        item["status"] = "cancelled"
    elif problem == "moved":
        item["end"] = {"dateTime": "2199-01-01T02:00:00Z"}
    elif problem == "title":
        api.routes[_GOOGLE + "series-b"]["summary"] = "旧定例会"
    elif problem == "uid":
        item["iCalUID"] = "other"
    elif problem == "count":
        api.routes[_GOOGLE + "series-b"]["recurrence"] = ["RRULE:FREQ=WEEKLY;COUNT=3"]
    elif problem == "loop":
        page["nextPageToken"] = "page&2"
    elif problem == "limit":
        page["nextPageToken"] = "3"
        for n in (3, 4):
            api.routes[_INSTANCES + f"&pageToken={n}"] = {"items": [], "nextPageToken": str(n + 1)}
    elif problem == "page_error":
        api.status[_INSTANCES + "&pageToken=page%262"] = 503
    else:
        item["id"] = "selected-a"
    result = _report(capsys)
    assert result["A"]["google"] == "match"
    assert result["B"]["google"] in ("parent_unconfirmed", "instances_unconfirmed", "http_503", "selection_conflict")
    assert result["B"]["discord_links"] == "unverified"
    assert sum("instances?" in call[2] for call in api.calls) <= 4
    if problem == "cancelled":
        assert result["B"]["cancelled_seen"] is True
    if problem == "moved":
        assert result["B"]["not_ended_seen"] is True
    if problem == "page_error":
        assert result["B"]["pages_read"] == 1 and "occurrences" not in result["B"]


@pytest.mark.parametrize("status", ["cancelled", "private-detail"])
def test_unconfirmed_parent_exposes_only_recognized_statuses(api, capsys, status):
    api.routes[_GOOGLE + "series-b"]["status"] = status
    b = _report(capsys)["B"]
    assert b["google"] == "parent_unconfirmed" and b["pages_read"] == 0
    assert b["parent_status"] == ("cancelled" if status == "cancelled" else "unverified")


def test_other_series_cannot_supply_parent_status_or_observations(api, capsys):
    api.routes[_GOOGLE + "series-b"].update(id="other", status="cancelled")
    b = _report(capsys)["B"]
    assert b["parent_status"] == "unverified" and b["pages_read"] == 0
    api.routes[_GOOGLE + "series-b"].update(id="series-b", status="confirmed")
    api.routes[_INSTANCES]["items"][0].update(iCalUID="other", status="cancelled")
    b = _report(capsys)["B"]
    assert b["google"] == "instances_unconfirmed" and "cancelled_seen" not in b


@pytest.mark.parametrize("linked", ["series-b", "old-1", "old-2"])
def test_both_parent_and_occurrences_checked_against_discord(api, capsys, linked):
    api.kv["map:gcal_discord"][linked] = "88"
    api.routes[_LIST].append({"id": "88", "guild_id": "101", "status": 1})
    result = _report(capsys)
    assert result["B"]["discord_links"] == "listed" and result["decision"] == "manual_review_required"


def test_discord_list_conflict_is_distinct_from_google_projection(api, capsys):
    api.routes[_LIST].append({**api.routes[_DETAIL], "name": "other"})
    a = _report(capsys)["A"]
    assert a["discord_list"] == "listed" and a["discord_comparison"] == "mismatch" and a["projection"] == "match"


def test_untrusted_responses_do_not_confirm_matches(api, capsys):
    api.routes[_DETAIL]["guild_id"] = "other"
    api.routes[_LIST] *= 2
    api.routes[_GOOGLE + "selected-a"]["recurringEventId"] = "other"
    api.routes[_INSIDE] = OSError("private-detail")
    result = _report(capsys)
    a = result["A"]
    assert a["google"] == "mismatch" and a["projection"] == "unverified"
    assert a["discord_list"] == a["discord_detail"] == result["B"]["discord_links"] == "unverified"
    assert a["notion"]["internal"]["page"] == "unverified"


def test_original_candidates_exclude_replies_reschedules_and_other_authors(api, capsys):
    original = _message("104", 50)
    api.routes[_DEDICATED] = [
        {**original, "id": "55", "author": {"id": "202", "bot": True}},
        {**original, "id": "54", "type": 19}, {**original, "id": "53", "webhook_id": "2"},
        {**original, "id": "52", "content": original["content"].replace("新しいイベントが作成", "イベントの日程が変更")},
        {**original, "id": "51", "content": original["content"] + "0"}, original, _message("104", 49),
    ]
    assert _report(capsys)["A"]["creation"]["dedicated"] == {"scan": "read", "candidates": 2}


def test_bounded_history_and_unavailable_content_are_not_negative_proof(api, capsys):
    for i in range(4):
        key = _NORMAL if not i else _NORMAL + f"&before={1000 - i * 100}"
        api.routes[key] = [{**_message("103", n), "content": "other"} for n in range(999 - i * 100, 899 - i * 100, -1)]
    api.routes[_DEDICATED] = [{**_message("104", 1000), "content": ""}]
    messages = _report(capsys)["A"]["creation"]
    assert messages["normal"]["scan"] == "limited" and messages["dedicated"]["scan"] == "content_unavailable"
    assert sum(call[2].startswith(_NORMAL) for call in api.calls) == 4


@pytest.mark.parametrize("problem", ["id", "parent", "date", "link", "archived", "duplicate", "partial"])
def test_notion_page_and_db_query_must_each_match(api, capsys, problem):
    page = api.routes[_OUTSIDE]
    if problem == "id":
        page["id"] = "a" * 32
    elif problem == "parent":
        page["parent"]["database_id"] = "a" * 32
    elif problem == "date":
        page["properties"]["日時"]["date"]["end"] = None
    elif problem == "link":
        page["properties"]["メッセージID"]["rich_text"].append({"plain_text": "other"})
    elif problem == "archived":
        page["in_trash"] = True
    elif problem == "duplicate":
        api.routes[_QUERY]["results"].append({**page, "id": "a" * 32})
    else:
        api.routes[_QUERY]["has_more"] = True
    external = _report(capsys)["A"]["notion"]["external"]
    if problem in ("duplicate", "partial"):
        assert external["page"] == "match" and external["query"] == "ambiguous"
    else:
        assert external["page"] == external["query"] == ("archived" if problem == "archived" else "mismatch")


def test_foreign_archived_page_cannot_describe_mapped_page(api, capsys):
    api.routes[_OUTSIDE].update(id="5" * 32, archived=True)
    external = _report(capsys)["A"]["notion"]["external"]
    assert external["page"] == external["query"] == "mismatch"


def test_public_url_is_only_a_signal_and_never_printed(api, capsys):
    api.routes[_OUTSIDE]["public_url"] = "https://example.test/private-detail"
    result = _report(capsys, ["--read-kv", "--notion"])
    assert result["A"]["notion"]["external"]["public_url"] == "present"
    assert result["decision"] == "manual_review_required"
    assert len(api.calls) == 4 and all(host == "api.notion.com" for host, *_ in api.calls)


@pytest.mark.parametrize("field", ["scheduled_start_time", "scheduled_end_time", "name", "entity_metadata"])
def test_matching_incomplete_discord_responses_are_not_a_comparison(api, capsys, field):
    del api.routes[_DETAIL][field]
    api.routes[_LIST].append(api.routes[_DETAIL])
    a = _report(capsys)["A"]
    assert a["discord_comparison"] == a["projection"] == "unverified"


@pytest.mark.parametrize("valid", [True, False])
def test_cancelled_selection_requires_identity(api, capsys, valid):
    event = api.routes[_GOOGLE + "selected-a"]
    event["status"] = "cancelled"
    if not valid:
        del event["recurringEventId"], event["iCalUID"]
    a = _report(capsys)["A"]
    assert a["google"] == ("cancelled" if valid else "unverified") and a["projection"] == "unverified"


@pytest.mark.parametrize(("url", "options"), [
    ("https://unapproved.invalid/path", {"method": "GET"}),
    ("https://www.googleapis.com" + _GOOGLE + "series-b", {"method": "PATCH"}),
    ("https://www.googleapis.com" + _GOOGLE + "series-b", {"method": "GET", "body": "data"}),
    ("https://www.googleapis.com" + _GOOGLE + "series-b/../other", {"method": "GET"}),
    ("https://www.googleapis.com" + _INSTANCES + "&timeMin=now", {"method": "GET"}),
])
def test_worker_fetch_is_not_a_general_http_adapter(api, url, options):
    client = reader.Reader(_ENV, {"google", "discord", "notion"})
    with pytest.raises(reader.ReadFailure, match="request_denied"):
        client.google_evidence("series-b", url, options)
    assert not api.calls


@pytest.mark.parametrize(("service", "path"), [("notion", _INSIDE), ("notion", "/v1/databases/other/query"),
                                              ("discord", _NORMAL), ("google", _INSTANCES)])
def test_body_denied_except_for_two_notion_queries(api, service, path):
    client = reader.Reader(_ENV, {service})
    with pytest.raises(reader.ReadFailure, match="request_denied"):
        client._request(service, path, filters=[])
    assert not api.calls


def test_partial_history_is_not_a_complete_search(api, capsys):
    api.routes[_NORMAL] = [_message("103", i) for i in range(1000, 900, -1)]
    api.routes[_NORMAL + "&before=901"] = [_message("103", 901)]
    assert _report(capsys)["A"]["creation"]["normal"] == {"scan": "unverified"}


def test_later_history_page_can_supply_a_candidate(api, capsys):
    api.routes[_NORMAL] = [{**_message("103", i), "content": "other"} for i in range(1000, 900, -1)]
    api.routes[_NORMAL + "&before=901"] = [_message("103", 900)]
    assert _report(capsys)["A"]["creation"]["normal"] == {"scan": "read", "candidates": 1}


def test_config_mismatch_stops_before_wrangler_without_fetching_history(monkeypatch, capsys):
    old = {"name": "fixture", "account_id": "private-detail", "kv_namespaces": [], "vars": vars(_ENV)}
    current = {**old, "vars": {**old["vars"], "DISCORD_GUILD_ID": "other"}}
    commands = []

    def read_text(path, **kwargs):
        if path == reader._CONFIG:
            return json.dumps(current)
        assert path.name == "package.json"
        return json.dumps({"version": "4.127.1"})

    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(old).encode())

    monkeypatch.setattr(reader.Path, "read_text", read_text)
    monkeypatch.setattr(reader.subprocess, "run", run)
    assert _report(capsys, code=1) == {"error": "config_unavailable"}
    assert len(commands) == 1 and commands[0][0] == "git" and "--no-lazy-fetch" in commands[0]
