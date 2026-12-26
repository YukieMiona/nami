"""The inside of her home: her room (2026-11-14).

- Her home has a door. At home (within AT_BLOCKS of it) `use` with `{"do": "enter"}` takes her in, and
  `{"do": "leave"}` takes her out. `World.inside` keeps where she is; her place on the land stays.
- Inside, `look` shows her room, and `place`, `move` and `remove` change it: the code and the checks of
  app/room.py, through the door that the caller gives (`Ctx.room`, app/world_room.py). The things are in
  `room.json` only: the world file keeps no list of them, so there is one truth.
- A thing from her bag can go into her room (FROM_BAG decides which), and `remove` puts it back in her bag.
- With no door (ROOM_ENABLED=false) her home has no inside, and she is outside.
- The engine reads no clock: the window shows the hour and the weather of `now`.
"""

from __future__ import annotations

from typing import Any, Protocol

from ..local_time import Zone
from .args import item, word
from .blocks import plural, words
from .common import Ctx, refuse
from .describe import (
    AT_BLOCKS,
    bag_text,
    brief,
    clock_text,
    compass_word,
    distance,
    look_text,
    time_text,
)
from .house import look_line
from .life import grow
from .state import BAG_KINDS, STACK, World

# A thing from her bag that her room can hold: (the kind of thing in app/room.py, its colour).
# Blocks of the land, tools and building blocks stay outside.
FROM_BAG: dict[str, tuple[str, str]] = {
    "bed": ("bed", "red"),
    "table": ("desk", "wood"),
    "bench": ("chair", "wood"),
    "chest": ("shelf", "wood"),
    "lantern": ("lamp", "orange"),
    "torch": ("lamp", "yellow"),
    "flower_pot": ("plant", "brown"),
    "sapling": ("plant", "green"),
    "red_flower": ("plant", "red"),
    "yellow_flower": ("plant", "yellow"),
    "blue_flower": ("plant", "blue"),
    "white_flower": ("plant", "white"),
    "pink_flower": ("plant", "pink"),
    "bread": ("thing", "beige"),
    "fish": ("thing", "grey"),
}
# The actions that are the same inside and outside: they do not depend on where she stands.
SAME_INSIDE = frozenset({"craft", "set_goal"})
GO_OUT = 'you are inside your home: go out first (use with {"do": "leave"}).'
HOW = (
    'In your room: place {"kind": "<kind>", "x": ..., "y": ...} or {"item": "<a thing in your bag>", "x": ..., '
    '"y": ...}, move {"id": <number>, "x": ..., "y": ...}, remove {"id": <number>}; use {"do": "leave"} goes out.'
)
HEAD = "You are inside your home, in your room."


class Door(Protocol):
    """The way into her room (app/world_room.py). Each method never raises."""

    def look(self, window: str) -> str: ...

    def count(self) -> int | None: ...

    def find(self, number: Any) -> dict | None: ...

    def change(self, action: str, args: dict, *, item: str, now: float, check: Any) -> tuple[str, dict | None]: ...


def window_text(world: World, now: float, tz_offset: Zone) -> str:
    """What the window of her room shows: the hour and the weather of her world."""
    return f"Through the window: {time_text(world, now, tz_offset)}"


def window_of(seed: int, created: float, now: float, tz_offset: Zone) -> str:
    """`window_text` from the two values that it needs (a reply reads only these from the world file)."""
    return f"Through the window: {clock_text(seed, created, now, tz_offset)}"


def _room_look(world: World, ctx: Ctx) -> str:
    lines = [HEAD, ctx.room.look(window_text(world, ctx.now, ctx.tz_offset)), bag_text(world)]
    if world.goal:
        lines.append(f"Your goal: {world.goal}")
    return "\n".join([*lines, HOW])


def look_here(world: World, now: float, tz_offset: Zone, room: Door | None = None) -> str:
    """Her look where she is: her room when she is inside (and the door is there), else the land around her."""
    if world.inside and room is not None:
        grow(world, now)
        return _room_look(world, Ctx(float(now), tz_offset, None, room))
    return look_text(world, now, tz_offset)


def room_fact(world: World, room: Door | None) -> str:
    """One line for the start of a visit: her home has a room, empty or with her things (a fact, not a task)."""
    if room is None:
        return ""
    things = room_count_text(room)
    if world.inside:
        return f'You are inside your home, in your room; use with {{"do": "leave"}} goes out. {things}'
    return (
        "Your home has an inside: your own room, with a window. When you are at home, use with "
        '{"do": "enter"} goes in; inside, look shows your room, and place, move and remove change it. ' + things
    )


