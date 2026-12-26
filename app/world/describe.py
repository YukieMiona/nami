"""What she sees, in short English: for `look`, for the result of each action, and for a visit."""

from __future__ import annotations

import math

from ..local_time import Zone
from ..world_facts import ago, place_words
from .args import COMPASS
from .blocks import (
    BLOCKS,
    FLOWERS,
    ID,
    LEAF_SIGHT,
    NATURAL,
    SEA,
    SEE_THROUGH,
    SIZE_X,
    SIZE_Z,
    blocks_away,
    plural,
    words,
)
from .body import step, walkable
from .gen import inside
from .life import (
    HOUR,
    animal_name,
    animals,
    clock,
    crop_stage,
    grow,
    light_at,
    part_of_day,
    rain_ended,
    season,
    sight,
    turned_at,
    under_roof,
    under_tree,
    weather,
)
from .reach import REACH_SHOWN, offset_words, reach_text
from .state import World

CARDINALS = ("north", "east", "south", "west")
PLACES_NEAR = 24
FAR_LIMIT = 40
# She hears an animal that she cannot see when it is at most this many blocks away (not a fish).
HEAR_BLOCKS = 8
# Her eyes are this high over her feet (her head is the block over her feet).
EYE = 1.6
_SEE = tuple(block.name in SEE_THROUGH for block in BLOCKS)
_SOLID = tuple(block.solid for block in BLOCKS)
_GLASS = ID["glass"]
_LEAVES = ID["leaves"]


def clear_line(world: World, start: tuple[float, float, float], end: tuple[float, float, float],
               *, column: bool = False) -> tuple[bool, bool]:
    """Her sight from the point `start` to the point `end` (in blocks): (nothing stops it, it goes through glass).

    A walk over the cells of the line (Amanatides and Woo). The cell of `start` and the cell of `end` do not
    count. With `column`, the line ends where it comes into the column of `end` (a feature of the land: she
    sees the column). A block that is not in SEE_THROUGH stops the line; leaves stop it only farther than
    LEAF_SIGHT from her eyes. Where the line goes through a corner, one of the two cells counts.
    """
    x0, y0, z0 = start
    x1, y1, z1 = end
    cx, cy, cz = math.floor(x0), math.floor(y0), math.floor(z0)
    ex, ey, ez = math.floor(x1), math.floor(y1), math.floor(z1)
    walk = []
    for here, there, a, b in ((cx, ex, x0, x1), (cy, ey, y0, y1), (cz, ez, z0, z1)):
        d = b - a
        if here == there or d == 0:
            walk.append((0, math.inf, math.inf))
            continue
        way = 1 if d > 0 else -1
        span = abs(1.0 / d)
        walk.append((way, ((here + 1 - a) if d > 0 else (a - here)) * span, span))
    (sx, tx, dx), (sy, ty, dy), (sz, tz, dz) = walk
    glass = False
    for _ in range(abs(ex - cx) + abs(ey - cy) + abs(ez - cz)):
        if tx <= ty and tx <= tz:
            cx, tx = cx + sx, tx + dx
        elif ty <= tz:
            cy, ty = cy + sy, ty + dy
        else:
            cz, tz = cz + sz, tz + dz
        if (cx, cy) == (ex, ey) and (column or cz == ez):
            break
        number = world.block_id(cx, cy, cz)
        if _SEE[number]:
            glass = glass or number == _GLASS
        elif not (number == _LEAVES and max(abs(cx + 0.5 - x0), abs(cy + 0.5 - y0)) <= LEAF_SIGHT):
            return False, False
    return True, glass


def eyes(world: World) -> tuple[float, float, float]:
    x, y, z = world.pos
    return x + 0.5, y + 0.5, z + EYE


def sees(world: World, x: int, y: int, z: int) -> tuple[bool, bool]:
    """Her sight to the middle of the block (x, y, z): (she sees it, through glass)."""
    return clear_line(world, eyes(world), (x + 0.5, y + 0.5, z + 0.5))


