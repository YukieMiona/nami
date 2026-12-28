"""The limits and the words of her world that her record and the world engine share.

The world engine (`app/world/`) checks and cuts the texts of the world file with these limits, and
writes the times and the places of her visits with these words. Her record (`app/her_record.py`) reads
the summary of her world for a reply, and it must use the same limits and words. This module imports no
module of the app, so her state reads it without an import of her world.
"""

from __future__ import annotations

import re
from typing import Any

MAX_WISHES = 5


NAME_CHARS = 32


GOAL_CHARS = 160


WISH_CHARS = 120


# A time from the file or from the caller: seconds since 1970, before the year 2500.
TIME_LIMIT = 16_725_225_600.0


def one_line(value: Any, limit: int) -> str:
    """Her words: one line, no control characters, at most `limit` characters. Not a string: no words."""
    if not isinstance(value, str):
        return ""
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", value[: limit * 4]).split())[:limit]


def is_time(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < TIME_LIMIT


def ago(seconds: float) -> str:
    """`5 minutes ago`, `3 hours ago`, `2 days ago` (English, for a prompt): her visits and her notes."""
    minutes = max(1, int(max(0.0, seconds) // 60))
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    return f"{hours // 24} days ago"


def real_world(settings: Any) -> bool:
    """Her visits go to a real game (WORLD_BODY_SOCKET, with WORLD_ENABLED). Then the land of the world file is not where
    she goes: each reader of that file asks here, and shows only her own words of it."""
    return bool(getattr(settings, "world_enabled", False) and getattr(settings, "world_body_socket", ""))


def place_words(name: str | None) -> str:
    """The words of a place name from `world.describe.place_name_here`: `at home`, `at "Old oak"`, or "" for None."""
    if name is None:
        return ""
    return f'at "{name}"' if name else "at home"
