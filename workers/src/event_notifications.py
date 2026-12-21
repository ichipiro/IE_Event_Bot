"""予定登録の可否と個別設定から、Discordの通知先を解決する。"""

from event_settings import EventOptions


def creation_channel(env, options: EventOptions) -> str:
    if not options.discord or not options.creation:
        return ""
    return options.creation_channel or str(getattr(env, "EVENT_CREATE_CHANNEL_ID", "") or "").strip()


def reminder_channel(env, options: EventOptions) -> str:
    if not options.discord or not options.reminder:
        return ""
    return options.reminder_channel or str(getattr(env, "REMINDER_CHANNEL_ID", "") or "").strip()
