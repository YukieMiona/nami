"""Her world as data: the seed, her body, her bag, and only the blocks that differ from the land.

The visit record owns her history. The terrain can lag by one save after an interruption.
The first writable open imports the old world file without changing it. Replies only read.
A visit is in the record before it does anything (`reserve_visit`). A visit that is still open in the
record when a worker starts was cut off by the end of its process: `close_interrupted` keeps its count.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import tempfile
import threading
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..world_facts import GOAL_CHARS, MAX_WISHES, NAME_CHARS, WISH_CHARS, is_time, one_line
from .blocks import AIR, BLOCKS, ID, ITEMS, SIZE_X, SIZE_Y, SIZE_Z
from .gen import MAX_SEED, Terrain, col, generate, index, inside

FILE_NAME = "world.json"  # Read-only import source.
RECORD_FILE = "visits.json"
TERRAIN_FILE = "terrain.json"
RECORD_VERSION = 2  # Version 1 has no `active`.
VISIT_ID = re.compile(r"[0-9a-f]{16}")
# The names that `_staged` gives to the temporary files of a save.
_STAGED = re.compile(rf"(?:{re.escape(RECORD_FILE)}|{re.escape(TERRAIN_FILE)})\.[a-z0-9_]{{8}}\.tmp")
MAX_RECORD_BYTES = 128 * 1024
_FILES = threading.RLock()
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


class RecordCommitted(OSError):
    """The history was replaced. Only a failed terrain rename still needs a bag rollback."""

    def __init__(self, error: OSError, terrain_replaced: bool) -> None:
        super().__init__(type(error).__name__)
        self.terrain_replaced = terrain_replaced


def file_error(exc: WorldUnreadable | OSError) -> str:
    """Only the fixed validation reasons are safe to log. OS errors can include paths."""
    if isinstance(exc, WorldUnreadable):
        return f"WorldUnreadable reason={exc}"
    if isinstance(exc, RecordCommitted):
        return str(exc)
    return type(exc).__name__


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
    # The ID of the visit that is open ("": none). Its start is the last one of `visits`.
    active: str = ""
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
        "active": world.active,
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


def _body(data: dict) -> tuple[list[int], str]:
    pos, facing = data.get("pos"), data.get("facing")
    _need(isinstance(pos, list) and len(pos) == 3, "pos")
    _need(_int(pos[0], 0, SIZE_X) and _int(pos[1], 0, SIZE_Y) and _int(pos[2], 0, SIZE_Z), "pos")
    _need(facing in FACINGS, "facing")
    return list(pos), facing


@dataclass(frozen=True)
class MapHistory:
    """These words and coordinates belong only to the block world that she visited."""

    source: str
    seed: int
    goal: str
    places: list[dict]


@dataclass(frozen=True)
class VisitRecord:
    version: int
    created: float
    visits: list[float]
    visit_count: int
    active: str
    acts: list[list[str]]
    wishes: list[str]
    wished: list[float]
    told: float
    map_history: MapHistory

    def for_blocks(self) -> dict:
        data = asdict(self)
        history = data.pop("map_history")
        del data["version"]
        return {**data, "goal": history["goal"], "places": history["places"]}


def _history(data: dict) -> VisitRecord:
    """Validate the shared fields. Only the old import format permits absent fields."""
    _need(_int(data.get("seed"), 0, MAX_SEED), "seed")
    _need(is_time(data.get("created")), "created")
    places = data.get("places")
    _need(isinstance(places, list) and len(places) <= MAX_PLACES and all(_place_ok(p) for p in places), "places")
    goal = data.get("goal")
    _need(isinstance(goal, str) and len(goal) <= GOAL_CHARS, "goal")
    # An older file has no visits and no told time: both are optional.
    visits, told = data.get("visits", []), data.get("told", 0.0)
    _need(isinstance(visits, list) and len(visits) <= MAX_VISITS and all(is_time(t) for t in visits), "visits")
    _need(is_time(told), "told")
    count, wished = data.get("visit_count", len(visits)), data.get("wished", [])
    _need(_int(count, len(visits), 10**9), "visit_count")
    _need(count == 0 or bool(visits), "missing starts")
    active = data.get("active", "")
    _need(active == "" or (isinstance(active, str) and VISIT_ID.fullmatch(active) is not None and bool(visits)), "active")
    _need(isinstance(wished, list) and len(wished) <= MAX_WISHES and all(is_time(t) for t in wished), "wished")
    # A file from before the kinds of action has no "acts": it is optional.
    acts = data.get("acts", [])
    _need(isinstance(acts, list) and len(acts) <= MAX_ACTS and all(
        isinstance(one, list) and len(one) <= ACT_KINDS and all(isinstance(k, str) and 0 < len(k) <= ACT_CHARS for k in one)
        for one in acts), "acts")
    wishes = _need(_text_list(data.get("wishes"), MAX_WISHES, WISH_CHARS), "wishes")
    return VisitRecord(RECORD_VERSION, float(data["created"]), list(map(float, visits)), count, active,
                       [list(one) for one in acts], wishes, list(map(float, wished)), float(told),
                       MapHistory("blocks", data["seed"], goal, list(places)))


def from_json(data: Any) -> World:
    """A world from the parsed file. Raises WorldUnreadable for anything that this code did not write."""
    _need(isinstance(data, dict), "root")
    version = data.get("version")
    _need(_int(version, 1, 10**6), "version")
    if version > VERSION:
        raise WorldUnreadable(f"version:{version}")
    pos, facing = _body(data)
    record = _history(data)
    animals, grown = data.get("animals"), data.get("grown")
    _need(isinstance(animals, dict) and all(_animal_ok(k, v) for k, v in animals.items()), "animals")
    _need(isinstance(grown, list) and len(grown) <= MAX_GROWN and all(_grown_ok(g) for g in grown), "grown")
    signs, chests = _signs_and_chests(data)
    # A file from before her room was the inside of her home has no "inside": she is outside.
    in_home = data.get("inside", False)
    _need(isinstance(in_home, bool) or None, "inside")
    # A file from before houses has no "home" and no "project": her home is the home of the land.
    home_door, project = data.get("home"), data.get("project")
    _need(home_door is None or _where(home_door, 0) is not None, "home")
    _need(project is None or _project_ok(project), "project")
    world = World(
        seed=record.map_history.seed, pos=pos, facing=facing, **record.for_blocks(),
        bag=_need(_counts(data.get("bag"), BAG_KINDS), "bag"),
        changes=_changes(data.get("changes")), plants=_plants(data.get("plants")),
        signs=signs, chests=chests, animals=dict(animals), grown=list(grown), inside=in_home,
        home_door=list(home_door) if home_door else None,
        project={**project, "todo": [list(e) for e in project["todo"]]} if project else None,
    )
    world.index_cols()
    return world


def _unique(pairs: list[tuple[str, Any]]) -> dict:
    data = dict(pairs)
    _need(len(data) == len(pairs), "duplicate")
    return data


def _read(path: Path, limit: int = MAX_FILE_BYTES) -> dict:
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise WorldUnreadable("size")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError) as exc:
        raise WorldUnreadable(type(exc).__name__) from exc
    _need(isinstance(data, dict), "root")
    return data


def read_record(folder: Path) -> VisitRecord:
    """Read only the record. A missing record is never an empty visit history."""
    try:
        data = _read(folder / RECORD_FILE, MAX_RECORD_BYTES)
    except FileNotFoundError as exc:
        raise WorldUnreadable("missing record") from exc
    if _int(data.get("version"), 1, 2):
        _need("active" not in data, "record")
        data["active"] = ""
    _need(data.keys() == VisitRecord.__annotations__.keys(), "record")
    _need(_int(data["version"], 1, RECORD_VERSION + 1), "record version")
    history = data.pop("map_history")
    _need(isinstance(history, dict) and history.keys() == MapHistory.__annotations__.keys(), "history")
    _need(history["source"] == "blocks", "source")
    record = _history({**data, **history})
    _need(len(record.wishes) == len(record.wished), "wish times")
    return record


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _split(folder: Path) -> bool:
    return _present(folder / TERRAIN_FILE) or _present(folder / RECORD_FILE)


def _load(folder: Path) -> World | None:
    if not _split(folder):
        return from_json(_read(folder / FILE_NAME)) if _present(folder / FILE_NAME) else None
    return _pair(folder)


def _pair(folder: Path) -> World:
    record = read_record(folder)
    try:
        terrain = _read(folder / TERRAIN_FILE)
    except FileNotFoundError:
        # Read-only callers can see a recovered view. Only open_world repairs the pair.
        if _present(folder / TERRAIN_FILE):
            raise WorldUnreadable("missing terrain") from None
        old = folder / FILE_NAME
        candidate = (from_json(_read(old)) if _present(old)
                     else new_world(record.map_history.seed, record.created))
        if _history(to_json(candidate)) != record:
            raise WorldUnreadable("missing terrain") from None
        return candidate
    _need(terrain.get("seed") == record.map_history.seed and type(terrain.get("seed")) is int, "different map")
    fields = record.for_blocks()
    _need(fields.keys().isdisjoint(terrain), "history in terrain")
    return from_json({**terrain, **fields})


def snapshot(path: Path) -> World:
    """Load a split record with its terrain, or a legacy file, for a read-only evaluation."""
    if path.name == RECORD_FILE:
        return _pair(path.parent)
    return from_json(_read(path))


def load(settings: Any) -> World | None:
    """Read without migration, including on the reply path."""
    with _FILES:
        return _load(Path(world_dir(settings)))


def open_world(settings: Any, *, now: float, seed: int | None = None) -> World:
    """Import once on a writable open. Only a new installation starts with empty counters."""
    with _FILES:
        folder = Path(world_dir(settings))
        found = _load(folder)
        _remove_staged(folder)
        if found is None:
            # A first visit must not leave a nonempty record with no terrain to recover.
            found = new_world(seed_for(now) if seed is None else seed, now)
        if not _split(folder):
            save(settings, found)
        elif not _present(folder / TERRAIN_FILE):
            _, terrain = _encode_pair(found)
            with _staged(folder / TERRAIN_FILE, terrain) as temp:
                os.replace(temp, folder / TERRAIN_FILE)
                _sync(folder)
        return found


def reserve_visit(settings: Any, *, now: float, visit_id: str) -> World:
    """Charge a visit: its start, the lifetime count and its ID, in one rename of the record.

    Call it before the first model call or action, and act only on the world that it returns. A check that can
    fail with no charge goes before this call. When it raises, no visit starts; read the counts from the file again,
    because the rename can be done (RecordCommitted). A charge is never taken back.
    """
    with _FILES:
        world = open_world(settings, now=now)
        note_visit(world, now)
        world.active = visit_id
        _commit_record(settings, world)
        return world


def close_interrupted(settings: Any, *, now: float) -> World:
    """Close the visit that a stopped process left open. Its start and the count stay."""
    with _FILES:
        world = open_world(settings, now=now)
        world.active = ""
        _commit_record(settings, world)
        return world


def save_record(settings: Any, world: World) -> None:
    """Save her history only, after a visit to a real game: the file of the terrain stays as it is."""
    with _FILES:
        _need(read_record(Path(world_dir(settings))).map_history.seed == world.seed, "different map")
        _commit_record(settings, world)
        world.revision = 0


def _commit_record(settings: Any, world: World) -> None:
    """Replace the record only. The terrain is encoded too: a world that cannot be saved starts no visit."""
    folder = Path(world_dir(settings))
    record, _ = _encode_pair(world)
    with _staged(folder / RECORD_FILE, record) as temp:
        os.replace(temp, folder / RECORD_FILE)
        try:
            _sync(folder)
        except OSError as exc:
            raise RecordCommitted(exc, False) from exc


def _remove_staged(folder: Path) -> None:
    """Remove what a killed save left. The caller holds _FILES, so no save of this process runs."""
    if not folder.is_dir():
        return
    for path in folder.iterdir():
        if _STAGED.fullmatch(path.name) and stat.S_ISREG(path.lstat().st_mode):
            path.unlink()


def _encode_pair(world: World) -> tuple[bytes, bytes]:
    terrain = to_json(world)
    record = _history(terrain)
    for key in record.for_blocks():
        del terrain[key]

    def encode(data: dict, limit: int) -> bytes:
        try:
            raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (ValueError, RecursionError) as exc:
            raise WorldUnreadable("encoding") from exc
        if len(raw) > limit:
            raise WorldUnreadable("size")
        return raw

    return encode(asdict(record), MAX_RECORD_BYTES), encode(terrain, MAX_FILE_BYTES)


@contextlib.contextmanager
def _staged(path: Path, raw: bytes) -> Iterator[str]:
    fd, temp = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        yield temp
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)


def _sync(folder: Path) -> None:
    if os.name == "posix":
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def save(settings: Any, world: World) -> None:
    """Stage both files before either rename. Commit the count and goal first."""
    with _FILES:
        folder = Path(world_dir(settings))
        if _split(folder):
            prior = read_record(folder)
            _need(prior.map_history.seed == world.seed, "different map")
        record, terrain = _encode_pair(world)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (_staged(folder / RECORD_FILE, record) as first,
              _staged(folder / TERRAIN_FILE, terrain) as second):
            os.replace(first, folder / RECORD_FILE)
            replaced = False
            try:
                _sync(folder)
                os.replace(second, folder / TERRAIN_FILE)
                replaced = True
                _sync(folder)
            except OSError as exc:
                raise RecordCommitted(exc, replaced) from exc
        world.revision = 0
