"""One entry for each action from the model: `act`. Each action returns a short English text.

`act` never raises on bad arguments: it returns a refusal that starts with
NOT_DONE and says what a correct value is, so the model can try again.
"""

from __future__ import annotations

import json
import logging
import math
import threading
from collections.abc import Callable
from datetime import datetime, tzinfo
from typing import Any

from ..local_time import Zone
from ..world_facts import GOAL_CHARS, MAX_WISHES, NAME_CHARS, WISH_CHARS
from ..world_facts import one_line as _line
from .args import COMPASS, clean, direction, whole, word
from .blocks import blocks_away
from .body import MAX_PATH, MAX_STEPS, Step, climb, find_path, settle, step, way_out
from .build import craft, dig, place, plant
from .common import NOT_DONE, Ctx, face, refuse, refused, words_refused
from .describe import brief, compass_word, distance, look_far, look_place, look_text
from .gen import index
from .house import build, look_line
from .inside import act_inside, enter, leave, step_out
from .life import grow
from .reach import (
    NEAR_BLOCKS,
    Kind,
    nearest,
    nearest_in_reach,
    offset_words,
    under_feet,
    under_feet_text,
    what_kind,
)
from .state import (
    MAX_PLACES,
    NOTE_CHARS,
    SIGN_CHARS,
    World,
    WorldUnreadable,
    load,
    new_world,
    save,
    seed_for,
    wish_times,
)
from .use import find_block, use

log = logging.getLogger(__name__)

# One argument line for each action, for a refusal and for the tool texts of a later step.
ACTIONS: dict[str, str] = {
    "look": '{} to look around; {"at": "<place name>"}; {"far": "<direction>"} for a long look from a high place',
    "move": '{"dir": "<direction>", "steps": 1-32}, {"dir": "up"} or {"dir": "down"} on a ladder or in water, '
            'or {"to": "<place name>" or "home"}, or {"to": "tree"} (or "water", "stone", ...) to walk next to the nearest one; '
            'inside your home {"id": <number>, "x": ..., "y": ...} moves a thing in your room',
    "dig": '{"dir": "<direction>" or "up" or "down", "height": -2..3 (0 is your feet), "distance": 1-3}, '
           'or {"what": "log"} (or "stone", "sand", a flower, ...) for the nearest one, and it walks there first '
           'when none is in reach and one is within 12 blocks; {"what": "tree"} fells a whole tree',
    "place": '{"item": "<block in your bag>", "dir": ..., "height": ..., "distance": ...}; inside your home it puts '
             'a thing in your room: {"kind": "<kind>", "x": ..., "y": ..., "name": ..., "note": ...} or '
             '{"item": "<a thing in your bag>", "x": ..., "y": ...}',
    "craft": '{"item": "<thing to make>", "count": 1-64}',
    "build": '{"shape": "line|wall|floor|house", "item": "<block in your bag>", "dir": "<north|east|south|west>", '
             '"length": ..., "height": ..., "width": ..., "size": 4-7, "roof": "<block>"} plans a shape in front of you '
             'and puts up 16 blocks at most from your bag; {} continues the plan on a later visit; {"cancel": true} '
             'gives it up; a finished house with its door is your home',
    "plant": '{"item": "sapling" or "seeds" or a flower or "farmland", "dir": ..., "height": ... (-1 is the ground)}',
    "use": '{"do": "open|close|put|take|look_in|sleep|sit|fish|feed|pet|name|enter|leave", "dir": ..., '
           '"item": ..., "count": ..., "animal": ..., "name": ...}; "enter" at home goes into your home, "leave" goes out',
    "name_place": '{"name": "<short name>", "note": "<one line>"} for the place where you stand; '
                  '{"name": ..., "remove": true} to forget a name',
    "write_sign": '{"text": "<one line>", "dir": ...} for a sign that you placed',
    "set_goal": '{"goal": "<one line>"}, {"wish": "<one line>"} to keep a wish, {"done_wish": 1-5} to let one go',
    "remove": '{"id": <number>} inside your home: takes a thing out of your room (a thing from your bag goes back '
              'into your bag)',
}