def compass_word(dx: int, dy: int) -> str:
    """The compass word for an offset (`north`, `northeast`, ...); `here` for no offset."""
    if dx == 0 and dy == 0:
        return "here"
    if abs(dx) > 2 * abs(dy):
        return "east" if dx > 0 else "west"
    if abs(dy) > 2 * abs(dx):
        return "north" if dy > 0 else "south"
    return ("north" if dy > 0 else "south") + ("east" if dx > 0 else "west")


def distance(x: int, y: int, ox: int, oy: int) -> int:
    return max(abs(x - ox), abs(y - oy))


def time_text(world: World, now: float, tz_offset: Zone) -> str:
    return clock_text(world.seed, world.created, now, tz_offset)


def clock_text(seed: int, created: float, now: float, tz_offset: Zone) -> str:
    """The hour, the weather and the season of her world: only the seed and the time it was made are needed."""
    when = clock(now, tz_offset)
    day = when.day - clock(created, tz_offset).day + 1
    hour, minute = divmod(when.minute, 60)
    sky = weather(seed, now, tz_offset)
    return f"Day {max(day, 1)} in your world, {hour:02d}:{minute:02d} ({part_of_day(when.hour)}), {sky}, {season(when.date)}."


def wet_text(world: World, now: float, tz_offset: Zone) -> str:
    """"The rain stopped 40 minutes ago; the grass is still wet." for WET_AFTER_HOURS after rain or snow; else ""."""
    ended = rain_ended(world.seed, now, tz_offset)
    if ended is None:
        return ""
    what = weather(world.seed, now - ended - 1, tz_offset)
    return f"The {what} stopped {ago(ended)}; the grass is still wet."


def bag_text(world: World, limit: int = 8) -> str:
    if not world.bag:
        return "Bag: empty."
    items = sorted(world.bag.items(), key=lambda kv: (-kv[1], kv[0]))
    shown = ", ".join(plural(k, n) for k, n in items[:limit])
    more = f", and {len(items) - limit} more kinds" if len(items) > limit else ""
    return f"Bag: {shown}{more}."


# She is "at" a place within this many blocks of it.
AT_BLOCKS = 2


def place_name_here(world: World) -> str | None:
    """The place where she is: "" for home, the name of a named place, or None for no place.

    Home first, then her places in the order that she named them, each within AT_BLOCKS.
    """
    x, y, _ = world.pos
    hx, hy, _ = world.home
    if distance(x, y, hx, hy) <= AT_BLOCKS:
        return ""
    for place in world.places:
        if distance(x, y, place["x"], place["y"]) <= AT_BLOCKS:
            return place["name"]
    return None


def place_here(world: World) -> str:
    """`at home`, `at "Old oak"` or "" when no named place is within 2 blocks."""
    return place_words(place_name_here(world))


def _feature(world: World, x: int, y: int) -> tuple[str, int]:
    """What the top of a column is, in words for a list, and its height."""
    top = world.top(x, y)
    name = world.name_at(x, y, top)
    if name == "water":
        return "water", top
    if name in ("log", "leaves"):
        return "trees", top
    if name in FLOWERS:
        return f"{words(name).split()[0]} flowers", top
    if name in ("crop", "sapling", "bud"):
        return f"your {'crops' if name == 'crop' else words(name) + 's'}", top
    if name not in NATURAL:
        return f"your {words(name)}", top
    if name in ("sand", "stone", "tall_grass", "clay"):
        return {"stone": "bare stone"}.get(name, words(name)), top
    return "", top


def _cone(x: int, y: int, way: str, reach: int, start: int = 1) -> list[tuple[int, int, int]]:
    """The columns in a quarter of the circle around (x, y) toward `way`: (x, y, distance)."""
    fx, fy = COMPASS[way]
    sx, sy = fy, -fx
    out = []
    for d in range(start, reach + 1):
        for side in range(-d + 1, d):
            cx, cy = x + fx * d + sx * side, y + fy * d + sy * side
            if inside(cx, cy):
                out.append((cx, cy, d))
    return out


def _ahead(world: World, way: str) -> str:
    dx, dy = COMPASS[way]
    found, why = step(world, tuple(world.pos), dx, dy)
    if found is None:
        return f"blocked by {why}"
    drop = world.pos[2] - found[2]
    if world.name_at(*found) == "water":
        return "water (you would swim)"
    if drop >= 2:
        return f"a drop of {blocks_away(drop)}"
    return "open" if found[2] == world.pos[2] else ("a step up" if found[2] > world.pos[2] else "a step down")


