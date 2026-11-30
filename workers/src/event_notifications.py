"""イベント名に応じてDiscord通知先を解決する。"""

from event_names import is_regular_meeting


def event_notification_channel(env, event: dict, default_key: str) -> str:
    """定例会の専用チャンネルを優先し、未設定なら通常の通知先を返す。"""
    if is_regular_meeting(str((event or {}).get("name") or "")):
        channel = str(getattr(env, "REGULAR_MEETING_CHANNEL_ID", "") or "").strip()
        if channel:
            return channel
    return str(getattr(env, default_key, "") or "").strip()
