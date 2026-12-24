"""What is in her reach, how to aim at it, and the blocks that a word names.

Her arms reach REACH blocks in the 8 compass directions, from 2 below her feet to 3 above them. A block that
is not on one of those 8 lines (2 blocks south and 1 east) is not in reach. In a real visit (2026-11-14) she
swung at air 33 times in 35 digs next to a tree: the look said "a tree from 4 blocks", and `dig` needs the
exact direction, distance and height. The texts here tell her what is in reach and how to aim at it, and
`what` lets her aim with a word ("log", "tree", 木头).
"""

from __future__ import annotations

from typing import Any, NamedTuple

from .args import COMPASS, word
from .blocks import BLOCKS, FLOWERS, ID, UNDIGGABLE, blocks_away, words
from .common import LEVELS, REACH
from .gen import inside
from .names import THINGS
from .state import World

# The longest word that `what` takes (a longer value is refused, not searched).
WHAT_CHARS = 40
# The most things in a line of what is in reach.
REACH_SHOWN = 3
# How far the search for the nearest block of a kind goes (blocks, each way), and how far `move` walks to one.
NEAR_BLOCKS = 12
# The ground: listed after the other things in reach (she stands on it, it is everywhere).
GROUND = frozenset({"grass", "dirt", "sand", "stone", "farmland", "path"})
# What she most likely wants after a dig that hit air: a tree first, then the small things, then the rest.
_WANT = ("log", "leaves", *FLOWERS, "coal_ore", "iron_ore", "clay", "tall_grass", "crop", "sapling")

# Words that name a kind of block, besides the names of app/world/names.py (in the 4 languages).
_TREE = ("tree", "trees", "树", "樹", "大树", "大樹", "木", "き")
_LOG = ("trunk", "wood", "timber", "树干", "樹幹", "树木", "樹木", "木材", "幹")
_ALIASES: dict[str, frozenset[str]] = {
    **{w: frozenset({"log"}) for w in _LOG},
    "flower": frozenset(FLOWERS), "flowers": frozenset(FLOWERS), "花": frozenset(FLOWERS), "はな": frozenset(FLOWERS),
    "ore": frozenset({"coal_ore", "iron_ore"}), "矿": frozenset({"coal_ore", "iron_ore"}),
    "礦": frozenset({"coal_ore", "iron_ore"}), "鉱石": frozenset({"coal_ore", "iron_ore"}),
    "rock": frozenset({"stone"}), "石": frozenset({"stone"}), "leaf": frozenset({"leaves"}),
    "water": frozenset({"water"}), "水": frozenset({"water"}),
}


def _word_table() -> dict[str, frozenset[str]]:
    table: dict[str, set[str]] = {}
    for key, names in THINGS.items():
        if key not in ID or key == "air":
            continue
        for one in (key, key.replace("_", " "), *names.en, *names.zh, *names.zh_tw, *names.ja):
            table.setdefault(one.casefold(), set()).add("door" if key == "door_open" else key)
    return {k: frozenset(v) for k, v in table.items()}


_WORDS = _word_table()


class Kind(NamedTuple):
    # The block names that the word names.
    names: frozenset[str]
    # The word names a whole tree: `dig` fells it.
    tree: bool
    # The word for the texts ("log", "flower").
    label: str


def what_kind(value: Any) -> Kind | str:
    """The blocks that `what` names, or a refusal reason (model output: not a string, too long, unknown)."""
    text = word(value) if isinstance(value, str) and len(value) <= WHAT_CHARS else None
    if text is None:
        return f"`what` is a short word for a block, for example tree, log, leaves, stone, sand or a flower (at most {WHAT_CHARS} characters)."
    if text in _TREE:
        return Kind(frozenset({"log"}), True, "tree")
    found = _ALIASES.get(text) or _WORDS.get(text)
    if found is None and text.endswith("s"):
        found = _WORDS.get(text[:-1]) or (_WORDS.get(text[:-2]) if text.endswith("es") else None)
    if not found:
        return f'there is no block called "{text[:WHAT_CHARS]}". Try tree, log, leaves, stone, sand, dirt, grass or a flower.'
    label = "flower" if found == frozenset(FLOWERS) else "ore" if len(found) > 1 else words(next(iter(found)))
    return Kind(frozenset(found), False, label)


class Spot(NamedTuple):
    name: str
    x: int
    y: int
    z: int
    way: str
    far: int
    height: int

    def args(self) -> dict[str, Any]:
        return {"dir": self.way, "distance": self.far, "height": self.height}

    def text(self, how: bool = True) -> str:
        """`a log 1 block southeast, at your eyes (dir southeast, distance 1, height 1)`."""
        thing = words(self.name)
        article = "" if thing.endswith(("s", "grass", "sand", "dirt", "stone", "water", "clay", "farmland")) else "a "
        aim = f" (dir {self.way}, distance {self.far}, height {self.height})" if how else ""
        return f"{article}{thing} {blocks_away(self.far)} {self.way}, {LEVELS[self.height]}{aim}"


