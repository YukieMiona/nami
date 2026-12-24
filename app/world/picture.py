"""Two pictures of her world, as PNG bytes made with only `zlib` and `struct`.

- `map_png`: the world from above. Each column is CELL pixels; land is lighter
  with height, water darker with depth. Her position (pink), home (a white
  house) and the named places (a yellow box with the number of the place, its
  order in `world.places`, for the first 9) are marked; the blocks that she
  made have a light edge. A north arrow with N is in the top left corner.
- `view_png`: the blocks around her, VIEW columns wide, at an angle (an
  isometric view) from the corner where the fewest blocks hide her. The cubes
  are drawn back to front, so a near block covers a far one; each face has its
  own shade. Under a roof, nothing above her head is drawn. Home and her named
  places in the window have the marks of the map; an arrow with N points north.
- Both pictures have the light of her clock (dawn and dusk warmer, night darker
  and blue, with warm light near her torches) and the weather (rain and snow as
  strokes and flakes, fog and clouds as a grey veil).
"""

from __future__ import annotations

import functools
from typing import NamedTuple

from .blocks import BLOCKS, ID, NATURAL, SEA, SIZE_X, SIZE_Y, SIZE_Z
from .gen import inside
from .life import animals, clock, crop_stage, daylight, under_roof, weather
from .noise import mix
from .png import Canvas, Colour, glyph_width, shade, text
from .state import World

CELL = 5
VIEW = 24
HW, HH, BH = 10, 5, 12
MARGIN = 16
MAX_LEVELS = 22
# Places with a number on the pictures (the rest have a mark with no number).
NUMBERED = 9
_HER_DRESS: Colour = (236, 112, 166)
_HER_SKIN: Colour = (250, 222, 196)
_HER_HAIR: Colour = (92, 58, 44)
_HOME: Colour = (250, 250, 250)
_HOME_EDGE: Colour = (90, 50, 30)
_PLACE: Colour = (250, 210, 40)
_PLACE_EDGE: Colour = (40, 30, 0)
_MADE_EDGE: Colour = (255, 244, 205)
_WARM: Colour = (255, 196, 110)


# ---- light and weather ------------------------------------------------------------------------------


class Sky(NamedTuple):
    # The part of the daylight on the land (1.0 by day).
    light: float
    # The colour that the hour and the weather pull each colour toward, and how far (0 to 1).
    tint: Colour
    pull: float
    # The colour of the sky in the view.
    colour: Colour
    weather: str


def sky_of(world: World, now: float, tz_offset: float) -> Sky:
    """The light of the hour on her clock and the weather: day, dawn or dusk, night; clear, cloudy, rain, fog, snow."""
    when = clock(now, tz_offset)
    part = daylight(when.hour)
    sky = weather(world.seed, now, tz_offset)
    if part == "day":
        light, tint, pull, colour = 1.0, (255, 255, 255), 0.0, (176, 214, 240)
    elif part == "twilight":
        light, tint, pull, colour = 0.8, (255, 160, 110), 0.16, (236, 168, 140)
    else:
        # Night: darker and blue, but each kind of land keeps its own colour (a person can read the map).
        light, tint, pull, colour = 0.5, (40, 60, 130), 0.28, (22, 28, 56)
    if sky == "rain":
        light, tint, pull, colour = light * 0.8, _mix(tint, (110, 118, 130), 0.6), min(0.4, pull + 0.18), shade((150, 156, 166), light)
    elif sky == "snow":
        light, tint, pull, colour = light * 0.9, _mix(tint, (225, 232, 245), 0.6), min(0.4, pull + 0.16), shade((205, 210, 220), light)
    elif sky == "fog":
        tint, pull, colour = _mix(tint, (200, 204, 210), 0.7), min(0.5, pull + 0.35), shade((200, 204, 210), light)
    elif sky == "cloudy":
        light, tint, pull, colour = light * 0.92, _mix(tint, (150, 156, 166), 0.5), pull + 0.08, shade((170, 180, 192), light)
    return Sky(light, tint, pull, colour, sky)


def _mix(a: Colour, b: Colour, part: float) -> Colour:
    return tuple(int(x + (y - x) * part) for x, y in zip(a, b, strict=True))  # type: ignore[return-value]


