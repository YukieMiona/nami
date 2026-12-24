"""The catalog of her world: each block, each item and each recipe, in one place.

A block id is a byte in the generated world (see gen.py). The file stores block
names, not ids, so this table can grow without a change of the file format.
"""

from __future__ import annotations

from typing import NamedTuple

# The size of the world: x goes east, y goes north, z goes up.
SIZE_X = 96
SIZE_Y = 96
SIZE_Z = 32
# The level of the lake surface.
SEA = 10


class Block(NamedTuple):
    name: str
    # She can stand on it.
    solid: bool
    # She can walk through it (her feet and her head can be in it).
    walk: bool
    # What digging gives: (item, count). An empty item is nothing.
    drop: tuple[str, int]
    # A second thing that digging can give: (item, chance in percent).
    bonus: tuple[str, int]
    # Colour in the pictures.
    colour: tuple[int, int, int]
    # Shape in the side view: (width, height) as parts of a full block.
    shape: tuple[float, float]
    # Light radius in blocks (0: no light).
    light: int = 0


_FULL = (1.0, 1.0)
_NONE: tuple[str, int] = ("", 0)

# The order is the id: never reorder, only add at the end (the generator cache uses the ids).
BLOCKS: tuple[Block, ...] = (
    Block("air", False, True, _NONE, _NONE, (0, 0, 0), (0, 0)),
    Block("bedrock", True, False, _NONE, _NONE, (60, 60, 66), _FULL),
    Block("stone", True, False, ("stone", 1), _NONE, (128, 128, 132), _FULL),
    Block("dirt", True, False, ("dirt", 1), _NONE, (134, 96, 67), _FULL),
    Block("grass", True, False, ("dirt", 1), ("seeds", 15), (106, 170, 72), _FULL),
    Block("sand", True, False, ("sand", 1), _NONE, (222, 208, 150), _FULL),
    Block("water", False, True, _NONE, _NONE, (58, 112, 200), _FULL),
    Block("log", True, False, ("log", 1), ("sapling", 25), (110, 82, 50), _FULL),
    Block("leaves", True, False, ("leaves", 1), ("sapling", 30), (58, 128, 52), _FULL),
    Block("tall_grass", False, True, _NONE, ("seeds", 60), (120, 186, 84), (0.6, 0.6)),
    Block("red_flower", False, True, ("red_flower", 1), _NONE, (214, 50, 56), (0.3, 0.45)),
    Block("yellow_flower", False, True, ("yellow_flower", 1), _NONE, (240, 210, 60), (0.3, 0.45)),
    Block("blue_flower", False, True, ("blue_flower", 1), _NONE, (80, 120, 230), (0.3, 0.45)),
    Block("white_flower", False, True, ("white_flower", 1), _NONE, (240, 240, 236), (0.3, 0.45)),
    Block("coal_ore", True, False, ("coal", 2), _NONE, (70, 70, 74), _FULL),
    Block("iron_ore", True, False, ("iron", 1), _NONE, (196, 160, 130), _FULL),
    Block("clay", True, False, ("clay", 2), _NONE, (160, 166, 180), _FULL),
    # Things she makes.
    Block("planks", True, False, ("planks", 1), _NONE, (196, 156, 96), _FULL),
    Block("glass", True, False, ("glass", 1), _NONE, (200, 232, 240), _FULL),
    Block("brick", True, False, ("brick", 1), _NONE, (170, 74, 60), _FULL),
    Block("stone_brick", True, False, ("stone_brick", 1), _NONE, (150, 150, 156), _FULL),
    Block("torch", False, True, ("torch", 1), _NONE, (255, 200, 60), (0.15, 0.6), 5),
    Block("lantern", False, True, ("lantern", 1), _NONE, (255, 170, 60), (0.4, 0.5), 7),
    Block("door", False, True, ("door", 1), _NONE, (150, 100, 52), (1.0, 1.0)),
    Block("door_open", False, True, ("door", 1), _NONE, (150, 100, 52), (0.2, 1.0)),
    Block("fence", True, False, ("fence", 1), _NONE, (170, 130, 80), (0.3, 1.0)),
    Block("ladder", False, True, ("ladder", 1), _NONE, (180, 140, 84), (0.9, 1.0)),
    Block("chest", True, False, ("chest", 1), _NONE, (160, 110, 40), (0.85, 0.85)),
    Block("bed", True, False, ("bed", 1), _NONE, (200, 60, 70), (1.0, 0.55)),
    Block("table", True, False, ("table", 1), _NONE, (176, 128, 74), (0.9, 0.8)),
    Block("bench", True, False, ("bench", 1), _NONE, (186, 140, 86), (0.9, 0.5)),
    Block("sign", False, True, ("sign", 1), _NONE, (206, 170, 110), (0.6, 0.7)),
    Block("path", True, False, ("dirt", 1), _NONE, (190, 160, 100), _FULL),
    Block("farmland", True, False, ("dirt", 1), _NONE, (100, 66, 40), _FULL),
    Block("thatch", True, False, ("thatch", 1), _NONE, (214, 186, 92), _FULL),
    Block("sapling", False, True, ("sapling", 1), _NONE, (80, 160, 60), (0.35, 0.6)),
    # A crop: its growth comes from the time of planting (life.py).
    Block("crop", False, True, ("seeds", 1), _NONE, (150, 190, 70), (0.7, 0.5)),
    # A flower that she planted and that has not opened yet.
    Block("bud", False, True, ("seeds", 1), _NONE, (110, 170, 80), (0.3, 0.3)),
    Block("flower_pot", True, False, ("flower_pot", 1), _NONE, (180, 96, 70), (0.45, 0.45)),
    Block("pink_flower", False, True, ("pink_flower", 1), _NONE, (240, 140, 190), (0.3, 0.45)),
)