# Read-check-write must not interleave: a visit and a reply can act at the same time.
_LOCK = threading.Lock()


def _look(world: World, a: dict, ctx: Ctx) -> str:
    if "at" in a:
        name = _line(a.get("at"), NAME_CHARS)
        found = _place_named(world, name)
        if found is None:
            return refuse(f"no place has that name. {_names_hint(world)}")
        return look_place(world, found["name"], found["x"], found["y"], found.get("note", ""), ctx.now, ctx.tz_offset)
    if "far" in a:
        way = direction(a.get("far"), world.facing)
        if way is None:
            return refuse("`far` is a compass direction, for example north or southwest.")
        face(world, way)
        return look_far(world, way, ctx.now, ctx.tz_offset)
    line = look_line(world)
    return look_text(world, ctx.now, ctx.tz_offset) + (f"\n{line}" if line else "")


def _place_named(world: World, name: str) -> dict | None:
    if not name:
        return None
    if name.casefold() == "home":
        hx, hy, hz = world.home
        return {"name": "home", "x": hx, "y": hy, "z": hz, "note": "where you started"}
    return next((p for p in world.places if p["name"].casefold() == name.casefold()), None)


def _names_hint(world: World) -> str:
    names = ["home", *(p["name"] for p in world.places)]
    return "Your places: " + ", ".join(f'"{n}"' for n in names[:12]) + "."


def _walk(world: World, way: str, steps: int) -> tuple[int, str, int]:
    """Steps in one direction: (steps done, why she stopped or "", the largest fall)."""
    dx, dy = COMPASS[way]
    fell = 0
    for done in range(steps):
        found, why = step(world, tuple(world.pos), dx, dy)
        if found is None:
            return done, why, fell
        fell = max(fell, world.pos[2] - found[2])
        world.pos = list(found)
    return steps, "", fell


def _move(world: World, a: dict, ctx: Ctx) -> str:
    if "to" in a:
        return _move_to(world, a, ctx)
    raw = word(a.get("dir"))
    if raw in ("up", "down"):
        found, why = climb(world, tuple(world.pos), raw == "up")
        if found is None:
            return refuse(why + ".")
        world.pos = [found[0], found[1], settle(world, *found) if raw == "down" else found[2]]
        world.revision += 1
        return f"You went {raw} one block.\n{brief(world, ctx.now, ctx.tz_offset)}"
    way = direction(a.get("dir"), world.facing)
    if way is None:
        return refuse(f"give `dir` (a compass direction, forward, back, left, right, up or down) or `to`. {ACTIONS['move']}.")
    steps = whole(a.get("steps", 1), 1, MAX_STEPS)
    if steps is None:
        return refuse(f"`steps` is a whole number from 1 to {MAX_STEPS}.")
    face(world, way)
    done, why, fell = _walk(world, way, steps)
    world.revision += 1
    paces = "step" if steps == 1 else "steps"
    head = f"You walked {done} of {steps} {paces} {way}" if why else f"You walked {done} {paces} {way}"
    stop = f"; you stopped because of {why}" if why else ""
    drop = f" You dropped {fell} blocks on the way, unhurt." if fell >= 2 else ""
    return f"{head}{stop}.{drop}\n{brief(world, ctx.now, ctx.tz_offset)}"