@functools.lru_cache(maxsize=8192)
def tone(colour: Colour, sky: Sky, glow: float = 0.0) -> Colour:
    """A colour in the light of `sky`. `glow` (0 to 1) is the light of a torch near it: warm, as by day."""
    if sky.pull == 0.0 and sky.light >= 1.0:
        return colour
    light = sky.light + (1.0 - sky.light) * glow
    pull = sky.pull * (1.0 - glow)
    lit = shade(colour, light)
    out = _mix(lit, sky.tint, pull)
    return _mix(out, _WARM, 0.18 * glow) if glow else out


def glow_of(world: World) -> dict[tuple[int, int, int], int]:
    """Each torch and lantern that she placed: (x, y, z) -> its light radius."""
    found = {}
    for i, number in world.changes.items():
        if BLOCKS[number].light:
            c, z = divmod(i, SIZE_Z)
            y, x = divmod(c, SIZE_X)
            found[(x, y, z)] = BLOCKS[number].light
    return found


def _glow_at(lights: dict[tuple[int, int, int], int], x: int, y: int, z: int | None = None) -> float:
    best = 0.0
    for (lx, ly, lz), reach in lights.items():
        d = max(abs(lx - x), abs(ly - y), 0 if z is None else abs(lz - z))
        if d <= reach:
            best = max(best, 1.0 - d / (reach + 1))
    return round(best, 2)


