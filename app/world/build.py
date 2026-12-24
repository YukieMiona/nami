"""The actions that change blocks and the bag: dig, place, craft and plant."""

from __future__ import annotations

from .args import item, whole
from .blocks import (
    BLOCKS,
    FLOWERS,
    ID,
    ITEMS,
    ITEMS_ONLY,
    NATURAL,
    NEEDS_GROUND,
    NOT_PLACEABLE,
    RECIPES,
    SIZE_Z,
    SOIL,
    UNDIGGABLE,
    plural,
    words,
)
from .body import find_path, settle
from .common import Aim, Ctx, aim, face, refuse, refused
from .describe import compass_word
from .gen import index
from .life import BLOOM_HOURS, CROP_HOURS, TREE_HOURS, crop_stage
from .noise import chance, mix
from .reach import (
    NEAR_BLOCKS,
    Kind,
    Spot,
    help_text,
    nearest,
    nearest_in_reach,
    offset_words,
    reach_text,
    way_to,
    what_kind,
)
from .state import BAG_KINDS, MAX_CHESTS, MAX_PLANTS, MAX_SIGNS, STACK, World

# Things on top of a block that come off with it (they stand on it).
_ON_TOP = frozenset({"torch", "lantern", "sign", "sapling", "crop", "bud", "tall_grass", *FLOWERS})
PLANTABLE = frozenset({"sapling", "seeds", "farmland", *FLOWERS})
FARM_WATER = 4


def _drops(world: World, x: int, y: int, z: int, now: float) -> list[tuple[str, int]]:
    name = world.name_at(x, y, z)
    if name == "crop":
        planted = world.plants.get(index(x, y, z), ("crop", now))[1]
        return [("wheat", 2), ("seeds", 2)] if crop_stage(planted, now) == "ripe" else [("seeds", 1)]
    spec = BLOCKS[ID[name]]
    out = [spec.drop] if spec.drop[0] else []
    bonus, percent = spec.bonus
    if bonus and chance(world.seed, percent, x, y, z, int(now)):
        out.append((bonus, 1))
    return out


def _fits(world: World, gains: list[tuple[str, int]]) -> str:
    """"" when the bag has room for all of `gains`, else the item that does not fit."""
    bag = dict(world.bag)
    for thing, count in gains:
        if bag.get(thing, 0) + count > STACK or (thing not in bag and len(bag) >= BAG_KINDS):
            return thing
        bag[thing] = bag.get(thing, 0) + count
    return ""


def _remove(world: World, x: int, y: int, z: int) -> None:
    i = index(x, y, z)
    world.plants.pop(i, None)
    world.signs.pop(i, None)
    world.chests.pop(i, None)
    world.set_block(x, y, z, "air")


def _door_pair(world: World, x: int, y: int, z: int) -> list[int]:
    """The levels of a door of two blocks that has a block at level z."""
    levels = [z]
    for other in (z - 1, z + 1):
        if world.name_at(x, y, other) in ("door", "door_open"):
            levels.append(other)
    return levels[:2]


def _walk_and_dig(world: World, kind: Kind, ctx: Ctx) -> str:
    """No block of `kind` is in reach: walk next to the nearest one within NEAR_BLOCKS and dig it, in one action.

    "" when there is none near, no way to it, or it is still not in reach after the walk (she stays where she
    is, and `dig` refuses as it did before). A dig that is refused after the walk (a full bag) is refused
    with her back where she was: an action that is refused changes nothing. Felling a tree walks too: a tree
    is the most common thing that she is not next to.
    """
    found = nearest(world, kind.names)
    if found is None:
        return ""
    x, y, _ = world.pos
    way, _reached = find_path(world, tuple(world.pos), found[:2])
    # A low block (sand, a flower) can be walked over: she stops next to it, not on it.
    while way and tuple(way[-1][:2]) == tuple(found[:2]):
        way.pop()
    if not way:
        return ""
    before = (list(world.pos), world.facing, world.revision)
    last = way[-1]
    face(world, compass_word(last[0] - x, last[1] - y))
    world.pos = list(last)
    spot = nearest_in_reach(world, kind.names)
    out = ""
    if spot is not None:
        out = fell(world, spot, ctx) if kind.tree else dig(world, spot.args(), ctx)
    if spot is None or refused(out):
        world.pos, world.facing, world.revision = before
        return out if spot is not None else ""
    world.revision += 1
    label = "tree" if kind.tree else kind.label
    paces = f'{len(way)} {"step" if len(way) == 1 else "steps"}'
    return f"You walked {paces} to the {label} ({offset_words(found[0] - x, found[1] - y)} of where you were), then: {out}"