def _trunk(world: World, x: int, y: int) -> bool:
    """A column with a tree trunk under its leaves: one for each tree."""
    top = world.top(x, y)
    return any(world.name_at(x, y, top - k) == "log" for k in range(0, 4))


# A tree trunk at most this far is given by its place ("its trunk is 4 blocks south, 1 block east").
TRUNK_NEAR = 6


def _near_trunk(world: World, way: str) -> tuple[int, int] | None:
    """The offset of the nearest tree trunk toward `way` (the diagonal columns count for both sides), at most
    TRUNK_NEAR away. The crown hides its own trunk, so this is given when she sees the crown."""
    x, y, _ = world.pos
    fx, fy = COMPASS[way]
    for d in range(1, TRUNK_NEAR + 1):
        for side in sorted(range(-d, d + 1), key=abs):
            cx, cy = x + fx * d + fy * side, y + fy * d - fx * side
            if inside(cx, cy) and _feature(world, cx, cy)[0] == "trees" and _trunk(world, cx, cy) \
                    and any(world.name_at(cx, cy, level) == "log" for level in range(world.pos[2] - 2, world.pos[2] + 4)):
                return cx - x, cy - y
    return None


def _summary(features: dict[str, list[int]], trunks: int, trunk: tuple[int, int] | None = None) -> list[str]:
    """The features of a direction, nearest first. `trunk` is the offset of the nearest tree trunk, when it is near."""
    parts = []
    for name, (near, count) in sorted(features.items(), key=lambda kv: kv[1][0]):
        if name == "trees":
            many = "a tree" if trunks <= 1 else ("a few trees" if trunks < 5 else "many trees (a wood)")
            where = f" (the nearest trunk is {offset_words(*trunk)} of you)" if trunk else ""
            parts.append(f"{many} from {blocks_away(near)}{where}")
        elif name == "water":
            parts.append(f"water from {blocks_away(near)}" if count > 2 else f"a little water {blocks_away(near)} away")
        else:
            parts.append(f"{name} {blocks_away(near)} away")
    return parts[:4]


def direction_text(world: World, way: str, reach: int) -> str:
    """One line for a direction: the next step, the slope, and what is there."""
    x, y, z = world.pos
    if under_roof(world, x, y, z):
        return f"{way.capitalize()}: {_inside_ray(world, way, reach)}."
    features: dict[str, list[int]] = {}
    tree_cols = 0
    rise = 0
    eye = eyes(world)
    for cx, cy, d in _cone(x, y, way, reach):
        name, top = _feature(world, cx, cy)
        if name == "" or name in ("water", "sand", "bare stone", "tall grass", "clay") or name.endswith("flowers"):
            # Only the land itself: her walls are not a slope.
            rise = max(rise, top + 1 - z, key=abs)
        has_trunk = name == "trees" and _trunk(world, cx, cy)
        if name:
            # A thing behind a wall or a hill is not in the list. She sees the upper face of a solid block.
            aim = top + (0.9 if _SOLID[world.block_id(cx, cy, top)] else 0.5)
            if not clear_line(world, eye, (cx + 0.5, cy + 0.5, aim), column=True)[0]:
                continue
        tree_cols += has_trunk
        if name:
            entry = features.setdefault(name, [d, 0])
            entry[0], entry[1] = min(entry[0], d), entry[1] + 1
    parts = [_ahead(world, way)]
    if rise >= 2:
        parts.append(f"the ground rises {blocks_away(rise)}")
    elif rise <= -2:
        parts.append(f"the ground falls {blocks_away(-rise)}")
    parts.extend(_summary(features, tree_cols, _near_trunk(world, way) if "trees" in features else None))
    return f"{way.capitalize()}: " + "; ".join(parts) + "."


