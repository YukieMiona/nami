"""Her room (2026-11-10 and 2026-11-11).

She asked for a space that is fully her own. Decision: this is
not a folder: it is a simulated room. The room is data that only she changes.
It is a box of ROOM_X by ROOM_Y metres. She starts with an empty room and
furnishes it herself.

- The room is one file, `room.json` in ROOM_DIR (default `<DATA_DIR>/room`).
  The model never gives a path.
- She has two tools, only with ROOM_ENABLED: `room_look` (what is in the room
  and where) and `room_change` (place, move or remove one thing).
- A thing has a kind from KINDS, her own name for it, a position on the grid,
  a turn, a colour from COLOURS and a short note of hers. A thing of the kind
  `thing` has only her words, so she can have things that the list of kinds
  does not know.
- Large things stand on the floor and cannot stand in each other. A rug lies
  under other things. A small thing lies on the floor or on a thing with a
  top (a desk, a shelf, a bed). A poster hangs on a wall.
- Model output is untrusted: each value is checked, a number must be finite,
  and a name or a note with a muted name or with text that looks like an
  instruction is refused, because her prompts show these words later.
- A file that cannot be read is never written again by this code: her room is
  not replaced by an empty one.
- A thing placed in a reply records its source chat and the one member she answered
  (0 when there is none, or more than one). A move changes neither. Other chats
  see only the kind in place of her words. The same applies after /forgetme (rule 1).
- No member can call the tools, and nothing here is a shell or a file tool:
  the code writes only this one file (rule 8 of AGENTS.md).
- The room is also the inside of her home in her world of blocks (app/world_room.py). A thing that she put in during a visit records
  `"from": "world"`, and `"item"` when it came from her bag there. A visit
  shows her words only for those things: a name from a reply can come from a
  chat, and a visit reads no chat text.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable
from typing import Any

from .input_checks import thought_text_blocked
from .names import FoldedMutedNames
from .refusal import Refusal
from .trace import trace
from .world_facts import real_world

log = logging.getLogger(__name__)

ROOM_X = 6.0
ROOM_Y = 4.0
# The middle of a thing is on steps of STEP, so a thing of 0.5 metres can stand against a wall.
STEP = 0.25
MAX_THINGS = 60
# A number from the model or from the file is a position or a turn: never larger than this.
NUMBER_LIMIT = 1000.0
ID_LIMIT = 10**9
NAME_CHARS = 40
NOTE_CHARS = 120
FILE_NAME = "room.json"
# The first words of a refused change (a `Refusal`), which she reads.
NOT_CHANGED = "Not changed"
FLOOR = "floor"
WALL = "wall"

# kind: (size along x, size along y, in metres; it has a top that holds small things; where it can be)
# A size of 0 is a small thing: it takes no place on the floor.
KINDS: dict[str, tuple[float, float, bool, str]] = {
    "bed": (2.0, 1.0, True, FLOOR),
    "desk": (1.5, 1.0, True, FLOOR),
    "chair": (0.5, 0.5, False, FLOOR),
    "shelf": (1.0, 0.5, True, FLOOR),
    "lamp": (0.5, 0.5, False, FLOOR),
    "plant": (0.5, 0.5, False, FLOOR),
    "rug": (2.0, 1.5, False, FLOOR),
    "poster": (0.0, 0.0, False, WALL),
    "cup": (0.0, 0.0, False, "top"),
    "book": (0.0, 0.0, False, "top"),
    "thing": (0.0, 0.0, False, "top"),
}
COLOURS = (
    "white", "black", "grey", "brown", "beige", "red", "orange", "yellow",
    "green", "teal", "blue", "navy", "purple", "pink", "wood",
)
TURNS = (0, 90, 180, 270)
WALLS = ("north", "south", "east", "west")
# `from` of a thing that she put in during a visit to her world (app/world_room.py).
FROM_WORLD = "world"
ITEM_CHARS = 32

# The words that make a turn about her room: the reply offers room_look and room_change only
# then. One list for the 4 locales, because a member can write in any of them. Chinese and Japanese
# words match as parts of the text. A word that is often part of other words is not in the list:
# 床 (起床), 机 (机器人), 布置 and 佈置 (布置作业), ラグ (フラグ, タイムラグ). The furniture words
# catch a follow-up that names no room ("那放张小床吧").
ROOM_WORDS_CJK = (
    # zh
    "房间", "屋子", "屋里", "卧室", "家具", "摆设", "装修", "书架", "书桌", "地毯", "海报", "台灯", "盆栽",
    "床上", "小床", "桌子", "椅子", "沙发", "窗帘", "衣柜", "柜子", "家里", "你家",
    # zh-tw
    "房間", "屋裡", "臥室", "傢俱", "擺設", "裝修", "書架", "書桌", "海報", "檯燈", "台燈",
    "沙發", "窗簾", "衣櫃", "櫃子", "家裡", "妳家",
    # ja
    "部屋", "寝室", "模様替え", "インテリア", "本棚", "ベッド", "ポスター", "観葉植物", "ソファ", "カーテン",
    "クッション", "机の上",
)
# English: a bare "room" or "desk" is in many other talks, so an English word counts only after
# "your", "her", "my", "ur", "a" or "the" ("your room", "a lamp"). Some words count alone.
ROOM_WORDS_EN = (
    "room", "bedroom", "desk", "bed", "chair", "sofa", "couch", "lamp", "shelf", "bookshelf", "rug",
    "poster", "plant", "curtains", "furniture", "walls", "window",
)
ROOM_WORDS_EN_ALONE = ("bedroom", "bookshelf", "furniture", "decorate", "redecorate")
_ROOM_EN_RE = re.compile(
    r"\b(?:(?:your|her|my|ur|a|the)\s+(?:own\s+)?(?:" + "|".join(ROOM_WORDS_EN) + r")s?"
    r"|(?:" + "|".join(ROOM_WORDS_EN_ALONE) + r"))\b",
    re.IGNORECASE,
)


def mentions_room(text: Any) -> bool:
    """True when `text` has a word of ROOM_WORDS_CJK, a word of ROOM_WORDS_EN after "your", "her", "my", "ur",
    "a" or "the", or a word of ROOM_WORDS_EN_ALONE. Not a string: False."""
    if not isinstance(text, str) or not text:
        return False
    return any(word in text for word in ROOM_WORDS_CJK) or bool(_ROOM_EN_RE.search(text))


ROOM_NOTE = (
    "You have your own room (room_look, room_change). It is yours: you decide what is in it and where, "
    "for your own reasons, and nobody else can change it. It starts empty. You do not need to say in the "
    "chat that you changed it."
)

ROOM_LOOK = {
    "type": "function",
    "function": {
        "name": "room_look",
        "description": "Look at your own room: what is in it and where each thing is.",
        "parameters": {"type": "object", "properties": {}},
    },
}

ROOM_CHANGE = {
    "type": "function",
    "function": {
        "name": "room_change",
        # That the room is hers and when she changes it is in ROOM_NOTE (one text for each fact).
        "description": (
            f"Place, move or remove one thing. The room is {ROOM_X:g} by {ROOM_Y:g} metres: x and y are the middle "
            f"of the thing, x from 0 (west wall) to {ROOM_X:g}, y from 0 (south wall, door) to {ROOM_Y:g} (north "
            f"wall, window), in steps of {STEP:g}. Never put a person's name or private details in a name or a note."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["place", "move", "remove"]},
                "id": {"type": "integer", "description": "For move and remove (room_look)."},
                "kind": {"type": "string", "enum": list(KINDS), "description": "For place."},
                "name": {"type": "string", "description": f"For place; at most {NAME_CHARS} characters."},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "turn": {"type": "integer", "enum": list(TURNS), "description": "90 turns a long thing along y."},
                "on": {
                    "type": "string",
                    "description": (
                        "`floor`; the id of a thing with a top (desk, shelf, bed) for a cup, book or thing; "
                        "a wall (north, south, east, west) for a poster."
                    ),
                },
                "colour": {"type": "string", "enum": list(COLOURS)},
                "note": {"type": "string", "description": f"Your short note; at most {NOTE_CHARS} characters."},
            },
            "required": ["action"],
        },
    },
}

# Read-check-write must not interleave: several chats can change the room at once.
_LOCK = threading.Lock()


class RoomUnreadable(Exception):
    """The room file is there, and it is not a room that this code wrote."""


def room_dir(settings: Any) -> str:
    """ROOM_DIR, or `<DATA_DIR>/room`."""
    return getattr(settings, "room_dir", "") or os.path.join(getattr(settings, "data_dir", "/data"), "room")


def _one_line(value: Any, limit: int) -> str:
    """Her words for a name or a note: one line, no control characters. Not a string: no words."""
    if not isinstance(value, str):
        return ""
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", value).split())[:limit]


def _number(value: Any, limit: float = NUMBER_LIMIT) -> bool:
    """A number with a size that a room can have. Not a boolean, not inf or NaN, not a number of 400 digits."""
    return not isinstance(value, bool) and isinstance(value, (int, float)) and -limit < value < limit


def _on_grid(value: Any) -> float | None:
    """A position in steps of STEP (a half goes up), or None when the value is not a usable number."""
    if not _number(value):
        return None
    return math.floor(float(value) / STEP + 0.5) * STEP


def _size(thing: dict) -> tuple[float, float]:
    width, depth = KINDS[thing["kind"]][:2]
    return (depth, width) if thing["turn"] in (90, 270) else (width, depth)


def _box(thing: dict) -> tuple[float, float, float, float]:
    width, depth = _size(thing)
    return thing["x"] - width / 2, thing["y"] - depth / 2, thing["x"] + width / 2, thing["y"] + depth / 2


def _valid(thing: Any) -> bool:
    """A thing as this code writes it. A file from a different source can hold anything."""
    if not isinstance(thing, dict) or not isinstance(thing.get("kind"), str) or thing["kind"] not in KINDS:
        return False
    if not all(_number(thing.get(key)) for key in ("x", "y", "turn")) or not _number(thing.get("id"), ID_LIMIT):
        return False
    return (
        isinstance(thing["id"], int)
        and thing["id"] > 0
        and isinstance(thing.get("by", 0), int)
        and not isinstance(thing.get("by", 0), bool)
        and thing["turn"] in TURNS
        and isinstance(thing.get("name"), str)
        and isinstance(thing.get("note"), str)
        and thing.get("colour") in COLOURS
        and isinstance(thing.get("on"), (str, int))
        and not isinstance(thing.get("on"), bool)
        # Optional: a thing from a visit (app/world_room.py).
        and thing.get("from", FROM_WORLD) == FROM_WORLD
        and isinstance(thing.get("item", ""), str)
        and len(thing.get("item", "")) <= ITEM_CHARS
    )


def _read(settings: Any) -> tuple[list[dict], int]:
    """The things in her room, and the number for the next new thing. No file: an empty room.

    Raises RoomUnreadable for a file that is not a room, and OSError for a file that cannot be read.
    """
    path = os.path.join(room_dir(settings), FILE_NAME)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return [], 1
    except (ValueError, RecursionError) as exc:
        raise RoomUnreadable(type(exc).__name__) from exc
    things = data.get("things") if isinstance(data, dict) else None
    if not isinstance(things, list) or len(things) > MAX_THINGS or not all(_valid(t) for t in things):
        raise RoomUnreadable("shape")
    # A number is never used again, also after the thing with the largest number is removed.
    after = max((t["id"] for t in things), default=0) + 1
    kept = data.get("next")
    return things, max(after, kept) if _number(kept, ID_LIMIT) and isinstance(kept, int) else after


def load(settings: Any) -> list[dict]:
    """The things in her room, in the order she added them (see `_read`)."""
    return _read(settings)[0]


# The writers of the room file. Each write names one: `_save` is the only code that writes the file.
WRITER_REPLY = "reply"  # the tool room_change in a reply (app/tools.py)
WRITER_VISIT = "visit"  # an action of a visit to her world (app/world_room.py)
WRITER_VISIT_BACK = "visit_back"  # things of a visit put back after a failed save of her world
WRITERS = (WRITER_REPLY, WRITER_VISIT, WRITER_VISIT_BACK)


def _save(settings: Any, things: list[dict], next_id: int, writer: str) -> None:
    """The one write of `room.json`. `writer` is one of WRITERS; it goes to the `world` trace, with no text."""
    if writer not in WRITERS:
        raise ValueError(f"unknown room writer: {writer!r}")
    folder = room_dir(settings)
    # Mode 700 only for a folder that this code makes: ROOM_DIR can be a folder that other programs read.
    os.makedirs(folder, mode=0o700, exist_ok=True)
    path = os.path.join(folder, FILE_NAME)
    fd, temp = tempfile.mkstemp(prefix=f"{FILE_NAME}.", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "next": next_id, "things": things}, handle, ensure_ascii=False, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        # One step: a reader sees the old room or the new one, never a part.
        os.replace(temp, path)
        trace("world", "Room written", writer=writer, things=len(things), next=next_id)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def _where(thing: dict, things: list[dict]) -> str:
    on = thing["on"]
    if on == FLOOR:
        return f"on the floor at x={thing['x']:g}, y={thing['y']:g}" + (f", turned {thing['turn']}" if thing["turn"] else "")
    if on in WALLS:
        return f"on the {on} wall"
    under = next((t for t in things if t["id"] == on), None)
    return f"on #{on} ({under['name']})" if under else "on the floor"


def shown(
    things: list[dict], settings: Any, *, hidden: Callable[[int], bool] | None = None,
    chat_id: int = 0, owner_view: bool = False,
) -> list[dict]:
    """Filter the whole room before a look or a change result: a support can have a private name too.

    With no chat, only visit words are visible. Only the control app can show words of unknown origin.
    The member and muted name filters apply to the owner view too.
    """
    moves = dict(getattr(settings, "moved_groups", ()))

    muted = FoldedMutedNames(settings)

    def visible(t: dict) -> bool:
        by = t.get("by", 0)
        if not owner_view:
            if t.get("from") == FROM_WORLD:
                if "chat_id" in t or by:
                    return False
            else:
                source = t.get("chat_id")
                # A boolean or float can equal an integer ID. Never infer a source from the member.
                if type(source) is not int or not source or type(chat_id) is not int or moves.get(source, source) != chat_id:
                    return False
        return (not by or (hidden is not None and not hidden(by))) and not muted.matches(f"{t['name']} {t['note']}")

    result = []
    for thing in things:
        view = {key: value for key, value in thing.items() if key not in ("chat_id", "by")}
        if not visible(thing):
            view.update(name=thing["kind"], note="")
        result.append(view)
    return result


def describe(things: list[dict], window: str = "") -> str:
    """Her room in words, for `room_look`. The names and notes are her own earlier words.

    `window` is one line of what the window shows (the hour and the weather of her world), or "".
    """
    head = (
        f"Your room is {ROOM_X:g} by {ROOM_Y:g} metres. The door is in the south wall (y=0), "
        f"the window is in the north wall (y={ROOM_Y:g})."
    ) + (f"\n{window}\n" if window else " ")
    if not things:
        return f"{head}It is empty: nothing is in it yet."
    lines = [
        f"#{t['id']} {t['kind']} \"{t['name']}\", {t['colour']}, {_where(t, things)}" + (f" (your note: {t['note']})" if t["note"] else "")
        for t in things
    ]
    return f"{head}{len(things)} of at most {MAX_THINGS} things:\n" + "\n".join(lines)


def _placed(things: list[dict], thing: dict) -> str:
    """"" when `thing` can be where it is; else the reason. `things` does not hold `thing`."""
    kind = thing["kind"]
    width, depth, _, home = KINDS[kind]
    on = thing["on"]
    if home == WALL:
        return "" if on in WALLS else f"a {kind} hangs on a wall: give `on` as north, south, east or west."
    if on in WALLS:
        return f"only a poster hangs on a wall; a {kind} cannot."
    if on != FLOOR:
        if home != "top":
            return f"a {kind} stands on the floor."
        under = next((t for t in things if t["id"] == on), None)
        if under is None:
            return f"there is no thing #{on} in the room."
        if not KINDS[under["kind"]][2]:
            return f"a {under['kind']} has no top to put things on."
        return ""
    if thing["x"] is None or thing["y"] is None:
        return "give x and y for a thing on the floor."
    left, low, right, high = _box(thing)
    if left < 0 or low < 0 or right > ROOM_X or high > ROOM_Y:
        return f"it does not fit there: the room is {ROOM_X:g} by {ROOM_Y:g} metres and the {kind} is {width:g} by {depth:g}."
    if not width or kind == "rug":
        return ""
    for other in things:
        if other["on"] != FLOOR or other["kind"] == "rug" or not KINDS[other["kind"]][0]:
            continue
        o_left, o_low, o_right, o_high = _box(other)
        if left < o_right and o_left < right and low < o_high and o_low < high:
            return f"#{other['id']} ({other['kind']}) is in the way there."
    return ""


def _target(value: Any) -> str | int | None:
    """`on` from the model: floor, a wall, or the number of a thing. None when it is something else."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value == int(value):
        return int(value)
    if isinstance(value, str):
        word = value.strip().lstrip("#").casefold()
        if word in (FLOOR, *WALLS):
            return word
        if word.isdigit() and len(word) < 6:
            return int(word)
    return None


