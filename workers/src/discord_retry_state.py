"""snapshotとqueueの双方から未処理操作を復元する。"""

import json
import re
from copy import deepcopy

PENDING_FIELD = "_pending_sync"
CREATION_NOTICE_FIELD = "_creation_notice"
MISSING_FIELD = "_missing_selected"
SELECTION_FIELD = "_selected_occurrence"


def split_snapshot(
    snapshot: dict, *, creation_notices: dict | None = None, missing: dict[str, str] | None = None,
    selections: dict[str, tuple[str, str, str]] | None = None,
) -> tuple[dict, list]:
    """保存済みの通知と残件を、イベントの指紋から取り除く。"""
    observed, pending = dict(snapshot), []
    for event_id, text in snapshot.items():
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            continue  # 旧形式の扱いは通常の差分判定へ委ねる。
        if not isinstance(value, dict) or not (value.keys() & {CREATION_NOTICE_FIELD, PENDING_FIELD, MISSING_FIELD, SELECTION_FIELD}):
            continue
        if SELECTION_FIELD in value:
            selection = value.pop(SELECTION_FIELD)
            if (value.get("id") != event_id or not isinstance(selection, list) or len(selection) != 3
                    or not all(isinstance(item, str) and item and item.strip() == item for item in selection)
                    or not re.fullmatch(r"[0-9a-f]{64}", selection[0])
                    or value.get(MISSING_FIELD, selection[2]) != selection[2]):
                raise RuntimeError("discord_snapshot_selection_invalid")
            if selections is not None:
                selections[event_id] = (selection[0], selection[1], selection[2])
        if MISSING_FIELD in value:
            google_id = value.pop(MISSING_FIELD)
            if not isinstance(google_id, str) or not google_id.strip() or value.get("id") != event_id:
                raise RuntimeError("discord_snapshot_missing_invalid")
            if missing is not None:
                missing[event_id] = google_id
        if CREATION_NOTICE_FIELD in value:
            notice = value.pop(CREATION_NOTICE_FIELD)
            if (value.get("id") != event_id or not isinstance(notice, dict)
                    or any(not isinstance(notice.get(key), str) or not notice[key].strip()
                           for key in ("channel_id", "message_id"))):
                raise RuntimeError("discord_creation_notice_invalid")
            if creation_notices is not None:
                creation_notices[event_id] = notice
        if PENDING_FIELD in value:
            op = value.pop(PENDING_FIELD)
            if (
                not isinstance(op, dict)
                or op.get("id") != event_id
                or op.get("op") not in ("upsert", "delete", "notify")
                or set(op) - {"op", "id", "notification"}
                or value.get("id") != event_id
            ):
                raise RuntimeError("discord_snapshot_pending_invalid")
            pending.append(op)
            if op["op"] == "delete":
                observed.pop(event_id, None)
                continue
        observed[event_id] = json.dumps(value, sort_keys=True, ensure_ascii=False)
    return observed, pending


def merge_retry_ops(snapshot_ops: list, queue_ops: list) -> list:
    """どちらか一方に残る操作も維持し、投稿済みIDは古い値で消さない。"""
    merged = {}
    for original in [*queue_ops, *snapshot_ops]:
        if not isinstance(original, dict) or not original.get("id"):
            continue
        op = deepcopy(original)
        event_id = str(op["id"])
        if event_id not in merged:
            merged[event_id] = op
            continue
        previous = merged[event_id]
        # 未適用の可能性が残る場合は通知だけの再試行に縮めない。
        if op.get("op") == "upsert":
            previous["op"] = "upsert"
        new_delivery = op.get("notification")
        if new_delivery is None:
            continue
        old_delivery = previous.get("notification")
        if old_delivery is None:
            previous["notification"] = new_delivery
            continue
        if isinstance(old_delivery, dict) and isinstance(new_delivery, dict):
            # 宛先の変更前後でqueueとsnapshotがずれた場合は、新しい設定版を残す。
            old_settings = old_delivery.get("settings_revision", 0)
            new_settings = new_delivery.get("settings_revision", 0)
            if type(old_settings) is int and type(new_settings) is int and old_settings != new_settings:
                if new_settings > old_settings:
                    previous["notification"] = new_delivery
                continue
            old_revision = old_delivery.get("revision", 0)
            new_revision = new_delivery.get("revision", 0)
            if (type(old_revision) is int and type(new_revision) is int
                    and old_revision != new_revision):
                # 日程変更通知の新しい版は、古いsnapshotの投稿済みIDで戻さない。
                if new_revision > old_revision:
                    previous["notification"] = new_delivery
                continue
        if (
            not isinstance(old_delivery, dict)
            or not isinstance(new_delivery, dict)
            or old_delivery.get("channel_id") != new_delivery.get("channel_id")
            or (
                old_delivery.get("message_id")
                and new_delivery.get("message_id")
                and old_delivery["message_id"] != new_delivery["message_id"]
            )
            or (
                old_delivery.get("reply_to")
                and new_delivery.get("reply_to")
                and old_delivery["reply_to"] != new_delivery["reply_to"]
            )
        ):
            raise RuntimeError("discord_notification_state_conflict")
        if new_delivery.get("message_id") or (
            not old_delivery.get("message_id") and new_delivery.get("reply_to") and not old_delivery.get("reply_to")
        ):
            previous["notification"] = new_delivery
    return list(merged.values())


def snapshot_with_pending(
    current: dict, previous: dict, pending: list, *, creation_notices: dict | None = None,
    missing: dict[str, str] | None = None, selections: dict[str, tuple[str, str, str]] | None = None,
) -> dict:
    """指紋と選出回、作成通知、未処理の操作を1回のKV putにまとめる。"""
    snapshot = dict(current)
    for event_id, google_id in (missing or {}).items():
        # queueだけ届いた場合も、初めて一覧に載る予定と区別する。日時や投稿IDは推測しない。
        held: dict = json.loads(previous[event_id]) if event_id in previous else {"id": event_id}
        held[MISSING_FIELD] = google_id
        snapshot[event_id] = json.dumps(held, sort_keys=True, ensure_ascii=False)
    for field, records in ((SELECTION_FIELD, selections), (CREATION_NOTICE_FIELD, creation_notices)):
        for event_id, record in (records or {}).items():
            if event_id in snapshot:
                value = json.loads(snapshot[event_id])
                value[field] = record
                snapshot[event_id] = json.dumps(value, sort_keys=True, ensure_ascii=False)
    for op in pending:
        event_id = op["id"]
        text = snapshot.get(event_id, previous.get(event_id))
        try:
            value = json.loads(text) if text else None
        except (TypeError, ValueError):
            value = None
        if not isinstance(value, dict):
            value = {"id": event_id, "status": "1"}
        value["id"] = event_id
        value[PENDING_FIELD] = deepcopy(op)
        snapshot[event_id] = json.dumps(value, sort_keys=True, ensure_ascii=False)
    return snapshot
