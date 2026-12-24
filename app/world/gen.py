"""The land of her world, made from a seed.

The land is made one time for each seed and kept in a cache: a `bytes` of
SIZE_X * SIZE_Y * SIZE_Z block ids (288 KiB), not Python objects. Her own
changes are in the state (state.py), never in this land.

A column is a run of SIZE_Z bytes, so the code reads a column with one slice.
Float math here is only +, -, *, / and sqrt, which IEEE 754 rounds the same
way on each machine; there is no `**` on floats (C `pow` can differ).
"""

from __future__ import annotations

import functools
import math
from collections import deque
from dataclasses import dataclass

from .blocks import ID, SEA, SIZE_X, SIZE_Y, SIZE_Z
from .noise import chance, field, mix, unit

MIDDLE = (SIZE_X // 2, SIZE_Y // 2)
# Eight directions in whole steps; the order turns counterclockwise from east.
COMPASS8 = ((1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1))
MAX_SEED = 2**31

_STONE, _DIRT, _GRASS, _SAND = ID["stone"], ID["dirt"], ID["grass"], ID["sand"]
_WATER, _LOG, _LEAVES, _CLAY = ID["water"], ID["log"], ID["leaves"], ID["clay"]
_AIR, _BEDROCK = ID["air"], ID["bedrock"]


def col(x: int, y: int) -> int:
    return y * SIZE_X + x


def index(x: int, y: int, z: int) -> int:
    return (y * SIZE_X + x) * SIZE_Z + z


def inside(x: int, y: int) -> bool:
    return 0 <= x < SIZE_X and 0 <= y < SIZE_Y


@dataclass(frozen=True)
class Terrain:
    seed: int
    blocks: bytes
    # The highest block that is not air, for each column.
    top: tuple[int, ...]
    # Her start: the position of her feet.
    home: tuple[int, int, int]
    lake: tuple[int, int]
    hill: tuple[int, int]
    # (x, y, z of the highest leaves) for each tree.
    trees: tuple[tuple[int, int, int], ...]
    burrows: tuple[tuple[int, int], ...]
    lake_cols: tuple[int, ...]
    caves: tuple[tuple[int, int, int], ...]


@dataclass
class _Layout:
    heights: list[int]
    lake: tuple[int, int]
    lake_dir: int
    hill: tuple[int, int]
    hill_dir: int


def _offset(direction: int, straight: int) -> tuple[int, int]:
    dx, dy = COMPASS8[direction]
    # A diagonal step is longer: 7/10 of the length on each axis keeps the distance near `straight`.
    length = straight if dx == 0 or dy == 0 else straight * 7 // 10
    return MIDDLE[0] + dx * length, MIDDLE[1] + dy * length


def _layout(seed: int) -> _Layout:
    lake_dir = mix(seed, 1) % 8
    hill_dir = (lake_dir + 3 + mix(seed, 2) % 3) % 8
    lake = _offset(lake_dir, 13)
    hill = _offset(hill_dir, 30)
    base, rough, hills = field(seed, 11, 16), field(seed, 23, 8), field(seed, 37, 32)
    rx, ry = 7 + mix(seed, 3) % 3, 6 + mix(seed, 4) % 3
    hill_r, hill_h = 15 + mix(seed, 5) % 4, 10 + mix(seed, 6) % 4
    heights = []
    for y in range(SIZE_Y):
        for x in range(SIZE_X):
            c = col(x, y)
            h = SEA + 2.0 + base[c] * 3.0 + (rough[c] - 0.5) * 1.2
            to_middle = math.sqrt((x - MIDDLE[0]) ** 2 + (y - MIDDLE[1]) ** 2)
            # Rolling hills only away from the middle, so her start is open land.
            h += max(0.0, hills[c] - 0.55) * 30.0 * min(1.0, max(0.0, (to_middle - 14.0) / 16.0))
            near_hill = ((x - hill[0]) ** 2 + (y - hill[1]) ** 2) / hill_r**2
            if near_hill < 1.0:
                h += hill_h * (1.0 - near_hill) * (1.0 - near_hill) * (0.8 + 0.4 * rough[c])
            lx, ly = (x - lake[0]) / rx, (y - lake[1]) / ry
            in_lake = (lx * lx + ly * ly) * (0.85 + 0.3 * rough[c])
            if in_lake < 1.0:
                h = min(h, SEA - 0.5 - 3.5 * (1.0 - in_lake))
            elif in_lake < 2.2:
                h = min(h, SEA + 1.0 + (in_lake - 1.0) * 2.5)
            heights.append(min(26, max(2, int(h))))
    return _Layout(heights, lake, lake_dir, hill, hill_dir)


def _water_distance(heights: list[int], limit: int = 24) -> list[int]:
    """Steps from each column to the nearest water column (at most `limit`)."""
    far = [limit] * len(heights)
    queue: deque[int] = deque()
    for c, h in enumerate(heights):
        if h < SEA:
            far[c] = 0
            queue.append(c)
    while queue:
        c = queue.popleft()
        x, y = c % SIZE_X, c // SIZE_X
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, ny = x + dx, y + dy
            if inside(nx, ny) and far[col(nx, ny)] > far[c] + 1:
                far[col(nx, ny)] = far[c] + 1
                queue.append(col(nx, ny))
    return far


def _steep(heights: list[int], x: int, y: int) -> bool:
    h = heights[col(x, y)]
    return any(
        inside(x + dx, y + dy) and abs(heights[col(x + dx, y + dy)] - h) >= 3
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))
    )