def _words_refused(settings: Any, *words: str) -> str:
    muted = FoldedMutedNames(settings)
    for text in words:
        if muted.matches(text):
            return "the words have a name that you do not say."
        if text and thought_text_blocked(text):
            return "write the name and the note as plain words about the thing, with no private details."
    return ""


def change(
    settings: Any, args: Any, *, chat_id: int = 0, user_id: int = 0, now: float | None = None,
    hidden: Callable[[int], bool] | None = None,
) -> str | Refusal:
    """Place, move or remove one thing in a reply. Returns a short result for the model, or a `Refusal`. Never raises.

    `user_id` is the one member she answers (0 when there is none); a new thing records it. `hidden` is the
    /forgetme check for the words in the result (see `shown`). A thing from her bag in her world (`item`)
    is not removed here: she takes it out herself in a visit, and it goes back into her bag.
    """
    # Only placement consumes extra. Never take the source from the model or update it on a move.
    return change_thing(settings, args, writer=WRITER_REPLY, user_id=user_id, now=now,
                        extra={"chat_id": chat_id}, view=lambda t: shown(t, settings, hidden=hidden, chat_id=chat_id))[0]


def change_thing(
    settings: Any, args: Any, *, writer: str, user_id: int = 0, now: float | None = None, extra: dict | None = None,
    view: Callable[[list[dict]], list[dict]] | None = None, bag: bool = False,
) -> tuple[str | Refusal, dict | None]:
    """`change`, and the thing that was placed, moved or removed (None when nothing changed).

    `writer` is the caller (one of WRITERS), recorded by the write. `extra` goes into a new thing as it is (`from` and `item` of a visit, app/world_room.py). `view` gives the
    things as the text of the result can show them (`shown`); None hides each member's words. `bag`: the
    caller puts a thing with `item` back into her bag (a visit), so `remove` can take it out.
    """
    view = view or (lambda things: shown(things, settings))
    # A null from the model is a value that it did not give.
    args = {key: value for key, value in args.items() if value is not None} if isinstance(args, dict) else {}
    action = args.get("action")
    if action not in ("place", "move", "remove"):
        return Refusal(f"{NOT_CHANGED}: the action is place, move or remove."), None
    try:
        with _LOCK:
            things, next_id = _read(settings)
            before = {t["id"]: t for t in things}
            if action == "place":
                stamp = time.time() if now is None else now
                result, things = _place(settings, things, args, next_id, int(user_id or 0), stamp, extra or {}, view)
                next_id += 0 if isinstance(result, Refusal) else 1
            else:
                result, things = _move_or_remove(things, args, action, view, bag, stays=real_world(settings))
            if isinstance(result, Refusal):
                return result, None
            _save(settings, things, next_id, writer)
            after = {t["id"]: t for t in things}
            changed = next((t for i, t in after.items() if i not in before or t is not before[i]), None)
            return result, changed or next((t for i, t in before.items() if i not in after), None)
    except RoomUnreadable as exc:
        log.warning("Room file not readable reason=%s; it is left as it is", exc)
        return Refusal(f"{NOT_CHANGED}: your room cannot be opened right now."), None
    except OSError as exc:
        log.warning("Room unavailable: %s", type(exc).__name__)
        return Refusal(f"{NOT_CHANGED}: your room cannot be opened right now."), None