def _inside_ray(world: World, way: str, reach: int) -> str:
    """Under a roof (a house or a cave): what is at the height of her body in a straight line."""
    x, y, z = world.pos
    dx, dy = COMPASS[way]
    for d in range(1, reach + 1):
        cx, cy = x + dx * d, y + dy * d
        if not inside(cx, cy):
            return f"the edge of the world {blocks_away(d)} away"
        for level in (z, z + 1):
            name = world.name_at(cx, cy, level)
            if name in ("door", "door_open"):
                return f"a door {blocks_away(d)} away ({'open' if name == 'door_open' else 'closed'})"
            if name == "glass":
                return f"a glass window {blocks_away(d)} away"
            if name in ("coal_ore", "iron_ore"):
                return f"{words(name)} in the wall {blocks_away(d)} away"
        if not walkable(world, cx, cy, z):
            return f"a wall of {words(world.name_at(cx, cy, z))} {blocks_away(d)} away"
    return f"open for {reach} blocks (as far as you can see)"


def animals_text(world: World, now: float, tz_offset: Zone, reach: int) -> str:
    """The animals that she sees (a wall, a hill or a tree crown hides one), and one line for those that she hears."""
    x, y, _z = world.pos
    seen, heard = [], []
    for animal in animals(world, now, tz_offset):
        d = distance(x, y, animal.x, animal.y)
        limit = {"bird": reach + 6, "fish": min(reach, 5)}.get(animal.kind, reach + 2)
        visible, glass = sees(world, animal.x, animal.y, animal.z) if d <= limit else (False, False)
        if visible:
            where = "right next to you" if d <= 1 else f"{blocks_away(d)} {compass_word(animal.x - x, animal.y - y)}"
            window = " through the window" if glass else ""
            seen.append((d, f"{animal_name(world, animal)}, {where}{window}, {animal.doing}"))
        elif d <= HEAR_BLOCKS and animal.kind != "fish":
            heard.append((d, animal_name(world, animal)))
    lines = []
    if seen:
        lines.append("Animals: " + "; ".join(text for _, text in sorted(seen)[:5]) + ".")
    if heard:
        names = [name for _, name in sorted(heard)[:3]]
        who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}"
        lines.append(f"You hear {who} somewhere near, out of sight.")
    return "\n".join(lines)


def places_text(world: World) -> str:
    """Her home and her named places near her, when she sees them (from her eyes to the head of a person there)."""
    x, y, _ = world.pos
    hx, hy, hz = world.home
    near = []
    if 2 < distance(x, y, hx, hy) <= PLACES_NEAR * 2 and sees(world, hx, hy, hz + 1)[0]:
        near.append((distance(x, y, hx, hy), f"home {blocks_away(distance(x, y, hx, hy))} {compass_word(hx - x, hy - y)}"))
    for place in world.places:
        d = distance(x, y, place["x"], place["y"])
        if 2 < d <= PLACES_NEAR and sees(world, place["x"], place["y"], place["z"] + 1)[0]:
            near.append((d, f'"{place["name"]}" {blocks_away(d)} {compass_word(place["x"] - x, place["y"] - y)}'))
    if not near:
        return ""
    return "Places in sight: " + ", ".join(text for _, text in sorted(near)[:5]) + "."


# The most places in the line of the places that she knows.
KNOWN_PLACES = 6


def known_places_text(world: World) -> str:
    """"Places you know: home 6 blocks north; "Rain shore" 12 blocks northeast": home and each place that she
    named, nearest first, with no line of sight (she named them, so she knows where they are). The place where
    she is (AT_BLOCKS) is left out; at most KNOWN_PLACES."""
    x, y, _ = world.pos
    hx, hy, _ = world.home
    known = [(distance(x, y, hx, hy), "home", hx - x, hy - y)]
    known += [(distance(x, y, p["x"], p["y"]), f'"{p["name"]}"', p["x"] - x, p["y"] - y) for p in world.places]
    near = sorted((d, n, name, dx, dy) for n, (d, name, dx, dy) in enumerate(known) if d > AT_BLOCKS)
    if not near:
        return ""
    return "Places you know: " + "; ".join(
        f"{name} {blocks_away(d)} {compass_word(dx, dy)}" for d, _, name, dx, dy in near[:KNOWN_PLACES]) + "."


