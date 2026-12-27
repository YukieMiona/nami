"""The action `build`: a line, a wall, a floor or a house, in a few visits.

- `build` with a `shape` makes a plan from the block in front of her and puts up to BUILD_BLOCKS blocks of it,
  from her bag. What is not put up yet stays in `world.project` (terrain.json). `build` with no `shape`
  continues the project; `{"cancel": true}` gives it up. The blocks that were put up stay.
- A house of `size` blocks (4 to 7): walls 3 blocks high, a roof, a door in the wall that faces her, and a
  window of glass in the wall behind it. When the last block is up, the door is her home (`World.home`): her
  room is the inside, and she goes in at the door (app/world/inside.py).
- A block that is missing gives a refusal that tells how many, and where to get it (as `craft` does).
- The engine reads no clock and no random source.
"""

from __future__ import annotations

from collections.abc import Iterator

from .args import direction, item, whole, word
from .blocks import BLOCKS, SIZE_Z, plural, words
from .build import source_line
from .common import NOT_DONE, Ctx, refuse
from .describe import compass_word, distance
from .gen import inside
from .state import FACINGS, MAX_PROJECT, PROJECT_SHAPES, World

BUILD_BLOCKS = 16
# The blocks that a wall, a floor or a roof can have.
BUILD_ITEMS = frozenset({"planks", "stone", "stone_brick", "brick", "log", "clay", "thatch", "dirt", "sand", "path"})
# She must be within this many blocks of the first block of the project to put blocks up.
BUILD_RANGE = 12
FREE = ("air", "tall_grass")
HOUSE_HIGH = 3
HOUSE_SIZES = (4, 7)
HOW = (
    '{"shape": "line|wall|floor|house", "item": "<block in your bag>", "dir": "<north|east|south|west>", '
    '"length": ..., "height": ..., "width": ..., "size": 4-7, "roof": "<block>"} plans it in front of you and puts up '
    f"{BUILD_BLOCKS} blocks at most; {{}} continues it; "
    '{"cancel": true} gives it up'
)


def _spec(shape: str, a: dict) -> tuple[str, list[int]] | str:
    """(the item, the numbers of the shape) or a refusal text."""
    kind = item(a.get("item", "planks"), BUILD_ITEMS)
    if kind is None:
        return refuse("`item` is a block for building: " + ", ".join(sorted(BUILD_ITEMS)) + ".")
    limits = {"line": (("length", 5, 1, 32),), "wall": (("length", 5, 1, 16), ("height", 3, 1, 6)),
              "floor": (("length", 3, 1, 9), ("width", 3, 1, 9)), "house": (("size", 5, 4, 7),)}[shape]
    numbers = []
    for name, default, low, high in limits:
        value = whole(a.get(name, default), low, high)
        if value is None:
            return refuse(f"`{name}` is a whole number from {low} to {high}.")
        numbers.append(value)
    return kind, [*numbers, 0, 0][:3]