def dig(world: World, a: dict, ctx: Ctx) -> str:
    """Dig one block in reach. It goes into the bag (with what stood on it).

    `what` aims by a word: the nearest block of that kind in reach; "tree" fells the whole tree (fell).
    """
    if "what" in a:
        kind = what_kind(a.get("what"))
        if isinstance(kind, str):
            return refuse(kind)
        spot = nearest_in_reach(world, kind.names)
        if spot is None:
            walked = _walk_and_dig(world, kind, ctx)
            if walked:
                return walked
            found = reach_text(world, kind.names)
            return refuse(f"no {kind.label} is in reach. {way_to(world, kind)}" + (f" {found}" if found else ""))
        if kind.tree:
            return fell(world, spot, ctx)
        return dig(world, spot.args(), ctx)
    target = aim(world, a, 0)
    if isinstance(target, str):
        return target
    x, y, z = target.x, target.y, target.z
    name = world.name_at(x, y, z)
    if name in UNDIGGABLE:
        why = {"air": "there is only air there", "water": "water cannot be dug",
               "bedrock": "bedrock is the floor of the world and cannot be dug"}[name]
        hint = help_text(world)
        return refuse(f"{why} ({target.where})." + (f" {hint}" if hint else ""))
    if world.chests.get(index(x, y, z)):
        return refuse("the chest is not empty: take the things out first (use, do: take).")
    gains = _drops(world, x, y, z, ctx.now)
    above = world.name_at(x, y, z + 1)
    if above in _ON_TOP:
        gains += _drops(world, x, y, z + 1, ctx.now)
    full = _fits(world, gains)
    if full:
        return refuse(f"your bag has no room for {words(full)}.")
    levels = _door_pair(world, x, y, z) if name in ("door", "door_open") else [z]
    if above in _ON_TOP:
        levels.append(z + 1)
    for level in levels:
        _remove(world, x, y, level)
    for thing, count in gains:
        world.add_item(thing, count)
    world.pos[2] = settle(world, *world.pos)
    got = ", ".join(plural(t, n) for t, n in gains) or "nothing"
    return f"You dug the {words(name)} ({target.where}). Into your bag: {got}."


# A tree that she fells: at most this many logs, and the saplings that it gives (generous: this is a place
# to enjoy). One dig of a log gives 1 log (and a sapling at 25 %); a tree of the land has 4 or 5 logs, so it
# took 4 or 5 exact digs of the 8 actions of a visit.
TREE_LOGS = 16
TREE_SAPLINGS = (1, 2)


def fell(world: World, spot: Spot, ctx: Ctx) -> str:
    """Fell the tree whose log is at `spot`: each log that touches it (up to TREE_LOGS) goes into her bag, its
    leaves fall away at once, and she gets 1 or 2 saplings."""
    logs, todo = set(), [(spot.x, spot.y, spot.z)]
    while todo and len(logs) < TREE_LOGS:
        here = todo.pop()
        if here in logs or world.name_at(*here) != "log" or max(abs(here[0] - spot.x), abs(here[1] - spot.y)) > 2:
            continue
        logs.add(here)
        x, y, z = here
        todo += [(x + dx, y + dy, z + dz) for dx in (-1, 0, 1) for dy in (-1, 0, 1) for dz in (-1, 0, 1)]
    saplings = TREE_SAPLINGS[0] + mix(world.seed, 861, spot.x, spot.y, int(ctx.now)) % (TREE_SAPLINGS[1] - TREE_SAPLINGS[0] + 1)
    gains = [("log", len(logs)), ("sapling", saplings)]
    full = _fits(world, gains)
    if full:
        return refuse(f"your bag has no room for {words(full)}.")
    low, high = min(z for _, _, z in logs), max(z for _, _, z in logs)
    for here in logs:
        _remove(world, *here)
    # The crown: leaves near the felled trunk and not near a log of another tree.
    others = {(x, y, z) for x in range(spot.x - 5, spot.x + 6) for y in range(spot.y - 5, spot.y + 6)
              for z in range(low, high + 3) if world.name_at(x, y, z) == "log"}
    fallen = 0
    for x in range(spot.x - 3, spot.x + 4):
        for y in range(spot.y - 3, spot.y + 4):
            for z in range(low + 1, high + 4):
                if world.name_at(x, y, z) == "leaves" and not any(
                        max(abs(x - ox), abs(y - oy)) <= 2 and abs(z - oz) <= 3 for ox, oy, oz in others):
                    _remove(world, x, y, z)
                    fallen += 1
    for thing, count in gains:
        world.add_item(thing, count)
    world.pos[2] = settle(world, *world.pos)
    leaves = " Its leaves fell away." if fallen else ""
    return (f"You felled the tree ({spot.text(how=False)}). Into your bag: {plural('log', len(logs))} and "
            f"{plural('sapling', saplings)}.{leaves} You have {plural('log', world.bag.get('log', 0))} now.")


