"""Her hands in a real world of blocks: the tool that a model gets, and what it reads after each call.

`body_tool` is the specification: only the actions that the body has (`ops/world-body/README.md`, "The body").
`BodyVisit` is one visit through one `Body` (`app/world_body.py`): `enter`, then `act` for each tool call. It gives the text
of the result, and it keeps the confirmed `effects`. A text and an effect say only what the typed `Outcome` has:

- `ok` starts with "Done", `partial` with "Not all of it was done", and `refused` with "Not done", as a `partial` `collect` or
  `craft` that gave, used and lost nothing;
- `unknown` tells that nobody knows. It gives no effect and ends the visit: no later call goes to the body.

A reason of the body becomes a sentence of WHY. A reason that is not there gets a general one, so no word of it is shown.
The limits of the lists keep each text below TEXT_MAX characters.

`confirmed` has the names of the things that she saw or had. They are the evidence for a note: a sentence can also name a
thing that is not there, such as the ingredient that she lacks.

`set_goal` is an action of a visit of her own only (`app/world_time.py`): it changes her record, and the body never gets it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from .world_body import Body
from .world_body_data import (
    RANGES,
    WANTS,
    Built,
    Cell,
    Changed,
    Collected,
    Counts,
    Crafted,
    Data,
    Found,
    Look,
    Outcome,
    Place,
    Recipe,
)

TOOL_NAME = "world"
GOAL = "set_goal"
TEXT_MAX = 1000
SIGHT_CHARS = 480  # of the blocks that she sees
LIST_CHARS = 160  # of each other list
FULL = 20  # health and food
EYES = 1.62  # above her feet
# The end of each part of the day. The time of the world starts at 6 in the morning, and 1000 is one hour.
DAY = ((5000, "in the morning"), (7000, "at midday"), (11000, "in the afternoon"), (13000, "in the evening"), (23000, "at night"),
       (24000, "in the morning"))

# What each action does, for the description. A limit here is one of the body.
ABOUT = {
    "look": "the nearest block of each kind that you see, with its place, and what you have. You see 10 blocks to each side, 4 down "
            "and 5 up.",
    "walk": "go to a place that you see, 32 blocks away at most, where you can stand. A step goes 1 block up or 3 down at most.",
    "dig": "break one block, 4.5 blocks from your eyes at most. `block` is its name; with another block there, nothing is dug.",
    "collect": "pick up the things on the ground that you see, 8 blocks away at most.",
    "place": "put one block of your bag in an empty place beside a whole block, 4.5 blocks from your eyes at most. Only a whole "
             "block that does not fall and has no front or other state, such as dirt, planks or a log: no furnace, door, bed, stairs, "
             "plant, sand or gravel.",
    "build": "put one kind of block in each empty place between two corners: a row, a wall or a floor, one block thick, 16 places at "
             "most. You do not move, and each block has the rules of `place`. You must see the top of a block to put the next one on it, so "
             "from the ground a wall that stands free gets 2 high. A place where you see the block already is done: the same call again goes on with the rest. A row of 3: "
             '{"x": 4, "y": 64, "z": 7, "to_x": 6, "to_y": 64, "to_z": 7, "block": "dirt"}.',
    "recipe": "what one recipe needs to make a thing, and what you lack. Nothing is made.",
    "craft": "make this many of a thing, or some more, from your bag. For some things you must be near a crafting table.",
}
_FORM = dict.fromkeys((*"xyz", "to_x", "to_y", "to_z"), "whole number") | {"count": "{} to {}".format(*RANGES["count"]), "block": "name", "item": "name"}


def _form(action: str) -> str:
    return "{" + ", ".join(f'"{key}": {_FORM[key]}' for key in WANTS[action]) + "}"


def body_tool(goal: bool = False) -> dict[str, Any]:
    """The one tool of a visit to the real world. With `goal`, it has `set_goal` too."""
    lines = "\n".join(f"- {name}: args {_form(name)}: {ABOUT[name]}" for name in WANTS)
    kinds = {key: {"type": "integer" if key in RANGES else "string"} for key in _FORM}
    if goal:
        lines += f'\n- {GOAL}: args {{"goal": one line of words}}: change your goal. An empty line clears it.'
        kinds["goal"] = {"type": "string"}
    return {
        "type": "function",
        "function": {
            "name": TOOL_NAME,
            "description": (
                "Do one thing in your world of blocks. The result tells what was done, what was not done, and why. A place is "
                "three whole numbers: x grows to the east, y up, z to the south. Your own place is the one of your feet. Write a "
                "name as a result has it, for example oak_log. A block that only \"looks like\" its name can be another one, and "
                "you cannot dig or place it.\nThe actions and their args:\n" + lines
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": [*WANTS, *([GOAL] if goal else [])]},
                    "args": {"type": "object", "properties": kinds, "description": "The args of the action, as in the list; {} for none."},
                },
                "required": ["action"],
            },
        },
    }


_STOPPED = {
    "blocked": "something was in your way. Look before you go on.",
    "way_changed": "something changed on your way, or pushed you. Look before you go on.",
    "not_there": "you do not stand safely at that place. Look, then try again.",
}
_NO_NAME = "that name can stand for two different blocks, so you cannot use it. Choose something else."
_REACH = "it is more than 4.5 blocks from your eyes. Walk nearer first."
_NOT_LOADED = "you cannot know what is there from so far away. Walk nearer first."
_WINDOW = "a window of the world is open before you. Do something else."
_NO_ROOM = "your bag has no room for it. Place blocks from your bag until one slot is empty, or leave it."
_NOT_PLAIN = "you can only place a whole block that does not fall and has no front or other state, such as dirt, planks or a log. Choose another one."
_RECIPE = {
    "ambiguous": "its name, or a thing that it needs, can stand for two different ones, so you cannot make it. Choose something else.",
    "no_recipe": "no crafting recipe makes this, and you have no other way to make things. Choose something else.",
}
# Why something was not done, or not all of it, and what she can do next: for each action and reason of the body.
WHY: dict[str, dict[str, str]] = {
    "walk": _STOPPED | {
        "too_far": "it is more than 32 blocks away. Walk to a nearer place first.",
        "not_loaded": _NOT_LOADED,
        "not_in_sight": "you do not see that place from here. Walk to a place that you see, then look again.",
        "no_floor": "you cannot stand at that place: it is filled, too low for you, or has no safe floor. Choose the empty place above a block that you see.",
        "not_safe": "water, lava, fire or another danger is there or beside it. Choose another place.",
        "no_start": "you do not stand on firm ground, so no walk starts here. Do something else.",
        "no_way": "no way goes there on foot. Choose another place, or make a way: dig a block, or place one as a step.",
    },
    "dig": {
        "not_loaded": _NOT_LOADED,
        "other_block": "that block is not there. Look, then use the name and the place that you see.",
        "ambiguous": _NO_NAME,
        "kept": "it is a part of a building that stays as it is. Choose another block.",
        "cannot_dig": "you cannot break this. Choose another block.",
        "too_far": _REACH,
        "not_in_sight": "something hides it. Walk to a place from which you see it, or dig what is before it.",
        "under_her": "you stand on it. Walk to another place first.",
        "not_safe": "it is not safe: water, lava or something loose, such as sand or gravel, can come into the hole, or something below can fall. Choose another block.",
        "too_slow": "it takes longer than you have for one action. Choose a softer block.",
        "not_broken": "the block is still there, because the world did not let you break it. Leave it.",
    },
    "collect": _STOPPED | {
        "nothing_near": "you see nothing on the ground within 8 blocks. Look: it can be in your bag already.",
        "not_reached": "a thing that you saw still lies there, and you did not get it. Collect again, or walk to another place near it first.",
        "gone": "what lay there is gone. Do something else.",
        "full_bag": _NO_ROOM,
        "limit": "you cannot get all of it at one time. Collect again.",
    },
    "place": {
        "ambiguous": _NO_NAME,
        "cannot_place": _NOT_PLAIN,
        "not_in_bag": "it is not in your bag. Look at what you have, then dig or craft it first.",
        "not_loaded": _NOT_LOADED,
        "not_free": "something is there already. Choose an empty place, or dig what is there first, if it is not water or lava.",
        "too_far": _REACH,
        "not_in_sight": "something hides that place. Walk to a place from which you see it.",
        "covered": "you stand there, or something else is in that place. Walk away from it, or choose another place.",
        "not_safe": "it would break a cactus or spoil the ground below it. Choose another place.",
        "window_open": _WINDOW,
        "no_neighbour": "you see no side of a whole block at that place that can hold it. Choose a place that touches one, or walk to where you see its side.",
        "too_slow": "there is not enough time for it now. Do something else.",
        "not_in_hand": "you did not get it into your hand. Look at what you have, then try again.",
        "not_placed": "the world did not let you put it there. Choose another place.",
    },
    "build": {
        "not_flat": "a row, a wall or a floor is one block thick, and this is thicker. Choose other corners.",
        "too_many": "there are more than 16 places between these corners. Build a smaller part first, then the next one.",
        "ambiguous": _NO_NAME,
        "cannot_place": _NOT_PLAIN,
        "not_in_bag": "your bag has none of it now. Get more, then build the same again.",
        "not_loaded": "you cannot know what is at one of the places from so far away. Walk nearer, then build the same again.",
        "not_free": "something else is at one of the places. Dig what is there first, if it is not water or lava, or choose other corners.",
        "too_far": "one of the places is more than 4.5 blocks from your eyes. Walk nearer, then build the same again.",
        "not_in_sight": "something hides one of the places. Walk to where you see it, then build the same again.",
        "covered": "you stand in one of the places, or something else is in it. Walk away from it, or choose other corners.",
        "not_safe": "a block at one of the places would break a cactus or spoil the ground below it. Choose other corners.",
        "window_open": _WINDOW,
        "no_neighbour": "at one of the places, you see no side of a whole block that can hold the next one. Walk to where you see such a side, or stand higher, then build the same again.",
        "too_slow": "there is not enough time for all of it now. Build the same again: it goes on with the rest.",
        "not_in_hand": "you did not get it into your hand. Look at what you have, then build the same again.",
        "not_placed": "the world did not let you put a block at one of the places. Choose other corners.",
    },
    "recipe": _RECIPE,
    "craft": _RECIPE | {
        "missing": "you do not have all that it needs. Get what you lack first.",
        "window_open": _WINDOW,
        "too_slow": "there was not enough time for it. Try a smaller number.",
        "no_table": "it needs a crafting table, and you see none within 4.5 blocks. Go to one, or craft and place one.",
        "not_opened": "the crafting table did not open. Look, then try again.",
        "no_result": "the world makes nothing from these things. Make something else.",
        "other_result": "the world makes another thing from these things. Make something else.",
        "full_bag": _NO_ROOM,
        "dropped": "not all things are in your bag.",
        "not_moved": "a thing did not go where you put it. Look at what you have, then try again.",
        "window_changed": "the crafting table closed, or another window opened. Look, then try again.",
    },
}
_NO_ANSWER = "it does not answer now. Try it in a later visit."
_NO_DOOR = "it does not let you in, and another try changes nothing. Do something else today."
_HERE_TWICE = "you are still there from another visit. Try it in a later visit."
# Why she did not come into her world.
CLOSED = dict.fromkeys(("no_server", "no_host", "start", "no_answer", "no_chunks", "connection", "deadline", "died", "gone", "life",
                        "memory", "stop", "frame", "body_frame", "sequence", "bad_answer", "too_long"), _NO_ANSWER)
CLOSED |= dict.fromkeys(("not_allowed", "version", "generation", "peer"), _NO_DOOR) | dict.fromkeys(("busy", "twice"), _HERE_TWICE)
CLOSED |= {
    "full": "all places in it are taken. Try it in a later visit.",
    "too_soon": "you left it a moment ago. Try it in a later visit.",
    "kicked": "it sent you out again. Try it in a later visit.",
}
# Why a visit ended. With one of these and no data, the stream is over, also when the request itself was `refused`.
_LOST = "you lost the connection to your world."
ENDS = dict.fromkeys(("gone", "died", "memory", "stop", "frame", "body_frame", "version", "sequence", "session", "changed", "peer",
                      "connection", "body_error", "bad_answer", "too_long", "left"), _LOST)
ENDS |= {
    "closed": "this visit is over.",
    "life": "the time of this visit is over.",
    "deadline": "the time for it was over.",
    "no_confirmation": "the world did not confirm it.",
    "kicked": "the world sent you out.",
    "dead": "you died.",
}
# A call in the wrong order. It ends nothing.
_ORDER = ("not_open", "one_at_a_time")
_GENERAL = "nobody knows why. Look, then do something else."
_END = "The visit ends here, and no other action runs. In your next visit, look first."


@dataclass
class Effects:
    """What she did in one visit, as the outcomes confirm it. No name or number here comes from a request."""

    dug: Counts = field(default_factory=dict)
    placed: Counts = field(default_factory=dict)
    built: list[int] = field(default_factory=list)  # for each `build`, how many of `placed` it put
    gained: Counts = field(default_factory=dict)  # from the ground, or left after a craft (an empty bucket)
    used: Counts = field(default_factory=dict)  # by a craft; a placed block is only in `placed`
    crafted: Counts = field(default_factory=dict)
    walked: list[Cell] = field(default_factory=list)  # where each walk ended, if she was not there before


class BodyVisit:
    """The tool calls of one visit. The caller opens no other one on this `Body`, and closes the `Body` at the end."""

    def __init__(self, body: Body) -> None:
        self._body = body
        self._cell: Cell | None = None  # where she was after the last answer that told it
        self.over = False
        self.last: Outcome | None = None  # of the last call, for a person: she reads only the texts
        self.effects = Effects()
        self.confirmed: set[str] = set()

    async def enter(self, seconds: float = 32.0) -> str:
        return self._take("open", None, await self._body.open(seconds))

    async def act(self, arguments: object, seconds: float = 32.0) -> str:
        """The arguments of one call of the tool, as the model gave them. `collect` and `craft` need 32 seconds."""
        call = arguments if isinstance(arguments, dict) else {}
        action, args = call.get("action"), call.get("args")
        args = {} if args is None else dict(args) if isinstance(args, dict) else args  # the caller can change its own
        outcome = Outcome("refused", "closed") if self.over else await self._body.act(action, args, seconds)
        return self._take(action if isinstance(action, str) and action in WANTS else "", args, outcome)

    def _take(self, name: str, args: Any, outcome: Outcome) -> str:
        """One place for each outcome: the end of the visit, the effect and the text."""
        ended = outcome.data is None and outcome.reason in ENDS
        self.over |= outcome.status == "unknown" or ended or (name == "open" and outcome.status != "ok" and outcome.reason not in _ORDER)
        self.last = outcome
        if outcome.status in ("ok", "partial"):
            self._keep(name, args, outcome.data)
        if isinstance(outcome.data, Place):
            self._cell = outcome.data.cell
        self.confirmed |= _confirmed(outcome.data)
        return tell(name, outcome) + (f" {_END}" if self.over and (name, outcome.status) != ("open", "refused") else "")

    def _keep(self, name: str, args: Any, data: Data | None) -> None:
        done = self.effects
        if isinstance(data, Changed):
            _add(done.dug if name == "dig" else done.placed, {data.was if name == "dig" else data.now: 1})
        elif isinstance(data, Built):
            if data.placed:  # with all blocks there before, she did nothing
                _add(done.placed, {data.block: data.placed})
                done.built.append(data.placed)
        elif isinstance(data, Collected):
            _add(done.gained, data.gained)
        elif isinstance(data, Crafted):
            # The request only tells which of the things that came was the one to make. An empty bucket is not.
            made = {thing: count for thing, count in data.gained.items() if thing == args["item"]}
            _add(done.crafted, made)
            _add(done.gained, {thing: count for thing, count in data.gained.items() if thing not in made})
            _add(done.used, data.used)
        elif name == "walk" and data.cell != self._cell:
            done.walked.append(data.cell)


def _confirmed(data: Data | None) -> set[str]:
    """The names of what she saw, had or changed. Not a block that only looks like its name, what a recipe needs and she
    lacks, what the world offered in place of the thing that she wanted, or what a refusal tells of a place (`Found`): it does
    not tell if the block only looks like its name."""
    names: set[str | None] = set()
    if isinstance(data, Changed):
        names |= {data.was, data.now}
    elif isinstance(data, Built):
        names |= {data.block} if data.placed or data.had else set()
    elif isinstance(data, Recipe):
        names |= {thing for thing, count in data.needs.items() if count > data.missing.get(thing, 0)}
        names |= {"crafting_table"} if data.table == "near" else set()
    elif isinstance(data, Place):
        names |= {data.hand, *data.bag}
        names |= {kind.name for kind in getattr(data, "blocks", ()) if kind.sure}
        for key in ("gained", "used", "left", "lost"):
            names |= set(getattr(data, key, ()))
    return names - {None}


def _add(total: Counts, more: Counts) -> None:
    for name, count in more.items():
        total[name] = total.get(name, 0) + count


def tell(name: str, outcome: Outcome) -> str:
    """What she reads for this outcome of `open` or of an action. `name` is "" for an action that does not exist."""
    status, reason, data = outcome.status, outcome.reason, outcome.data
    if status == "ok":
        return " ".join(["Done.", *_facts(name, data)])
    if status == "unknown":
        return f"Nobody can tell if this was done: {ENDS.get(reason, _LOST)} Do not count on it."
    nothing = isinstance(data, (Collected, Crafted)) and not any(getattr(data, key, None) for key in ("gained", "used", "lost"))
    start = "Not all of it was done" if status == "partial" and not nothing else "Not done"
    return " ".join([f"{start}: {_why(name, reason, data)}", *_facts(name, data)])


def _why(name: str, reason: str, data: Data | None) -> str:
    if reason == "one_at_a_time":
        return "another action still runs. Wait for its result."
    if reason == "not_open":
        return "you are in your world already." if name == "open" else "you are not in your world yet."
    if name == "open":
        return f"you did not come into your world: {CLOSED.get(reason, 'it did not open. Try it in a later visit.')}"
    if data is None and reason in ENDS:
        return ENDS[reason]
    if reason == "unknown_action" or not name:
        return f"there is no such action. The actions are {', '.join(WANTS)}."
    if reason.startswith("bad_"):
        hint = " A name is one of the game, for example oak_log." if "name" in _form(name) else ""
        return f"the args do not fit. `{name}` takes {_form(name)}.{hint}"
    return WHY.get(name, {}).get(reason, _GENERAL)


def _facts(name: str, data: Data | None) -> list[str]:
    """The sentences for what the data has."""
    if isinstance(data, Changed):
        if name == "dig":
            return [f"You dug {data.was} at {_at(data.cell)}. That place shows {data.now} now.", "If something fell out, it can be in your bag already; `collect` picks up the rest."]
        return [f"You placed {data.now} at {_at(data.cell)}." + (f" It lies along {data.axis}." if data.axis else "")]
    if isinstance(data, Built):
        placed = [f"You placed {data.placed} {data.block}."] if data.placed else []
        had = [f"Places that had {data.block} before: {data.had}."] if data.had else []
        return [*placed, *had, *([f"Places that are not done, or that you cannot see: {data.undone}."] if data.undone else [])]
    if isinstance(data, Found):
        return [f"That place shows {data.now}."]
    if isinstance(data, Recipe):
        table = {"none": "It needs no crafting table.", "near": "It needs a crafting table, and you see one near you.",
                 "missing": "It needs a crafting table, and you see none within 4.5 blocks."}[data.table]
        lack = f"You lack: {_counts(data.missing)}." if data.missing else "You have all of it."
        return [f"One recipe makes {data.makes} from: {_counts(data.needs)}. {lack} {table}"]
    if not isinstance(data, Place):
        return []
    if isinstance(data, Crafted):
        got = [f"New in your bag: {_counts(data.gained)}. Used: {_counts(data.used)}."]
        got += [f"The world offered {data.offered}."] if data.offered else []
        return got + ([f"Not back in your bag: {_list(data.lost)}. If it lies on the ground, `collect` picks it up."] if data.lost else [])
    if isinstance(data, Collected):
        left = [f"Still on the ground: {_list(data.left, more=data.more)}."] if data.left else []
        return [f"New in your bag: {_counts(data.gained)}.", *left, _where(data)]
    if name in ("open", "look"):
        return [_where(data), f"In your hand: {data.hand or 'nothing'}. In your bag: {_counts(data.bag)}.", *_sight(data)]
    return [_where(data)]


def _where(data: Place) -> str:
    low = f" Your health is {round(data.health, 1):g} and your food is {data.food}; {FULL} is full." if min(data.health, data.food) < FULL else ""
    return f"You are at {_at(data.cell)}{_day(data.time)}.{low}"


def _day(time: int | None) -> str:
    return "" if time is None else " " + next(words for end, words in DAY if time < end)


def _sight(data: Place) -> list[str]:
    if not isinstance(data, Look):
        return []
    x, y, z = data.at
    near = sorted(data.blocks, key=lambda kind: math.dist([n + 0.5 for n in kind.at], (x, y + EYES, z)))
    seen = [f"{'' if kind.sure else 'looks like '}{kind.name} at {_at(kind.at)}" + (f" ({kind.count} of them)" if kind.count > 1 else "")
            for kind in near]
    return [f"You see, the nearest first: {_list(seen, SIGHT_CHARS, data.more)}."]


def _at(cell: Cell) -> str:
    return " ".join(map(str, cell))


def _counts(things: Counts) -> str:
    return _list([f"{count} {name}" for name, count in things.items()])


def _list(parts: list[str] | tuple[str, ...], room: int = LIST_CHARS, more: int = 0) -> str:
    """The parts that fit, the first one in each case, and how many are not told."""
    shown = list(parts[:1])
    for part in parts[1:]:
        if len("; ".join([*shown, part])) > room:
            break
        shown.append(part)
    left = len(parts) - len(shown) + more
    return "; ".join(shown or ["nothing"]) + (f"; and {left} more" if left else "")