def _place(
    settings: Any, things: list[dict], args: dict, next_id: int, user_id: int, now: float, extra: dict,
    view: Callable[[list[dict]], list[dict]],
) -> tuple[str | Refusal, list[dict]]:
    kind = args.get("kind")
    if not isinstance(kind, str) or kind not in KINDS:
        return Refusal(f"{NOT_CHANGED}: the kind is one of {', '.join(KINDS)}."), things
    if len(things) >= MAX_THINGS:
        return Refusal(f"{NOT_CHANGED}: the room is full ({MAX_THINGS} things). Take a thing out first."), things
    name = _one_line(args.get("name"), NAME_CHARS) or kind
    note = _one_line(args.get("note"), NOTE_CHARS)
    refused = _words_refused(settings, name, note)
    if refused:
        return Refusal(f"{NOT_CHANGED}: {refused}"), things
    colour = args.get("colour", "white")
    if not isinstance(colour, str) or colour not in COLOURS:
        return Refusal(f"{NOT_CHANGED}: the colour is one of {', '.join(COLOURS)}."), things
    turn = args.get("turn", 0)
    if isinstance(turn, bool) or turn not in TURNS:
        return Refusal(f"{NOT_CHANGED}: the turn is 0, 90, 180 or 270."), things
    home = KINDS[kind][3]
    on = _target(args.get("on", FLOOR if home != WALL else None))
    if on is None:
        return Refusal(f"{NOT_CHANGED}: `on` is floor, a wall, or the number of a thing."), things
    thing = {
        "id": next_id,
        "kind": kind,
        "name": name,
        "x": _on_grid(args.get("x")),
        "y": _on_grid(args.get("y")),
        "turn": int(turn),
        "on": on,
        "colour": colour,
        "note": note,
        "added": int(now),
        "by": user_id,
        **extra,
    }
    reason = _placed(things, thing)
    if reason:
        return Refusal(f"{NOT_CHANGED}: {reason}"), things
    if on != FLOOR:
        # A thing on a top or on a wall has no place of its own on the grid.
        thing["x"], thing["y"] = 0.0, 0.0
    return f"Done. It is thing #{thing['id']} in your room, {_where(thing, view(things))}.", [*things, thing]


