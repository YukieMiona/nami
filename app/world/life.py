"""Time, light, weather, plants and animals: each one is a function of `now` and the seed.

Nothing here reads a clock. `now` is seconds since 1970 (UTC); `tz_offset` is
her time zone or its offset in hours from UTC. The animals keep no
position in the file: where an animal is comes from the seed and the time.
"""

from __future__ import annotations

import datetime
import functools
import math
from typing import NamedTuple

from ..local_time import Zone, wall_times
from .blocks import BLOCKS, FLOWERS, ID, SEA, SIZE_X, SIZE_Z
from .gen import inside, tree_shape
from .noise import mix
from .state import MAX_GROWN, World

HOUR = 3600.0
TREE_HOURS = 6.0
CROP_HOURS = 4.0
BLOOM_HOURS = 2.0
SIGHT_DAY = 6
_EPOCH = datetime.date(1970, 1, 1)
_LIGHTS = frozenset(n for n, b in enumerate(BLOCKS) if b.light)


class Clock(NamedTuple):
    day: int
    hour: float
    date: datetime.date
    # Whole minutes since midnight, from whole seconds (no float rounding: 09:20 is never 09:19).
    minute: int


def clock(now: float, tz_offset: Zone = 0.0) -> Clock:
    """The day number (days since 1970 on her clock), the hour and the date of the world."""
    if isinstance(tz_offset, datetime.tzinfo):
        offset = datetime.datetime.fromtimestamp(now, tz_offset).utcoffset().total_seconds()
    else:
        offset = tz_offset * HOUR
    seconds = math.floor(now + offset)
    day, of_day = divmod(seconds, 86400)
    return Clock(day, of_day / HOUR, _EPOCH + datetime.timedelta(days=day), of_day // 60)


def part_of_day(hour: float) -> str:
    for end, word in ((5.0, "night"), (7.0, "early morning"), (11.0, "morning"), (14.0, "midday"),
                      (18.0, "afternoon"), (21.0, "evening")):
        if hour < end:
            return word
    return "night"


def daylight(hour: float) -> str:
    """`day`, `twilight` or `night`."""
    if 6.5 <= hour < 19.0:
        return "day"
    if 5.5 <= hour < 6.5 or 19.0 <= hour < 20.0:
        return "twilight"
    return "night"


def season(date: datetime.date) -> str:
    return ("winter", "spring", "summer", "autumn")[(date.month % 12) // 3]


# The weather comes in spans inside a day of her clock (2026-11-14). The weather was one
# value for each half day, and a rain of 12 hours or more kept her in one spot: in production it rained from
# her first visit at 00:57 to at least 08:44, and in an evaluation run of 8 visits (1 hour apart) it rained for
# all 8 hours. Now a day is cut into spans of SPAN_HOURS (lengths from the seed), and rain is a part of a day.
SPAN_HOURS = (3, 6)
# A span is wet (rain, or snow in winter) for this many percent of its rolls, and only when the span before it
# did not roll wet: two wet spans never follow each other. With spans of 3 to 6 hours and at most WET_HOURS of
# wet weather in a span, about 15 to 20 percent of the hours are wet (tests/suites/test_suite_world.py, s22).
WET_PERCENT = 30
# The longest rain or snow: the rest of a longer span is cloudy (the clouds after the rain).
WET_HOURS = 4
# Fog: only in spring and autumn, only in a span that starts from 03:00 to 08:59, and at most FOG_HOURS (the
# rest of the span is clear). FOG_PERCENT of those spans.
FOG_PERCENT = 25
FOG_HOURS = 2
# Of the dry spans: CLEAR_PERCENT are clear, the rest cloudy.
CLEAR_PERCENT = 62
# After rain the grass stays wet for this many hours (the text of look and of what changed).
WET_AFTER_HOURS = 2.0


def _spans(seed: int, day: int) -> list[tuple[int, int, int]]:
    """The spans of one day of her clock: (start hour, end hour, number of the span in the day)."""
    out, start, k = [], 0, 0
    while start < 24:
        low, high = SPAN_HOURS
        end = min(24, start + low + mix(seed, 803, day, k) % (high - low + 1))
        out.append((start, end, k))
        start, k = end, k + 1
    return out


def _rolls_wet(seed: int, day: int, k: int) -> bool:
    return mix(seed, 801, day, k) % 100 < WET_PERCENT


def _before(seed: int, day: int, k: int) -> tuple[int, int]:
    """The span before span k of a day: (day, k)."""
    return (day, k - 1) if k > 0 else (day - 1, _spans(seed, day - 1)[-1][2])


@functools.lru_cache(maxsize=512)
def day_weather(seed: int, day: int) -> tuple[tuple[float, float, str], ...]:
    """The weather of one day of her clock, as parts: (start hour, end hour, kind), from 0 to 24.

    A pure function of the seed and the day: no state, the same parts on each machine.
    """
    date = _EPOCH + datetime.timedelta(days=day)
    time_of_year = season(date)
    parts: list[tuple[float, float, str]] = []
    for start, end, k in _spans(seed, day):
        if _rolls_wet(seed, day, k) and not _rolls_wet(seed, *_before(seed, day, k)):
            wet = "snow" if time_of_year == "winter" and mix(seed, 804, day, k) % 2 else "rain"
            cut = min(end, start + WET_HOURS)
            parts.append((start, cut, wet))
            if cut < end:
                parts.append((cut, end, "cloudy"))
            continue
        if time_of_year in ("spring", "autumn") and 3 <= start < 9 and mix(seed, 805, day, k) % 100 < FOG_PERCENT:
            cut = min(end, start + FOG_HOURS)
            parts.append((start, cut, "fog"))
            if cut < end:
                parts.append((cut, end, "clear"))
            continue
        parts.append((start, end, "clear" if mix(seed, 802, day, k) % 100 < CLEAR_PERCENT else "cloudy"))
    return tuple(parts)


def weather_part(seed: int, now: float, tz_offset: Zone = 0.0) -> tuple[float, float, str]:
    """The part of the weather at `now`: (its start, its end, as seconds since 1970, and its kind)."""
    when = clock(now, tz_offset)
    if isinstance(tz_offset, datetime.tzinfo) and not isinstance(tz_offset, datetime.timezone):
        # A span can lose an hour or contain it twice. Resolve its endpoints on the local calendar.
        base = datetime.datetime.combine(when.date, datetime.time(), tzinfo=tz_offset)
        begin = wall_times(base)[0]
        for _, end, kind in day_weather(seed, when.day):
            finish = wall_times(base + datetime.timedelta(hours=end))[0]
            if now < finish:
                return begin, finish, kind
            begin = finish
    midnight = now - when.hour * HOUR
    for start, end, kind in day_weather(seed, when.day):
        if start <= when.hour < end:
            return midnight + start * HOUR, midnight + end * HOUR, kind
    start, end, kind = day_weather(seed, when.day)[-1]
    return midnight + start * HOUR, midnight + end * HOUR, kind


def weather(seed: int, now: float, tz_offset: Zone = 0.0) -> str:
    """The weather at `now`: clear, cloudy, rain, fog or snow (snow only in winter, fog only in the morning of
    spring and autumn). It changes inside a day (day_weather)."""
    return weather_part(seed, now, tz_offset)[2]


def turned_at(seed: int, now: float, tz_offset: Zone = 0.0) -> float:
    """When the weather of `now` began (the start of its kind, also over the end of a span), at most 2 days back."""
    start, _end, kind = weather_part(seed, now, tz_offset)
    for _ in range(40):
        before = weather_part(seed, start - 1, tz_offset)
        if before[2] != kind:
            break
        start = before[0]
    return start


def rain_ended(seed: int, now: float, tz_offset: Zone = 0.0) -> float | None:
    """Seconds since the last rain or snow stopped, when that is at most WET_AFTER_HOURS ago and it is dry now;
    else None."""
    start, _end, kind = weather_part(seed, now, tz_offset)
    if kind in ("rain", "snow"):
        return None
    before = weather_part(seed, start - 1, tz_offset)
    if before[2] in ("rain", "snow") and now - before[1] <= WET_AFTER_HOURS * HOUR:
        return now - before[1]
    return None


def light_at(world: World, x: int, y: int, z: int) -> int:
    """The strongest torch or lantern light at a place (0: none near)."""
    best = 0
    for i, number in world.changes.items():
        if number not in _LIGHTS:
            continue
        c, lz = divmod(i, SIZE_Z)
        ly, lx = divmod(c, SIZE_X)
        reach = BLOCKS[number].light - max(abs(lx - x), abs(ly - y), abs(lz - z))
        best = max(best, reach)
    return best


_LEAVES = ID["leaves"]
_AIR = ID["air"]


def _over_head(world: World, x: int, y: int, z: int) -> list[int]:
    """The blocks above her head in her column, from low to high (air left out)."""
    return [b for level in range(z + 2, world.top(x, y) + 1) if (b := world.block_id(x, y, level)) != _AIR]


def under_roof(world: World, x: int, y: int, z: int) -> bool:
    """A roof: a block over her head that is not leaves (her planks, the stone of a cave). Leaves are a tree."""
    return any(b != _LEAVES for b in _over_head(world, x, y, z))


def under_tree(world: World, x: int, y: int, z: int) -> bool:
    """Only leaves over her head: the shade of a tree. By day she sees as far as in the open."""
    above = _over_head(world, x, y, z)
    return bool(above) and all(b == _LEAVES for b in above)


def sight(world: World, now: float, tz_offset: Zone) -> tuple[int, str]:
    """How far she sees (blocks) and why it is less than a full day's sight ("" when it is not)."""
    x, y, z = world.pos
    lit = light_at(world, x, y, z) > 0
    if lit:
        return SIGHT_DAY, ""
    light = daylight(clock(now, tz_offset).hour)
    if under_roof(world, x, y, z):
        return (4, "it is dim under the roof") if light == "day" else (2, "it is dark under the roof")
    if light == "night":
        return 2, "it is night and dark, with no torch near"
    if weather(world.seed, now, tz_offset) == "fog":
        return 3, "fog hides what is far"
    if light == "twilight":
        return 4, "the light is low"
    return SIGHT_DAY, ""


def crop_stage(planted: float, now: float) -> str:
    age = (now - planted) / HOUR
    if age < 1.0:
        return "sprouting"
    return "growing" if age < CROP_HOURS else "ripe"


def _grow_tree(world: World, x: int, y: int, z: int, planted: float) -> None:
    tall = 4 + mix(world.seed, 851, x, y, int(planted)) % 2
    for tx, ty, tz, kind in tree_shape(x, y, z - 1, tall):
        here = world.block_id(tx, ty, tz)
        free = here == ID["air"] or (tx, ty, tz) == (x, y, z)
        if free and (kind == ID["log"] or here == ID["air"]) and not world.set_block(tx, ty, tz, BLOCKS[kind].name):
            return


def grow(world: World, now: float) -> None:
    """Saplings that are old enough become trees, and buds open: computed when the world is read."""
    for i, (kind, planted) in sorted(world.plants.items()):
        due = planted + (TREE_HOURS if kind == "sapling" else BLOOM_HOURS) * HOUR
        if kind == "crop" or now < due:
            continue
        c, z = divmod(i, SIZE_Z)
        y, x = divmod(c, SIZE_X)
        expected = "sapling" if kind == "sapling" else "bud"
        del world.plants[i]
        world.revision += 1
        if world.name_at(x, y, z) != expected:
            continue
        if kind == "sapling":
            _grow_tree(world, x, y, z, planted)
        elif kind in FLOWERS:
            world.set_block(x, y, z, kind)
        world.grown.append([due, kind, x, y])
    world.grown.sort(key=lambda g: g[0])
    del world.grown[:-MAX_GROWN]


# ---- animals ---------------------------------------------------------------------------------


class Animal(NamedTuple):
    id: str
    kind: str
    x: int
    y: int
    z: int
    doing: str


_CAT_DAY = ("sitting in the sun", "washing its paws", "watching a butterfly", "lying in the grass",
            "sniffing the flowers", "stretching")


def _ground(world: World, x: int, y: int) -> int | None:
    """The level of the feet of an animal on the column, or None on water or outside the world."""
    if not inside(x, y):
        return None
    top = world.top(x, y)
    here = BLOCKS[world.block_id(x, y, top)]
    if here.name == "water":
        return None
    if here.solid:
        return top + 1
    # A flower or tall grass is the top: the animal stands in it.
    return top if here.walk else None


def _bed_near(world: World, x: int, y: int) -> tuple[int, int, int] | None:
    bed = ID["bed"]
    for i, number in sorted(world.changes.items()):
        if number == bed:
            c, z = divmod(i, SIZE_Z)
            by, bx = divmod(c, SIZE_X)
            if max(abs(bx - x), abs(by - y)) <= 10:
                return bx, by, z + 1
    return None


def _cat(world: World, now: float, hour: float, sky: str) -> Animal:
    hx, hy, hz = world.home
    fed = world.animals.get("cat", {}).get("fed", 0)
    px, py, _pz = world.pos
    if 0 <= now - fed < 1800 and max(abs(px - hx), abs(py - hy)) <= 16:
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1)):
            z = _ground(world, px + dx, py + dy)
            if z is not None:
                return Animal("cat", "cat", px + dx, py + dy, z, "following you, purring")
    if daylight(hour) == "night" or sky in ("rain", "snow"):
        bed = _bed_near(world, hx, hy)
        if bed:
            return Animal("cat", "cat", bed[0], bed[1], bed[2], "asleep on your bed")
        z = _ground(world, hx + 1, hy + 1)
        return Animal("cat", "cat", hx + 1, hy + 1, hz if z is None else z, "asleep, curled up near home")
    slot = int(now // 900)
    for attempt in range(6):
        x = hx + mix(world.seed, 901, slot, attempt) % 13 - 6
        y = hy + mix(world.seed, 902, slot, attempt) % 13 - 6
        z = _ground(world, x, y)
        if z is not None:
            return Animal("cat", "cat", x, y, z, _CAT_DAY[mix(world.seed, 903, slot) % len(_CAT_DAY)])
    return Animal("cat", "cat", hx, hy, hz, "sitting at home")


def _rabbits(world: World, now: float, hour: float, sky: str) -> list[Animal]:
    if daylight(hour) == "night" or sky in ("rain", "snow"):
        return []
    found = []
    for n, (bx, by) in enumerate(world.land.burrows):
        slot = int(now // 300) + n * 7
        x = bx + mix(world.seed, 911, n, slot) % 11 - 5
        y = by + mix(world.seed, 912, n, slot) % 11 - 5
        z = _ground(world, x, y)
        if z is not None:
            doing = ("nibbling grass", "sitting still, ears up", "hopping about")[mix(world.seed, 913, n, slot) % 3]
            found.append(Animal(f"rabbit{n + 1}", "rabbit", x, y, z, doing))
    return found


def _birds(world: World, now: float, hour: float, sky: str) -> list[Animal]:
    trees = world.land.trees
    if not trees or daylight(hour) != "day" or sky in ("rain", "snow", "fog"):
        return []
    found = []
    for n in range(4):
        slot = int(now // 600)
        x, y, z = trees[mix(world.seed, 921, n, slot) % len(trees)]
        doing = ("singing in a tree", "sitting in a tree")[mix(world.seed, 922, n, slot) % 2]
        found.append(Animal(f"bird{n + 1}", "bird", x, y, z + 1, doing))
    return found


def _fish(world: World, now: float, hour: float) -> list[Animal]:
    water = world.land.lake_cols
    if not water or daylight(hour) == "night":
        return []
    found = []
    for n in range(3):
        c = water[mix(world.seed, 931, n, int(now // 120)) % len(water)]
        found.append(Animal(f"fish{n + 1}", "fish", c % SIZE_X, c // SIZE_X, SEA, "swimming"))
    return found


def animals(world: World, now: float, tz_offset: Zone = 0.0) -> list[Animal]:
    """The animals that are out now (a rabbit in its burrow or a bird at night is not)."""
    hour = clock(now, tz_offset).hour
    sky = weather(world.seed, now, tz_offset)
    return [
        _cat(world, now, hour, sky),
        *_rabbits(world, now, hour, sky),
        *_birds(world, now, hour, sky),
        *_fish(world, now, hour),
    ]


def animal_name(world: World, animal: Animal) -> str:
    """`your cat Mochi`, `a rabbit`: the words for an animal, with the name she gave it."""
    name = world.animals.get(animal.id, {}).get("name", "")
    if animal.kind == "cat":
        return f"your cat {name}" if name else "your cat"
    return f"the {animal.kind} {name}" if name else f"a {animal.kind}"
