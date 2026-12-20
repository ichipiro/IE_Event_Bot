"""今回の履歴取り込みをローカルでプレビューまたは適用する。"""

import argparse
import asyncio
import fcntl
import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from hmac import compare_digest
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

from tools.backfill_runtime import install_worker_fetch


_REQUIRED_ENV = ("GOOGLE_API_BEARER_TOKEN", "GOOGLE_CALENDAR_ID", "NOTION_TOKEN", "NOTION_EVENT_INTERNAL_ID")
_REPO_ROOT = Path(__file__).resolve().parents[1]


def _date_arg(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("日付は YYYY-MM-DD 形式で指定してください")


def _page_arg(value: str) -> str:
    try:
        page = UUID(value)
        if value.lower() in (page.hex, str(page)):
            return page.hex
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("復元ページ ID は UUID 形式で指定してください")


def _print_json(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


async def _run(args: argparse.Namespace, env: SimpleNamespace) -> int:
    from tools.historical_calendar import HistoryReadError, plan_history

    try:
        plan = await plan_history(env, args.start_date, args.end_date, args.restore_page_id)
    except HistoryReadError as exc:
        _print_json({"ok": False, "error": str(exc)})
        return 1
    if args.apply_digest is None:
        _print_json(plan.preview())
        return 0
    if not compare_digest(args.apply_digest, plan.digest):
        _print_json({"ok": False, "error": "history_plan_changed"})
        return 1
    result = await plan.apply()
    _print_json(result)
    return 0 if result.get("ok") else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="終了済みの予定を Notion 内部イベント DB に一度取り込む")
    parser.add_argument("--start-date", type=_date_arg, required=True, help="日本時間の開始日。この日を含む")
    parser.add_argument("--end-date", type=_date_arg, required=True, help="日本時間の終了日。この日を含まない")
    parser.add_argument("--restore-page-id", type=_page_arg, action="append", default=[],
                        help="復元すると確認した Notion ページ ID。複数回指定可")
    parser.add_argument("--apply-digest", help="プレビューが表示した照合結果のダイジェスト")
    args = parser.parse_args()
    today = datetime.now(timezone(timedelta(hours=9))).date()
    if not args.start_date < args.end_date <= today:
        parser.error("開始日より後で、今日までの終了日を指定してください")
    if args.apply_digest is not None and not re.fullmatch(r"[a-f0-9]{64}", args.apply_digest):
        parser.error("--apply-digest にはプレビューが返したダイジェストを指定してください")

    missing = [key for key in _REQUIRED_ENV if not os.environ.get(key, "").strip()]
    if missing:
        print("環境変数が未設定です。 " + ", ".join(missing), file=sys.stderr)
        return 2
    config = {key: os.environ[key] for key in _REQUIRED_ENV}
    config.update({key: value for key, value in os.environ.items()
                   if key == "NOTION_EVENT_ID" or key.startswith("NOTION_PROP_")})

    install_worker_fetch()
    if args.apply_digest is None:
        return asyncio.run(_run(args, SimpleNamespace(**config)))

    # 同じワークスペースでの重複実行を、再照合から書き込み完了まで直列化する。
    repo_fd = os.open(_REPO_ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(repo_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _print_json({"ok": False, "error": "history_apply_in_progress"})
            return 1
        return asyncio.run(_run(args, SimpleNamespace(**config)))
    finally:
        os.close(repo_fd)


if __name__ == "__main__":
    raise SystemExit(main())