def _move_or_remove(
    things: list[dict], args: dict, action: str, view: Callable[[list[dict]], list[dict]], bag: bool, *, stays: bool = False
) -> tuple[str | Refusal, list[dict]]:
    number = _target(args.get("id"))
    thing = next((t for t in things if t["id"] == number), None) if isinstance(number, int) else None
    if thing is None:
        return Refusal(f"{NOT_CHANGED}: there is no thing with that number in the room. Look first (room_look)."), things
    rest = [t for t in things if t["id"] != thing["id"]]
    if action == "remove" and thing.get("item") and not bag:
        if stays:  # no visit goes to her home and her bag of that world now
            return Refusal(f"{NOT_CHANGED}: #{thing['id']} came from your bag in your world, so it stays in your room now."), things
        return Refusal(f"{NOT_CHANGED}: #{thing['id']} came from your bag in your world. Take it out there yourself, "
                       "in your home: then it goes back into your bag."), things
    if action == "remove":
        # What was on it goes to the floor where it stood.
        for other in rest:
            if other["on"] == thing["id"]:
                other["on"], other["x"], other["y"] = FLOOR, thing["x"], thing["y"]
        return f"Done. #{thing['id']} is out of your room.", rest
    moved = dict(thing)
    if "on" in args:
        on = _target(args.get("on"))
        if on is None or on == thing["id"]:
            return Refusal(f"{NOT_CHANGED}: `on` is floor, a wall, or the number of a different thing."), things
        moved["on"] = on
    elif thing["on"] != FLOOR and ("x" in args or "y" in args):
        # A position with no `on` is a position on the floor.
        moved["on"] = FLOOR
    if "turn" in args:
        turn = args.get("turn")
        if isinstance(turn, bool) or turn not in TURNS:
            return Refusal(f"{NOT_CHANGED}: the turn is 0, 90, 180 or 270."), things
        moved["turn"] = int(turn)
    if moved["on"] == FLOOR:
        for axis in ("x", "y"):
            if axis in args or thing["on"] != FLOOR:
                moved[axis] = _on_grid(args.get(axis))
    reason = _placed(rest, moved)
    if reason:
        return Refusal(f"{NOT_CHANGED}: {reason}"), things
    if moved["on"] != FLOOR:
        moved["x"], moved["y"] = 0.0, 0.0
    # Small things on its top go with it: they have no place of their own.
    return f"Done. #{thing['id']} is {_where(moved, view(rest))} now.", [moved if t["id"] == thing["id"] else t for t in things]