def _at_home(world: World) -> str:
    """"" when she is at the door of her home, else the refusal."""
    x, y, z = world.pos
    hx, hy, hz = world.home
    d = distance(x, y, hx, hy)
    if d <= AT_BLOCKS and abs(z - hz) <= AT_BLOCKS:
        return ""
    if d <= AT_BLOCKS:
        way, levels = ("down", z - hz) if z > hz else ("up", hz - z)
        return refuse(f"the door of your home is at the level of the ground there, {plural('block', levels)} "
                      f"{'below' if way == 'down' else 'above'} you: go {way} to it first.")
    return refuse(f'your home is {plural("block", d)} {compass_word(hx - x, hy - y)}: '
                  'move with {"to": "home"} first.')


def enter(world: World, ctx: Ctx) -> str:
    if ctx.room is None:
        return refuse("your home has no inside that you can go into now.")
    if world.inside:
        return refuse("you are inside your home already.")
    far = _at_home(world)
    if far:
        return far
    world.inside = True
    world.revision += 1
    return "You open the door of your home, go in and close it behind you.\n" + _room_look(world, ctx)


def step_out(world: World) -> None:
    """Take her out of her home onto the land (her place on the land stays)."""
    world.inside = False
    world.revision += 1


def leave(world: World, ctx: Ctx) -> str:
    if not world.inside:
        return refuse("you are not inside your home.")
    step_out(world)
    return f"You step out of your home.\n{brief(world, ctx.now, ctx.tz_offset)}"


def _bag_has_room(world: World, thing: str) -> bool:
    have = world.bag.get(thing, 0)
    return have + 1 <= STACK and (have > 0 or len(world.bag) < BAG_KINDS)


def _place(world: World, a: dict, ctx: Ctx) -> str:
    if "item" not in a:
        text, placed = ctx.room.change("place", a, item="", now=ctx.now, check=ctx.words_check)
        world.revision += placed is not None
        return text
    thing = item(a.get("item"), world.bag)
    can = sorted(k for k in world.bag if k in FROM_BAG)
    if thing is None:
        have = ", ".join(words(k) for k in can) if can else "none now"
        return refuse(f"`item` is a thing in your bag that can go into your room ({have}).")
    if thing not in FROM_BAG:
        return refuse(f"a {words(thing)} does not go into your room. Things that can: "
                      + ", ".join(words(k) for k in FROM_BAG) + ".")
    kind, colour = FROM_BAG[thing]
    args = {**a, "kind": kind, "colour": a.get("colour", colour), "name": a.get("name", words(thing))}
    text, placed = ctx.room.change("place", args, item=thing, now=ctx.now, check=ctx.words_check)
    if placed is not None:
        world.take_item(thing, 1)
    return text


def _remove(world: World, a: dict, ctx: Ctx) -> str:
    found = ctx.room.find(a.get("id"))
    back = found.get("item", "") if found else ""
    if back and not _bag_has_room(world, back):
        return refuse(f"your bag has no room for the {words(back)}; it stays in your room.")
    text, gone = ctx.room.change("remove", a, item="", now=ctx.now, check=ctx.words_check)
    if gone is None:
        return text
    world.revision += 1
    # The thing that went out is the one that was found (a reply can change the room at the same time).
    back = gone.get("item", "")
    if back and back in FROM_BAG and world.add_item(back, 1):
        return f"{text} The {words(back)} is in your bag again."
    return text


def act_inside(world: World, name: str, a: dict, ctx: Ctx) -> str | None:
    """The action when she is inside her home, or None for an action that is the same there (SAME_INSIDE)."""
    if name in SAME_INSIDE:
        return None
    if name == "look":
        line = look_line(world)
        return _room_look(world, ctx) + (f"\n{line}" if line else "")
    if name == "use":
        verb = word(a.get("do"))
        if verb == "leave":
            return leave(world, ctx)
        if verb == "enter":
            return refuse("you are inside your home already.")
        return refuse('inside your home, use has only {"do": "leave"}.')
    if name == "place":
        return _place(world, a, ctx)
    if name == "remove":
        return _remove(world, a, ctx)
    if name == "move":
        if "id" not in a:
            return refuse('inside your home, move takes {"id": <number>} of a thing in your room; ' + GO_OUT)
        text, moved = ctx.room.change("move", a, item="", now=ctx.now, check=ctx.words_check)
        world.revision += moved is not None
        return text
    return refuse(GO_OUT)


def room_count_text(room: Door) -> str:
    """"Your room is empty now." or "Your room has 3 things now." (or that it cannot be opened)."""
    count = room.count()
    if count is None:
        return "Your room cannot be opened right now."
    return "Your room is empty now." if count == 0 else f"Your room has {plural('thing', count)} now."