def _move_to(world: World, a: dict, ctx: Ctx) -> str:
    name = _line(a.get("to"), NAME_CHARS)
    found = _place_named(world, name)
    if found is None:
        kind = what_kind(a.get("to"))
        if isinstance(kind, str):
            return refuse(f"no place has that name, and it is not a kind of block. {_names_hint(world)}")
        return _move_to_thing(world, kind, ctx)
    x, y, _ = world.pos
    if distance(x, y, found["x"], found["y"]) == 0:
        return f'You are at "{found["name"]}" already.\n{brief(world, ctx.now, ctx.tz_offset)}'
    way, reached = find_path(world, tuple(world.pos), (found["x"], found["y"]))
    if way:
        last = way[-1]
        face(world, compass_word(last[0] - x, last[1] - y))
        world.pos = list(last)
        world.revision += 1
    left = distance(world.pos[0], world.pos[1], found["x"], found["y"])
    if reached:
        head = f'You walked {len(way)} {"step" if len(way) == 1 else "steps"} to "{found["name"]}".'
    elif way:
        why = "the way is long" if len(way) >= MAX_PATH else "the way is blocked"
        head = f'You walked {len(way)} steps toward "{found["name"]}" and stopped {blocks_away(left)} from it: {why}.'
    else:
        return refuse(f'you find no way toward "{found["name"]}" from here ({blocks_away(left)} away).')
    return f"{head}\n{brief(world, ctx.now, ctx.tz_offset)}"


def _move_to_thing(world: World, kind: Kind, ctx: Ctx) -> str:
    """Walk to stand next to the nearest block of a kind (within NEAR_BLOCKS), and say where it is then."""
    if nearest_in_reach(world, kind.names) and kind.names != frozenset({"water"}):
        spot = nearest_in_reach(world, kind.names)
        return f"A {kind.label} is in reach already: {spot.text()}.\n{brief(world, ctx.now, ctx.tz_offset)}"
    found = nearest(world, kind.names)
    if found is None:
        return refuse(f"no {kind.label} is within {NEAR_BLOCKS} blocks of you.")
    x, y, _ = world.pos
    way, _reached = find_path(world, tuple(world.pos), found[:2])
    if not way:
        return refuse(f"you find no way to the {kind.label} {offset_words(found[0] - x, found[1] - y)} of you.")
    last = way[-1]
    face(world, compass_word(last[0] - x, last[1] - y))
    world.pos = list(last)
    world.revision += 1
    spot = nearest_in_reach(world, kind.names)
    paces = f'{len(way)} {"step" if len(way) == 1 else "steps"}'
    depth = under_feet(world, kind.names) if spot is None else 0
    if depth:
        # It is under the ground of her column (her coal ore was 5 blocks under her feet, and the line said
        # "it is where you stand of you, not in reach yet").
        return f"You walked {paces} to the {kind.label}. {under_feet_text(kind.label, depth)}\n{brief(world, ctx.now, ctx.tz_offset)}"
    if spot is None:
        left = offset_words(found[0] - world.pos[0], found[1] - world.pos[1])
        why = "the way is long" if len(way) >= MAX_PATH else "the way is blocked"
        return f"You walked {paces} toward the {kind.label}; it is {left} of you, not in reach yet: {why}.\n" \
               f"{brief(world, ctx.now, ctx.tz_offset)}"
    verb = "" if kind.names == frozenset({"water"}) else f' (dig with {{"what": "{"tree" if kind.tree else kind.label}"}})'
    return f"You walked {paces} to the {kind.label}. It is {spot.text(how=False)}{verb}.\n{brief(world, ctx.now, ctx.tz_offset)}"


def _name_place(world: World, a: dict, ctx: Ctx) -> str:
    name = _line(a.get("name"), NAME_CHARS)
    if not name:
        return refuse(f"`name` is a short name (at most {NAME_CHARS} characters).")
    if name.casefold() == "home":
        return refuse("home has its name already.")
    old = next((p for p in world.places if p["name"].casefold() == name.casefold()), None)
    if a.get("remove") is True:
        if old is None:
            return refuse(f"no place has that name. {_names_hint(world)}")
        world.places.remove(old)
        world.revision += 1
        return f'You forget the name "{old["name"]}".'
    note = _line(a.get("note"), NOTE_CHARS)
    reason = words_refused(ctx, name, note)
    if reason:
        return refuse(reason)
    if old is None and len(world.places) >= MAX_PLACES:
        return refuse(f"you have {MAX_PLACES} named places, the most you can keep; forget one first (remove).")
    x, y, z = world.pos
    entry = {"name": name, "note": note, "x": x, "y": y, "z": z, "t": ctx.now}
    if old is not None:
        world.places[world.places.index(old)] = entry
    else:
        world.places.append(entry)
    world.revision += 1
    moved = "now names this place" if old else "is the name of this place now"
    return f'"{name}" {moved} ({x}, {y}).' + (f" Note: {note}" if note else "")