UNAVAILABLE = "Your room cannot be opened right now."


def look(settings: Any, hidden: Callable[[int], bool] | None = None, window: str = "", *, chat_id: int = 0) -> str:
    """Her room in words. Never raises.

    `hidden(user_id)` is true for a member whose words must not reach a prompt (/forgetme). With no
    `hidden`, each thing that records a member is shown without her words. `window`: see `describe`.
    """
    try:
        with _LOCK:
            things = load(settings)
        return describe(shown(things, settings, hidden=hidden, chat_id=chat_id), window)
    except (RoomUnreadable, OSError) as exc:
        log.warning("Room unavailable: %s", type(exc).__name__)
        return UNAVAILABLE


def read_locked(settings: Any) -> list[dict]:
    """The things, read under the lock of the room (see `_read` for the errors)."""
    with _LOCK:
        return load(settings)


def target(value: Any) -> str | int | None:
    """`on` or `id` from the model: floor, a wall, or the number of a thing (None: not usable)."""
    return _target(value)


def put_back(settings: Any, things: list[dict], *, writer: str = WRITER_VISIT_BACK) -> int:
    """Things that a visit took out of her room, back in it (by their numbers; a number that is in the room
    again is left out, and the room keeps at most MAX_THINGS). Returns how many went back. Never raises."""
    if not things:
        return 0
    try:
        with _LOCK:
            now_things, next_id = _read(settings)
            ids = {t["id"] for t in now_things}
            back = [t for t in things if t["id"] not in ids][: max(0, MAX_THINGS - len(now_things))]
            if back:
                _save(settings, [*now_things, *back], next_id, writer)
            return len(back)
    except (RoomUnreadable, OSError) as exc:
        log.warning("Room things not put back count=%d type=%s", len(things), type(exc).__name__)
        return 0


def opted_out_check(store: Any) -> Callable[[int], bool]:
    """`hidden` for `look` in a reply: true for a member who used /forgetme (rule 1).

    A read error hides the words: a member who used /forgetme must not reach a prompt.
    """

    def hidden(user_id: int) -> bool:
        try:
            return store is None or bool(store.forgetme.opted_out(user_id))
        except (sqlite3.Error, RuntimeError) as exc:
            log.info("Opt-out read for the room unavailable: %s", type(exc).__name__)
            return True

    return hidden