def _support(world: World, name: str, x: int, y: int, z: int) -> str:
    """"" when the block can stand at (x, y, z), else the reason."""
    under = BLOCKS[world.block_id(x, y, z - 1)]
    if name in NEEDS_GROUND:
        return "" if under.solid else f"a {words(name)} needs solid ground under it."
    sides = [world.block_id(x + dx, y + dy, z) for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))]
    if name == "ladder":
        solid_side = any(BLOCKS[s].solid for s in sides)
        return "" if solid_side or under.name == "ladder" else "a ladder needs a wall beside it or a ladder under it."
    near = [*sides, world.block_id(x, y, z - 1), world.block_id(x, y, z + 1)]
    if any(BLOCKS[n].solid or n == ID["water"] for n in near):
        return ""
    return "it would float in the air: place it against another block."


def _free_for(world: World, target: Aim, name: str) -> str:
    x, y, z = target.x, target.y, target.z
    px, py, pz = world.pos
    if (x, y) == (px, py) and z in (pz, pz + 1):
        return "that is where your body is."
    here = world.name_at(x, y, z)
    if here not in ("air", "water", "tall_grass"):
        return f"there is {words(here)} there already ({target.where})."
    if name == "door" and (z + 1 >= SIZE_Z or world.name_at(x, y, z + 1) not in ("air", "tall_grass")):
        return "a door is two blocks high: the block above must be free."
    return _support(world, name, x, y, z)


def place(world: World, a: dict, ctx: Ctx) -> str:
    """Put a block from the bag in reach."""
    name = item(a.get("item"), ITEMS)
    if name is None:
        return refuse("`item` is a thing in your bag. " + _bag_hint(world))
    if name in PLANTABLE - {"farmland"} and name not in FLOWERS:
        # A sapling or seeds go into the ground: `place` does what `plant` does (the wish is clear).
        # `height` of place is the level of her feet; the ground of plant is one lower.
        sub = {**a, "item": name}
        level = whole(a.get("height", 0), -1, 3)
        if level is not None:
            sub["height"] = level - 1
        return plant(world, sub, ctx)
    if name in ITEMS_ONLY or name in NOT_PLACEABLE:
        return refuse(f"{words(name)} is not a block that you can place.")
    if world.bag.get(name, 0) < 1:
        return refuse(f"you have no {words(name)}. " + _bag_hint(world))
    if name == "sign" and len(world.signs) >= MAX_SIGNS:
        return refuse(f"your world has {MAX_SIGNS} signs, the most it keeps.")
    if name == "chest" and len(world.chests) >= MAX_CHESTS:
        return refuse(f"your world has {MAX_CHESTS} chests, the most it keeps.")
    target = aim(world, a, 0)
    if isinstance(target, str):
        return target
    reason = _free_for(world, target, name)
    if reason:
        return refuse(reason)
    levels = [target.z, target.z + 1] if name == "door" else [target.z]
    for level in levels:
        if not world.set_block(target.x, target.y, level, name):
            return refuse("your world keeps no more changes (the limit is reached): dig some of your blocks first.")
    if name == "chest":
        world.chests[index(target.x, target.y, target.z)] = {}
    if name == "sign":
        world.signs[index(target.x, target.y, target.z)] = ""
    world.take_item(name, 1)
    left = world.bag.get(name, 0)
    return f"You placed a {words(name)} ({target.where}). {plural(name, left)} left in your bag."


