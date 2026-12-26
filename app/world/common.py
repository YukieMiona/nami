"""Shared parts of the actions: the context of one action, refusals, and the aim at a block."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..local_time import Zone
from .args import COMPASS, direction, whole
from .blocks import SIZE_Z
from .gen import inside
from .state import FACINGS, World

# A refused action starts with this. The model reads why, and can try again.
NOT_DONE = "Not done"
REACH = 3


@dataclass(frozen=True)
class Ctx:
    now: float
    tz_offset: Zone
    # Returns "" for words that she can write, else the reason. The caller gives it (for example the
    # muted names and the instruction check of the bot); with no check, all one-line words pass.
    words_check: Callable[[str], str] | None = None
    # The door of her room (app/world/inside.py, app/world_room.py); None: her home has no inside.
    room: Any = None


def refuse(reason: str) -> str:
    return f"{NOT_DONE}: {reason}"


def refused(text: str) -> bool:
    return text.startswith(NOT_DONE)


def words_refused(ctx: Ctx, *texts: str) -> str:
    """The reason when one of her texts cannot be written, else ""."""
    if ctx.words_check is None:
        return ""
    for text in texts:
        if text:
            reason = ctx.words_check(text)
            if reason:
                return reason
    return ""


def face(world: World, way: str) -> None:
    """She turns to a compass direction (a diagonal turns her to its north or south part)."""
    if way in FACINGS:
        world.facing = way
    elif way.startswith(("north", "south")):
        world.facing = "north" if way.startswith("north") else "south"


@dataclass(frozen=True)
class Aim:
    x: int
    y: int
    z: int
    # Words for where it is from her: `1 block north, at your feet`.
    where: str


LEVELS = {-2: "two below your feet", -1: "the ground", 0: "at your feet", 1: "at your eyes",
           2: "above your head", 3: "high above"}


def aim(world: World, a: dict, default_height: int) -> Aim | str:
    """The block that an action points at: `dir` (a compass word, `here`, `up` or `down`), `height`, `distance`.

    Returns a refusal text when an argument is not usable.
    """
    x, y, z = world.pos
    raw = a.get("dir", "forward")
    text = raw.strip().casefold() if isinstance(raw, str) else None
    if text in ("up", "above"):
        return Aim(x, y, z + 2, "just above your head")
    if text in ("down", "below", "under"):
        return Aim(x, y, z - 1, "under your feet")
    way = "here" if text == "here" else direction(raw, world.facing)
    if way is None:
        return refuse("`dir` is north, east, south, west (or northeast and the other diagonals), "
                      "forward, back, left, right, here, up or down.")
    height = whole(a.get("height", default_height), -2, 3)
    if height is None:
        return refuse("`height` is a whole number from -2 (two below your feet) to 3; 0 is the level of your feet.")
    far = 0 if way == "here" else whole(a.get("distance", 1), 1, REACH)
    if far is None:
        return refuse(f"`distance` is a whole number from 1 to {REACH}: your arms reach {REACH} blocks.")
    dx, dy = COMPASS.get(way, (0, 0))
    tx, ty, tz = x + dx * far, y + dy * far, z + height
    if not inside(tx, ty) or not 0 <= tz < SIZE_Z:
        return refuse("that is outside the world.")
    if way == "here":
        return Aim(x, y, tz, f"where you stand, {LEVELS[height]}")
    face(world, way)
    blocks = "block" if far == 1 else "blocks"
    return Aim(tx, ty, tz, f"{far} {blocks} {way}, {LEVELS[height]}")