def in_reach(world: World) -> list[Spot]:
    """Each block in her reach that is not air, nearest first (the 8 directions, distance 1 to REACH, height -2 to 3)."""
    x, y, z = world.pos
    out = []
    for way, (dx, dy) in COMPASS.items():
        for far in range(1, REACH + 1):
            tx, ty = x + dx * far, y + dy * far
            if not inside(tx, ty):
                break
            for height in range(-2, 4):
                name = BLOCKS[world.block_id(tx, ty, z + height)].name
                if name not in UNDIGGABLE or name == "water":
                    out.append(Spot(name, tx, ty, z + height, way, far, height))
    out.sort(key=lambda s: (s.far, abs(s.height), list(COMPASS).index(s.way)))
    return out


def nearest_in_reach(world: World, names: frozenset[str]) -> Spot | None:
    return next((s for s in in_reach(world) if s.name in names), None)


def reach_text(world: World, prefer: frozenset[str] = frozenset(), limit: int = REACH_SHOWN, how: bool = True) -> str:
    """"In reach: a log 1 block north, at your feet (dir north, ...); ...": one (the nearest) of each kind, the
    kinds in `prefer` first, then the things that she most likely wants, the ground last; "" for nothing."""
    first: dict[str, Spot] = {}
    for spot in in_reach(world):
        if spot.name != "water":
            first.setdefault(spot.name, spot)

    def rank(spot: Spot) -> tuple:
        want = _WANT.index(spot.name) if spot.name in _WANT else len(_WANT)
        return (spot.name not in prefer, spot.name in GROUND, want, spot.far, abs(spot.height))

    shown = sorted(first.values(), key=rank)[:limit]
    return ("In reach: " + "; ".join(s.text(how) for s in shown) + ".") if shown else ""


def offset_words(dx: int, dy: int) -> str:
    """`4 blocks south, 1 block east` for an offset (north and south first)."""
    parts = []
    if dy:
        parts.append(f"{blocks_away(abs(dy))} {'north' if dy > 0 else 'south'}")
    if dx:
        parts.append(f"{blocks_away(abs(dx))} {'east' if dx > 0 else 'west'}")
    return ", ".join(parts) or "where you stand"


def nearest(world: World, names: frozenset[str], radius: int = NEAR_BLOCKS) -> tuple[int, int, int] | None:
    """The nearest block of a kind within `radius` columns, from 3 below her feet to 8 above (not in her column)."""
    x, y, z = world.pos
    best = None
    for cx in range(x - radius, x + radius + 1):
        for cy in range(y - radius, y + radius + 1):
            if (cx, cy) == (x, y) or not inside(cx, cy):
                continue
            d = max(abs(cx - x), abs(cy - y))
            if best is not None and d > best[0]:
                continue
            for cz in range(z - 3, z + 9):
                if BLOCKS[world.block_id(cx, cy, cz)].name in names:
                    key = (d, abs(cz - z), cx, cy, cz)
                    best = key if best is None or key < best else best
                    break
    return None if best is None else best[2:]


#: How deep under her feet `under_feet` looks.
UNDER_BLOCKS = 8


def under_feet(world: World, names: frozenset[str]) -> int:
    """How many blocks under her feet the nearest block of a kind is, straight down (0: none within UNDER_BLOCKS).
    `nearest` does not look in her column; this does (her coal ore was 5 blocks under her feet)."""
    x, y, z = world.pos
    for depth in range(1, UNDER_BLOCKS + 1):
        if z - depth >= 0 and BLOCKS[world.block_id(x, y, z - depth)].name in names:
            return depth
    return 0


def under_feet_text(label: str, depth: int) -> str:
    """The line for a block `depth` blocks under her feet: the digs that reach it."""
    times = "time" if depth == 1 else "times"
    return f'The {label} is {depth} {"block" if depth == 1 else "blocks"} under your feet: dig with {{"dir": "down"}} {depth} {times} reaches it.'


def way_to(world: World, kind: Kind) -> str:
    """Where the nearest block of a kind is, and the actions that bring it into reach (or that none is near)."""
    depth = under_feet(world, kind.names)
    if depth:
        return under_feet_text(kind.label, depth)
    found = nearest(world, kind.names)
    if found is None:
        return f"No {kind.label} is within {NEAR_BLOCKS} blocks."
    x, y, _ = world.pos
    word_ = "tree" if kind.tree else kind.label
    return (f"The nearest {word_} is {offset_words(found[0] - x, found[1] - y)} of you: "
            f'move with {{"to": "{word_}"}}, then dig with {{"what": "{word_}"}}.')


def help_text(world: World, prefer: frozenset[str] = frozenset({"log"})) -> str:
    """The help after a dig that found nothing to dig: what is in reach, and the way to a tree when none is."""
    lines = [reach_text(world, prefer)]
    if "log" in prefer and not any(s.name in prefer for s in in_reach(world)) and nearest(world, prefer) is not None:
        lines.append(way_to(world, Kind(frozenset({"log"}), True, "tree")))
    return " ".join(line for line in lines if line)