def signs_text(world: World) -> str:
    x, y, z = world.pos
    near = []
    for i, text in sorted(world.signs.items()):
        c, sz = divmod(i, SIZE_Z)
        sy, sx = divmod(c, SIZE_X)
        if distance(x, y, sx, sy) <= 3 and abs(sz - z) <= 3 and text and sees(world, sx, sy, sz)[0]:
            near.append(f'a sign {compass_word(sx - x, sy - y)} says "{text}"')
    return ("Signs: " + "; ".join(near[:3]) + ".") if near else ""


def where_text(world: World) -> str:
    x, y, z = world.pos
    feet = world.name_at(x, y, z)
    ground = world.name_at(x, y, z - 1)
    here = place_here(world)
    at = f"{here} " if here else ""
    if feet == "water":
        body = "swimming in the water"
    elif feet == "ladder":
        body = "on a ladder"
    else:
        body = f"standing on {words(ground)}"
    roof = (" You are under a roof." if under_roof(world, x, y, z)
            else " You are in the shade under a tree." if under_tree(world, x, y, z) else "")
    return f"You are {at}at ({x}, {y}), height {z}, {body}, facing {world.facing}.{roof}"


def look_text(world: World, now: float, tz_offset: Zone) -> str:
    """Her look around: the time and weather, where she is, each direction, animals, places, her bag."""
    grow(world, now)
    reach, why = sight(world, now, tz_offset)
    lines = [time_text(world, now, tz_offset), where_text(world)]
    if why:
        lines.append(f"You see only {reach} blocks: {why}.")
    wet = wet_text(world, now, tz_offset)
    if wet:
        lines.append(wet)
    lines.extend(direction_text(world, way, reach) for way in CARDINALS)
    near = reach_text(world, limit=REACH_SHOWN + 1, how=False)
    for extra in (near, animals_text(world, now, tz_offset, reach), signs_text(world), places_text(world),
                  known_places_text(world), bag_text(world)):
        if extra:
            lines.append(extra)
    if world.goal:
        lines.append(f"Your goal: {world.goal}")
    return "\n".join(lines)


def brief(world: World, now: float, tz_offset: Zone) -> str:
    """Two lines after an action: where she is and what is just ahead of her."""
    reach, why = sight(world, now, tz_offset)
    ahead = direction_text(world, world.facing, min(reach, 4))
    dark = f" ({why})" if why else ""
    return f"{where_text(world)}{dark}\nAhead: {ahead.split(': ', 1)[1]}"


def look_place(world: World, name: str, x: int, y: int, note: str, now: float, tz_offset: Zone) -> str:
    """Her look at a named place: where it is from her, her note, and what is around it."""
    px, py, _ = world.pos
    d = distance(px, py, x, y)
    reach, why = sight(world, now, tz_offset)
    where = "here" if d == 0 else f"{blocks_away(d)} {compass_word(x - px, y - py)} of you"
    head = f'"{name}" is {where}.' + (f" Your note: {note}" if note else "")
    if d > max(reach * 3, 4) and why:
        return f"{head} You cannot see it from here: {why}."
    found: dict[str, list[int]] = {}
    for cx in range(x - 4, x + 5):
        for cy in range(y - 4, y + 5):
            if inside(cx, cy):
                feature, _ = _feature(world, cx, cy)
                if feature:
                    entry = found.setdefault(feature, [distance(cx, cy, x, y), 0])
                    entry[0], entry[1] = min(entry[0], distance(cx, cy, x, y)), entry[1] + 1
    around = ", ".join(f"{k}" for k, _ in sorted(found.items(), key=lambda kv: kv[1][0])[:5])
    return f"{head} Around it: {around or 'open grass'}."


def far_place(world: World, place: dict) -> str:
    """The sentence for one named place in a distant view."""
    x, y, _ = world.pos
    away = blocks_away(distance(x, y, place["x"], place["y"]))
    return f' Your place "{place["name"]}" is {away} away.'