def _cells(world: World, shape: str, way: str, kind: str, nums: tuple[int, int, int], roof: str) -> tuple[list, list | None, list]:
    """The plan: [[x, y, z, name], ...] from the bottom up (a house: walls, roof, window, door), and the door."""
    px, py, z0 = world.pos
    fx, fy = {"north": (0, 1), "east": (1, 0), "south": (0, -1), "west": (-1, 0)}[way]
    rx, ry = fy, -fx

    def at(a: int, b: int, z: int, name: str) -> list:
        return [px + fx * a + rx * b, py + fy * a + ry * b, z, name]

    one, two, _ = nums
    out: list[list] = []
    if shape == "line":
        out = [at(a, 0, z0, kind) for a in range(1, one + 1)]
    elif shape == "wall":
        out = [at(a, 0, z0 + h, kind) for h in range(two) for a in range(1, one + 1)]
    elif shape == "floor":
        low = -((two - 1) // 2)
        out = [at(a, b, z0, kind) for b in range(low, low + two) for a in range(1, one + 1)]
    else:
        n = one
        low = -((n - 1) // 2)
        sides = range(low, low + n)
        ring = [(a, b) for a in range(1, n + 1) for b in sides if a in (1, n) or b in (low, low + n - 1)]
        for h in range(HOUSE_HIGH):
            for a, b in ring:
                if (a, b) == (1, 0) and h < 2:
                    continue
                if (a, b) == (n, 0) and h == 1:
                    continue
                out.append(at(a, b, z0 + h, kind))
        out += [at(a, b, z0 + HOUSE_HIGH, roof) for a in range(1, n + 1) for b in sides]
        out.append(at(n, 0, z0 + 1, "glass"))
        out.append(at(1, 0, z0, "door"))
        room = [at(a, b, z0 + h, "air") for a in range(2, n) for b in range(low + 1, low + n - 1) for h in range(HOUSE_HIGH)]
        return out, out[-1][:3], room
    return out, None, []


# What she levels away for free when a plan needs the place: loose ground and small plants. A tree, ore and
# her own blocks are in the way, and the plan is refused.
LEVELLED = frozenset({"stone", "dirt", "grass", "sand", "clay", "tall_grass", "red_flower", "yellow_flower",
                      "blue_flower", "white_flower", "pink_flower"})
# The most blocks that levelling removes, and the most levels of ground that it fills under a plan.
MAX_LEVEL_CLEAR = 60
MAX_FILL = 2


def _prepare(world: World, todo: list[list], room: list[list]) -> str | list[tuple[int, int, int, str]]:
    """The levelling of the place: the blocks to remove and the holes to fill, as (x, y, z, name) with the block
    that goes there, or a refusal reason. Nothing changes here."""
    if len(todo) > MAX_PROJECT:
        return f"that is {len(todo)} blocks; a project has {MAX_PROJECT} at most."
    ground = world.pos[2]
    ops: list[tuple[int, int, int, str]] = []
    clear = 0
    columns: set[tuple[int, int]] = set()
    for x, y, z, name in [*todo, *room]:
        tall = 2 if name == "door" else 1
        if not inside(x, y) or z + tall > SIZE_Z:
            return f"({x}, {y}) is outside your world: choose another direction."
        for level in range(z, z + tall):
            here = world.name_at(x, y, level)
            if here == name or here == "air":
                continue
            if here not in LEVELLED:
                return f"there is {words(here)} at ({x}, {y}) already: choose another place or direction, or dig it first."
            clear += 1
            ops.append((x, y, level, "air"))
        if z == ground:
            columns.add((x, y))
    if clear > MAX_LEVEL_CLEAR:
        return f"the ground there is too steep ({clear} blocks would have to go): choose a flatter place."
    for x, y in sorted(columns):
        for level in range(ground - 1, ground - 1 - MAX_FILL - 1, -1):
            here = world.name_at(x, y, level)
            if here == "water":
                return f"there is water under ({x}, {y}): choose a place with dry ground."
            if BLOCKS[world.block_id(x, y, level)].solid:
                break
            if level < ground - MAX_FILL:
                return f"there is no ground under ({x}, {y}): choose a place with ground, or another direction."
            ops.append((x, y, level, "dirt"))
    return ops


def _counts(todo: list[list]) -> dict[str, int]:
    out: dict[str, int] = {}
    for *_, name in todo:
        out[name] = out.get(name, 0) + 1
    return out


def _needs(world: World, todo: list[list]) -> str:
    return ", ".join(plural(k, n) for k, n in _counts(todo).items())


def _house_sizes(world: World) -> str:
    """Her bag against the blocks of the smallest and the largest house, as facts. A house of `size`
    has walls, a roof of the same item, a door and a window; the first is her bag's planks."""
    have = world.bag.get("planks", 0)
    parts = []
    for size in HOUSE_SIZES:
        todo, _, _ = _cells(world, "house", "north", "planks", (size, 0, 0), "planks")
        counts = _counts(todo)
        parts.append(f"size {size} needs {plural('planks', counts.get('planks', 0))}, 1 door and 1 glass")
    return f"You have {plural('planks', have)} in your bag; a house of {parts[0]}; a house of {parts[1]}."


def project_text(world: World) -> str:
    """One fact line for the prompt of a visit: her project and how far it is; with no project and no house of
    her own, that her home has no house yet ("" when she has a house and no project)."""
    project = world.project
    if not project:
        if world.home_door is not None:
            return ""
        # A fact, not a task: her home is a spot, and she can put a house there (2026-11-16).
        return ("No house of your own stands in your world yet: your home is a spot on the map. "
                "build {\"shape\": \"house\"} puts up walls "
                f"{HOUSE_HIGH} blocks high, a roof, a door and a window from blocks of your bag (planks from logs, "
                f"or stone), over one or more visits; its door is then your home. {_house_sizes(world)} "
                "A house can start before you have all of it: build puts up what your bag has now, keeps the rest "
                "as your project, and you add the rest on later visits.")
    total, left = project["total"], len(project["todo"])
    text = f"Your {project['shape']} is not finished: {total - left} of {total} blocks are up; it still needs {_needs(world, project['todo'])}."
    return f"{text} {_now(world, project)}"


def _verdict(world: World, entry: list, bag: dict[str, int]) -> tuple[str, tuple[int, ...]]:
    """What a block of the project gets now: "done" (it stands), "skip" (something else is there), "body" (she
    stands in its place), "lacking" (the bag has none) or "put" (it goes up), and its levels (`_turns` gives it
    to `_ready` and `_work`)."""
    px, py, pz = world.pos
    x, y, z, name = entry
    levels = (z, z + 1) if name == "door" else (z,)
    here = [world.name_at(x, y, level) for level in levels]
    if all(h == name for h in here):
        return "done", levels
    if any(h not in FREE for h in here):
        return "skip", levels
    if (x, y) == (px, py) and any(level in (pz, pz + 1) for level in levels):
        return "body", levels
    if bag.get(name, 0) < 1:
        return "lacking", levels
    return "put", levels


def _turns(world: World, project: dict, bag: dict[str, int]) -> Iterator[tuple[list, str, tuple[int, ...]]]:
    """Each block of the project in order, with what it gets now (`_verdict`) and its levels. After BUILD_BLOCKS
    blocks that get "put", the rest get "later" (no verdict). The verdict of a block is made when the caller asks
    for it: a caller that puts a block up first takes it out of `bag`, so the next verdict sees the bag after it.
    `_ready` and `_work` both read this one order, so the count of the project line is the count of `build {}`."""
    put = 0
    for entry in project["todo"]:
        if put >= BUILD_BLOCKS:
            yield entry, "later", ()
            continue
        verdict, levels = _verdict(world, entry, bag)
        put += verdict == "put"
        yield entry, verdict, levels


def _ready(world: World, project: dict) -> dict[str, int]:
    """The blocks that `build {}` puts up now, by item (BUILD_BLOCKS at most): the count of `_work`, with no change."""
    bag, out = dict(world.bag), {}
    for entry, verdict, _ in _turns(world, project, bag):
        if verdict != "put":
            continue
        name = entry[3]
        bag[name] -= 1
        out[name] = out.get(name, 0) + 1
    return out


def _now(world: World, project: dict) -> str:
    """What `build {}` does with her bag now, as facts: where the project is, how many of its blocks her
    bag has, and the way out when she is in her room. She saw "it still needs 33 planks" with 14 planks in her
    bag, and no line said that the 14 go up now."""
    x, y, _ = world.pos
    bx, by, _ = project["todo"][0][:3]
    d = distance(x, y, bx, by)
    where = f"{plural('block', d)} {compass_word(bx - x, by - y)} of you" if d else "where you stand"
    if d > BUILD_RANGE:
        return (f"It is {where}; build {{}} works within {BUILD_RANGE} blocks of it, and puts up {BUILD_BLOCKS} "
                "blocks at most from your bag.")
    ready = _ready(world, project)
    if not ready:
        # Where each missing block comes from: with 1 glass left and no coal, she saw only "none of these
        # blocks", and for 2 days no visit made glass. Inside her home the land is not around her (as `craft`).
        counts = _counts(project["todo"])
        sources = "" if world.inside else " " + " ".join(
            source_line(world, k, n - world.bag.get(k, 0)) for k, n in counts.items() if world.bag.get(k, 0) < n)
        return (f"It is {where}. Your bag has none of these blocks now; when it has some, build {{}} puts them up "
                f"({BUILD_BLOCKS} at most in one action).{sources.rstrip()}")
    count = sum(ready.values())
    have = ", ".join(plural(k, n) for k, n in ready.items())
    out = ('. You are inside your home: build {} takes you out and' if world.inside else ": build {}")
    return (f"It is {where}. Your bag has {have} for it{out} puts up {plural('block', count)} of it now, and the "
            "rest can wait for a later visit.")


def look_line(world: World) -> str:
    """The line of her unfinished project for the result of a look ("" with no project): a look then tells what
    can go on, not only what the prompt of the visit told already."""
    return project_text(world) if world.project else ""


def _far(world: World, project: dict) -> str:
    x, y, _ = world.pos
    bx, by, _ = project["todo"][0][:3]
    d = distance(x, y, bx, by)
    if d <= BUILD_RANGE:
        return ""
    return refuse(f"your {project['shape']} is {plural('block', d)} {compass_word(bx - x, by - y)} of you: "
                  f"walk to it first (it must be within {BUILD_RANGE} blocks).")


def _work(world: World, project: dict, ctx: Ctx) -> str:
    """Put up what the bag allows, at most BUILD_BLOCKS blocks, and return the result text."""
    far = _far(world, project)
    if far:
        return far
    left: list[list] = []
    put = skipped = 0
    lacking: dict[str, int] = {}
    body = False
    stopped = ""
    for entry, verdict, levels in _turns(world, project, world.bag):
        x, y, _, name = entry
        if verdict == "later" or stopped:
            left.append(entry)
            continue
        if verdict == "done":
            continue
        if verdict == "skip":
            skipped += 1
            continue
        if verdict == "body":
            body = True
            left.append(entry)
            continue
        if verdict == "lacking":
            lacking[name] = lacking.get(name, 0) + 1
            left.append(entry)
            continue
        if not all(world.set_block(x, y, level, name) for level in levels):
            stopped = "your world keeps no more changes (the limit is reached): dig some of your blocks first."
            left.append(entry)
            continue
        world.take_item(name, 1)
        put += 1
    if put == 0 and left:
        why = (" ".join(source_line(world, k, n) for k, n in lacking.items()) if lacking else "") \
            or ("you stand where the next block goes: step aside." if body else stopped)
        need = f"you need {', '.join(plural(k, n) for k, n in lacking.items())} more. " if lacking else ""
        return refuse(f"nothing could be put up: {need}{why}".strip())
    done = project["total"] - len(left)
    world.revision += 1
    if left:
        project["todo"] = left
        world.project = project
        more = f" Still needed: {_needs(world, left)}."
        short = (" Missing in your bag: " + " ".join(source_line(world, k, n) for k, n in lacking.items())) if lacking else ""
        return (f"You put up {plural('block', put)}. Your {project['shape']}: {done} of {project['total']} blocks are up."
                f"{more}{short}")
    world.project = None
    if project["shape"] == "house" and project.get("door"):
        world.home_door = list(project["door"])
        return (f"You put up the last {plural('block', put)}: your house is finished. Its door is your home now: "
                'walk to the door (move with {"to": "home"}) and use with {"do": "enter"} goes into your room.')
    return f"You put up the last {plural('block', put)}: your {project['shape']} is finished ({project['total']} blocks)."


def build(world: World, a: dict, ctx: Ctx) -> str:
    """The action `build` (see HOW). A refused build changes nothing."""
    project = world.project
    if a.get("cancel") is True:
        if not project:
            return refuse("you have no build project to give up.")
        world.project = None
        world.revision += 1
        return f"You give up the {project['shape']}: the {project['total'] - len(project['todo'])} blocks that are up stay."
    if "shape" not in a:
        if not project:
            return refuse("you have no build project: start one with build and a `shape` (line, wall, floor or house).")
        return _work(world, project, ctx)
    if project:
        return refuse(f"your {project['shape']} is not finished. Continue it with build {{}}, or give it up with "
                      '{"cancel": true}.')
    shape = word(a.get("shape"))
    if shape not in PROJECT_SHAPES:
        return refuse("`shape` is one of " + ", ".join(PROJECT_SHAPES) + ".")
    way = direction(a.get("dir", world.facing), world.facing)
    if way not in FACINGS:
        return refuse("`dir` is north, east, south or west (the way the plan goes from you).")
    spec = _spec(shape, a)
    if isinstance(spec, str):
        return spec
    kind, nums = spec
    roof = item(a.get("roof", kind), BUILD_ITEMS)
    if roof is None:
        return refuse("`roof` is a block for building: " + ", ".join(sorted(BUILD_ITEMS)) + ".")
    todo, door, room = _cells(world, shape, way, kind, (nums[0], nums[1], nums[2]), roof)
    ops = _prepare(world, todo, room)
    if isinstance(ops, str):
        return refuse(ops)
    project = {"shape": shape, "total": len(todo), "todo": todo, "door": door}
    # The place is levelled, and the work starts; a refused work puts the land back (a refusal changes nothing).
    before = (dict(world.changes), world.revision)
    for x, y, z, name in ops:
        world.set_block(x, y, z, name)
    result = _work(world, project, ctx)
    if result.startswith(NOT_DONE):
        world.changes, world.revision = before
        world.index_cols()
        return result
    return f"You plan a {shape} of {project['total']} blocks ({_needs(world, todo)}) in front of you, to the {way}. {result}"


__all__ = ["BUILD_BLOCKS", "HOW", "build", "look_line", "project_text"]