def _bag_hint(world: World) -> str:
    if not world.bag:
        return "Your bag is empty."
    return "In your bag: " + ", ".join(sorted(world.bag)) + "."


def recipes_text() -> str:
    return "; ".join(
        f"{made} ({n}) from " + " + ".join(plural(k, c) for k, c in needs.items())
        for made, (n, needs) in RECIPES.items()
    )


# The blocks that give an item when dug (the blocks of the land, and a crop for wheat).
def _sources(item: str) -> frozenset[str]:
    names = {b.name for b in BLOCKS if b.drop[0] == item and b.name in NATURAL}
    return frozenset(names | ({"crop"} if item == "wheat" else set()))


#: How far `_where` looks for a material when none is within NEAR_BLOCKS.
FAR_BLOCKS = 32


def _where(world: World, item: str) -> str:
    """Where the nearest block that gives `item` is: in reach, within NEAR_BLOCKS (direction and distance), within
    FAR_BLOCKS (a walk toward it first), or none."""
    names = _sources(item)
    if not names:
        return "none near"
    spot = nearest_in_reach(world, names)
    if spot is not None:
        return f"in reach: {spot.text()}"
    found = nearest(world, names)
    x, y, _ = world.pos
    if found is not None:
        return f"{offset_words(found[0] - x, found[1] - y)} of you (move with {{\"to\": \"{words(world.name_at(*found))}\"}})"
    # Farther than `move {"to"}` looks (her only coal ore was 16 blocks away, and the line said "none
    # near" for 2 days): a walk in its direction first, then the `to` move.
    found = nearest(world, names, radius=FAR_BLOCKS)
    if found is None:
        return f"none within {FAR_BLOCKS} blocks"
    dx, dy = found[0] - x, found[1] - y
    steps = max(1, max(abs(dx), abs(dy)) - NEAR_BLOCKS // 2)
    name = words(world.name_at(*found))
    return (f"{offset_words(dx, dy)} of you, farther than {NEAR_BLOCKS} blocks (move with "
            f"{{\"dir\": \"{compass_word(dx, dy)}\", \"steps\": {steps}}}, then with {{\"to\": \"{name}\"}})")


def source_line(world: World, item: str, short: int) -> str:
    """One missing material: how many, and where to get it. A material that is crafted says so and where its parts are."""
    if item in RECIPES:
        made, parts = RECIPES[item]
        recipe = " + ".join(plural(k, c) for k, c in parts.items())
        lacking = [k for k, c in parts.items() if world.bag.get(k, 0) < c]
        also = "; ".join(f"{k}: {_where(world, k)}" for k in lacking if k not in RECIPES)
        return (f"{plural(item, short)}: crafted, not dug (craft {item} from {recipe}, which gives {made})"
                + (f"; {also}" if also else "") + ".")
    return f"{plural(item, short)}: {_where(world, item)}."


def craft(world: World, a: dict, ctx: Ctx) -> str:
    """Make a thing from a recipe, `count` times (the count of recipe runs)."""
    name = item(a.get("item"), RECIPES)
    if name is None:
        return refuse(f"`item` is a thing that you can make: {recipes_text()}.")
    times = whole(a.get("count", 1), 1, 64)
    if times is None:
        return refuse("`count` is how many times to use the recipe: a whole number from 1 to 64.")
    made, needs = RECIPES[name]
    missing = [plural(k, c * times - world.bag.get(k, 0)) for k, c in needs.items() if world.bag.get(k, 0) < c * times]
    if missing:
        # Inside her home the land is not around her: the line says where to get things only outside.
        where = "" if world.inside else " ".join(
            source_line(world, k, c * times - world.bag.get(k, 0)) for k, c in needs.items()
            if world.bag.get(k, 0) < c * times)
        return refuse(f"for {plural(name, made * times)} you need {', '.join(missing)} more." + (f" {where}" if where else ""))
    after = dict(world.bag)
    for k, c in needs.items():
        after[k] -= c * times
    after = {k: n for k, n in after.items() if n}
    if after.get(name, 0) + made * times > STACK or (name not in after and len(after) >= BAG_KINDS):
        return refuse(f"your bag has no room for {plural(name, made * times)}.")
    for k, c in needs.items():
        world.take_item(k, c * times)
    world.add_item(name, made * times)
    used = " + ".join(plural(k, c * times) for k, c in needs.items())
    return f"You made {plural(name, made * times)} from {used}. You have {plural(name, world.bag[name])} now."


def _water_near(world: World, x: int, y: int, z: int) -> bool:
    return any(
        world.block_id(x + dx, y + dy, level) == ID["water"]
        for dx in range(-FARM_WATER, FARM_WATER + 1)
        for dy in range(-FARM_WATER, FARM_WATER + 1)
        # The lake lies lower than the land at its shore: water up to 4 levels below counts.
        for level in range(z - 4, z + 2)
    )


def _plant_check(world: World, what: str, ground: str, above: str) -> str:
    if what == "farmland":
        if ground not in ("grass", "dirt"):
            return f"farmland is made from grass or dirt, and this is {words(ground)}."
        return "" if above in ("air", *_ON_TOP) else f"there is {words(above)} on that ground."
    if above not in ("air", "tall_grass"):
        return f"there is {words(above)} on that ground."
    if what == "seeds":
        return "" if ground == "farmland" else f"seeds need farmland (plant farmland first), and this is {words(ground)}."
    return "" if ground in SOIL else f"a {words(what)} needs grass or dirt, and this is {words(ground)}."


def plant(world: World, a: dict, ctx: Ctx) -> str:
    """Plant a sapling, seeds or a flower on the ground in front; or make farmland from dirt near water."""
    what = item(a.get("item"), PLANTABLE)
    if what is None:
        return refuse("`item` is sapling, seeds, a flower (for example red_flower), or farmland.")
    if what != "farmland" and world.bag.get(what, 0) < 1:
        return refuse(f"you have no {words(what)}.")
    target = aim(world, a, -1)
    if isinstance(target, str):
        return target
    x, y, z = target.x, target.y, target.z
    ground, above = world.name_at(x, y, z), world.name_at(x, y, z + 1)
    reason = _plant_check(world, what, ground, above)
    if reason:
        # Help: the ground in reach that this plant can go on (the plant goes on it, at height -1 of it).
        soil = frozenset({"farmland"}) if what == "seeds" else frozenset({"grass", "dirt"}) if what == "farmland" else SOIL
        found = reach_text(world, soil)
        return refuse(f"{reason.rstrip('.')} ({target.where})." + (f" {found}" if found and any(n in found for n in ("grass", "dirt", "farmland")) else ""))
    if what == "farmland":
        if not _water_near(world, x, y, z):
            return refuse(f"farmland needs water within {FARM_WATER} blocks.")
        picked = _drops(world, x, y, z + 1, ctx.now) if above in _ON_TOP else []
        if _fits(world, picked):
            return refuse(f"your bag has no room for the {words(above)} on that ground.")
        if above in _ON_TOP:
            _remove(world, x, y, z + 1)
        for thing, count in picked:
            world.add_item(thing, count)
        world.set_block(x, y, z, "farmland")
        got = f" You picked up {', '.join(plural(t, n) for t, n in picked)} from it." if picked else ""
        return f"You made farmland ({target.where}).{got} Plant seeds on it."
    if len(world.plants) >= MAX_PLANTS:
        return refuse(f"your world has {MAX_PLANTS} young plants, the most it keeps; harvest some first.")
    block_name, kind, hours = {
        "sapling": ("sapling", "sapling", TREE_HOURS), "seeds": ("crop", "crop", CROP_HOURS),
    }.get(what, ("bud", what, BLOOM_HOURS))
    if not world.set_block(x, y, z + 1, block_name):
        return refuse("your world keeps no more changes (the limit is reached).")
    world.plants[index(x, y, z + 1)] = (kind, ctx.now)
    world.take_item(what, 1)
    grows = {"sapling": "a tree", "seeds": "ripe wheat"}.get(what, f"an open {words(what)}")
    return f"You planted {words(what)} ({target.where}). It becomes {grows} in about {hours:g} hours."
