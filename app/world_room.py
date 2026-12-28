"""Her room is the inside of her home in her world (2026-11-14).

Decision: her room is the inside of her home in her world.

- One truth: the things are in `room.json` only (app/room.py). The world file keeps only whether she is
  inside (`World.inside`). `look` inside her home, `world_look` in a reply and `room_look` in a reply read
  the same file with the same code (`room.describe`).
- `RoomDoor` is the door that the engine uses in a visit (app/world/inside.py): look, place, move and
  remove with the checks of app/room.py. With ROOM_ENABLED=false there is no door, and her home has no inside.
- Model output is untrusted (rule 4): in a visit, a `name` or a `note` that is not a string, or that is
  longer than the limit of the room, is refused (a reply cuts a long name; a visit refuses it, as a sign or
  a place name). The words check of the visit (muted names, instruction text) and the check of the room
  both run. Numbers are checked by app/room.py (finite, in the room).
- A visit reads no chat text: a thing that she put in during a reply shows only its kind in a visit
  (`room.shown`). A reply also shows words from that chat, except for a member who used /forgetme
  (rule 1; `room.opted_out_check`).
- The window of her room shows the hour and the weather of her world, also in `room_look`.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import room
from . import world as engine
from .config import local_zone
from .refusal import Refusal
from .world.common import refuse
from .world.gen import MAX_SEED
from .world.state import FILE_NAME, MAX_FILE_BYTES, RECORD_FILE, TERRAIN_FILE, read_record
from .world_facts import TIME_LIMIT, real_world

log = logging.getLogger(__name__)

# The words that a visit can give for a thing: the limits of app/room.py.
WORDS = (("name", room.NAME_CHARS), ("note", room.NOTE_CHARS))


def door(settings: Any) -> RoomDoor | None:
    """The door of her room for a visit, or None when the room is off (ROOM_ENABLED=false)."""
    return RoomDoor(settings) if getattr(settings, "room_enabled", False) else None


def _as_world(result: str | Refusal) -> str:
    """A result of app/room.py as a result of her world: a refusal starts with NOT_DONE."""
    if isinstance(result, Refusal):
        text = result.text.replace("(room_look)", "(look)")
        return refuse(text.removeprefix(room.NOT_CHANGED).lstrip(": ").strip())
    return result.replace("(room_look)", "(look)")


def _words_refused(args: dict, check: Callable[[str], str] | None) -> str:
    """The reason when a name or a note from the model cannot go into her room, else ""."""
    for key, limit in WORDS:
        if key not in args:
            continue
        value = args[key]
        if not isinstance(value, str):
            return f"`{key}` is words in one line, at most {limit} characters."
        text = " ".join(value.split())
        if len(text) > limit:
            return f"`{key}` is at most {limit} characters."
        reason = check(text) if check and text else ""
        if reason:
            return reason
    return ""


@dataclass(frozen=True)
class RoomDoor:
    """Her room, for the engine in a visit (app/world/inside.py: the Door protocol). Never raises."""

    settings: Any
    # The things with `item` that this visit took out: they go back if the save of her world fails.
    taken: list[dict] = field(default_factory=list)

    def _things(self) -> list[dict] | None:
        try:
            return room.shown(room.read_locked(self.settings), self.settings)
        except (room.RoomUnreadable, OSError) as exc:
            log.warning("Room unavailable for her world type=%s", type(exc).__name__)
            return None

    def look(self, window: str) -> str:
        things = self._things()
        if things is None:
            return room.UNAVAILABLE
        return room.describe(things, window)

    def count(self) -> int | None:
        things = self._things()
        return None if things is None else len(things)

    def find(self, number: Any) -> dict | None:
        wanted = room.target(number)
        if not isinstance(wanted, int):
            return None
        return next((t for t in self._things() or [] if t["id"] == wanted), None)

    def change(self, action: str, args: dict, *, item: str, now: float,
               check: Callable[[str], str] | None) -> tuple[str, dict | None]:
        args = {k: v for k, v in args.items() if k != "item"}
        if action == "place":
            reason = _words_refused(args, check)
            if reason:
                return refuse(reason), None
        extra = {"from": room.FROM_WORLD, **({"item": item} if item else {})}
        # The one rule for her words in each text of a visit (room.shown): the look, and each result and refusal.
        text, thing = room.change_thing(self.settings, {**args, "action": action}, writer=room.WRITER_VISIT, now=now,
                                        extra=extra, bag=True)
        if action == "remove" and thing is not None and thing.get("item"):
            self.taken.append(thing)
        return _as_world(text), room.shown([thing], self.settings)[0] if thing is not None else None

    def put_back(self) -> int:
        """The things with `item` that this visit took out, back in her room: the save of her world failed,
        so her bag does not have them. Returns how many went back."""
        back = room.put_back(self.settings, self.taken)
        self.taken.clear()
        return back


# The seed and the time of making of each world file, by its path, with the mtime and size that they are from:
# a reply reads the file again only when it changed (a visit writes it about 12 times a day).
_CLOCKS: dict[str, tuple[tuple[int, int], tuple[int, float] | None]] = {}
_CLOCKS_LOCK = threading.Lock()


def _read_clock(path: str) -> tuple[int, float]:
    """The seed and `created` of a world file. Raises WorldUnreadable or OSError."""
    if os.path.basename(path) == RECORD_FILE:
        record = read_record(Path(path).parent)
        return record.map_history.seed, record.created
    with open(path, "rb") as handle:
        raw = handle.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise engine.WorldUnreadable("size")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise engine.WorldUnreadable(type(exc).__name__) from exc
    seed = data.get("seed") if isinstance(data, dict) else None
    created = data.get("created") if isinstance(data, dict) else None
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed < MAX_SEED:
        raise engine.WorldUnreadable("shape:seed")
    if isinstance(created, bool) or not isinstance(created, (int, float)) or not 0 <= created < TIME_LIMIT:
        raise engine.WorldUnreadable("shape:created")
    return seed, float(created)


def window_line(settings: Any, now: float) -> str:
    """The window of her room in a reply: the hour and the weather of her world ("" with no world, or with a real one).

    Reads only the seed and the time of making, once for each version of the file. A file that cannot be
    read gives one WARN line, and no line again until the file changes.
    """
    if not getattr(settings, "world_enabled", False) or real_world(settings):
        return ""
    folder = engine.world_dir(settings)
    path = os.path.join(folder, RECORD_FILE)
    if not os.path.lexists(path) and not os.path.lexists(os.path.join(folder, TERRAIN_FILE)):
        path = os.path.join(folder, FILE_NAME)
    try:
        info = os.stat(path)
        stamp = (info.st_mtime_ns, info.st_size)
    except FileNotFoundError:
        if os.path.basename(path) != RECORD_FILE:
            return ""
        # Cache a missing record like an unreadable one until a new file appears.
        stamp = (-1, -1)
    except OSError as exc:
        log.warning("World for the room window unavailable type=%s", type(exc).__name__)
        return ""
    with _CLOCKS_LOCK:
        kept = _CLOCKS.get(path)
        if kept is None or kept[0] != stamp:
            try:
                value: tuple[int, float] | None = _read_clock(path)
            except (engine.WorldUnreadable, OSError) as exc:
                log.warning("World for the room window unavailable type=%s; no line again until the file changes",
                            engine.file_error(exc))
                value = None
            kept = _CLOCKS[path] = (stamp, value)
    if kept[1] is None:
        return ""
    seed, created = kept[1]
    return engine.window_of(seed, created, now, local_zone(settings))


def room_for_reply(settings: Any, hidden: Callable[[int], bool], now: float | None = None,
                   window: str | None = None, *, chat_id: int = 0) -> str:
    """`room_look` in a reply, and the room in `world_look`: the same text. Never raises.

    `window` is the line of the window when the caller has the world already; None reads it.
    """
    now = time.time() if now is None else now
    return room.look(settings, hidden, window_line(settings, now) if window is None else window, chat_id=chat_id)
