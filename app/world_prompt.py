"""The prompts of a visit to her world: the tool, the visit prompt and the note prompt (model-only, English,
AGENTS.md rule 6), and the line of a visit that repeats the ones before it. The worker of her visits is in
`app/world_time.py`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from . import world as engine
from .own_view import OwnState, who
from .prompt_files import build_task, task_text
from .world_body_data import WANTS
from .world_body_tool import GOAL
from .world_facts import ago as _ago

TOOL_NAME = "world"
# The most actions in one reply of the model. A call after these is not run.
CALLS_PER_REPLY = 3


def world_tool() -> dict[str, Any]:
    """The one tool of a visit. Its description comes from the engine's list of actions."""
    lines = "\n".join(f"- {name}: args {spec}" for name, spec in engine.ACTIONS.items())
    return {
        "type": "function",
        "function": {
            "name": TOOL_NAME,
            "description": (
                "Do one thing in your world of blocks, or up to "
                f"{CALLS_PER_REPLY} things one after the other in one reply (call this tool that many times). "
                "The result says what happened and what you see now. If one of them is not done, the rest of "
                "that reply is not run. "
                f'A result that starts with "{engine.NOT_DONE}" says why it did not happen; you can try another '
                "way, or do something else. Directions are north, east, south, west (and the diagonals), or "
                "forward, back, left and right from where you face.\nThe actions and their args:\n" + lines
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": list(engine.ACTIONS)},
                    "args": {"type": "object", "description": "The args of the action, as in the list; {} for none."},
                },
                "required": ["action"],
            },
        },
    }


def ordinal(number: int) -> str:
    """1st, 2nd, 3rd, 4th, 11th, 21st."""
    tail = "th" if 10 <= number % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{tail}"


# The words for the kinds of action of a visit (act_kinds), for the line of a visit that repeats.
ACT_WORDS = {
    "look": "looked around", "move": "walked", "dig": "dug", "place": "placed a block", "craft": "made something", "build": "built", "collect": "picked things up",
    "plant": "planted", "name_place": "named a place", "write_sign": "wrote a sign", "set_goal": "changed your goal",
    "use pet": "petted an animal", "use sit": "sat", "use sleep": "slept", "use fish": "fished",
    "use feed": "fed an animal", "use name": "named an animal", "use open": "opened a door",
    "use close": "closed a door", "use put": "put things in a chest", "use take": "took things from a chest",
    "use look in": "looked in a chest", "use enter": "went into your home", "use leave": "went out of your home",
    "remove": "took a thing out of your room", "place room": "put a thing in your room",
    "move room": "moved a thing in your room",
}
# The start of a result of `place` and of `move` in her room (app/room.py), not on the land.
ROOM_PLACED = "Done. It is thing #"
ROOM_MOVED = "Done. #"
# The visits in a row that are alike before the visit prompt has the line of a visit that repeats.
SAME_VISITS = 3


def act_kinds(steps: list[Any]) -> list[str]:
    """The kinds of action that a visit did (refusals left out): the action name, and for `use` its `do`."""
    kinds = []
    for one in steps:
        if one.result.startswith(engine.NOT_DONE):
            continue
        kind = one.action
        if kind == "place" and one.result.startswith(ROOM_PLACED):
            kind = "place room"
        elif kind == "move" and one.result.startswith(ROOM_MOVED):
            kind = "move room"
        if kind == "use":
            verb = one.args.get("do") if isinstance(one.args, dict) else None
            verb = " ".join(re.sub(r"[_\-]", " ", verb).split()).casefold() if isinstance(verb, str) else ""
            kind = f"use {verb}" if f"use {verb}" in ACT_WORDS else "use"
        kinds.append(kind)
    return kinds


def _alike(one: list[str], other: list[str]) -> bool:
    """Two visits are alike: the same kinds in the same order, or each of 2 actions or fewer."""
    return one == other or (len(one) <= 2 and len(other) <= 2)


def same_run(acts: list[list[str]]) -> int:
    """How many visits in a row, up to the newest, are alike (0 for none, 1 for a visit with no alike one before)."""
    if not acts:
        return 0
    run = 1
    for newer, older in zip(reversed(acts), list(reversed(acts))[1:], strict=False):
        if not _alike(newer, older):
            break
        run += 1
    return run


def repeat_line(acts: list[list[str]]) -> str:
    """The fact line for a visit after SAME_VISITS alike visits ("" when her last visits were not alike)."""
    if same_run(acts) < SAME_VISITS:
        return ""
    words = list(dict.fromkeys(ACT_WORDS.get(kind, kind.replace("_", " ")) for kind in acts[-1]))
    text = "did nothing" if not words else words[0] if len(words) == 1 else ", ".join(words[:-1]) + f" and {words[-1]}"
    same = all(one == acts[-1] for one in acts[-SAME_VISITS:])
    did = f"you {text}" if same else f"each had 2 actions or fewer; the last time you {text}"
    return task_text("world_repeat.txt", did=did)


