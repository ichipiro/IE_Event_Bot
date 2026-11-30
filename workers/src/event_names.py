"""イベント名に共通する判定を提供する。"""

REGULAR_MEETING_LABEL = "定例会"


def is_regular_meeting(name: str) -> bool:
    return REGULAR_MEETING_LABEL in name
