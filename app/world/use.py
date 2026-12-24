"""`use`: doors, chests, a bed, a bench, fishing, and the animals. Each one gives a short text."""

from __future__ import annotations

from ..world_facts import NAME_CHARS, one_line
from .args import item, whole, word
from .blocks import FOOD, ITEMS, blocks_away, plural, words
from .common import Aim, Ctx, aim, refuse, words_refused
from .describe import compass_word, distance
from .gen import index
from .life import Animal, animal_name, animals, clock, daylight
from .noise import chance
from .state import CHEST_KINDS, STACK, World

BLOCK_VERBS = ("open", "close", "put", "take", "look_in", "sleep", "sit", "fish")
ANIMAL_VERBS = ("feed", "pet", "name")
VERBS = BLOCK_VERBS + ANIMAL_VERBS
_NEEDS = {"open": ("door",), "close": ("door_open",), "put": ("chest",), "take": ("chest",),
          "look_in": ("chest",), "sleep": ("bed",), "sit": ("bench",), "fish": ("water",)}


def find_block(world: World, kinds: tuple[str, ...], a: dict) -> Aim | str | None:
    """The block of a kind that `use` acts on: at `dir` when it is given, else the nearest in reach."""
    if "dir" in a:
        found = aim(world, a, 0)
        if isinstance(found, str) or world.name_at(found.x, found.y, found.z) in kinds:
            return found
        found2 = Aim(found.x, found.y, found.z + 1, found.where)
        return found2 if world.name_at(found2.x, found2.y, found2.z) in kinds else None
    x, y, z = world.pos
    best: tuple[int, Aim] | None = None
    for dz in (-1, 0, 1):
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                if world.name_at(x + dx, y + dy, z + dz) in kinds:
                    d = max(abs(dx), abs(dy))
                    spot = Aim(x + dx, y + dy, z + dz, "here" if d == 0 else f"{blocks_away(d)} {compass_word(dx, dy)}")
                    if best is None or d < best[0]:
                        best = (d, spot)
    return best[1] if best else None


def _door(world: World, spot: Aim, verb: str) -> str:
    new = "door_open" if verb == "open" else "door"
    for level in (spot.z - 1, spot.z, spot.z + 1):
        if world.name_at(spot.x, spot.y, level) in ("door", "door_open"):
            world.set_block(spot.x, spot.y, level, new)
    return f"You {verb} the door ({spot.where})."


def _chest_text(contents: dict[str, int]) -> str:
    return ", ".join(plural(k, n) for k, n in sorted(contents.items())) or "nothing"


def _chest(world: World, spot: Aim, verb: str, a: dict) -> str:
    contents = world.chests.setdefault(index(spot.x, spot.y, spot.z), {})
    if verb == "look_in":
        return f"In the chest ({spot.where}): {_chest_text(contents)}."
    source = world.bag if verb == "put" else contents
    thing = item(a.get("item"), source)
    if thing is None:
        return refuse(f"`item` is a thing in {'your bag' if verb == 'put' else 'the chest'}: {_chest_text(source)}.")
    raw = a.get("count", 1)
    count = source[thing] if word(raw) == "all" else whole(raw, 1, STACK)
    if count is None or count > source[thing]:
        return refuse(f"`count` is a whole number from 1 to {source[thing]}, or all.")
    if verb == "put":
        if contents.get(thing, 0) + count > STACK or (thing not in contents and len(contents) >= CHEST_KINDS):
            return refuse("the chest has no room for that.")
        world.take_item(thing, count)
        contents[thing] = contents.get(thing, 0) + count
    else:
        if not world.add_item(thing, count):
            return refuse("your bag has no room for that.")
        contents[thing] -= count
        if not contents[thing]:
            del contents[thing]
    world.revision += 1
    moved = "into the chest" if verb == "put" else "out of the chest"
    return f"You put {plural(thing, count)} {moved}. In the chest now: {_chest_text(contents)}."


def _rest(world: World, verb: str, spot: Aim | None, ctx: Ctx) -> str:
    hour = clock(ctx.now, ctx.tz_offset).hour
    if verb == "sit":
        seat = f"on the bench ({spot.where})" if spot else "down on the ground"
        return f"You sit {seat} and look around for a while."
    if spot is None:
        return refuse("there is no bed in reach. Make one (craft bed) and place it.")
    if daylight(hour) == "night":
        return f"You lie down in your bed ({spot.where}) and sleep for a while. The world stays quiet around you."
    return f"You lie on your bed ({spot.where}) and rest a little. It is day outside."


