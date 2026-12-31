"""過去予定の取得範囲とページ送りを検証する。"""

import asyncio
import json
from datetime import date
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

import pytest
from workers import Response

import historical_google as calendar
from tools import backfill_runtime


@pytest.fixture
def history_reader(monkeypatch):
    env = SimpleNamespace(GOOGLE_CALENDAR_ID="test/calendar", GOOGLE_API_BEARER_TOKEN="test-token")

    def read_history(*pages):
        requests = 0

        async def fetch(url, *, method, headers, redirect):
            nonlocal requests
            index = requests
            requests += 1
            request = urlsplit(url)
            assert request.netloc == "www.googleapis.com"
            assert request.path == "/calendar/v3/calendars/test%2Fcalendar/events"
            assert method == "GET"
            assert redirect == "manual"
            assert headers["Authorization"] == "Bearer test-token"
            query = parse_qs(request.query)
            assert query.pop("pageToken", None) == (["next+/="] if index else None)
            assert query == {
                "maxResults": ["2500"],
                "singleEvents": ["true"],
                "showDeleted": ["true"],
                "timeMin": ["2026-10-31T15:00:00Z"],
                "timeMax": ["2026-11-30T15:00:00Z"],
            }
            return pages[index]

        monkeypatch.setattr(calendar, "fetch", fetch)
        try:
            return asyncio.run(calendar.read_google_history(env, date(2026, 11, 1), date(2026, 12, 1)))
        finally:
            assert requests == len(pages)

    return read_history


def test_history_lists_all_occurrences_in_the_date_range(history_reader):
    first = {"id": "series_1", "recurringEventId": "series"}
    second = {"id": "series_2", "recurringEventId": "series"}
    deleted = {"id": "gone", "status": "cancelled"}

    assert history_reader(
        Response(json.dumps({"items": [first], "nextPageToken": "next+/="})),
        Response(json.dumps({"items": [second, deleted]})),
    ) == [first, second, deleted]


@pytest.mark.parametrize("last_page", [
    Response("", status=503),
    Response(""),
    Response('{"items": ["invalid"]}'),
    Response('{"items": [], "nextPageToken": 42}'),
    Response('{"items": [], "nextPageToken": "next+/="}'),
])
def test_history_fails_without_returning_a_partial_result(history_reader, last_page):
    with pytest.raises(calendar.GoogleHistoryReadError, match="google_history_read_failed"):
        history_reader(Response('{"items": [{"id": "first"}], "nextPageToken": "next+/="}'), last_page)


@pytest.mark.parametrize(("url", "method"), [
    ("http://api.notion.com/v1/search", "POST"),
    ("https://api.notion.com.example/v1/search", "POST"),
    ("https://www.googleapis.com/calendar/v3/calendars/test/events", "PATCH"),
])
def test_backfill_transport_rejects_unapproved_target_before_request(monkeypatch, url, method):
    def unexpected_opener(*args):
        pytest.fail("許可されていないリクエストが送られた")

    monkeypatch.setattr(backfill_runtime, "build_opener", unexpected_opener)
    with pytest.raises(ValueError, match="history_request_denied"):
        asyncio.run(backfill_runtime.fetch(url, method=method))


def test_backfill_transport_does_not_follow_redirect_without_explicit_policy(monkeypatch):
    requests = []

    def response_redirect(self, request):
        requests.append(request.full_url)
        headers = Message()
        headers["Location"] = "https://api.notion.com/v1/search"
        response = addinfourl(BytesIO(b""), headers, request.full_url, 302)
        setattr(response, "msg", "Found")
        return response

    monkeypatch.setattr(HTTPSHandler, "https_open", response_redirect)
    response = asyncio.run(backfill_runtime.fetch("https://api.notion.com/v1/pages"))
    assert response.status == 302
    assert requests == ["https://api.notion.com/v1/pages"]