def look_far(world: World, way: str, now: float, tz_offset: Zone) -> str:
    """A long look in one direction: higher ground shows more (6 blocks more for each 2 blocks of height)."""
    x, y, z = world.pos
    reach, why = sight(world, now, tz_offset)
    if why:
        return f"You look {way}, but {why}: you see only {reach} blocks."
    if under_roof(world, x, y, z):
        return f"You are under a roof: go out to look far {way}."
    span = min(FAR_LIMIT, 6 + max(0, z - SEA - 2) * 3)
    bands = []
    for start in range(1, span + 1, 8):
        features: dict[str, list[int]] = {}
        trees = 0
        for cx, cy, d in _cone(x, y, way, min(span, start + 7), start):
            name, _ = _feature(world, cx, cy)
            trees += name == "trees" and _trunk(world, cx, cy)
            if name:
                entry = features.setdefault(name, [d, 0])
                entry[0], entry[1] = min(entry[0], d), entry[1] + 1
        parts = _summary(features, trees)
        if parts:
            bands.append(", ".join(parts))
    places = [p for p in world.places if 0 < distance(x, y, p["x"], p["y"]) <= span
              and compass_word(p["x"] - x, p["y"] - y) == way]
    names = "".join(far_place(world, p) for p in places[:3])
    seen = "; then ".join(bands) if bands else "open land"
    return f"From height {z} you see {span} blocks {way}: {seen}.{names}"


def what_changed(world: World, since: float, now: float, tz_offset: Zone = 0.0) -> str:
    """A short text of what changed in her world from `since` to `now`, for the start of a visit."""
    grow(world, now)
    if not since < now:
        return f"Nothing changed since you were here. {time_text(world, now, tz_offset)}"
    hours = (now - since) / HOUR
    span = f"{hours:.0f} hours" if hours >= 1.5 else f"{max(1, round(hours * 60))} minutes"
    lines = [f"You were away for {span}. Now: {time_text(world, now, tz_offset)}"]
    days = clock(now, tz_offset).day - clock(since, tz_offset).day
    if days:
        lines.append("A new day began." if days == 1 else f"{days} days passed.")
    before, after = weather(world.seed, since, tz_offset), weather(world.seed, now, tz_offset)
    if before != after:
        turned = turned_at(world.seed, now, tz_offset)
        lines.append(f"The weather turned from {before} to {after} {ago(now - turned)}."
                     if since < turned <= now else f"The weather turned from {before} to {after}.")
    wet = wet_text(world, now, tz_offset)
    if wet:
        lines.append(wet)
    lines.extend(_grown_lines(world, since, now))
    lines.extend(_cat_line(world, now, tz_offset))
    if light_at(world, *world.pos) and clock(now, tz_offset).hour >= 19.0:
        lines.append("Your torches are burning.")
    return "\n".join(lines)


def _cat_line(world: World, now: float, tz_offset: Zone) -> list[str]:
    """Her cat at the start of a visit, only as far as she can know it from where she stands: where it is and
    what it does when she sees it (the rule of look: light, distance and line of sight); "you hear it" when it
    is within HEAR_BLOCKS and out of sight; nothing when it is farther."""
    cat = next(a for a in animals(world, now, tz_offset) if a.kind == "cat")
    x, y, _ = world.pos
    d = distance(x, y, cat.x, cat.y)
    who = animal_name(world, cat)
    reach, _why = sight(world, now, tz_offset)
    if d <= reach + 2 and sees(world, cat.x, cat.y, cat.z)[0]:
        where = "next to you" if d <= 1 else f"{blocks_away(d)} {compass_word(cat.x - x, cat.y - y)} of you"
        return [f"{who[0].upper()}{who[1:]} is {where}, {cat.doing}."]
    if d <= HEAR_BLOCKS:
        return [f"You hear {who} somewhere near, out of sight."]
    return []


def _grown_lines(world: World, since: float, now: float) -> list[str]:
    lines = []
    for when, kind, gx, gy in world.grown:
        if since < when <= now:
            what = "grew into a tree" if kind == "sapling" else f"opened as a {words(kind)}"
            lines.append(f"Your {'sapling' if kind == 'sapling' else 'flower bud'} at ({gx}, {gy}) {what}.")
    ripe = sum(1 for kind, t in world.plants.values() if kind == "crop" and since < t + 4 * HOUR <= now)
    if ripe:
        lines.append(f"{ripe} of your crops became ripe (wheat).")
    growing = sum(1 for kind, t in world.plants.values() if kind == "crop" and crop_stage(t, now) != "ripe")
    if growing:
        lines.append(f"{growing} of your crops are still growing.")
    return lines[:6]
