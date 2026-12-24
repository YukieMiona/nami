"""Her world as data: the seed, her body, her bag, and only the blocks that differ from the land.

The file is `world.json` in WORLD_DIR (default `<DATA_DIR>/world`). Only this
code writes it, with a temporary file and a rename, so a reader sees the old
world or the new one. A file that this code cannot read raises WorldUnreadable
and is never replaced by a new world.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from typing import Any

from ..world_facts import GOAL_CHARS, MAX_WISHES, NAME_CHARS, WISH_CHARS, is_time, one_line
from .blocks import AIR, BLOCKS, ID, ITEMS, SIZE_X, SIZE_Y, SIZE_Z
from .gen import MAX_SEED, Terrain, col, generate, index, inside

FILE_NAME = "world.json"
VERSION = 1
MAX_FILE_BYTES = 4_000_000
MAX_CHANGES = 20_000
MAX_PLANTS = 400
MAX_PLACES = 40
MAX_SIGNS = 80
MAX_CHESTS = 40
MAX_GROWN = 30
# The start times of her last visits (her own time, app/world_time.py), newest last.
MAX_VISITS = 48
# The kinds of action of her last visits (app/world_time.py: a visit that repeats the ones before it), newest
# last: at most MAX_ACTS visits, ACT_KINDS kinds each, ACT_CHARS characters each ("use pet").
MAX_ACTS = 6
ACT_KINDS = 8
ACT_CHARS = 24
BAG_KINDS = 24
CHEST_KINDS = 24
STACK = 999
# A build project (app/world/house.py): the shapes, and the most blocks that wait in it.
PROJECT_SHAPES = ("line", "wall", "floor", "house")
MAX_PROJECT = 200
NOTE_CHARS = 120
SIGN_CHARS = 80
FACINGS = ("north", "east", "south", "west")
ANIMAL_IDS = ("cat", "rabbit1", "rabbit2", "rabbit3", "bird1", "bird2", "bird3", "bird4", "fish1", "fish2", "fish3")
PLANT_KINDS = ("sapling", "crop", "red_flower", "yellow_flower", "blue_flower", "white_flower", "pink_flower")
START_BAG = {"torch": 4, "sapling": 2, "seeds": 6, "bread": 2}


class WorldUnreadable(Exception):
    """The world file is there, and it is not a world that this code can read."""


def world_dir(settings: Any) -> str:
    """WORLD_DIR, or `<DATA_DIR>/world` (beside the room folder)."""
    return getattr(settings, "world_dir", "") or os.path.join(getattr(settings, "data_dir", "/data"), "world")


@dataclass
class World:
    seed: int
    created: float
    pos: list[int]
    facing: str = "north"
    bag: dict[str, int] = field(default_factory=dict)
    # block index -> block id, only where the block differs from the land.
    changes: dict[int, int] = field(default_factory=dict)
    # block index -> (kind, time planted).
    plants: dict[int, tuple[str, float]] = field(default_factory=dict)
    signs: dict[int, str] = field(default_factory=dict)
    chests: dict[int, dict[str, int]] = field(default_factory=dict)
    places: list[dict] = field(default_factory=list)
    animals: dict[str, dict] = field(default_factory=dict)
    goal: str = ""
    wishes: list[str] = field(default_factory=list)
    # [time, kind, x, y]: what grew, newest last.
    grown: list[list] = field(default_factory=list)
    # When each wish was kept (seconds; 0: not known), in the order of `wishes`.
    wished: list[float] = field(default_factory=list)
    # The start times of her last MAX_VISITS visits, newest last (note_visit).
    visits: list[float] = field(default_factory=list)
    # The kinds of action of her last MAX_ACTS visits, newest last (note_acts).
    acts: list[list[str]] = field(default_factory=list)
    # How many visits she made in all (visits keeps only the last MAX_VISITS times).
    visit_count: int = 0
    # When a wish from a visit last went to her open thoughts (0: never).
    told: float = 0.0
    # She is inside her home, in her room (app/world/inside.py). Her place on the land stays `pos`.
    inside: bool = False
    # The door of a house that she built (x, y, level): her home when it is set (app/world/house.py). None: the
    # home of the land.
    home_door: list[int] | None = None
    # The build project that goes on over her visits: {"shape", "total", "todo": [[x, y, z, name], ...],
    # "door": [x, y, z] or None}. None: no project.
    project: dict | None = None
    # Changes since the load; the caller saves when it is not 0.
    revision: int = 0
    # column -> levels with a change, so the top of a column is fast to find.
    _cols: dict[int, set[int]] = field(default_factory=dict, repr=False)
    # The land of the seed, kept here so that a lookup of a block does not go through the cache each time.
    _land: Terrain | None = field(default=None, repr=False, compare=False)

    @property
    def land(self) -> Terrain:
        if self._land is None or self._land.seed != self.seed:
            self._land = generate(self.seed)
        return self._land

    @property
    def home(self) -> tuple[int, int, int]:
        """The door of her home: the door of the house that she built, else the home of the land."""
        if self.home_door is not None:
            x, y, z = self.home_door
            return x, y, z
        return self.land.home

    def block_id(self, x: int, y: int, z: int) -> int:
        if not inside(x, y) or z >= SIZE_Z:
            return AIR
        if z < 0:
            return ID["bedrock"]
        i = index(x, y, z)
        found = self.changes.get(i)
        return self.land.blocks[i] if found is None else found

    def name_at(self, x: int, y: int, z: int) -> str:
        return BLOCKS[self.block_id(x, y, z)].name

    def set_block(self, x: int, y: int, z: int, name: str) -> bool:
        """Put a block. False when the world holds MAX_CHANGES changes already."""
        i = index(x, y, z)
        number = ID[name]
        if self.land.blocks[i] == number:
            self.changes.pop(i, None)
            self._cols.get(col(x, y), set()).discard(z)
        else:
            if i not in self.changes and len(self.changes) >= MAX_CHANGES:
                return False
            self.changes[i] = number
            self._cols.setdefault(col(x, y), set()).add(z)
        self.revision += 1
        return True

    def top(self, x: int, y: int) -> int:
        """The highest block that is not air in the column (0 outside the world)."""
        if not inside(x, y):
            return 0
        c = col(x, y)
        start = self.land.top[c]
        changed = self._cols.get(c)
        if changed:
            start = max(start, *changed)
        for z in range(start, -1, -1):
            if self.block_id(x, y, z) != AIR:
                return z
        return 0

    def index_cols(self) -> None:
        self._cols = {}
        for i in self.changes:
            self._cols.setdefault(i // SIZE_Z, set()).add(i % SIZE_Z)

    def add_item(self, item: str, count: int) -> bool:
        """Put items in the bag. False (and no change) when the bag has no room."""
        have = self.bag.get(item, 0)
        if have + count > STACK or (not have and len(self.bag) >= BAG_KINDS):
            return False
        self.bag[item] = have + count
        self.revision += 1
        return True

    def take_item(self, item: str, count: int) -> bool:
        have = self.bag.get(item, 0)
        if have < count:
            return False
        if have == count:
            del self.bag[item]
        else:
            self.bag[item] = have - count
        self.revision += 1
        return True


def new_world(seed: int, now: float) -> World:
    """A new world from the seed, with her at home and a small start bag."""
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed < MAX_SEED:
        raise ValueError("seed")
    land = generate(seed)
    return World(seed=seed, created=float(now), pos=list(land.home), bag=dict(START_BAG))


def note_visit(world: World, now: float) -> None:
    """Keep the start of a visit: the count for her day and the gap to the next visit come from these times."""
    world.visits = [*world.visits, float(now)][-MAX_VISITS:]
    world.visit_count = max(world.visit_count, len(world.visits) - 1) + 1
    world.revision += 1


def last_visit(world: World) -> float:
    """The start of her last visit, or 0.0 before the first one."""
    return max(world.visits, default=0.0)


def wish_times(world: World) -> list[float]:
    """When each wish was kept, in the order of `wishes` (0.0 when it is not known)."""
    times = list(world.wished[: len(world.wishes)])
    return times + [0.0] * (len(world.wishes) - len(times))


def add_wish(world: World, text: str, now: float) -> str:
    """Keep a wish (one line, at most WISH_CHARS). When MAX_WISHES are kept, the oldest goes. Returns the
    wish that was kept ("" for no words). The caller checks the words (muted names, instructions)."""
    wish = one_line(text, WISH_CHARS)
    if not wish:
        return ""
    times = wish_times(world)
    wishes = list(world.wishes)
    if wish in wishes:
        at = wishes.index(wish)
        del wishes[at], times[at]
    wishes.append(wish)
    times.append(float(now))
    world.wishes, world.wished = wishes[-MAX_WISHES:], times[-MAX_WISHES:]
    world.revision += 1
    return wish


def note_acts(world: World, kinds: list[str]) -> None:
    """Keep the kinds of action of the visit that ends (at most ACT_KINDS, each cut to ACT_CHARS)."""
    kept = [one_line(k, ACT_CHARS) for k in kinds[:ACT_KINDS]]
    world.acts = [*world.acts, [k for k in kept if k]][-MAX_ACTS:]
    world.revision += 1


def note_told(world: World, now: float) -> None:
    """Keep the time when a wish from a visit went to her open thoughts."""
    world.told = float(now)
    world.revision += 1


def seed_for(now: float) -> int:
    """A seed when the caller gives none: from the time of the first visit."""
    return int(now) % MAX_SEED


# ---- the file -------------------------------------------------------------------------------


def _xyz(i: int) -> list[int]:
    c, z = divmod(i, SIZE_Z)
    y, x = divmod(c, SIZE_X)
    return [x, y, z]


def to_json(world: World) -> dict:
    return {
        "version": VERSION,
        "seed": world.seed,
        "created": world.created,
        "pos": list(world.pos),
        "facing": world.facing,
        "bag": dict(sorted(world.bag.items())),
        "changes": [[*_xyz(i), BLOCKS[b].name] for i, b in sorted(world.changes.items())],
        "plants": [[*_xyz(i), kind, t] for i, (kind, t) in sorted(world.plants.items())],
        "signs": [[*_xyz(i), text] for i, text in sorted(world.signs.items())],
        "chests": [[*_xyz(i), dict(sorted(items.items()))] for i, items in sorted(world.chests.items())],
        "places": world.places,
        "animals": world.animals,
        "goal": world.goal,
        "wishes": world.wishes,
        "grown": world.grown,
        "wished": wish_times(world),
        "visits": world.visits,
        "visit_count": world.visit_count,
        "told": world.told,
        "acts": world.acts,
        "inside": world.inside,
        "home": world.home_door,
        "project": world.project,
    }


def _int(value: Any, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value < high


def _where(entry: Any, extra: int) -> int | None:
    """The block index of `[x, y, z, ...]` with `extra` more values, or None."""
    if not isinstance(entry, list) or len(entry) != 3 + extra:
        return None
    x, y, z = entry[:3]
    if not (_int(x, 0, SIZE_X) and _int(y, 0, SIZE_Y) and _int(z, 0, SIZE_Z)):
        return None
    return index(x, y, z)


def _counts(value: Any, kinds: int) -> dict[str, int] | None:
    if not isinstance(value, dict) or len(value) > kinds:
        return None
    if not all(k in ITEMS and _int(n, 1, STACK + 1) for k, n in value.items()):
        return None
    return dict(value)


def _text_list(value: Any, count: int, limit: int) -> list[str] | None:
    if not isinstance(value, list) or len(value) > count:
        return None
    if not all(isinstance(t, str) and len(t) <= limit for t in value):
        return None
    return list(value)


def _need(value: Any, what: str) -> Any:
    """`value`, unless it is None or False: then the file is not one that this code wrote."""
    if value is None or value is False:
        raise WorldUnreadable(f"shape:{what}")
    return value


def _changes(data: list) -> dict[int, int]:
    out: dict[int, int] = {}
    for entry in _need(isinstance(data, list) and len(data) <= MAX_CHANGES and data, "changes"):
        i = _need(_where(entry, 1), "changes")
        _need(isinstance(entry[3], str) and entry[3] in ID, "changes")
        out[i] = ID[entry[3]]
    return out


def _plants(data: list) -> dict[int, tuple[str, float]]:
    out: dict[int, tuple[str, float]] = {}
    for entry in _need(isinstance(data, list) and len(data) <= MAX_PLANTS and data, "plants"):
        i = _need(_where(entry, 2), "plants")
        _need(entry[3] in PLANT_KINDS and is_time(entry[4]), "plants")
        out[i] = (entry[3], float(entry[4]))
    return out


def _signs_and_chests(data: dict) -> tuple[dict[int, str], dict[int, dict[str, int]]]:
    signs: dict[int, str] = {}
    for entry in _need(isinstance(data.get("signs"), list) and len(data["signs"]) <= MAX_SIGNS and data["signs"], "signs"):
        i = _need(_where(entry, 1), "signs")
        _need(isinstance(entry[3], str) and len(entry[3]) <= SIGN_CHARS, "signs")
        signs[i] = entry[3]
    chests: dict[int, dict[str, int]] = {}
    for entry in _need(isinstance(data.get("chests"), list) and len(data["chests"]) <= MAX_CHESTS and data["chests"], "chests"):
        i = _need(_where(entry, 1), "chests")
        chests[i] = _need(_counts(entry[3], CHEST_KINDS), "chests")
    return signs, chests


def _place_ok(place: Any) -> bool:
    return (
        isinstance(place, dict)
        and isinstance(place.get("name"), str) and 0 < len(place["name"]) <= NAME_CHARS
        and isinstance(place.get("note"), str) and len(place["note"]) <= NOTE_CHARS
        and _int(place.get("x"), 0, SIZE_X) and _int(place.get("y"), 0, SIZE_Y) and _int(place.get("z"), 0, SIZE_Z)
        and is_time(place.get("t"))
    )


def _animal_ok(key: Any, entry: Any) -> bool:
    if key not in ANIMAL_IDS or not isinstance(entry, dict):
        return False
    return (
        isinstance(entry.get("name", ""), str) and len(entry.get("name", "")) <= NAME_CHARS
        and all(is_time(entry.get(k, 0)) for k in ("met", "fed"))
        and _int(entry.get("fed_count", 0), 0, 10**6)
    )


def _grown_ok(entry: Any) -> bool:
    return (
        isinstance(entry, list) and len(entry) == 4 and is_time(entry[0]) and entry[1] in PLANT_KINDS
        and _int(entry[2], 0, SIZE_X) and _int(entry[3], 0, SIZE_Y)
    )


def _project_ok(project: Any) -> bool:
    if not isinstance(project, dict) or project.get("shape") not in PROJECT_SHAPES:
        return False
    todo, total, door = project.get("todo"), project.get("total"), project.get("door")
    if not (isinstance(todo, list) and len(todo) <= MAX_PROJECT and _int(total, 1, MAX_PROJECT + 1) and len(todo) <= total):
        return False
    for entry in todo:
        if not (isinstance(entry, list) and len(entry) == 4 and _where(entry[:3], 0) is not None
                and isinstance(entry[3], str) and entry[3] in ID and entry[3] not in ("air", "bedrock", "water")):
            return False
    return door is None or _where(door, 0) is not None


def _body(data: dict) -> tuple[int, float, list[int], str]:
    seed, created, pos, facing = data.get("seed"), data.get("created"), data.get("pos"), data.get("facing")
    _need(_int(seed, 0, MAX_SEED), "seed")
    _need(is_time(created), "created")
    _need(isinstance(pos, list) and len(pos) == 3, "pos")
    _need(_int(pos[0], 0, SIZE_X) and _int(pos[1], 0, SIZE_Y) and _int(pos[2], 0, SIZE_Z), "pos")
    _need(facing in FACINGS, "facing")
    return seed, float(created), list(pos), facing


def from_json(data: Any) -> World:
    """A world from the parsed file. Raises WorldUnreadable for anything that this code did not write."""
    _need(isinstance(data, dict), "root")
    version = data.get("version")
    _need(_int(version, 1, 10**6), "version")
    if version > VERSION:
        raise WorldUnreadable(f"version:{version}")
    seed, created, pos, facing = _body(data)
    places, animals = data.get("places"), data.get("animals")
    _need(isinstance(places, list) and len(places) <= MAX_PLACES and all(_place_ok(p) for p in places), "places")
    _need(isinstance(animals, dict) and all(_animal_ok(k, v) for k, v in animals.items()), "animals")
    goal, grown = data.get("goal"), data.get("grown")
    _need(isinstance(goal, str) and len(goal) <= GOAL_CHARS, "goal")
    _need(isinstance(grown, list) and len(grown) <= MAX_GROWN and all(_grown_ok(g) for g in grown), "grown")
    signs, chests = _signs_and_chests(data)
    # An older file has no visits and no told time: both are optional.
    visits, told = data.get("visits", []), data.get("told", 0.0)
    _need(isinstance(visits, list) and len(visits) <= MAX_VISITS and all(is_time(t) for t in visits), "visits")
    _need(is_time(told), "told")
    count, wished = data.get("visit_count", len(visits)), data.get("wished", [])
    _need(_int(count, len(visits), 10**9), "visit_count")
    _need(isinstance(wished, list) and len(wished) <= MAX_WISHES and all(is_time(t) for t in wished), "wished")
    # A file from before the kinds of action has no "acts": it is optional.
    acts = data.get("acts", [])
    _need(isinstance(acts, list) and len(acts) <= MAX_ACTS and all(
        isinstance(one, list) and len(one) <= ACT_KINDS and all(isinstance(k, str) and 0 < len(k) <= ACT_CHARS for k in one)
        for one in acts), "acts")
    # A file from before her room was the inside of her home has no "inside": she is outside.
    in_home = data.get("inside", False)
    _need(isinstance(in_home, bool) or None, "inside")
    # A file from before houses has no "home" and no "project": her home is the home of the land.
    home_door, project = data.get("home"), data.get("project")
    _need(home_door is None or _where(home_door, 0) is not None, "home")
    _need(project is None or _project_ok(project), "project")
    world = World(
        seed=seed, created=created, pos=pos, facing=facing,
        bag=_need(_counts(data.get("bag"), BAG_KINDS), "bag"),
        changes=_changes(data.get("changes")), plants=_plants(data.get("plants")),
        signs=signs, chests=chests, places=list(places), animals=dict(animals), goal=goal,
        wishes=_need(_text_list(data.get("wishes"), MAX_WISHES, WISH_CHARS), "wishes"), grown=list(grown),
        visits=[float(t) for t in visits], told=float(told), visit_count=count, wished=[float(t) for t in wished],
        acts=[list(one) for one in acts], inside=in_home,
        home_door=list(home_door) if home_door else None,
        project={**project, "todo": [list(e) for e in project["todo"]]} if project else None,
    )
    world.index_cols()
    return world


def load(settings: Any) -> World | None:
    """Her world from the file, or None when there is no file.

    Raises WorldUnreadable for a file that is not a world of this code, and OSError when it cannot be read.
    """
    path = os.path.join(world_dir(settings), FILE_NAME)
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(raw) > MAX_FILE_BYTES:
        raise WorldUnreadable("size")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise WorldUnreadable(type(exc).__name__) from exc
    return from_json(data)


def open_world(settings: Any, *, now: float, seed: int | None = None) -> World:
    """Her world from the file, or a new world (seed `seed`, else from `now`) when there is no file."""
    found = load(settings)
    if found is not None:
        return found
    return new_world(seed_for(now) if seed is None else seed, now)


def save(settings: Any, world: World) -> None:
    """Write the world: a temporary file in the same folder, then one rename."""
    folder = world_dir(settings)
    # Mode 700 only for a folder that this code makes: WORLD_DIR can be a folder that other programs read.
    os.makedirs(folder, mode=0o700, exist_ok=True)
    path = os.path.join(folder, FILE_NAME)
    fd, temp = tempfile.mkstemp(prefix=f"{FILE_NAME}.", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(to_json(world), handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    world.revision = 0