def _column(seed: int, x: int, y: int, h: int, top_block: int) -> bytearray:
    column = bytearray(SIZE_Z)
    column[0] = _BEDROCK
    under = _SAND if top_block == _SAND else _DIRT
    for z in range(1, h + 1):
        column[z] = _STONE if z <= h - 4 else under
    if h < SEA:
        column[h] = _CLAY if chance(seed, 30, x // 3, y // 3, 91) else _SAND
        for z in range(h + 1, SEA + 1):
            column[z] = _WATER
    else:
        column[h] = top_block
    return column


def _fill(seed: int, layout: _Layout, wet: list[int]) -> bytearray:
    blocks = bytearray(SIZE_X * SIZE_Y * SIZE_Z)
    heights = layout.heights
    for y in range(SIZE_Y):
        for x in range(SIZE_X):
            c = col(x, y)
            h = heights[c]
            if h <= SEA + 1 and wet[c] <= 2:
                top_block = _SAND
            elif h >= 21 or (h >= SEA + 4 and _steep(heights, x, y)):
                top_block = _STONE
            else:
                top_block = _GRASS
            start = c * SIZE_Z
            blocks[start:start + SIZE_Z] = _column(seed, x, y, h, top_block)
    return blocks


def _blob(blocks: bytearray, seed: int, x: int, y: int, z: int, ore: int, salt: int) -> None:
    """A small lump of ore around (x, y, z), only where there is stone."""
    for dx, dy, dz in ((0, 0, 0), (1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)):
        if (dx, dy, dz) != (0, 0, 0) and not chance(seed, 55, salt, dx, dy, dz):
            continue
        nx, ny, nz = x + dx, y + dy, z + dz
        if inside(nx, ny) and 1 <= nz < SIZE_Z and blocks[index(nx, ny, nz)] == _STONE:
            blocks[index(nx, ny, nz)] = ore


def _ores(blocks: bytearray, seed: int, heights: list[int]) -> None:
    coal, iron = ID["coal_ore"], ID["iron_ore"]
    for n in range(90):
        x, y = mix(seed, 301, n) % SIZE_X, mix(seed, 302, n) % SIZE_Y
        h = heights[col(x, y)]
        # Half of the coal is just under the surface of the hills, where she can find it.
        z = h - 1 - mix(seed, 303, n) % 3 if n % 2 else 1 + mix(seed, 304, n) % max(1, h - 1)
        _blob(blocks, seed, x, y, z, coal, n)
    for n in range(40):
        x, y = mix(seed, 311, n) % SIZE_X, mix(seed, 312, n) % SIZE_Y
        h = heights[col(x, y)]
        z = 2 + mix(seed, 313, n) % max(1, min(h, SEA + 4) - 3)
        _blob(blocks, seed, x, y, z, iron, 1000 + n)


def _carve(blocks: bytearray, cx: float, cy: float, cz: float, radius: float) -> None:
    r = int(radius) + 1
    for z in range(int(cz) - r, int(cz) + r + 1):
        for y in range(int(cy) - r, int(cy) + r + 1):
            for x in range(int(cx) - r, int(cx) + r + 1):
                if not inside(x, y) or not 1 <= z < SIZE_Z:
                    continue
                dx, dy, dz = x - cx, y - cy, z - cz
                if dx * dx + dy * dy + 1.6 * dz * dz > radius * radius:
                    continue
                i = index(x, y, z)
                if blocks[i] not in (_WATER, _BEDROCK):
                    blocks[i] = _AIR


def _cave_mouth(layout: _Layout, direction: int) -> tuple[int, int] | None:
    """The first column out from the top of the hill that is low enough for a mouth."""
    dx, dy = COMPASS8[direction]
    x, y = layout.hill
    for _ in range(40):
        x, y = x + dx, y + dy
        if not inside(x, y):
            return None
        if layout.heights[col(x, y)] <= SEA + 6:
            return x, y
    return None


def _caves(blocks: bytearray, seed: int, layout: _Layout) -> list[tuple[int, int, int]]:
    """One or two tunnels into the hill, each ending in a room with ore in the walls."""
    mouths = []
    for n in range(1 + mix(seed, 401) % 2):
        direction = (layout.hill_dir + 4 + (2 * n - 1 if n else 0)) % 8
        mouth = _cave_mouth(layout, direction)
        if mouth is None:
            continue
        dx, dy = COMPASS8[(direction + 4) % 8]
        px, py = float(mouth[0]), float(mouth[1])
        pz = float(layout.heights[col(*mouth)]) + 0.5
        mouths.append((mouth[0], mouth[1], int(pz)))
        for step in range(22 + mix(seed, 402, n) % 8):
            _carve(blocks, px, py, pz, 1.4)
            turn = (unit(seed, 403, n, step) - 0.5) * 0.8
            hx, hy = dx - dy * turn, dy + dx * turn
            length = math.sqrt(hx * hx + hy * hy)
            px, py = px + hx / length, py + hy / length
            pz = max(SEA + 1.5, pz - 0.3)
        _carve(blocks, px, py, pz + 0.5, 2.6)
        _cave_ore(blocks, seed, int(px), int(py), int(pz))
    return mouths


def _cave_ore(blocks: bytearray, seed: int, cx: int, cy: int, cz: int) -> None:
    for z in range(cz - 3, cz + 5):
        for y in range(cy - 4, cy + 5):
            for x in range(cx - 4, cx + 5):
                if not inside(x, y) or not 1 <= z < SIZE_Z or blocks[index(x, y, z)] != _STONE:
                    continue
                roll = mix(seed, 405, x, y, z) % 100
                if roll < 22:
                    blocks[index(x, y, z)] = ID["coal_ore"]
                elif roll < 30:
                    blocks[index(x, y, z)] = ID["iron_ore"]


def _surface(blocks: bytearray, x: int, y: int) -> int:
    start = col(x, y) * SIZE_Z
    column = blocks[start:start + SIZE_Z]
    for z in range(SIZE_Z - 1, -1, -1):
        if column[z] != _AIR:
            return z
    return 0


def _home(blocks: bytearray, heights: list[int], wet: list[int]) -> tuple[int, int, int]:
    """Dry flat grass near the middle, about 6 steps from the lake."""
    best: tuple[float, int, int] | None = None
    for y in range(MIDDLE[1] - 14, MIDDLE[1] + 15):
        for x in range(MIDDLE[0] - 14, MIDDLE[0] + 15):
            h = heights[col(x, y)]
            if blocks[index(x, y, h)] != _GRASS or not SEA + 1 <= h <= SEA + 4 or _surface(blocks, x, y) != h:
                continue
            bumps = [abs(heights[col(x + dx, y + dy)] - h) for dx in (-1, 0, 1) for dy in (-1, 0, 1)]
            if max(bumps) > 1 or not 4 <= wet[col(x, y)] <= 12:
                continue
            score = abs(wet[col(x, y)] - 6) * 2.0 + sum(bumps) * 1.5
            score += math.sqrt((x - MIDDLE[0]) ** 2 + (y - MIDDLE[1]) ** 2) * 0.25
            if best is None or score < best[0]:
                best = (score, x, y)
    if best is not None:
        return best[1], best[2], heights[col(best[1], best[2])] + 1
    # No good place: the dry column nearest to the middle.
    for radius in range(SIZE_X):
        for y in range(MIDDLE[1] - radius, MIDDLE[1] + radius + 1):
            for x in range(MIDDLE[0] - radius, MIDDLE[0] + radius + 1):
                if inside(x, y) and heights[col(x, y)] >= SEA:
                    return x, y, _surface(blocks, x, y) + 1
    return MIDDLE[0], MIDDLE[1], SEA + 1


def tree_shape(x: int, y: int, ground: int, tall: int) -> list[tuple[int, int, int, int]]:
    """The blocks of a tree on the ground block (x, y, ground): (x, y, z, block id), trunk first.

    Leaves go only where there is air; the caller checks that.
    """
    top = ground + tall
    shape = [(x, y, z, _LOG) for z in range(ground + 1, top + 1)]
    for z, reach in ((top - 1, 2), (top, 2), (top + 1, 1), (top + 2, 0)):
        for dy in range(-reach, reach + 1):
            for dx in range(-reach, reach + 1):
                corner = abs(dx) == reach and abs(dy) == reach and reach > 1
                trunk = z <= top and dx == 0 and dy == 0
                if not corner and not trunk and inside(x + dx, y + dy) and z < SIZE_Z:
                    shape.append((x + dx, y + dy, z, _LEAVES))
    return shape


def _tree(blocks: bytearray, x: int, y: int, ground: int, tall: int) -> tuple[int, int, int] | None:
    if ground + tall + 2 >= SIZE_Z:
        return None
    for tx, ty, tz, kind in tree_shape(x, y, ground, tall):
        i = index(tx, ty, tz)
        if kind == _LOG or blocks[i] == _AIR:
            blocks[i] = kind
    return x, y, ground + tall + 2


def _can_grow(blocks: bytearray, x: int, y: int, home: tuple[int, int, int], taken: set[int]) -> int:
    """The ground height for a tree at (x, y), or -1 when a tree cannot stand there."""
    if not 2 <= x < SIZE_X - 2 or not 2 <= y < SIZE_Y - 2:
        return -1
    if abs(x - home[0]) <= 3 and abs(y - home[1]) <= 3:
        return -1
    ground = _surface(blocks, x, y)
    if blocks[index(x, y, ground)] != _GRASS or ground < SEA + 1:
        return -1
    if any(col(x + dx, y + dy) in taken for dx in (-2, -1, 0, 1, 2) for dy in (-2, -1, 0, 1, 2)):
        return -1
    return ground


def _trees(blocks: bytearray, seed: int, layout: _Layout, home: tuple[int, int, int]) -> list[tuple[int, int, int]]:
    forest = field(seed, 53, 16)
    forest_at = _offset((layout.lake_dir + (2 if (layout.hill_dir - layout.lake_dir) % 8 > 4 else 6)) % 8, 28)
    taken: set[int] = set()
    spots = _grove(home, layout.lake)
    for cy in range(0, SIZE_Y, 4):
        for cx in range(0, SIZE_X, 4):
            x, y = cx + mix(seed, 501, cx, cy) % 4, cy + mix(seed, 502, cx, cy) % 4
            near = math.sqrt((x - forest_at[0]) ** 2 + (y - forest_at[1]) ** 2)
            woods = forest[col(x, y)] > 0.68 or near < 12 + forest[col(x, y)] * 6
            if chance(seed, 80 if woods else 5, 503, cx, cy):
                spots.append((x, y))
    trees = []
    for n, (x, y) in enumerate(spots):
        ground = _can_grow(blocks, x, y, home, taken)
        if ground < 0:
            continue
        grown = _tree(blocks, x, y, ground, 4 + mix(seed, 504, n) % 2)
        if grown:
            taken.add(col(x, y))
            trees.append(grown)
    return trees


def _grove(home: tuple[int, int, int], lake: tuple[int, int]) -> list[tuple[int, int]]:
    """Three trees 6 steps from her home, on the side away from the lake."""
    sx = (home[0] > lake[0]) - (home[0] < lake[0])
    sy = (home[1] > lake[1]) - (home[1] < lake[1])
    if sx == 0 and sy == 0:
        sx = 1
    px, py = -sy, sx
    return [(home[0] + sx * 6 + px * k, home[1] + sy * 6 + py * k) for k in (-4, 0, 4)]


def _flowers(blocks: bytearray, seed: int, home: tuple[int, int, int]) -> None:
    patches = field(seed, 61, 8, 1)
    colours = [ID[name] for name in ("red_flower", "yellow_flower", "blue_flower", "white_flower", "pink_flower")]
    tall = ID["tall_grass"]
    for y in range(SIZE_Y):
        for x in range(SIZE_X):
            if abs(x - home[0]) <= 1 and abs(y - home[1]) <= 1:
                continue
            ground = _surface(blocks, x, y)
            if blocks[index(x, y, ground)] != _GRASS or ground + 1 >= SIZE_Z:
                continue
            roll = mix(seed, 601, x, y) % 1000
            flower_rate = 90 if patches[col(x, y)] > 0.62 else 25
            if roll < flower_rate:
                blocks[index(x, y, ground + 1)] = colours[mix(seed, 602, x // 6, y // 6) % len(colours)]
            elif roll < flower_rate + 140:
                blocks[index(x, y, ground + 1)] = tall


def _burrows(blocks: bytearray, seed: int, home: tuple[int, int, int]) -> list[tuple[int, int]]:
    found: list[tuple[int, int]] = []
    for n in range(400):
        if len(found) == 3:
            break
        x = home[0] - 24 + mix(seed, 701, n) % 49
        y = home[1] - 24 + mix(seed, 702, n) % 49
        if not inside(x, y) or max(abs(x - home[0]), abs(y - home[1])) < 6:
            continue
        ground = _surface(blocks, x, y)
        if blocks[index(x, y, ground)] == _GRASS and all(abs(x - bx) + abs(y - by) > 8 for bx, by in found):
            found.append((x, y))
    return found


@functools.lru_cache(maxsize=2)
def generate(seed: int) -> Terrain:
    """The land for a seed (0 <= seed < 2**31). The same seed gives the same bytes each time."""
    layout = _layout(seed)
    wet = _water_distance(layout.heights)
    blocks = _fill(seed, layout, wet)
    _ores(blocks, seed, layout.heights)
    caves = _caves(blocks, seed, layout)
    home = _home(blocks, layout.heights, wet)
    trees = _trees(blocks, seed, layout, home)
    _flowers(blocks, seed, home)
    burrows = _burrows(blocks, seed, home)
    lake_cols = tuple(c for c, h in enumerate(layout.heights) if h < SEA)
    top = tuple(_surface(blocks, c % SIZE_X, c // SIZE_X) for c in range(SIZE_X * SIZE_Y))
    return Terrain(
        seed=seed, blocks=bytes(blocks), top=top, home=home, lake=layout.lake, hill=layout.hill,
        trees=tuple(trees), burrows=tuple(burrows), lake_cols=lake_cols, caves=tuple(caves),
    )
