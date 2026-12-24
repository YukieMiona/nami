"""Her body: two blocks high. She walks, steps up one block, swims, climbs ladders, and falls with no harm."""

from __future__ import annotations

import heapq

from .args import COMPASS
from .blocks import BLOCKS, ID, NATURAL, SIZE_X, SIZE_Y, SIZE_Z, UNDIGGABLE, words
from .gen import inside
from .state import World

MAX_STEPS = 32
# The longest way that one `move` walks to a place.
MAX_PATH = 64
# The path search stops after this many positions, so one action stays fast.
MAX_NODES = 350

Pos = tuple[int, int, int]


_WALK = tuple(block.walk for block in BLOCKS)


def walkable(world: World, x: int, y: int, z: int) -> bool:
    """Her feet or her head can be in this block. The path search calls this most: keep it lean."""
    if not (0 <= x < SIZE_X and 0 <= y < SIZE_Y) or z < 0:
        return False
    if z >= SIZE_Z:
        return True
    i = (y * SIZE_X + x) * SIZE_Z + z
    found = world.changes.get(i)
    return _WALK[world.land.blocks[i] if found is None else found]


def _holds(world: World, x: int, y: int, z: int) -> bool:
    """Something keeps her at this level: ground, a ladder, or water."""
    feet = world.block_id(x, y, z)
    under = world.block_id(x, y, z - 1)
    return BLOCKS[under].solid or under == ID["ladder"] or feet in (ID["water"], ID["ladder"])


def settle(world: World, x: int, y: int, z: int) -> int:
    """Where she stops: she falls to the ground, and in deep water she swims up to the surface."""
    while z > 1 and not _holds(world, x, y, z):
        z -= 1
    while world.block_id(x, y, z) == ID["water"] and world.block_id(x, y, z + 1) == ID["water"]:
        z += 1
    return z


def _wall(world: World, x: int, y: int, z: int) -> str:
    """Words for what stops a step at (x, y) for feet at z."""
    tall = 0
    while z + tall < SIZE_Z and not walkable(world, x, y, z + tall) and tall < 9:
        tall += 1
    first = world.name_at(x, y, z) if not walkable(world, x, y, z) else world.name_at(x, y, z + 1)
    if tall >= 2:
        return f"{words(first)} {tall} blocks high"
    return f"{words(first)} at the height of your head" if tall == 0 else f"{words(first)} with no room above it"


def step(world: World, pos: Pos, dx: int, dy: int) -> tuple[Pos | None, str]:
    """One step in a direction: the new position, or None and the reason."""
    x, y, z = pos
    nx, ny = x + dx, y + dy
    if not inside(nx, ny):
        return None, "the edge of the world (soft mist, and nothing beyond it)"
    if dx and dy and not any(walkable(world, a, b, z) and walkable(world, a, b, z + 1) for a, b in ((nx, y), (x, ny))):
        return None, "a corner is in the way"
    if walkable(world, nx, ny, z) and walkable(world, nx, ny, z + 1):
        return (nx, ny, settle(world, nx, ny, z)), ""
    if walkable(world, nx, ny, z + 1) and walkable(world, nx, ny, z + 2) and walkable(world, x, y, z + 2):
        return (nx, ny, z + 1), ""
    # Swimming, she can pull herself up onto a shore two blocks above her feet.
    swimming = world.block_id(x, y, z) == ID["water"]
    if swimming and all(walkable(world, nx, ny, z + k) for k in (2, 3)) and walkable(world, x, y, z + 3):
        return (nx, ny, z + 2), ""
    return None, _wall(world, nx, ny, z)


def climb(world: World, pos: Pos, up: bool) -> tuple[Pos | None, str]:
    """Up or down on a ladder or in water."""
    x, y, z = pos
    feet, under = world.block_id(x, y, z), world.block_id(x, y, z - 1)
    if up:
        if feet not in (ID["ladder"], ID["water"]):
            return None, "you can go up only on a ladder or in water"
        if not walkable(world, x, y, z + 2):
            return None, "something is above your head"
        return (x, y, z + 1), ""
    if under not in (ID["ladder"], ID["water"]) or not walkable(world, x, y, z - 1):
        return None, "you can go down only on a ladder or in water"
    return (x, y, z - 1), ""