def _write_sign(world: World, a: dict, ctx: Ctx) -> str:
    spot = find_block(world, ("sign",), a)
    if isinstance(spot, str):
        return spot
    if spot is None:
        return refuse("there is no sign in reach: place a sign first (craft sign, then place it).")
    if "text" not in a or not isinstance(a.get("text"), str):
        return refuse(f"`text` is one line of at most {SIGN_CHARS} characters.")
    text = _line(a.get("text"), SIGN_CHARS)
    reason = words_refused(ctx, text)
    if reason:
        return refuse(reason)
    world.signs[index(spot.x, spot.y, spot.z)] = text
    world.revision += 1
    return f'The sign ({spot.where}) says "{text}" now.' if text else f"The sign ({spot.where}) is blank now."


def put_goal(world: World, value: Any, check: Callable[[str], str] | None) -> str:
    """Her goal in her own words, and what she reads. A refusal changes nothing."""
    goal = _line(value, GOAL_CHARS)
    reason = check(goal) if check and goal else ""
    if reason or not isinstance(value, str):
        return refuse(reason or "`goal` is one line of words (an empty line clears it).")
    world.goal = goal
    return f"Your goal: {goal}" if goal else "You have no goal now."


def _set_goal(world: World, a: dict, ctx: Ctx) -> str:
    said = []
    if "done_wish" in a:
        number = whole(a.get("done_wish"), 1, MAX_WISHES)
        if number is None or number > len(world.wishes):
            return refuse(f"`done_wish` is the number of a wish, from 1 to {len(world.wishes)}." if world.wishes
                          else "you keep no wishes now.")
        times = wish_times(world)
        del times[number - 1]
        world.wished = times
        said.append(f'You let go of the wish "{world.wishes.pop(number - 1)}".')
    if "wish" in a:
        wish = _line(a.get("wish"), WISH_CHARS)
        reason = "`wish` is one line." if not wish else words_refused(ctx, wish)
        if reason:
            return refuse(reason)
        if len(world.wishes) >= MAX_WISHES:
            return refuse(f"you keep {MAX_WISHES} wishes already; let one go first (done_wish).")
        world.wished = [*wish_times(world), ctx.now]
        world.wishes.append(wish)
        said.append(f'You keep the wish "{wish}" (wish {len(world.wishes)}).')
    if "goal" in a:
        text = put_goal(world, a.get("goal"), ctx.words_check)
        if refused(text):
            return text
        said.append(text)
    if not said:
        return refuse(ACTIONS["set_goal"] + ".")
    world.revision += 1
    return " ".join(said)


def _remove_outside(world: World, a: dict, ctx: Ctx) -> str:
    return refuse('remove takes a thing out of your room: go into your home first (use with {"do": "enter"} at home).')


_HANDLERS: dict[str, Callable[[World, dict, Ctx], str]] = {
    "look": _look, "move": _move, "dig": dig, "place": place, "craft": craft, "build": build, "plant": plant, "use": use,
    "name_place": _name_place, "write_sign": _write_sign, "set_goal": _set_goal, "remove": _remove_outside,
}


def _action_name(action: Any) -> str:
    name = word(action)
    return name.replace(" ", "_") if name else ""


