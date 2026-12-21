"""ローカルブラウザー E2E 専用の Discord と Notion の応答。"""

import json
from urllib.parse import urlsplit

from workers import Response

import discord_calendar_interactions
import discord_calendar_instance
import notion_calendar_data
from entry import Default as Application
from sync_lock_do import SyncCoordinator


__all__ = ["Default", "SyncCoordinator"]


_PUBLIC_DATABASE = "1" * 32
_INTERNAL_DATABASE = "2" * 32
_MANUAL_DATABASE = "3" * 32
_messages: dict[str, dict] = {}


def _json(value, *, status: int = 200) -> Response:
    return Response(json.dumps(value), status=status, headers={"Content-Type": "application/json"})


async def _discord_fetch(url: str, *, method: str, body: str = "", **options) -> Response:
    prefix = "https://discord.com/api/v10/webhooks/800/"
    if url.startswith(prefix) and url.endswith("/messages/@original") and method == "PATCH":
        interaction = url.removeprefix(prefix).removesuffix("/messages/@original")
        _messages[interaction] = json.loads(body)
        return _json({})
    raise AssertionError("テスト対象外の Discord API")


async def _discord_activity_instance_fetch(url: str, *, method: str, headers: dict[str, str], **options) -> Response:
    prefix = "https://discord.com/api/v10/applications/800/activity-instances/"
    if method != "GET" or not url.startswith(prefix) or headers.get("Authorization") != "Bot calendar-browser-test-discord":
        raise AssertionError("予期しない Discord Activity 照会")
    instance_id = url.removeprefix(prefix)
    instances = {
        "i-300-gc-100-200": ("300", "100", "200"),
        "i-302-gc-999-200": ("302", "999", "200"),
        "i-303-gc-100-201": ("303", "100", "201"),
    }
    if instance_id not in instances:
        return _json({}, status=404)
    launch_id, guild_id, channel_id = instances[instance_id]
    return _json({
        "application_id": "800",
        "instance_id": instance_id,
        "launch_id": launch_id,
        "location": {"id": f"gc-{guild_id}-{channel_id}", "kind": "gc", "guild_id": guild_id, "channel_id": channel_id},
    })


def _text_property(kind: str, value: str) -> dict:
    return {"type": kind, kind: [{"type": "text", "text": {"content": value}, "plain_text": value}]}


def _notion_page(
    database: str, number: int, title: str, start: str, *,
    end: str | None = None, location: str = "",
) -> dict:
    return {
        "object": "page",
        "id": f"{number:032x}",
        "parent": {"type": "database_id", "database_id": database},
        "archived": False,
        "in_trash": False,
        "properties": {
            "イベント名": _text_property("title", title),
            "日時": {"type": "date", "date": {"start": start, "end": end, "time_zone": None}},
            "場所": _text_property("rich_text", location),
        },
    }


async def _notion_fetch(url: str, *, method: str, headers: dict[str, str], body: str, **options) -> Response:
    if headers["Authorization"] != "Bearer calendar-browser-test-notion" or headers["Notion-Version"] != "2022-06-28":
        raise AssertionError("予期しない Notion ヘッダー")
    if json.loads(body) != {"page_size": 100}:
        raise AssertionError("予期しない Notion クエリー")
    paths = {
        f"https://api.notion.com/v1/databases/{database}/query": database
        for database in (_PUBLIC_DATABASE, _INTERNAL_DATABASE, _MANUAL_DATABASE)
    }
    if url not in paths or method != "POST":
        raise AssertionError("テスト対象外の Notion API")
    database = paths[url]
    if database == _INTERNAL_DATABASE:
        pages = [
            _notion_page(database, 1, "内部確認会", "2026-12-18T15:00:00+09:00", end="2026-12-18T16:30:00+09:00", location="内部会議室"),
            _notion_page(database, 2, "定例会", "2026-12-18"),
        ]
    elif database == _MANUAL_DATABASE:
        pages = [
            _notion_page(
                database, 21, "手動確認会", "2026-12-18T17:00:00+09:00",
                end="2026-12-18T18:00:00+09:00", location="手動テスト会場",
            ),
            _notion_page(database, 22, "手動定例会", "2026-12-18"),
        ]
    else:
        pages = [
            _notion_page(database, 11, "オープンキャンパス", "2026-12-05"),
            _notion_page(database, 12, "冬の交流会", "2026-12-18T15:00:00+09:00", end="2026-12-18T16:30:00+09:00", location="第2会議室"),
            _notion_page(database, 13, "ボードゲーム会", "2026-12-18T18:00:00+09:00", end="2026-12-18T20:00:00+09:00"),
            _notion_page(database, 14, "残存した旧定例会", "2026-12-18"),
        ]
    return _json({"object": "list", "results": pages, "has_more": False, "next_cursor": None})


discord_calendar_interactions.fetch = _discord_fetch
discord_calendar_instance.fetch = _discord_activity_instance_fetch
notion_calendar_data.fetch = _notion_fetch


class Default(Application):
    async def fetch(self, request):
        path = urlsplit(request.url).path
        if request.method == "POST" and path == "/test/series":
            await self.env.STATE_KV.put("sync:google_recurring", json.dumps({
                "version": 1, "calendar_id": "calendar-browser-test",
                "series": {"local-series": {"title": "勉強会", "selected_id": "local-event"}},
            }))
            return _json({})
        if request.method == "GET" and path.startswith("/test/discord-message/"):
            message = _messages.get(path.removeprefix("/test/discord-message/"))
            return _json(message, status=200 if message else 404)
        return await super().fetch(request)