def _neighbours(world: World, pos: Pos) -> list[Pos]:
    out = []
    for dx, dy in COMPASS.values():
        found, _ = step(world, pos, dx, dy)
        if found:
            out.append(found)
    for up in (True, False):
        found, _ = climb(world, pos, up)
        if found:
            out.append(found)
    return out


def find_path(world: World, start: Pos, goal: tuple[int, int], limit: int = MAX_PATH) -> tuple[list[Pos], bool]:
    """The positions of a way to the column `goal` (or next to it), and True when the way reaches it.

    When it does not reach it, the way goes to the nearest position that the search found.
    """
    gx, gy = goal

    def far(p: Pos) -> int:
        return max(abs(p[0] - gx), abs(p[1] - gy))

    came: dict[Pos, Pos | None] = {start: None}
    cost = {start: 0}
    # Ties go to the deeper position: on open land the search then goes straight to the goal.
    queue = [(far(start), 0, start)]
    best = start
    while queue and len(came) < MAX_NODES:
        _, back, here = heapq.heappop(queue)
        steps = -back
        if (far(here), cost[here]) < (far(best), cost[best]):
            best = here
        if far(here) == 0:
            break
        if steps >= limit:
            continue
        for there in _neighbours(world, here):
            if there not in cost or steps + 1 < cost[there]:
                cost[there] = steps + 1
                came[there] = here
                heapq.heappush(queue, (steps + 1 + far(there), -(steps + 1), there))
    way = [best]
    while came[way[-1]] is not None:
        way.append(came[way[-1]])
    way.reverse()
    return way[1:], far(best) <= 1


#: She is in a pit when she can walk to this many places at most (a pit and the steps that she dug in it).
PIT_PLACES = 24


def _trapped(world: World, start: Pos) -> bool:
    """Whether the places that she can walk to from `start` are PIT_PLACES or fewer."""
    seen, todo = {start}, [start]
    while todo:
        here = todo.pop()
        for dx, dy in COMPASS.values():
            there, _ = step(world, here, dx, dy)
            if there is not None and there not in seen:
                if len(seen) >= PIT_PLACES:
                    return False
                seen.add(there)
                todo.append(there)
    return True


NATURAL_DIG = NATURAL - UNDIGGABLE
_SIDES = (("north", 0, 1), ("east", 1, 0), ("south", 0, -1), ("west", -1, 0))


#: One action of a way out: its name and its arguments (`("dig", {"dir": "up"})`). `actions.py` writes its text.
Step = tuple[str, dict[str, object]]


def way_out(world: World) -> list[Step]:
    """[] unless she is in a pit: PIT_PLACES places or fewer to walk to, and no ladder or water. Then the actions that
    lift her one block, in order: the digs, then a move (in an eval she dug 6 blocks down to coal ore and
    stayed in the pit for 2 visits)."""
    x, y, z = world.pos
    if world.block_id(x, y, z) in (ID["ladder"], ID["water"]):
        return []
    if not _trapped(world, (x, y, z)):
        return []
    for name, dx, dy in _SIDES:
        nx, ny = x + dx, y + dy
        if not inside(nx, ny) or not BLOCKS[world.block_id(nx, ny, z)].solid:
            continue
        cells: list[tuple[int, int, int, Step]] = [
            (nx, ny, z + 1, ("dig", {"dir": name, "height": 1})), (nx, ny, z + 2, ("dig", {"dir": name, "height": 2})),
            (x, y, z + 2, ("dig", {"dir": "up"}))]
        digs = [one for cx, cy, cz, one in cells if not walkable(world, cx, cy, cz)]
        # Only blocks of the land: never a wall that she built, and not bedrock.
        if any(not walkable(world, cx, cy, cz) and world.name_at(cx, cy, cz) not in NATURAL_DIG for cx, cy, cz, _ in cells):
            continue
        return [*digs, ("move", {"dir": name})]
    return []