ID: dict[str, int] = {block.name: number for number, block in enumerate(BLOCKS)}
AIR = ID["air"]
WATER = ID["water"]
BEDROCK = ID["bedrock"]

# Blocks of the land itself: what she did not make.
NATURAL = frozenset({
    "air", "bedrock", "stone", "dirt", "grass", "sand", "water", "log", "leaves", "tall_grass",
    "red_flower", "yellow_flower", "blue_flower", "white_flower", "pink_flower",
    "coal_ore", "iron_ore", "clay",
})
FLOWERS = ("red_flower", "yellow_flower", "blue_flower", "white_flower", "pink_flower")
# She cannot dig these.
UNDIGGABLE = frozenset({"air", "bedrock", "water"})
# Blocks that `place` does not put down: plants go in with `plant`, the rest are not items.
NOT_PLACEABLE = frozenset({"air", "bedrock", "water", "sapling", "crop", "bud", "door_open", "grass"})
# A plant needs one of these under it.
SOIL = frozenset({"grass", "dirt", "farmland"})
# These stand on a block under them; with nothing under them they cannot be placed.
NEEDS_GROUND = frozenset({
    "torch", "lantern", "door", "sign", "fence", "chest", "bed", "table", "bench", "flower_pot",
    *FLOWERS, "tall_grass",
})
# Her sight goes through these blocks (describe.clear_line). The reasons: air and water are clear; the
# small plants, a torch, a lantern and a sign are too small to hide a thing; an open door, a fence and a
# ladder have gaps; glass is a window; a bed, a bench, a table and a flower pot are low, so she looks over
# them. A closed door, a chest, the ground and each other full block stop her sight. Leaves: LEAF_SIGHT.
SEE_THROUGH = frozenset({
    "air", "water", "tall_grass", *FLOWERS, "sapling", "crop", "bud", "torch", "lantern", "sign",
    "door_open", "fence", "ladder", "glass", "bed", "bench", "table", "flower_pot",
})
# Leaves at most this many blocks from her eyes do not stop her sight: she looks between the branches of a
# tree beside her. Leaves farther away are a crown that hides what is in it or behind it.
LEAF_SIGHT = 2

# Things in the bag that are not blocks.
ITEMS_ONLY = frozenset({"sticks", "coal", "iron", "seeds", "wheat", "bread", "fish", "fishing_rod"})
ITEMS: frozenset[str] = frozenset(
    {b.name for b in BLOCKS if b.name not in ("air", "bedrock", "water", "grass", "crop", "bud", "door_open")}
    | ITEMS_ONLY
)

# result: (count made, {item: count used}). One table for each recipe that she knows.
RECIPES: dict[str, tuple[int, dict[str, int]]] = {
    "planks": (4, {"log": 1}),
    "sticks": (4, {"planks": 1}),
    "glass": (2, {"sand": 1, "coal": 1}),
    "brick": (2, {"clay": 1, "coal": 1}),
    "stone_brick": (2, {"stone": 2}),
    "torch": (4, {"planks": 1, "coal": 1}),
    "lantern": (1, {"iron": 1, "torch": 1}),
    "door": (1, {"planks": 2}),
    "fence": (3, {"planks": 2}),
    "ladder": (3, {"planks": 2}),
    "chest": (1, {"planks": 4}),
    "table": (1, {"planks": 3}),
    "bench": (1, {"planks": 2}),
    "sign": (2, {"planks": 1}),
    "bed": (1, {"planks": 3, "wheat": 3}),
    "path": (2, {"dirt": 1, "sand": 1}),
    "thatch": (2, {"wheat": 2}),
    "bread": (1, {"wheat": 3}),
    "fishing_rod": (1, {"sticks": 3}),
    "flower_pot": (1, {"brick": 1}),
}

# What each animal eats.
FOOD: dict[str, tuple[str, ...]] = {
    "cat": ("fish", "bread"),
    "rabbit": ("wheat", "seeds"),
    "bird": ("seeds", "bread"),
    "fish": ("seeds", "bread"),
}


def block(number: int) -> Block:
    return BLOCKS[number]


def plural(item: str, count: int) -> str:
    """`3 logs`, `1 glass`: the words for a count of an item."""
    word = item.replace("_", " ")
    if count == 1 and word in ("seeds", "sticks", "planks"):
        return f"1 {word[:-1]}"
    if count == 1 or word.endswith("s") or word.endswith(("glass", "sand", "dirt", "stone", "clay", "coal", "iron", "wheat",
                                    "bread", "fish", "seeds", "sticks", "leaves", "thatch", "farmland")):
        return f"{count} {word}"
    if word.endswith(("ch", "sh")):
        return f"{count} {word}es"
    return f"{count} {word}s"


def words(name: str) -> str:
    return name.replace("_", " ")


def blocks_away(count: int) -> str:
    return f"{count} block" if count == 1 else f"{count} blocks"
