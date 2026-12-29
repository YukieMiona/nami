"""What can go to her body, and what can come back (`ops/world-body/README.md`, "The body").

`read_action` makes an `Action` from the arguments that a model gave, or gives an `Outcome` that is `refused`.
`read_data` makes the typed data of one answer. Each value comes from the other side of a socket, so it has a closed form:
a number in a range, or a name of a block or an item (`NAME`). No other text gets through: no chat, no sign, no name that a
player gave. An answer that does not fit its action raises `BadAnswer`; `app/world_body.py` makes `unknown` of it.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import MISSING, dataclass, fields

NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")  # a block or an item, with no namespace
FAR = 30_000_000  # the border of a world
RANGES = {"x": (-FAR, FAR), "y": (-2048, 2047), "z": (-FAR, FAR), "count": (1, 64)}
RANGES |= {f"to_{key}": RANGES[key] for key in "xyz"}
COUNT_MAX = 9999  # more than her bag holds, and more than the cells that `look` reads
NAMES_MAX = 40  # the slots of her bag, and the kinds in one answer

_CELL = ("x", "y", "z")
WANTS = {"look": (), "walk": _CELL, "dig": (*_CELL, "block"), "collect": (), "place": (*_CELL, "block"),
         "build": (*_CELL, "to_x", "to_y", "to_z", "block"), "recipe": ("item", "count"), "craft": ("item", "count")}

Cell = tuple[int, int, int]
Counts = dict[str, int]


class BadAnswer(Exception):
    """The answer does not fit the request."""


@dataclass(frozen=True)
class Action:
    """One request that the body can get. `read_action` makes it."""

    name: str
    args: dict[str, int | str]


@dataclass(frozen=True)
class Place:
    """Where she is and what she has. The data of `open` and `walk`."""

    at: tuple[float, float, float]
    cell: Cell
    health: float
    food: int
    time: int | None
    hand: str | None
    bag: Counts


@dataclass(frozen=True)
class Kind:
    """One kind of block in sight: its nearest cell. With `sure` false, the name can stand for another block."""

    name: str
    at: Cell
    count: int
    sure: bool


@dataclass(frozen=True)
class Look(Place):
    blocks: tuple[Kind, ...]
    more: int


@dataclass(frozen=True)
class Collected(Place):
    gained: Counts
    left: tuple[str, ...]
    more: int


@dataclass(frozen=True)
class Crafted(Place):
    gained: Counts
    used: Counts
    lost: tuple[str, ...]
    offered: str | None = None


@dataclass(frozen=True)
class Changed:
    """The cell of a `dig` or a `place`, before and after."""

    cell: Cell
    was: str
    now: str
    axis: str | None = None


@dataclass(frozen=True)
class Built:
    """The cells of a `build`: how many got the block now, had it before, and are not done."""

    block: str
    placed: int
    had: int
    undone: int


@dataclass(frozen=True)
class Found:
    """What the cell of a refused `dig` or `place` has."""

    now: str


@dataclass(frozen=True)
class Recipe:
    needs: Counts
    missing: Counts
    makes: int
    table: str


Data = Place | Changed | Built | Found | Recipe


@dataclass(frozen=True)
class Outcome:
    """What is known about one request: `ok`, `refused` (nothing was done), `partial`, or `unknown` (possibly done)."""

    status: str
    reason: str = ""
    data: Data | None = None


def read_action(name: object, args: object) -> Action | Outcome:
    """The request for this action. Model output is untrusted, so nothing is changed to fit: `"3"` and `3.0` are no integer."""
    if type(name) is not str or name not in WANTS:
        return Outcome("refused", "unknown_action")
    if type(args) is not dict or args.keys() != set(WANTS[name]):
        return Outcome("refused", "bad_args")
    for key, value in args.items():
        if not (_in_range(value, *RANGES[key]) if key in RANGES else _is_name(value)):
            return Outcome("refused", f"bad_{key}")
    return Action(name, dict(args))  # the caller can change its own


def _in_range(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _is_name(value: object) -> bool:
    return type(value) is str and NAME.fullmatch(value) is not None


def _need(good: bool) -> None:
    if not good:
        raise BadAnswer


def _whole(low: int, high: int) -> Callable:
    def read(value: object) -> int:
        _need(_in_range(value, low, high))
        return value
    return read


def _real(low: float, high: float) -> Callable:
    def read(value: object) -> float:
        _need(type(value) in (int, float) and low <= value <= high)  # NaN is in no range
        return value
    return read


def _one_of(*words: str) -> Callable:
    def read(value: object) -> str:
        _need(type(value) is str and value in words)
        return value
    return read


def _list_of(read_one: Callable, least: int, most: int) -> Callable:
    def read(value: object) -> tuple:
        _need(type(value) is list and least <= len(value) <= most)
        return tuple(read_one(each) for each in value)
    return read


def _or_none(read_one: Callable) -> Callable:
    return lambda value: None if value is None else read_one(value)


def _name(value: object) -> str:
    _need(_is_name(value))
    return value


def _counts(value: object) -> Counts:
    _need(type(value) is dict and len(value) <= NAMES_MAX)
    return {_name(name): _count(count) for name, count in value.items()}


def _kind(value: object) -> Kind:
    _need(type(value) is dict and value.keys() == {"name", "at", "count", "sure"} and type(value["sure"]) is bool)
    return Kind(_name(value["name"]), _cell(value["at"]), _count(value["count"]), value["sure"])


_count, _cell = _whole(1, COUNT_MAX), _list_of(_whole(-FAR, FAR), 3, 3)
_names = _list_of(_name, 0, NAMES_MAX)
# A field has the same meaning in each answer.
READ: dict[str, Callable] = {
    "at": _list_of(_real(-FAR, FAR), 3, 3), "cell": _cell, "health": _real(0, 1024), "food": _whole(0, 20),
    "time": _or_none(_whole(0, 23999)), "hand": _or_none(_name), "bag": _counts, "blocks": _list_of(_kind, 0, NAMES_MAX),
    "more": _whole(0, COUNT_MAX), "gained": _counts, "used": _counts, "left": _names, "lost": _names,
    "offered": _or_none(_name), "was": _name, "now": _name,
    "block": _name, "placed": _whole(0, COUNT_MAX), "had": _whole(0, COUNT_MAX), "undone": _whole(0, COUNT_MAX),
    "axis": _one_of("x", "y", "z"), "needs": _counts, "missing": _counts, "makes": _count,
    "table": _one_of("none", "near", "missing"),
}
# The data of each answer. A `refused` can also have none, and `close` has none.
SHAPES: dict[tuple[str, str], tuple[type, ...]] = {
    ("open", "ok"): (Place,), ("look", "ok"): (Look,), ("recipe", "ok"): (Recipe,),
    ("walk", "ok"): (Place,), ("walk", "partial"): (Place,), ("walk", "refused"): (Place,),
    ("dig", "ok"): (Changed,), ("dig", "refused"): (Found,), ("place", "ok"): (Changed,), ("place", "refused"): (Found,),
    ("build", "ok"): (Built,), ("build", "partial"): (Built,), ("build", "refused"): (Built,),
    ("collect", "ok"): (Collected,), ("collect", "partial"): (Collected,), ("collect", "refused"): (Collected,),
    ("craft", "ok"): (Crafted,), ("craft", "partial"): (Crafted,), ("craft", "refused"): (Crafted, Recipe),
}


def read_data(name: str, args: dict, status: str, raw: dict) -> Data | None:
    """The data of an answer to `open`, `close` or an action. BadAnswer when a field is missing, wrong or not known."""
    if not raw and (status == "refused" or (name, status) == ("close", "ok")):
        return None
    for shape in SHAPES.get((name, status), ()):
        must = {field.name for field in fields(shape) if field.default is MISSING}
        if must <= raw.keys() <= {field.name for field in fields(shape)}:
            data = shape(**{key: READ[key](value) for key, value in raw.items()})
            _need(_agrees(name, args, status, data))
            return data
    raise BadAnswer


def _agrees(name: str, args: dict, status: str, data: Data) -> bool:
    """An `ok` tells of the thing that was asked, all of it. With a `refused`, nothing moved."""
    if isinstance(data, Built):
        cells = math.prod(abs(args[key] - args[f"to_{key}"]) + 1 for key in _CELL)
        right = "ok" if not data.undone else "partial" if data.placed else "refused"
        return data.block == args["block"] and data.placed + data.had + data.undone == cells and status == right
    if status == "refused":
        return not any(getattr(data, key, None) for key in ("gained", "used", "lost"))
    if status == "partial" or name in ("open", "look"):
        return True
    if name == "collect":
        return bool(data.gained) and not data.left and not data.more
    if name == "craft":
        return data.gained.get(args["item"], 0) >= args["count"] and not data.lost
    if name == "recipe":
        return data.makes >= args["count"]
    if data.cell != (args["x"], args["y"], args["z"]):
        return False
    if name == "dig":
        return data.was == args["block"] != data.now
    return name == "walk" or data.now == args["block"]
