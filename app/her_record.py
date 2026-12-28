"""The record of what she did, for her state (the record of her own time).

Her own time writes the record and her state reads it, so the dependency has one direction: the world job
writes here, and `her_state.build` reads here and imports no world job.

- `WORLD_KIND`: the kind of an `activities` row from a visit to her world (app/world_time.py writes it).
- `DIARY_KIND`: the row that she wrote in her diary in the evening (app/diary_evening.py writes it, with no text).
- `COCOA_KIND` and `cocoa_line`: the row of her cup of hot cocoa (app/cocoa.py writes it), and its line for her state.
- The one thing that she does now on her own: a visit, a page or a rest, her diary, a turn on her phone, or a first
  message.
  Each of these jobs does its work in `take`. `visit_running` gives the visit to a reply and to world_look. Only in
  process memory.
- The summary of her world: `world_chat.keep_summary` makes a `Summary` of the world file
  after the first read and after each save, and keeps it here with `remember`. `her_state.build` reads it with
  `summary` for the parts `where` and `wants`, so a reply reads no world file. Only in process memory.
  Her goal, her wishes and her place names are words of the model: `Summary` checks its values one time, when it
  is made.
- `where_line` and `wants_block`: the text of the summary for her state.

This module imports no reply code, no feelings and no world job (app/world_time.py, app/world_chat.py). It uses
only the limits and the words that it shares with the world engine (`app/world_facts.py`).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from .names import mentions_muted
from .trace import trace
from .world_facts import (
    GOAL_CHARS,
    MAX_WISHES,
    NAME_CHARS,
    WISH_CHARS,
    ago,
    is_time,
    one_line,
    place_words,
)

# The kind of a row from her time in her world (app/world_time.py).
WORLD_KIND = "world"


# The kind of a row of an evening diary entry (app/diary_evening.py). It has no text of the entry: each reader of
# `activities` can show the row to a group, and the diary has its own rules (`diary.group_may_read`).
DIARY_KIND = "diary"


# The kind of a row of her cup of hot cocoa (app/cocoa.py writes it): her state gives it its own line.
COCOA_KIND = "cocoa"


def minutes_words(seconds: float) -> str:
    """`1 minute`, `25 minutes`: the minutes since a time, at least 1."""
    minutes = max(1, int(max(0.0, seconds) // 60))
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


def cocoa_line(rows: list[dict], *, now: float) -> str:
    """One model-only line for a reply prompt when she has a warm cup, else "".

    `rows` are her activities that are not expired (Store.activities.recent).
    """
    starts = [float(r.get("started_at") or 0) for r in rows if r.get("kind") == COCOA_KIND]
    if not starts:
        return ""
    return (
        f"(You made yourself a cup of hot cocoa {minutes_words(now - max(starts))} ago. It is next to you. "
        "It is your own small comfort: you do not need to mention it.)"
    )


# ---------------------------------------------------------------- the one thing that she does now
# What she does now on her own, and since when ("": nothing). Only in memory, and only the event loop changes it.
_now: list[tuple[str, float]] = [("", 0.0)]


@contextmanager
def take(kind: str, now: float) -> Iterator[bool]:
    """She does `kind` in the `with` block, when she does nothing else of her own: a visit, a page or a rest, her diary, a
    turn on her phone, or a first message. The value is False when she does another thing now: then the caller does nothing.

    The check and the start are one step, so nothing can start between them. The end of the block is the end of the
    thing, also after an error or a cancel. A job that gets False counts nothing and sets no wait of its own, so its
    next tick asks again. A reply to a person never asks.
    """
    if _now[0][0]:
        yield False
        return
    _now[0] = (kind, float(now))
    try:
        yield True
    finally:
        _now[0] = ("", 0.0)


def visit_running() -> float:
    """The start time of the visit that runs now, or 0.0 when she is not in her world."""
    kind, since = _now[0]
    return since if kind == WORLD_KIND else 0.0


# She is at the door of a real game: it did not answer yet, so she is not in her world (`visit_running` gives 0.0).
WORLD_DOOR = "world door"


def came_in() -> None:
    """The world let her in, and the visit is charged: from now on she is in her world."""
    kind, since = _now[0]
    if kind == WORLD_DOOR:
        _now[0] = (WORLD_KIND, since)


# ---------------------------------------------------------------- the summary of her world
# The limits: "Where you are" 160 characters, "What you want next" 300.
WHERE_CHARS = 160
WANTS_CHARS = 300
# Her newest wishes in the part `wants`.
WANTS_WISHES = 2
WANTS_HEAD = "What you want to do next in your world of blocks (plans: you did not do these yet):"


def _is_words(value: Any, limit: int) -> bool:
    return isinstance(value, str) and one_line(value, limit) == value


@dataclass(frozen=True)
class Summary:
    """What a reply knows of her world without a read of the world file. `Summary()` is a world with no visit.

    The values are checked one time, here: a value of a wrong type, a text that is not one line in its limit or
    a time that is not a finite number raises `TypeError` or `ValueError` with the name of the field. So
    `where_line` and `wants_block` get only values that they can show.
    """

    # The start of her last visit (seconds; 0.0: no visit yet).
    last_visit: float = 0.0
    # Where she stopped: "" is home, a name is one of her places, None is no named place.
    place: str | None = None
    # She stopped inside her home, in her room.
    inside: bool = False
    goal: str = ""
    # (her wish, when she kept it; 0.0: not known), oldest first.
    wishes: tuple[tuple[str, float], ...] = ()
    # False: her visits go to a real game (`world_facts.real_world`), and nobody knows here where she stopped in it.
    known: bool = True

    def __post_init__(self) -> None:
        if not is_time(self.last_visit):
            raise TypeError("last_visit")
        if self.place is not None and not _is_words(self.place, NAME_CHARS):
            raise TypeError("place")
        if not isinstance(self.inside, bool):
            raise TypeError("inside")
        if not _is_words(self.goal, GOAL_CHARS):
            raise TypeError("goal")
        if not isinstance(self.wishes, tuple) or len(self.wishes) > MAX_WISHES:
            raise TypeError("wishes")
        for pair in self.wishes:
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise ValueError("wishes")
            if not pair[0] or not _is_words(pair[0], WISH_CHARS) or not is_time(pair[1]):
                raise TypeError("wishes")


# The summary of this process (None: the world job did not read the world file yet). Only in memory.
_summary: list[Summary | None] = [None]


def remember(found: Summary) -> None:
    """Put a summary in process memory (`world_chat.keep_summary`; a test or an evaluation program gives its own)."""
    _summary[0] = found


def clear_summary() -> None:
    """Forget the summary (a failed read of the world file, and the tests)."""
    _summary[0] = None


def summary() -> Summary | None:
    """The summary that the world job kept, or None when it did not read the world file yet."""
    return _summary[0]


def where_line(found: Summary | None, now: float, running: float, muted: Any = (), *, asleep: bool = False,
               room: bool = False) -> str:
    """One line of where she is, at most WHERE_CHARS: in her world now, or where she stopped at her last visit.

    `running` is the start of the visit that runs now (0.0: none). "" when nothing is known: no summary, or no
    visit yet. A place name with a muted name is left out. While she sleeps (`asleep`) and no visit runs, she is
    in bed in her home, whatever the last visit was (it needs no summary). `room` is ROOM_ENABLED at the time of
    the reply: with it, a summary that stopped inside says "inside your home, in your room"; without it, the
    room is not a place and the place on the land is said.
    """
    if running:
        first = found is not None and not found.last_visit
        line = (f"Where you are now: in your own world of blocks{', for the first time' if first else ''} "
                f"(you came {ago(now - running)}). What you do in this visit is not known here yet.")
        return line[:WHERE_CHARS]
    if asleep:
        return "Where you are now: in bed, in your home. You are asleep."[:WHERE_CHARS]
    if found is None or not found.last_visit:
        return ""
    if not found.known:
        return f"Where you are now: not in your world of blocks. Your last visit began {ago(now - found.last_visit)}."
    if found.inside and room:
        stopped = "inside your home, in your room"
    elif found.place == "" or (found.place and not mentions_muted(found.place, muted)):
        stopped = place_words(found.place)
    else:
        stopped = "out on the land"
    line = (f"Where you are now: not in your world of blocks. At your last visit ({ago(now - found.last_visit)}) "
            f"you stopped {stopped}.")
    return line[:WHERE_CHARS]


def wants_block(found: Summary | None, now: float, muted: Any = ()) -> str:
    """Her goal and her newest WANTS_WISHES wishes with their ages, as a block of at most WANTS_CHARS.

    They are plans, and the head says so (a wish is never a thing that she did). A line with a muted
    name is left out. When the block is too long, the oldest wish line goes: no text is cut in the middle.
    "" for no summary and for no goal and no wish.
    """
    if found is None:
        return ""
    goal = [f"- your goal: {found.goal}"] if found.goal and not mentions_muted(found.goal, muted) else []
    wishes = []
    for wish, at in found.wishes[-WANTS_WISHES:]:
        if not mentions_muted(wish, muted):
            wishes.append(f"- a wish ({ago(now - at)}): {wish}" if at else f"- a wish: {wish}")
    hidden = len(found.wishes[-WANTS_WISHES:]) - len(wishes) + (1 if found.goal and not goal else 0)
    cut = 0
    while wishes and len("\n".join([WANTS_HEAD, *goal, *wishes])) > WANTS_CHARS:
        wishes = wishes[1:]
        cut += 1
    if hidden or cut:
        trace("prompt", "wants shortened", muted=hidden, cut=cut, limit=WANTS_CHARS)
    if not goal and not wishes:
        return ""
    return "\n".join([WANTS_HEAD, *goal, *wishes])


# ---------------------------------------------------------------- her activities (the `activities` table)
# At most this many of her last activities go into a prompt: a reply (`her_state`) and her own
# view (`own_view`).
RECENT_ACTIVITIES = 2


def activities_on(settings: object) -> bool:
    """Whether her prompts read the activity record: the hobby job, her world or her evening diary writes it."""
    diary = getattr(settings, "diary_enabled", False) and getattr(settings, "diary_evening_enabled", True)
    return bool(getattr(settings, "hobby_enabled", False) or getattr(settings, "world_enabled", False) or diary)


def activity_ago(seconds: float) -> str:
    """The age of an activity for a prompt: `5 minutes ago`, `about 3 hours ago` (English, model-only)."""
    minutes = max(1, int(max(0.0, seconds) // 60))
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    hours = minutes // 60
    return f"about {hours} hour{'s' if hours != 1 else ''} ago"
