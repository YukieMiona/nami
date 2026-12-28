"""One whole visit of a model to the real world of blocks, through her body (`app/world_body_tool.py`).

`visit_body` enters, looks one time, lets the model act, leaves, and asks for the note. The rounds and the limits
are those of a visit to her other world (`WorldWorker.rounds`, `app/world_time.py`).

- One action after the other. An action that was not done, or not all of it, stops the rest of its reply.
- One action has ACTION_SECONDS at most, 30 of them for the body, and never more than her actions have left. No action
  starts with less than `_least`: the body ends the visit when an action is too late.
- She leaves before the note, and after an error or a cancel. Then no process of the body stays.
- The evidence of the note is what the body confirmed: `BodyVisit.confirmed` for the things, `Effects` for what she did.
  The texts that she read are no evidence: a recipe names what she lacks, and she chooses the recipe.

No job of the bot calls this module, and it writes nothing: no visit is charged, and the note goes only to the caller.
`tests/eval/nami_cli.py visit --body` with `--model` or `--real` does.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import world as engine
from . import world_time as wt
from .llm_types import LLMError
from .model_json import parse_object
from .names import mentions_muted
from .own_view import OwnState
from .trace import text as trace_text
from .trace import trace
from .world_body import SPARE_SECONDS, Body
from .world_body_data import WANTS
from .world_body_tool import TOOL_NAME, BodyVisit, Effects, body_tool
from .world_note import Note, clean_note
from .world_prompt import body_visit_prompt, note_prompt

ACTION_SECONDS = 30.0 + SPARE_SECONDS
# A walk of 32 blocks and a `place` have enough time with this.
SHORT_SECONDS = 14.0
NO_TIME = f"{engine.NOT_DONE}: too little time is left in this visit for it."
NO_MORE = f"{engine.NOT_DONE}: this visit has no more actions."
SKIPPED = f"{engine.NOT_DONE}: this was not run, because an earlier action in this reply was not done, or not all of it."


@dataclass(frozen=True)
class Before:
    """What she brings to a visit: her own words and her own view. The caller reads them; the visit leaves out each text that has
    a name of `muted`."""

    name: str = ""
    goal: str = ""
    wishes: tuple[str, ...] = ()
    wished: tuple[float, ...] = ()  # the time of each wish
    notes: tuple[str, ...] = ()
    own: OwnState = field(default_factory=OwnState)
    now: float = 0.0
    locale: str = "en"
    muted: tuple[str, ...] = ()


@dataclass
class RealVisit(wt.Visit):
    """What one visit did. No charge, goal or wish of `Visit` is used yet. `end` can also be `closed` (she did not come in,
    or saw nothing) and `over` (the visit of the body ended)."""

    entered: str = ""  # what she read when she came
    system: str = ""
    wishes: list[str] = field(default_factory=list)  # as she read them: `note.done` and `note.replaces` are numbers in it
    effects: Effects = field(default_factory=Effects)


def _least(action: str) -> float:
    return ACTION_SECONDS if action in ("collect", "craft") else SHORT_SECONDS


def _done_kinds(effects: Effects) -> set[str]:
    return {kind for kind, done in (("dig", effects.dug), ("place", effects.placed), ("craft", effects.crafted)) if done}


async def visit_body(llm: Any, body: Body, before: Before, *, steps: int,
                     monotonic: Callable[[], float] = time.monotonic) -> RealVisit:
    """One visit with a new `body`, which is closed after it in each case. `steps` is the most actions."""
    started = monotonic()
    visit, trip = RealVisit(started=before.now), BodyVisit(body)
    record: list[str] = []
    wished = [*before.wished, *[0.0] * len(before.wishes)]
    kept = [(wish, when) for wish, when in zip(before.wishes, wished, strict=False) if not mentions_muted(wish, before.muted)]
    visit.wishes = [wish for wish, _ in kept]

    def left() -> float:
        return wt.VISIT_SECONDS - wt.NOTE_SECONDS - (monotonic() - started)

    async def one(call: Any) -> tuple[str, bool]:
        if len(visit.steps) >= steps:
            return NO_MORE, True
        if left() < SHORT_SECONDS:  # no action can start any more
            visit.end = "time"
            return NO_TIME, False
        given = call.arguments if isinstance(call.arguments, dict) else {}
        action, args = given.get("action"), given.get("args")
        name = action if isinstance(action, str) and action in WANTS else "unknown"
        if call.name != TOOL_NAME:
            result = f"{engine.NOT_DONE}: the only tool here is `{TOOL_NAME}`."
        elif (seconds := min(ACTION_SECONDS, left())) < _least(name):
            result = NO_TIME
        else:
            result = await trip.act(given, seconds)
        if result.startswith(engine.NOT_DONE) and visit.refuse(name, args):
            result = f"{result} {wt.STUCK_LINE}"
        if trip.over:
            visit.end = "over"
        visit.steps.append(wt.Step(name, args, result))
        record.append(f"{len(visit.steps)}. {name}:\n{result}")
        trace("world", "real action", step=len(visit.steps), action=name, args=trace_text(args), result=trace_text(result))
        return result, result.startswith("Done")

    try:
        visit.entered = await trip.enter(min(ACTION_SECONDS, left()))
        if trip.last.status == "ok":
            visit.entered = await trip.act({"action": "look"}, min(ACTION_SECONDS, left()))
        if trip.last.status != "ok":
            visit.end, visit.error = "closed", f"{trip.last.status} {trip.last.reason}"
            return visit
        record.append(f"When you came:\n{visit.entered}")
        visit.system = body_visit_prompt(
            name=before.name, look=visit.entered.removeprefix("Done. "), wishes=visit.wishes, wished=[when for _, when in kept],
            goal="" if mentions_muted(before.goal, before.muted) else before.goal, steps=steps, locale=before.locale,
            notes=[line for line in before.notes if not mentions_muted(line, before.muted)], now=before.now, own=before.own,
        )
        await wt.WorldWorker.rounds(llm, visit, one, system=visit.system, tool=body_tool(), limit=steps, left=left, skipped_text=SKIPPED)
    finally:
        await body.close()
        visit.effects, visit.seconds = trip.effects, monotonic() - started
    if visit.end != "error" and (visit.steps or visit.end != "time"):
        await _note(llm, visit, before, "\n\n".join(record), trip.confirmed, left=lambda: left() + wt.NOTE_SECONDS)
        visit.seconds = monotonic() - started
    elif visit.end == "time":  # she did nothing, so there is nothing to tell
        visit.note = Note(reason="time")
    return visit


async def _note(llm: Any, visit: RealVisit, before: Before, record: str, confirmed: set[str], *, left: Callable[[], float]) -> None:
    if not visit.steps:
        record += "\n\nYou did no action."
    system = note_prompt(name=before.name, can_tell=False, locale=before.locale, wishes=visit.wishes, own=before.own)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": record[-wt.RECORD_CHARS:]}]
    seconds = left()
    try:
        raw = await asyncio.wait_for(llm.chat(messages, max_tokens=wt.NOTE_TOKENS, temperature=0.7, json_mode=True, thinking=False,
                                              kind="world", deadline=time.monotonic() + seconds + wt.CLIENT_SLACK), timeout=seconds)
    except TimeoutError:
        visit.note = Note(reason="time")
        return
    except LLMError as exc:
        late = left() <= wt.CLIENT_SLACK
        visit.note, visit.error = Note(reason="time" if late else "error"), "" if late else type(exc).__name__
        return
    visit.note = clean_note(parse_object(raw, null_non_finite=True), "", before.muted, (), len(visit.wishes),
                            done=_done_kinds(visit.effects), confirmed=confirmed)
    trace("world", "real note", did=trace_text(visit.note.did), reason=visit.note.reason)