def _fish(world: World, spot: Aim | None, ctx: Ctx) -> str:
    if world.bag.get("fishing_rod", 0) < 1:
        return refuse("you need a fishing rod (craft fishing_rod from 3 sticks).")
    if spot is None:
        return refuse("there is no water within 2 blocks of you.")
    if not chance(world.seed, 50, 977, int(ctx.now // 60)):
        return "You fish for a while. Nothing bites this time; the water is calm."
    if not world.add_item("fish", 1):
        return refuse("your bag has no room for a fish.")
    return f"You caught a fish. You have {plural('fish', world.bag['fish'])} now."


def _animal(world: World, a: dict, ctx: Ctx) -> Animal | str:
    wanted = word(a.get("animal"))
    if wanted is None:
        return refuse("`animal` is cat, rabbit, bird, fish, or the name that you gave one.")
    x, y, _ = world.pos
    out = animals(world, ctx.now, ctx.tz_offset)
    match = [m for m in out if wanted in (m.kind, m.id, world.animals.get(m.id, {}).get("name", "").casefold())]
    if not match:
        return refuse(f"no {wanted} is out now.")
    match.sort(key=lambda m: distance(x, y, m.x, m.y))
    near = match[0]
    d = distance(x, y, near.x, near.y)
    if d > 3:
        return refuse(f"{animal_name(world, near)} is {blocks_away(d)} {compass_word(near.x - x, near.y - y)}; go nearer first.")
    return near


def _food(world: World, kind: str, a: dict) -> str | None:
    """The food that she gives: `item`, or the first thing in her bag that the animal eats."""
    if "item" in a:
        food = item(a.get("item"), ITEMS)
        return food if food in FOOD[kind] else None
    return next((f for f in FOOD[kind] if world.bag.get(f)), FOOD[kind][0])


def _with_animal(world: World, verb: str, a: dict, ctx: Ctx) -> str:
    found = _animal(world, a, ctx)
    if isinstance(found, str):
        return found
    who = animal_name(world, found)
    name = food = ""
    if verb == "name":
        name = one_line(a.get("name"), NAME_CHARS)
        reason = "`name` is a short name in one line." if not name else words_refused(ctx, name)
        if reason:
            return refuse(reason)
    elif verb == "feed":
        food = _food(world, found.kind, a) or ""
        if not food:
            return refuse(f"a {found.kind} eats {' or '.join(FOOD[found.kind])}.")
        if not world.take_item(food, 1):
            return refuse(f"you have no {words(food)}; a {found.kind} eats {' or '.join(FOOD[found.kind])}.")
    record = world.animals.setdefault(found.id, {"name": "", "met": 0, "fed": 0, "fed_count": 0})
    record["met"] = ctx.now
    world.revision += 1
    if verb == "name":
        record["name"] = name
        return f"You call {who.replace('your ', 'the ')} {name} now."
    if verb == "pet":
        if found.kind == "fish":
            return "You put your hand in the water; the fish swims away and comes back."
        return f"You pet {who}. It stays close to you for a moment."
    record["fed"] = ctx.now
    record["fed_count"] = min(10**6 - 1, record.get("fed_count", 0) + 1)
    return f"You give {who} some {words(food)}. It eats it happily."


def use(world: World, a: dict, ctx: Ctx) -> str:
    """Open or close a door, a chest, sleep, sit, fish, or feed, pet or name an animal."""
    verb = word(a.get("do"))
    verb = verb.replace(" ", "_") if verb else None
    if verb not in VERBS:
        # enter and leave are the door of her home (app/world/inside.py, through actions._run).
        return refuse("`do` is one of " + ", ".join((*VERBS, "enter", "leave")) + ".")
    if verb in ANIMAL_VERBS:
        return _with_animal(world, verb, a, ctx)
    spot = find_block(world, _NEEDS[verb], a)
    if isinstance(spot, str):
        return spot
    if verb in ("sit", "sleep"):
        return _rest(world, verb, spot, ctx)
    if verb == "fish":
        return _fish(world, spot, ctx)
    if spot is None:
        thing = {"open": "closed door", "close": "open door"}.get(verb, "chest")
        return refuse(f"there is no {thing} in reach (2 blocks).")
    if verb in ("open", "close"):
        return _door(world, spot, verb)
    return _chest(world, spot, verb, a)