def _weather_marks(canvas: Canvas, sky: Sky, seed: int) -> None:
    """Rain as short slanted strokes, snow as flakes: the same places for the same seed and size."""
    if sky.weather not in ("rain", "snow"):
        return
    count = canvas.width * canvas.height // (900 if sky.weather == "rain" else 700)
    colour = shade((205, 214, 230), max(0.6, sky.light + 0.1)) if sky.weather == "rain" else (250, 250, 252)
    for k in range(count):
        x = mix(seed, 971, k) % canvas.width
        y = mix(seed, 972, k) % canvas.height
        if sky.weather == "rain":
            for step in range(6):
                canvas.span(y + step, x - step // 2, x - step // 2 + 1, colour)
        else:
            canvas.rect(x, y, 2, 2, colour)


def _house(canvas: Canvas, cx: int, cy: int) -> None:
    """The mark of home: a white house with a dark edge and a roof, 11 pixels wide."""
    for row in range(5):
        canvas.span(cy - 7 + row, cx - row - 1, cx + row + 2, _HOME_EDGE)
        canvas.span(cy - 6 + row, cx - row, cx + row + 1, _HOME)
    canvas.rect(cx - 5, cy - 2, 11, 8, _HOME_EDGE)
    canvas.rect(cx - 4, cy - 2, 9, 7, _HOME)
    canvas.rect(cx - 1, cy + 1, 3, 4, _HOME_EDGE)


# The box of a named place is up and to the right of the place, so it does not hide home or her work there.
PLACE_BOX = (8, -10)


def _place_box(canvas: Canvas, cx: int, cy: int, number: int) -> None:
    """The mark of a named place: a yellow dot at the place and, up and to the right of it, a yellow box with
    its number (1 to 9); only the dot for the rest."""
    canvas.rect(cx - 2, cy - 2, 5, 5, _PLACE_EDGE)
    canvas.rect(cx - 1, cy - 1, 3, 3, _PLACE)
    if number > NUMBERED:
        return
    bx, by = cx + PLACE_BOX[0], cy + PLACE_BOX[1]
    canvas.rect(cx + 1, by + 6, 2, cy - by - 6, _PLACE_EDGE)
    canvas.rect(cx + 1, by + 6, bx - cx - 5, 2, _PLACE_EDGE)
    canvas.rect(bx - 6, by - 8, 12, 16, _PLACE_EDGE)
    canvas.rect(bx - 5, by - 7, 10, 14, _PLACE)
    text(canvas, bx - 3, by - 5, str(number), _PLACE_EDGE)


def _north_mark(canvas: Canvas, x: int, y: int, way: tuple[float, float]) -> None:
    """A white box with N at (x, y) (its top left corner), and an arrow from the box toward `way` on the screen."""
    width = glyph_width("N") * 2 + 6
    canvas.rect(x, y, width, width, (255, 255, 255))
    text(canvas, x + 3, y + 3, "N", (30, 30, 30))
    cx, cy = x + width // 2, y + width // 2
    dx, dy = way
    for step in range(width // 2 + 2, width // 2 + 12):
        canvas.rect(cx + round(dx * step) - 1, cy + round(dy * step) - 1, 3, 3, (255, 255, 255))
    tip_x, tip_y = cx + round(dx * (width // 2 + 13)), cy + round(dy * (width // 2 + 13))
    canvas.rect(tip_x - 3, tip_y - 3, 7, 7, (255, 255, 255))
    canvas.rect(tip_x - 1, tip_y - 1, 3, 3, (30, 30, 30))


# ---- the map ----------------------------------------------------------------------------------


def _map_colour(world: World, x: int, y: int) -> tuple[Colour, Colour | None, bool]:
    """The colour of a column from above, the colour of a small thing on top (a flower), or None, and if she
    made the top (a block that is not of the land: her planks, a torch, a sapling)."""
    top = world.top(x, y)
    name = world.name_at(x, y, top)
    dot = None
    made = name not in NATURAL
    if not BLOCKS[ID[name]].solid and name != "water":
        dot = BLOCKS[ID[name]].colour
        top -= 1
        name = world.name_at(x, y, top)
        made = made or name not in NATURAL
    base = BLOCKS[ID[name]].colour
    if name == "water":
        floor = top
        while floor > 0 and world.name_at(x, y, floor) == "water":
            floor -= 1
        return shade(base, max(0.45, 1.08 - 0.12 * (top - floor))), dot, made
    light = min(1.3, max(0.72, 0.9 + 0.035 * (top - SEA)))
    behind = world.top(x - 1, y + 1) if inside(x - 1, y + 1) else top
    light -= max(-0.12, min(0.2, 0.07 * (behind - top)))
    return shade(base, light), dot, made


def _map_xy(x: int, y: int) -> tuple[int, int]:
    """The middle of a column on the map, in pixels."""
    return x * CELL + CELL // 2, (SIZE_Y - 1 - y) * CELL + CELL // 2


def map_png(world: World, now: float, tz_offset: float = 0.0) -> bytes:
    """The map from above: north is up. Her mark is pink, home is a white house, a named place is a yellow box
    with its number. The light of the hour and the weather are on the land; the marks keep their colours."""
    from .life import grow

    grow(world, now)
    sky = sky_of(world, now, tz_offset)
    lights = glow_of(world) if sky.light < 1.0 else {}
    canvas = Canvas(SIZE_X * CELL, SIZE_Y * CELL, (0, 0, 0))
    # One row of cells at a time: the land colours as full pixel rows, then the small things on top.
    for y in range(SIZE_Y):
        row = (SIZE_Y - 1 - y) * CELL
        line, extra = [], []
        for x in range(SIZE_X):
            colour, dot, made = _map_colour(world, x, y)
            glow = _glow_at(lights, x, y) if lights else 0.0
            line.append(bytes(tone(_MADE_EDGE if made else colour, sky, glow)) * CELL)
            if made or dot:
                extra.append((x, colour, dot, made, glow))
        canvas.rows(row, b"".join(line), CELL)
        for x, colour, dot, made, glow in extra:
            if made:
                # Her own work: a light edge and a brighter tone, so it stands out from the land.
                canvas.rect(x * CELL + 1, row + 1, CELL - 2, CELL - 2, tone(shade(colour, 1.15), sky, glow))
                if dot:
                    canvas.rect(x * CELL + 1, row + 1, 3, 3, tone(dot, sky, max(glow, 0.5)))
            else:
                canvas.rect(x * CELL + 1, row + 1, 2, 2, tone(dot, sky, glow))
    _weather_marks(canvas, sky, world.seed)
    # A house that she built is on the map with its own blocks: only the home of the land has the mark.
    if world.home_door is None:
        _house(canvas, *_map_xy(*world.home[:2]))
    for n, place in enumerate(world.places, 1):
        _place_box(canvas, *_map_xy(place["x"], place["y"]), n)
    cx, cy = _map_xy(world.pos[0], world.pos[1])
    canvas.rect(cx - 5, cy - 5, 10, 10, (255, 255, 255))
    canvas.rect(cx - 4, cy - 4, 8, 8, _HER_DRESS)
    _north_mark(canvas, 4, 24, (0.0, -1.0))
    return canvas.png()


# ---- the view at an angle -----------------------------------------------------------------------

# The four corners that the camera can look from: (name, x and y of the screen's i axis, of its j axis).
# i goes to the lower right of the picture and j to the lower left; both come toward the camera.
CORNERS = {
    "southeast": ((1, 0), (0, -1)),
    "southwest": ((0, -1), (-1, 0)),
    "northwest": ((-1, 0), (0, 1)),
    "northeast": ((0, 1), (1, 0)),
}


@functools.lru_cache(maxsize=64)
def _box_spans(wf: float, hf: float, lift: float) -> tuple[tuple[int, int, int, int], ...]:
    """Row spans of a box in a cell: (row, x0, x1, face) from the top corner of the cell's diamond.

    face 0 is the top, 1 the left face (darker), 2 the right face. Width `wf` and height `hf` are parts
    of a full block; `lift` raises the box from the floor of the cell.
    """
    hw, hh, bh = HW * wf, HH * wf, BH * hf
    centre_y = HH + BH - BH * lift - bh  # the middle of the top diamond
    sides, tops = [], []
    for row in range(int(centre_y - hh), int(centre_y + hh + bh) + 1):
        y = row + 0.5
        side = _side_span(y, centre_y, hw, hh, bh)
        if side:
            sides.append((row, -side[1], -side[0], 1))
            sides.append((row, side[0], side[1], 2))
        if abs(y - centre_y) < hh:
            half = hw * (1 - abs(y - centre_y) / hh)
            tops.append((row, round(-half), round(half), 0))
    # The top face is drawn last: it covers the inner ends of the side faces.
    return tuple(sides + tops)


def _side_span(y: float, centre_y: float, hw: float, hh: float, bh: float) -> tuple[int, int] | None:
    """For a row: the x range (0 to hw) of the right side face; the left face is its mirror."""
    lo, hi = None, None
    for px in range(int(hw) + 1):
        edge = centre_y + hh - hh * px / hw if hw else centre_y
        if edge <= y < edge + bh:
            lo = px if lo is None else lo
            hi = px + 1
    return (lo, hi) if lo is not None else None


def _box(canvas: Canvas, at: tuple[int, int], shape: tuple[float, float, float], colours: tuple[Colour, Colour, Colour]) -> None:
    sx, sy = at
    width, height, pixels = canvas.width, canvas.height, canvas.pixels
    runs = [bytes(c) for c in colours]
    edge = bytes(shade(colours[0], 0.86))
    for row, x0, x1, face in _box_spans(*shape):
        y = sy + row
        if not 0 <= y < height:
            continue
        a, b = max(0, sx + x0), min(width, sx + x1)
        if b <= a:
            continue
        base = y * width * 3
        pixels[base + a * 3:base + b * 3] = runs[face] * (b - a)
        if face == 0 and x1 - x0 > 2:
            # The edge of the top face: one darker pixel at each end.
            for x in (sx + x0, sx + x1 - 1):
                if a <= x < b:
                    pixels[base + x * 3:base + x * 3 + 3] = edge


def _faces(colour: Colour, light: float) -> tuple[Colour, Colour, Colour]:
    return shade(colour, light * 1.04), shade(colour, light * 0.62), shade(colour, light * 0.8)


def _opaque(number: int) -> bool:
    return BLOCKS[number].shape == (1.0, 1.0) and number not in (ID["air"], ID["water"], ID["glass"], ID["door_open"])


def _block_colour(world: World, xyz: tuple[int, int, int], number: int, now: float) -> Colour:
    x, y, z = xyz
    spec = BLOCKS[number]
    colour = spec.colour
    if spec.name == "crop":
        planted = world.plants.get((y * SIZE_X + x) * SIZE_Z + z, ("crop", now))[1]
        colour = {"sprouting": (120, 170, 70), "growing": (150, 190, 70), "ripe": (226, 196, 80)}[crop_stage(planted, now)]
    if spec.name in ("grass", "leaves", "stone", "dirt", "sand", "log"):
        # A small change of light for each block, so a flat field shows its blocks.
        colour = shade(colour, 0.94 + (mix(world.seed, 991, x, y, z) % 13) / 100)
    return colour


class _View:
    """The VIEW by VIEW columns around her, the levels that the picture shows, and the camera corner."""

    def __init__(self, world: World, now: float, tz_offset: float, corner: str) -> None:
        self.world, self.now = world, now
        self.ax, self.ay = CORNERS[corner]
        px, py, pz = world.pos
        self.cx, self.cy = px, py
        tops = [world.top(*self.xy(i, j)) for i in range(VIEW) for j in range(VIEW)]
        # Under a roof the picture shows the inside: nothing above her head is drawn.
        roof = under_roof(world, px, py, pz)
        self.z_high = min(SIZE_Z - 1, pz + 2 if roof else max(max(tops), pz + 2))
        self.z_low = max(0, min(tops) - 2, self.z_high - MAX_LEVELS + 1)
        self.width = 2 * VIEW * HW + 2 * MARGIN
        self.height = 2 * VIEW * HH + (self.z_high - self.z_low + 1) * BH + 2 * MARGIN
        self.sky = sky_of(world, now, tz_offset)
        self.lights = glow_of(world) if self.sky.light < 1.0 else {}

    def xy(self, i: int, j: int) -> tuple[int, int]:
        di, dj = i - VIEW // 2, j - VIEW // 2
        return self.cx + self.ax[0] * di + self.ay[0] * dj, self.cy + self.ax[1] * di + self.ay[1] * dj

    def screen(self, i: int, j: int, z: int) -> tuple[int, int]:
        return MARGIN + VIEW * HW + (i - j) * HW, MARGIN + (i + j) * HH + (self.z_high - z) * BH

    def glow(self, x: int, y: int, z: int) -> float:
        """The light of her torches at a block (0 to 1); 0 by day."""
        return _glow_at(self.lights, x, y, z) if self.lights else 0.0

    def ij(self, x: int, y: int) -> tuple[int, int] | None:
        """The window cell of the column (x, y), or None when it is not in the window."""
        dx, dy = x - self.cx, y - self.cy
        i = dx * self.ax[0] + dy * self.ax[1] + VIEW // 2
        j = dx * self.ay[0] + dy * self.ay[1] + VIEW // 2
        return (i, j) if 0 <= i < VIEW and 0 <= j < VIEW else None

    def hidden(self, i: int, j: int, z: int, number: int) -> bool:
        """The three faces that the camera sees are covered (never at the front edges of the window)."""
        if z >= self.z_high or i + 1 >= VIEW or j + 1 >= VIEW:
            return False
        world = self.world
        x, y = self.xy(i, j)
        others = (world.block_id(*self.xy(i + 1, j), z), world.block_id(*self.xy(i, j + 1), z), world.block_id(x, y, z + 1))
        water = number == ID["water"]
        return all(_opaque(o) or (water and o == ID["water"]) for o in others)


def _cover(world: World, corner: str) -> int:
    """How many solid blocks stand between her and a camera at this corner (near the line of sight)."""
    ax, ay = CORNERS[corner]
    px, py, pz = world.pos
    count = 0
    for k in range(1, 10):
        for side in (-1, 0, 1):
            x = px + (ax[0] + ay[0]) * k + ax[0] * side
            y = py + (ax[1] + ay[1]) * k + ax[1] * side
            # A block k cells nearer the camera covers her when it is about 5/6 of a level higher for each cell.
            for z in range(pz + (5 * k) // 6 - 1, pz + (5 * k) // 6 + 3):
                count += _opaque(world.block_id(x, y, z))
    return count


def best_corner(world: World) -> str:
    """The corner from which the fewest blocks cover her; south-east when it is a tie."""
    return min(CORNERS, key=lambda corner: (_cover(world, corner), list(CORNERS).index(corner)))


def _extras(world: World, view: _View, now: float, tz_offset: float) -> dict[tuple[int, int, int], list]:
    """Her body and the animals in the window, as boxes: (x, y, z) -> [(shape, colours)]."""
    out: dict[tuple[int, int, int], list] = {}
    px, py, pz = world.pos
    out[(px, py, pz)] = [((0.42, 1.0, 0.0), _faces(_HER_DRESS, 1.0))]
    out.setdefault((px, py, pz + 1), []).extend([
        ((0.46, 0.45, 0.0), _faces(_HER_DRESS, 1.0)),
        ((0.4, 0.42, 0.45), _faces(_HER_SKIN, 1.0)),
        ((0.42, 0.14, 0.87), _faces(_HER_HAIR, 1.0)),
    ])
    look = {"cat": ((0.36, 0.34, 0.0), (240, 160, 70)), "rabbit": ((0.28, 0.3, 0.0), (236, 230, 220)),
            "bird": ((0.2, 0.2, 0.1), (70, 90, 160)), "fish": ((0.25, 0.12, 0.7), (250, 140, 60))}
    for animal in animals(world, now, tz_offset):
        shape, colour = look[animal.kind]
        out.setdefault((animal.x, animal.y, animal.z), []).append((shape, _faces(tone(colour, view.sky), 1.0)))
    return out


def _draw_cell(view: _View, canvas: Canvas, ijz: tuple[int, int, int], extras: dict) -> None:
    i, j, z = ijz
    world = view.world
    x, y = view.xy(i, j)
    number = world.block_id(x, y, z)
    at = view.screen(i, j, z)
    if number != ID["air"] and not view.hidden(i, j, z, number):
        spec = BLOCKS[number]
        faces = _faces(tone(_block_colour(world, (x, y, z), number, view.now), view.sky, view.glow(x, y, z)), 1.0)
        if spec.name in ("sapling", "crop"):
            _plant(canvas, at, spec.name, faces, view.sky)
        elif spec.name != "water":
            _box(canvas, at, (spec.shape[0], spec.shape[1], 0.0), faces)
        elif world.block_id(x, y, z + 1) != ID["water"]:
            _box(canvas, at, (1.0, 0.88, 0.0), faces)
        if spec.light:
            _box(canvas, at, (0.22, 0.16, spec.shape[1] - 0.05), _faces((255, 236, 120), 1.0))
    for shape, colours in extras.get((x, y, z), ()):
        _box(canvas, at, shape, colours)


def _pin(view: _View, canvas: Canvas) -> None:
    """A pink pin above her head, drawn last, so she can be found also behind a tree."""
    i = j = VIEW // 2
    sx, sy = view.screen(i, j, view.world.pos[2] + 2)
    for row in range(7):
        canvas.span(sy - 10 + row, sx - (6 - row) // 2 - 1, sx + (6 - row) // 2 + 2, _HER_DRESS)
    canvas.rect(sx - 1, sy - 14, 3, 3, (255, 255, 255))


def _plant(canvas: Canvas, at: tuple[int, int], name: str, faces: tuple[Colour, Colour, Colour], sky: Sky) -> None:
    """A sapling or a crop: a thin stem with leaves (a sapling) or a head (a crop), not a green cube."""
    stem = _faces(tone((112, 82, 48) if name == "sapling" else (130, 160, 60), sky), 1.0)
    if name == "sapling":
        _box(canvas, at, (0.1, 0.42, 0.0), stem)
        _box(canvas, at, (0.42, 0.18, 0.32), faces)
        _box(canvas, at, (0.26, 0.14, 0.48), faces)
    else:
        _box(canvas, at, (0.5, 0.06, 0.0), stem)
        _box(canvas, at, (0.1, 0.38, 0.0), stem)
        _box(canvas, at, (0.3, 0.14, 0.36), faces)


def _view_marks(view: _View, canvas: Canvas) -> None:
    """Home and her named places in the window: the marks of the map, above the column."""
    world = view.world
    hx, hy, _ = world.home
    marks = [(hx, hy, 0)] + [(p["x"], p["y"], n) for n, p in enumerate(world.places, 1)]
    for x, y, number in marks:
        cell = view.ij(x, y)
        if cell is None or (x, y) == (world.pos[0], world.pos[1]):
            continue
        sx, sy = view.screen(cell[0], cell[1], min(world.top(x, y), view.z_high) + 2)
        sy += HH
        if number:
            _place_box(canvas, sx, sy, number)
        else:
            _house(canvas, sx, sy)


def _north(view: _View, canvas: Canvas) -> None:
    """A box with N, and an arrow from it that points north on the picture."""
    di, dj = view.ax[1], view.ay[1]
    dx, dy = (di - dj) * HW, (di + dj) * HH
    size = (dx * dx + dy * dy) ** 0.5 or 1.0
    way = (dx / size, dy / size)
    reach = min(canvas.width, canvas.height) // 2 - 40
    cx = min(max(canvas.width // 2 + round(way[0] * reach), 12), canvas.width - 28)
    cy = min(max(canvas.height // 2 + round(way[1] * reach), 12), canvas.height - 28)
    _north_mark(canvas, cx - 8, cy - 8, way)


def view_png(world: World, now: float, tz_offset: float = 0.0, corner: str | None = None) -> bytes:
    """The blocks around her at an angle, from the corner that shows her best (or from `corner`)."""
    from .life import grow

    grow(world, now)
    view = _View(world, now, tz_offset, corner if corner in CORNERS else best_corner(world))
    canvas = Canvas(view.width, view.height, view.sky.colour)
    extras = _extras(world, view, now, tz_offset)
    # Back to front: each block can cover only blocks with a smaller i, a smaller j or a lower level.
    for i in range(VIEW):
        for j in range(VIEW):
            for z in range(view.z_low, view.z_high + 1):
                _draw_cell(view, canvas, (i, j, z), extras)
    _weather_marks(canvas, view.sky, world.seed)
    _view_marks(view, canvas)
    _pin(view, canvas)
    _north(view, canvas)
    return canvas.png()
