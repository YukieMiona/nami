"""Her world of blocks in a chat: `world_look` for a reply, and the facts for `/world`.

- `world_look` is a read-only tool of a reply, with WORLD_ENABLED=true, in each chat where she
  replies (as `room_look`). It loads the world file and does not save it: `look_text` makes trees
  grow in the copy in memory only. It gives where she stopped at her last visit and what is there
  now, the hour and the weather there, her goal, her wishes and her last notes from there.
- The world has no chat text and no member data (her room, shown inside her home, has the words of this chat): the land, her body, her bag, and her own words
  from her visits (place names, signs, her goal, her wishes). Her notes (`activities` rows of kind
  `world`) come from the record of a visit only. The line to tell the owner (`tell`) is not in
  the world file and not in this text. A line with a muted name is left out.
- A world file that is missing (she did not go there yet) or that cannot be read gives a short
  text, not an exception: the reply path must not break (AGENTS.md rule 2).
- Her room is the inside of her home (app/world_room.py). When she stopped inside, the text has her
  room as `room_look` gives it (visit words and the words visible in this chat); else one line
  tells how many things her room has.
- With her visits in a real game (`world_facts.real_world`), the land of the world file is not where she goes. Then the text has
  only when she was there, her goal, her wishes and her notes, and the summary has no place.
- The summary: the world job makes a small `Summary` of the world file
  (`keep_summary`): when her last visit began, where she stopped, her goal and her wishes. It keeps the
  summary in the record of her state (`her_record.remember`); `her_state.build` reads it there for
  the parts `where` and `wants` of a reply, so a reply reads no world file and no part of this module.
  Her goal, her wishes and her place names are words of the model: `summarize` takes only a string, on
  one line, cut to the limit of the engine, and only a finite time. `Summary` checks its values one
  time, when it is made.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import world as engine
from .config import local_zone
from .her_record import WORLD_KIND, Summary, clear_summary, remember, visit_running
from .local_time import Zone
from .names import mentions_muted
from .room import opted_out_check
from .trace import text as trace_text
from .trace import trace
from .world.describe import distance, place_name_here
from .world.life import clock, weather
from .world_facts import (
    GOAL_CHARS,
    MAX_WISHES,
    NAME_CHARS,
    WISH_CHARS,
    ago,
    is_time,
    one_line,
    real_world,
)
from .world_room import door, room_for_reply

log = logging.getLogger(__name__)

# Her last notes from her world for a visit and for world_look (app/world_time.py, app/world_chat.py).
WORLD_NOTES_SHOWN = 3
# What a read of her notes can raise: SQLite, a disk error, a store that is closing.
NOTE_READ_ERRORS: tuple[type[Exception], ...] = (sqlite3.Error, OSError, RuntimeError)


def world_notes(store: object, *, now: float | None = None) -> list[dict]:
    """Her last WORLD_NOTES_SHOWN notes from her world that are not expired, newest first.

    The same rule as the activities block of a reply (`Store.activities.recent`): a note that the reply
    prompt treats as expired is not shown. Raises NOTE_READ_ERRORS.
    """
    return store.activities.recent(now=now, limit=WORLD_NOTES_SHOWN, kinds=(WORLD_KIND,))


# Her last notes from her world in the text of world_look: the read of a visit (`world_notes`).
NOTES_SHOWN = WORLD_NOTES_SHOWN
LOOK_CHARS = 3000

WORLD_LOOK = {
    "type": "function",
    "function": {
        "name": "world_look",
        "description": "Look at your own world of blocks: where you are there, what is near, your goal, your last notes.",
        "parameters": {"type": "object", "properties": {}},
    },
}



def look_spec(settings: Any) -> dict[str, Any]:
    """The spec of world_look. With her visits in a real game, it promises no place and no land."""
    if not real_world(settings):
        return WORLD_LOOK
    about = "Look at what you know of your own world of blocks: your last visit, your goal, your last notes."
    return {**WORLD_LOOK, "function": {**WORLD_LOOK["function"], "description": about}}


# Model-only, so English (rule 6). In the style of ROOM_NOTE (app/room.py).
WORLD_NOTE = (
    "You have a world of blocks of your own, and you go there in your own time. Do not say that you "
    "did a thing there that world_look or your notes do not show."
)

NOT_YET = (
    "Your own world of blocks: you have not been there yet, so nothing happened there. "
    "Do not say that you did a thing there."
)
FIRST_VISIT = (
    "Your own world of blocks: you are there right now, for the first time. Nothing from this visit is known "
    "here yet. Do not say what you did there."
)
LAST_LINE = "This is all that you know of it. Do not say that you did a thing there that this text does not show."
UNREADABLE = (
    "Your own world of blocks cannot be seen right now. Do not say what is there or what you did there."
)


def _note_line(row: dict, now: float) -> str:
    did = " ".join(str(row.get("observed") or "").split())
    felt = " ".join(str(row.get("felt") or "").split())
    if not did:
        return ""
    try:
        when = ago(now - float(row.get("started_at") or 0))
    except (TypeError, ValueError):
        return ""
    return f"- {when}: {did}" + (f" ({felt})" if felt else "")


# While a visit runs, the room can change at each action, and the world file is from before the visit.
RUNNING_INSIDE = ("You were inside your home, in your room, when you came. What is in your room can change "
                  "while you are there now, so it is not shown here.")
RUNNING_ROOM = ("Your home has an inside: your own room. What is in it can change while you are there now, "
                "so it is not shown here.")


def _around(settings: Any, world: engine.World, now: float, tz: Zone, hidden: Callable[[int], bool],
            running: bool, chat_id: int) -> tuple[list[str], list[str]]:
    """What is around her where she stopped: (the land, her room). Inside her home: no land, and her room as
    room_look shows it (one text, app/world_room.py). Outside, with the room on: the land, and one line of
    her room. While a visit runs: one line of her room, with no things and no count."""
    inside = world.inside and getattr(settings, "room_enabled", False)
    room_door = door(settings)
    if running and room_door is not None:
        return ([] if inside else engine.look_text(world, now, tz).splitlines()), [RUNNING_INSIDE if inside else RUNNING_ROOM]
    if inside:
        window = engine.window_text(world, now, tz)
        text = room_for_reply(settings, hidden, now, window, chat_id=chat_id)
        return [], ["You are inside your home, in your room.", *text.splitlines()]
    land = engine.look_text(world, now, tz).splitlines()
    if room_door is None:
        return land, []
    return land, [f"Your home has an inside: your own room. {engine.room_count_text(room_door)}"]


def look_text(settings: Any, notes: list[dict], now: float, hidden: Callable[[int], bool] | None = None,
              *, chat_id: int = 0) -> str:
    """The text of world_look: English for the model. Reads the world file and never writes it.

    `notes` are her `activities` rows of kind `world`, newest first. `hidden(user_id)` is true for a member
    who used /forgetme (rule 1, for her room); None hides each member's words. Never raises for a file
    that is missing or that cannot be read.
    """
    try:
        world = engine.load(settings)
    except (engine.WorldUnreadable, OSError) as exc:
        log.warning("World look unavailable error=%s", engine.file_error(exc))
        return UNREADABLE
    running = visit_running()
    # The visit that runs now is in the file from its start: only another one makes this not her first.
    if world is None or all(start == running for start in world.visits):
        return FIRST_VISIT if running else NOT_YET
    tz = local_zone(settings)
    muted = getattr(settings, "muted_names", ()) or ()
    if real_world(settings):
        lines = ["Your own world of blocks. " + ("You are there right now." if running else "You go there in your own time; you are not there now."),
                 f"This visit began {ago(now - running)}. What you do in it is not known here yet." if running
                 else f"Your last visit began {ago(now - engine.last_visit(world))}.",
                 "What is there cannot be seen from here."]
    elif running:
        # The file has the world from before this visit: what she does now is saved at its end.
        lines = [
            "Your own world of blocks. You are there right now; this is how it was when you came.",
            f"This visit began {ago(now - running)}. What you do in it is not known here yet. Where you were "
            "when you came, and what was there:",
        ]
    else:
        lines = [
            "Your own world of blocks. You go there in your own time; you are not there now.",
            f"Your last visit began {ago(now - engine.last_visit(world))}. Where you stopped, and what is there now:",
        ]
    if real_world(settings):
        around, room_part = [f"Your goal: {world.goal}"] if world.goal else [], []
    else:
        around, room_part = _around(settings, world, now, tz, hidden or (lambda _user: True), bool(running), chat_id)
    wishes = list(world.wishes)
    notes_shown = list(reversed([line for line in (_note_line(row, now) for row in notes[:NOTES_SHOWN]) if line]))
    # Lines with a muted name are left out before the wishes get their numbers. The room part is whole: its
    # words follow the rule of room_look (room.shown leaves out a name or a note with a muted name).
    parts = [lines, around, wishes, notes_shown]
    before = sum(len(part) for part in parts)
    lines, around, wishes, notes_shown = ([line for line in part if not mentions_muted(line, muted)] for part in parts)
    dropped = before - len(lines) - len(around) - len(wishes) - len(notes_shown)
    if dropped:
        trace("world", "look muted", lines=dropped)
    return _fit(lines, around, wishes, notes_shown, room_part)


def _room_cut(room_part: list[str], cut: int) -> list[str]:
    """The room part with its last `cut` thing lines left out, and one line that says how many."""
    if not cut:
        return room_part
    kept, left = list(room_part), cut
    for at in range(len(kept) - 1, -1, -1):
        if left and kept[at].startswith("#"):
            del kept[at]
            left -= 1
    return [*kept, f"And {cut} more {'thing' if cut == 1 else 'things'} in your room, not shown here."]


def _join(head: list[str], around: list[str], wishes: list[str], notes: list[str],
          room_part: list[str] | tuple[str, ...] = ()) -> str:
    out = head + around + list(room_part)
    if wishes:
        out += ["Things you said you want to do there:"] + [f"{n}. {wish}" for n, wish in enumerate(wishes, 1)]
    if notes:
        out += ["Your last notes from there, oldest first:", *notes]
    return "\n".join([*out, LAST_LINE])


def _fit(head: list[str], around: list[str], wishes: list[str], notes: list[str],
         room_part: list[str] | tuple[str, ...] = ()) -> str:
    """The text in at most LOOK_CHARS. The land goes first (from its end; the time and where she is stay),
    then the oldest wishes, then the oldest notes, then whole thing lines of her room from its end (with a
    line of how many). The other lines of the room part and the last line are always kept."""
    room_part = list(room_part)
    text = _join(head, around, wishes, notes, room_part)
    full = len(text)
    while len(text) > LOOK_CHARS and len(around) > 2:
        around = around[:-1]
        text = _join(head, around, wishes, notes, room_part)
    while len(text) > LOOK_CHARS and wishes:
        wishes = wishes[1:]
        text = _join(head, around, wishes, notes, room_part)
    while len(text) > LOOK_CHARS and len(notes) > 1:
        notes = notes[1:]
        text = _join(head, around, wishes, notes, room_part)
    things, cut = sum(1 for line in room_part if line.startswith("#")), 0
    while len(text) > LOOK_CHARS and cut < things:
        cut += 1
        text = _join(head, around, wishes, notes, _room_cut(room_part, cut))
    if len(text) > LOOK_CHARS:
        body = text[: -len(LAST_LINE) - 1]
        text = body[: LOOK_CHARS - len(LAST_LINE) - 2] + "…\n" + LAST_LINE
    if len(text) < full:
        log.warning("World look cut chars=%d kept=%d limit=%d", full, len(text), LOOK_CHARS)
    return text


async def look_for_reply(settings: Any, store: Any, *, chat_id: int, now: float | None = None) -> str:
    """world_look in a reply: her notes from the store, then the text in a thread (the file can be 4 MB)."""
    now = time.time() if now is None else now
    rows: list[dict] = []
    if store is not None:
        try:
            # On the store's worker thread; a store without `run` (a test double) reads inline.
            runner = getattr(store, "run", None)
            rows = world_notes(store, now=now) if runner is None else await runner(world_notes, store, now=now)
        except NOTE_READ_ERRORS as exc:
            # A fallback: the text has the world without her notes.
            log.warning("World notes for a reply unavailable error=%s; the text has no notes", type(exc).__name__)
            rows = []
    return await asyncio.to_thread(look_text, settings, rows, now, opted_out_check(store), chat_id=chat_id)


@dataclass(frozen=True)
class Facts:
    """What `/world` shows, from the world file (her words as she wrote them)."""

    day: int
    clock: str
    weather: str
    # Where she is (the rule of `describe.place_here`), else the nearest named place: "" is home.
    place: str
    # Blocks from her to that place: 0 when she is at it.
    place_blocks: int
    goal: str
    wishes: tuple[str, ...]
    visits_today: int
    # Her named places, in the order of their numbers on the map.
    places: tuple[str, ...] = ()


def facts(world: engine.World, now: float, tz_offset: Zone, day_start: float) -> Facts:
    """The facts for the caption of `/world`. `day_start` is the start of her day (PLANNER_HOUR)."""
    when = clock(now, tz_offset)
    hour, minute = divmod(when.minute, 60)
    # The rule of where_text (world_look and a visit) first: home, then her places, within 2 blocks.
    here = place_name_here(world)
    if here is not None:
        place, blocks = here, 0
    else:
        x, y, _ = world.pos
        hx, hy, _ = world.home
        near = [("", distance(x, y, hx, hy))] + [(p["name"], distance(x, y, p["x"], p["y"])) for p in world.places]
        place, blocks = min(near, key=lambda pair: pair[1])
    return Facts(
        day=max(1, when.day - clock(world.created, tz_offset).day + 1),
        clock=f"{hour:02d}:{minute:02d}",
        weather=weather(world.seed, now, tz_offset),
        place=place,
        place_blocks=blocks,
        goal=world.goal,
        wishes=tuple(world.wishes),
        visits_today=sum(1 for t in world.visits if t >= day_start),
        places=tuple(p["name"] for p in world.places),
    )


# ---------------------------------------------------------------- the summary for her state
# The summary itself, its slot in process memory and its text are the record of her state (app/her_record.py).


def _when(value: Any) -> float:
    """A time from the world: a time of the engine (`world_facts.is_time`), else 0.0."""
    return float(value) if is_time(value) else 0.0


# What `summarize` can raise for a world in memory that is not as the engine makes it: a list that is not a
# list, a place without its fields, a value that `Summary` refuses.
SUMMARY_ERRORS = (TypeError, ValueError, KeyError)


def summarize(world: engine.World | None, settings: Any) -> Summary:
    """The summary of a world (None: there is no world file yet).

    Her goal, her wishes and the names of her places are words of the model (rule 4): a value that is not a
    string gives no words, and each text is one line, cut to the limit of the engine. A time that is not a
    finite number is 0.0. Her wishes are in the order of the engine (newest last) with the times of
    `engine.wish_times`; the newest MAX_WISHES are kept. Raises one of SUMMARY_ERRORS for a world whose
    lists or places are not as the engine makes them.
    """
    if world is None:
        return Summary()
    wishes = []
    for value, at in list(zip(world.wishes, engine.wish_times(world), strict=True))[-MAX_WISHES:]:
        wish = one_line(value, WISH_CHARS)
        if wish:
            wishes.append((wish, _when(at)))
    known = not real_world(settings)
    place = place_name_here(world) if known else None
    return Summary(
        last_visit=max((_when(t) for t in world.visits), default=0.0),
        place=None if place is None else one_line(place, NAME_CHARS),
        inside=world.inside is True and known,
        goal=one_line(world.goal, GOAL_CHARS),
        wishes=tuple(wishes),
        known=known,
    )


def keep_summary(world: engine.World | None, settings: Any) -> Summary | None:
    """Keep the summary of `world` in the record of her state (`her_record.remember`, in process memory): the
    world job calls this after its first read of the world file and after each save.

    It raises none of SUMMARY_ERRORS: a world that cannot be summarized gives one WARN line and no summary
    (her state then has no `where` and no `wants`), and the visit of the caller goes on.
    """
    try:
        found = summarize(world, settings)
    except SUMMARY_ERRORS as exc:
        log.warning("World summary unavailable error=%s; her state has no where and no wants", type(exc).__name__)
        clear_summary()
        return None
    remember(found)
    trace("world", "summary kept", last_visit=int(found.last_visit), place=trace_text(found.place),
          inside=found.inside, goal=trace_text(found.goal), wishes=len(found.wishes))
    return found