# The heading of her own view in the visit prompt and in the note prompt.
OWN_HEAD = "Your day outside your world (your own record):"
# The goal line with no goal: a fact, not a rule about having one.
NO_GOAL = "(none yet. A goal stays from visit to visit, and you see it here each time.)"


def visit_prompt(*, name: str, changed: str, look: str, goal: str, wishes: list[str], notes: list[str],
                 steps: int, locale: str, wished: list[float] | None = None, now: float = 0.0,
                 visit_no: int = 1, day: int = 1, acts: list[list[str]] | None = None, room: str = "",
                 project: str = "", own: OwnState | None = None) -> str:
    """The system prompt of a visit (model-only, English, rule 6). `room` is the fact line of her room
    (engine.room_fact: a fact, not a task), or "" when her home has no inside. `own` is her own view
    (`own_view.own_view`: her clock, her mood, her last other activities)."""
    note_text = "\n".join(f"- {n}" for n in notes) or "(none: this is one of your first visits)"
    return build_task(
        "world_visit.txt",
        head="",
        gap="",
        locale=locale,
        values="the words that you put into your world (signs, names, your goal, your wishes)",
        who=who(name),
        visit=ordinal(visit_no),
        day=day,
        steps=steps,
        calls=CALLS_PER_REPLY,
        changed=changed,
        look=look,
        goal=goal or NO_GOAL,
        wishes=_wish_lines(wishes, wished, now),
        notes=note_text,
        actions=", ".join(engine.ACTIONS),
        tool=TOOL_NAME,
        repeat=(line + "\n") if (line := repeat_line(list(acts or []))) else "",
        room=(room + "\n") if room else "",
        project=(project + "\n") if project else "",
        own=_own_block(own),
    )


def body_visit_prompt(*, name: str, look: str, goal: str, wishes: list[str], notes: list[str], steps: int, locale: str,
                      wished: list[float] | None = None, now: float = 0.0, own: OwnState | None = None,
                      actions: Iterable[str] = tuple(WANTS)) -> str:
    """The system prompt of a visit to the real game (`app/world_body_visit.py`; model-only, English, rule 6). It tells only
    what the body can know and do. The sentences about her and her choice are those of `visit_prompt`."""
    actions = tuple(actions)
    values = "your goal and the short line with which you leave" if GOAL in actions else "the short line with which you leave"
    return build_task(
        "world_body_visit.txt", head="", gap="", locale=locale, values=values, who=who(name),
        steps=steps, calls=CALLS_PER_REPLY, look=look, goal=goal or NO_GOAL, wishes=_wish_lines(wishes, wished, now),
        notes="\n".join(f"- {n}" for n in notes) or "(none)", actions=", ".join(actions), tool=TOOL_NAME, own=_own_block(own),
    )


def _wish_lines(wishes: list[str], wished: list[float] | None, now: float) -> str:
    times = list(wished or [])
    return "\n".join(
        f"{n}. {w}" + (f" ({_ago(now - times[n - 1])})" if n <= len(times) and times[n - 1] > 0 else "")
        for n, w in enumerate(wishes, 1) if w
    ) or "(none)"


def _own_block(own: OwnState | None) -> str:
    """Her own view as a block of the prompt with an empty line after it, or "" when it has no text."""
    text = own.render() if own is not None else ""
    return f"{OWN_HEAD}\n{text}\n\n" if text else ""


def note_prompt(*, name: str, can_tell: bool, locale: str, wishes: list[str] | None = None,
                own: OwnState | None = None) -> str:
    """The system prompt of the note at the end of a visit (model-only, English, rule 6).

    `wishes` are her kept wishes, shown with their numbers for `next_replaces` and `done_wishes`. `own` is
    her own view, the same as in the visit prompt.
    """
    tell = (
        '- "tell": "" in most visits. Only if there is one thing from this visit that you really want to tell '
        "the person in your private chat later, write it as one short line in your own voice (for example a "
        "thing that you made and want to show). It must be true by the record. Do not write it because you "
        "think that you should."
        if can_tell
        else '- "tell": "".'
    )
    shown = "\n".join(f"{n}. {w}" for n, w in enumerate(wishes or [], 1)) or "(none)"
    return build_task("world_note.txt", head="", gap="", locale=locale, values="the values of did, felt, tell and next",
                      who=who(name), own=_own_block(own), tell=tell, wishes=shown)