def _run(world: World, action: Any, args: Any, ctx: Ctx) -> str:
    name = _action_name(action)
    handler = _HANDLERS.get(name)
    if handler is None:
        return refuse("the action is one of " + ", ".join(ACTIONS) + ".")
    if world.inside and ctx.room is None:
        # Her home has no inside now (ROOM_ENABLED=false): she is outside, at home.
        world.inside = False
        world.revision += 1
    grow(world, ctx.now)
    a = clean(args)
    if world.inside and name == "build":
        # Build from inside her home was refused, and she stopped there. Building is outside, so she steps
        # out first; the result tells both, and a refused build keeps its NOT_DONE start.
        step_out(world)
        out = handler(world, a, ctx)
        return f"{out} (You stepped out of your home for it.)" if refused(out) else f"You step out of your home. {out}"
    if world.inside:
        done = act_inside(world, name, a, ctx)
        if done is not None:
            return done
    elif name == "use" and word(a.get("do")) == "enter":
        return enter(world, ctx)
    elif name == "use" and word(a.get("do")) == "leave":
        return leave(world, ctx)
    out = handler(world, a, ctx)
    # Each result outside tells the way out of a pit (she stayed 2 visits in a pit that she had dug).
    pit = "" if world.inside else pit_line(way_out(world))
    return f"{out}\n{pit}" if pit else out


def action_text(step: Step) -> str:
    """One action as she writes it: the name, then its args as JSON (`dig {"dir": "up"}`)."""
    name, args = step
    return f"{name} {json.dumps(args, ensure_ascii=False)}"


def pit_line(steps: list[Step]) -> str:
    """The line about the way out of a pit (`body.way_out`), or "" with no steps. The last step is the move."""
    if not steps:
        return ""
    *digs, move = steps
    how = f"{', '.join(action_text(one) for one in digs)}, then {action_text(move)}" if digs else action_text(move)
    return f"You are in a pit: no side is low enough to step out. To climb 1 block: {how}."


def _check_time(now: Any, tz_offset: Any) -> None:
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
        raise ValueError("now must be a finite number")
    if isinstance(tz_offset, tzinfo):
        tz_offset = datetime.fromtimestamp(now, tz_offset).utcoffset().total_seconds() / 3600
    elif isinstance(tz_offset, bool) or not isinstance(tz_offset, (int, float)) or not math.isfinite(tz_offset):
        raise ValueError("tz_offset must be a zone or a finite number")
    if not -14.0 <= tz_offset <= 14.0 or now < 0:
        raise ValueError("now must not be negative and tz_offset is from -14 to 14 hours")


def act(
    target: Any,
    action: Any,
    args: Any,
    *,
    now: float,
    tz_offset: Zone = 0.0,
    seed: int | None = None,
    words_check: Callable[[str], str] | None = None,
    room: Any = None,
) -> str:
    """Do one action of hers in her world and return a short English text. Never raises on bad `action` or `args`.

    `target` is a World (the caller loads and saves it) or a settings object with `world_dir` and
    `data_dir`: then the file is read, the action done, and the file written when the world changed.
    A missing file makes a new world from `seed` (or from `now`). The caller supplies a time in seconds
    and a time zone or an offset in hours. An invalid clock raises ValueError.
    `room` is the door of her room (app/world_room.py), or None when her home has no inside.
    """
    _check_time(now, tz_offset)
    ctx = Ctx(float(now), tz_offset, words_check, room)
    if isinstance(target, World):
        return _run(target, action, args, ctx)
    with _LOCK:
        try:
            world = load(target)
        except WorldUnreadable as exc:
            log.warning("World file not readable reason=%s; it is left as it is", exc)
            return refuse("your world cannot be opened right now.")
        except OSError as exc:
            log.warning("World unavailable type=%s", type(exc).__name__)
            return refuse("your world cannot be opened right now.")
        fresh = world is None
        if world is None:
            world = new_world(seed_for(ctx.now) if seed is None else seed, ctx.now)
        text = _run(world, action, args, ctx)
        # A look changes nothing that must be kept: growth comes again from the plant times.
        changed = world.revision and _action_name(action) != "look" and not refused(text)
        if fresh or changed:
            try:
                save(target, world)
            except (WorldUnreadable, OSError) as exc:
                log.warning("World not saved type=%s", type(exc).__name__)
                return refuse("your world cannot be saved right now, so this did not happen.")
        return text


__all__ = ["ACTIONS", "NOT_DONE", "act", "put_goal"]
