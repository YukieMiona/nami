"""Her own time in her world of blocks (2026-11-13).

The goal: a world of blocks where she acts freely, and more thoughts that she starts herself. The engine
(`app/world/`) is plain code. This job gives her the moments in which she goes
there, and makes what she did there a part of her life.

- A background job, in her waking hours only (`planner.asleep_for_own_time`, as
  the hobby job and the proactive worker). A visit can start when
  WORLD_GAP_MINUTES (and a random part of up to GAP_SPREAD of it) passed since
  the last one, and when fewer than WORLD_VISITS_PER_DAY started on her day (her
  day starts at PLANNER_HOUR). The start, the count and the ID of a visit are saved
  before its first model call (`world.reserve_visit`), so a visit is charged also when the
  process stops in it: the next worker closes it with one line, gives no visit
  back and catches up none. When the charge cannot be saved, no visit starts. She does one
  thing at a time (`her_record.take`): a visit also waits for the end of
  another thing of her own, and until her last page or rest is PAUSE_SECONDS old.
  A visit that waits does not count, and the next tick asks again.
- A visit is one model conversation with one tool, `world`, and at most
  WORLD_STEPS_PER_VISIT actions, in at most VISIT_SECONDS. The prompt gives
  where she is and what changed, her goal, her wishes and her last notes. It does
  not tell her what to do: she can do one small thing, wander, sit, change her
  goal, or leave at once. The code gives her the moment and the limits, not the plan.
- At the end one more call, with the record of this visit as the only source,
  gives her note: what she did and how it felt (an `activities` row of kind
  `world`, which her reply prompts, her first messages and her evening diary
  read), and, only if she wants to, one line that she wants to tell the owner
  later. That line becomes an open thought for the owner's private chat
  (PROACTIVE_OWNER_DM and OWNER_IDS), at most TELLS_PER_DAY on her day; the
  proactive gates (daily cap, quiet hours, unanswered) still decide if and when
  she says it.
- Chat never starts a visit and never steers it. A visit reads no chat text and
  no member data: only the world file, her own earlier notes of kind `world`, and
  her own view (`own_view.own_view`: her clock, her mood, and the kind and the
  age of her last 2 other activities, never their web text).
  The note gets the same own view.
- Model output is untrusted (AGENTS.md rule 4): an unknown action, `args` that is
  not an object, `null`, more calls than the limit and a call after the limit
  each get a refusal text and change nothing. The note is checked as the hobby
  job checks its record, and a note that names a thing that the record of the
  visit does not have, or that says that she did an action (fed, petted,
  planted, placed, dug, crafted, named) that the record does not have as done,
  is not kept (she talks only about what happened). The words come
  from the engine (`app/world/names.py`).
- What she did is saved one time at the end of the visit, also after an error (what
  she did so far is kept).

- With WORLD_BODY_SOCKET, she goes to a real game through her body (`_real`, `app/world_body_visit.py`), and not to the
  engine. The gates, the note and her record (her goal, her wishes, the times) are the same, and no block of the
  engine changes. She comes in and looks before the visit is charged: a server that does not answer costs no visit
  and no model call.

This module has the worker and the loop of a visit. The gates are in `app/world_gates.py`, the prompts and
the tool in `app/world_prompt.py`, and the rules of her note and her words in `app/world_note.py`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import secrets
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from . import notes
from . import world as engine
from .config import local_zone
from .events import log_event
from .her_record import WORLD_DOOR, WORLD_KIND, came_in, clear_summary, take
from .i18n import normalize_locale
from .llm import tool_messages
from .llm_types import LLMError
from .local_time import Zone
from .model_json import parse_object
from .names import mentions_muted
from .own_view import OwnState, own_view
from .trace import text as trace_text
from .trace import trace
from .world.describe import far_place, known_places_text, places_text
from .world.life import clock as world_clock
from .world_body import Body
from .world_chat import NOTE_READ_ERRORS, WORLD_NOTES_SHOWN, keep_summary, world_notes
from .world_facts import real_world
from .world_gates import GAP_SPREAD, can_tell, closed_gate
from .world_note import Note, clean_note, done_kinds, settle_wishes, words_check
from .world_prompt import (
    CALLS_PER_REPLY,
    TOOL_NAME,
    act_kinds,
    note_prompt,
    same_run,
    visit_prompt,
    world_tool,
)
from .world_room import door as room_door

log = logging.getLogger(__name__)

# The same action with the same args refused this many times in a visit ends her actions (end=stuck).
STUCK_REFUSALS = 3
STUCK_LINE = "You tried this three times and it was not done; the visit goes on to your note."
SKIPPED = f"{engine.NOT_DONE}: this was not run, because an earlier action in this reply was not done."
OVER_CALLS = f"{engine.NOT_DONE}: this was not run, because one reply holds at most {CALLS_PER_REPLY} actions."
# The whole visit, the note call included. The primary model can take 20 s or more for one
# round, so 8 rounds and the note fit in about 4 minutes; the reply path never waits for it.
VISIT_SECONDS = 240.0
# Kept for the note call from the time of the visit.
NOTE_SECONDS = 60.0
# After a world file that cannot be read or saved, or a model error before any action: the next try.
RETRY_SECONDS = 1800
# Her notes stay "recent" for her prompts as long as a hobby activity does.
KEEP_HOURS = 36
NOTES_SHOWN = WORLD_NOTES_SHOWN
# The open thought of a line to tell (notes.add).
TELL_MOTIVATION = 3
TELL_HOURS = 24
ROUND_TOKENS = 500
# The deadline that the model client gets is this much later than the time limit of the visit.
CLIENT_SLACK = 5.0
NOTE_TOKENS = 400
RECORD_CHARS = 9000
RESULT_CHARS = 1500


def _shown(world: engine.World, text: str, muted: tuple[str, ...]) -> str:
    # Rebuild a mixed list from the places. The names themselves can contain commas or semicolons.
    places = [p for p in world.places if not mentions_muted(p["name"], muted)]
    if len(places) < len(world.places):
        for place in world.places:
            if place not in places:
                text = text.replace(far_place(world, place), "")
        view = replace(world, places=places)
        for render in (places_text, known_places_text):
            if (line := render(world)) and line in text:
                text = text.replace(line, render(view))
    return "\n".join(line for line in text.split("\n") if not mentions_muted(line, muted))


@dataclass
class Step:
    action: str
    args: Any
    result: str


@dataclass
class Visit:
    """What one visit did, for the log line, the tests and tests/eval/world_visits.py."""

    started: float
    # The ID that was charged for it ("": the charge was not saved, so no visit started).
    id: str = ""
    steps: list[Step] = field(default_factory=list)
    changed: int = 0
    refused: int = 0
    # How many times each (action, args) was refused in this visit, for end=stuck.
    tried: dict[str, int] = field(default_factory=dict)
    # How the action part ended: stopped (she answered without a call), steps, time, error, stuck (the same
    # action with the same args was refused STUCK_REFUSALS times).
    end: str = "stopped"
    error: str = ""
    goal: str = ""
    goal_changed: bool = False
    note: Note = field(default_factory=Note)
    # kept, none, or the reason it went nowhere (off, no_owner, day_cap, repeat, store, not_saved).
    wish: str = "none"
    # What she feels like doing next time: kept (a wish of the world), replaced (it took the place of a
    # wish that says the same thing), none, or dropped:<reason>.
    next: str = "none"
    # How many of her wishes left the list as done (or not wanted) in her note.
    done: int = 0
    # How many visits in a row, this one the last, did alike things (same_run).
    same: int = 0
    saved: bool = False
    seconds: float = 0.0

    def refuse(self, name: str, args: Any) -> bool:
        """Count a refused action. True at the same one for the STUCK_REFUSALS-th time: her actions end."""
        self.refused += 1
        tried = f"{name} {_args_key(args)}"
        self.tried[tried] = self.tried.get(tried, 0) + 1
        if self.tried[tried] < STUCK_REFUSALS:
            return False
        self.end = "stuck"
        log.info("World visit stuck action=%s count=%d", name, self.tried[tried])
        return True


class WorldWorker:
    """Her visits to her world. `tick` returns a short outcome word (for the tests).

    `ctx` is the app context: its `settings` (the panel replaces them) and `bot_name` are read at each
    tick. `rng` gives the random part of the gap; `clock` gives the time (both replaceable by a test).
    """

    def __init__(
        self,
        store: Any,
        llm: Any,
        settings: Any = None,
        *,
        ctx: Any = None,
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self.llm = llm
        self._settings = settings
        self.ctx = ctx
        self.rng = rng or random.Random()
        self.clock = clock
        self.monotonic = monotonic
        self._next_try = 0.0
        # The start times of her visits, as the file has them: from the first read, then from each charge (None: the
        # next tick reads the file).
        self._visits: list[float] | None = None
        # The ID of the last visit that the log told as left open: a close that fails is tried again with no new line.
        self._left_open = ""
        # Why the real game did not let her in at the last try ("": it did, or no try): one WARN line for each change.
        self._shut = ""
        self._spread = self.rng.random() * GAP_SPREAD

    @property
    def settings(self) -> Any:
        found = getattr(self.ctx, "settings", None) if self.ctx is not None else None
        return found if found is not None else self._settings

    def _name(self) -> str:
        return str(getattr(self.ctx, "bot_name", "") or "") if self.ctx is not None else ""

    async def _on_store(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        runner = getattr(self.store, "run", None)
        return fn(*args, **kwargs) if runner is None else await runner(fn, *args, **kwargs)

    async def tick(self) -> str:
        settings = self.settings
        if not getattr(settings, "world_enabled", False):
            return "off"
        now = self.clock()
        if now < self._next_try:
            return "wait"
        if self._visits is None:
            found = None
            try:
                found = await asyncio.to_thread(engine.load, settings)
                # Her state reads where she is and what she wants from this summary. The close below changes neither.
                keep_summary(found, settings)
                if found is not None and found.active:
                    # Its process stopped, or the save of its charge or of its end failed.
                    if found.active != self._left_open:
                        log.warning("World visit left open visit=%s number=%d started=%d; it stays counted", found.active,
                                    found.visit_count, int(found.visits[-1]))
                        self._left_open = found.active
                    found = await asyncio.to_thread(engine.close_interrupted, settings, now=now)
            except (engine.WorldUnreadable, OSError) as exc:
                log.warning("World file unavailable error=%s; the next try is in %d s", engine.file_error(exc), RETRY_SECONDS)
                if found is None:
                    # No summary: her state has no `where` and no `wants` until a read is good.
                    clear_summary()
                self._next_try = now + RETRY_SECONDS
                return "unreadable"
            self._visits = list(found.visits) if found is not None else []
        closed = await closed_gate(self.store, settings, self._visits, now, spread=self._spread, run=self._on_store,
                                   logger=log)
        if closed:
            return closed
        with take(WORLD_DOOR if real_world(settings) else WORLD_KIND, now) as free:
            if not free:
                return "busy"
            self._spread = self.rng.random() * GAP_SPREAD
            self._next_try = now + RETRY_SECONDS
            visit = await self.visit(now)
        if not visit.id:
            return "not_started"
        if not visit.saved:
            return "not_saved"
        if not (visit.end == "error" and not visit.steps):
            self._next_try = 0.0
        return "visited"

    async def _notes(self, now: float) -> list[str]:
        """Her last notes from her world (her own words, no chat text), oldest first."""
        try:
            rows = await self._on_store(world_notes, self.store, now=now)
        except NOTE_READ_ERRORS as exc:
            log.warning("World notes read unavailable error=%s; the visit has no notes", type(exc).__name__)
            return []
        notes = []
        for row in rows:
            did = " ".join(str(row.get("observed") or "").split())
            felt = " ".join(str(row.get("felt") or "").split())
            if did:
                notes.append(did + (f" ({felt})" if felt else ""))
            if len(notes) >= NOTES_SHOWN:
                break
        return list(reversed(notes))

    def _owner(self) -> int:
        return min(int(i) for i in self.settings.owner_ids)

    async def _admit(self, now: float, visit_id: str = "") -> engine.World | None:
        """Charge a visit and give the world for it, or None: then nothing may run. The one way into a visit."""
        try:
            world = await asyncio.to_thread(engine.reserve_visit, self.settings, now=now, visit_id=visit_id or secrets.token_hex(8))
        except (engine.WorldUnreadable, OSError) as exc:
            log.warning("World visit unavailable error=%s", engine.file_error(exc))
            # The type of the error does not tell if the file can be read. A read decides if her state keeps `where` and `wants`.
            try:
                keep_summary(await asyncio.to_thread(engine.load, self.settings), self.settings)
            except (engine.WorldUnreadable, OSError):
                clear_summary()
            # The charge can be in the file or not: the next tick reads it.
            self._visits = None
            return None
        self._visits = list(world.visits)
        trace("world", "visit charged", visit=world.active, number=world.visit_count)
        return world

    async def visit(self, now: float) -> Visit:
        """One visit at `now`: the charge, the actions, the note, the line to tell, one save. Gates are in `tick`.

        `tick` runs it in `her_record.take`: so `visit_running()` gives `now`, world_look and her state in a reply
        know that she is there, and her other jobs wait. A program that runs one visit alone needs no `take`.
        """
        settings = self.settings
        started = self.monotonic()
        if real_world(settings):
            return await self._real(now, started)
        visit = Visit(started=now)
        world = await self._admit(now)
        if world is None:
            return visit
        visit.id = world.active
        # The door of her room (None with ROOM_ENABLED=false): the room is the inside of her home.
        door = room_door(settings)
        try:
            await self._spend(world, visit, now=now, started=started, door=door)
        finally:
            record_kept = await self._save(world, visit, act_kinds(visit.steps), engine.save, door)
        await self._after(world, visit, now=now, started=started, record_kept=record_kept)
        return visit

    async def _real(self, now: float, started: float) -> Visit:
        """One visit to a real game. The charge comes when she is in and looked; without it, the body leaves and nothing is kept."""
        from .world_body_visit import Before, RealVisit, effect_kinds, visit_body  # it imports this module

        settings = self.settings
        visit, visit_id = RealVisit(started=now), secrets.token_hex(8)
        world: engine.World | None = None
        why_not = goal_before = ""

        async def admit() -> Before | None:
            nonlocal world, why_not, goal_before
            world = await self._admit(now, visit_id)
            if world is None:
                return None
            visit.id, goal_before, why_not = visit_id, world.goal, can_tell(settings, world.told, now)
            came_in()
            muted = getattr(settings, "muted_names", ()) or ()
            return Before(
                name=self._name(), goal=world.goal, wishes=tuple(world.wishes), wished=tuple(engine.wish_times(world)),
                notes=tuple(await self._notes(now)), own=await self._own(now), now=now, locale=normalize_locale(), muted=muted,
                can_tell=not why_not, set_goal=lambda goal: engine.put_goal(world, goal, words_check(muted)),
            )

        body = Body(settings.world_body_socket, settings.world_body_generation, visit_id)
        try:
            await visit_body(self.llm, body, admit, steps=int(settings.world_steps_per_visit), monotonic=self.monotonic, visit=visit)
            if world is not None:
                visit.goal, visit.goal_changed = world.goal, world.goal != goal_before
                self._settle(world, visit, visit.wishes, why_not, now)
        finally:
            if world is not None:
                record_kept = await self._save(world, visit, effect_kinds(visit.effects), engine.save_record)
        shut = visit.error if visit.end == "closed" else ""
        if shut and shut != self._shut:
            log.warning("World body did not let her in reason=%s; no visit is counted, and a try comes each %d s", shut, RETRY_SECONDS)
        self._shut = shut
        if world is not None:
            await self._after(world, visit, now=now, started=started, record_kept=record_kept)
        return visit

    async def _save(self, world: engine.World, visit: Visit, kinds: list[str], save: Callable[..., None], door: Any = None) -> bool:
        """The one save of a visit, also after an error: what she did so far is kept. True when her record is in the file."""
        engine.note_acts(world, kinds)
        visit.same = same_run(world.acts)
        world.active = ""
        # Off the event loop: the file can be 4 MB, with an fsync.
        try:
            await asyncio.to_thread(save, self.settings, world)
            visit.saved = True
            return True
        except (engine.WorldUnreadable, OSError) as exc:
            record_kept = isinstance(exc, engine.RecordCommitted)
            if not record_kept:
                # The visit is still open in the file: the next tick reads the file and closes it.
                self._visits = None
            terrain_replaced = isinstance(exc, engine.RecordCommitted) and exc.terrain_replaced
            log.warning("World not saved after a visit type=%s record=%s terrain=%s", engine.file_error(exc),
                        "kept" if record_kept else "not_saved", "unsynced" if terrain_replaced else "not_saved")
            # Her bag is not saved, so a thing from her bag that she took out of her room goes back into
            # her room: it must not be lost in both files.
            back = await asyncio.to_thread(door.put_back) if door is not None and not terrain_replaced else 0
            if back:
                log.warning("Room things put back after a world save failed count=%d", back)
            return record_kept

    async def _after(self, world: engine.World, visit: Visit, *, now: float, started: float, record_kept: bool) -> None:
        """After the save: the summary for her state, her note, the line to tell and the log line."""
        if visit.saved:
            # The summary follows the file: a visit that is not saved leaves the summary of the last save.
            # After the save and outside its `try`: `keep_summary` raises no error of a summary (a WARN line
            # and no summary), so her note is kept and the visit is logged.
            keep_summary(world, self.settings)
        if record_kept:
            await self._keep(visit, now)
        visit.seconds = self.monotonic() - started
        self._log(visit)

    async def _own(self, now: float) -> OwnState:
        """Her own view: her clock, her mood and her last other activities. No chat text."""
        try:
            return await self._on_store(own_view, self.store, self.settings, now=now)
        except RuntimeError as exc:  # a store that is closing; `own_view` catches the errors of its reads
            log.warning("Own view unavailable error=%s; the visit has no own view", type(exc).__name__)
            return OwnState()

    async def _spend(self, world: engine.World, visit: Visit, *, now: float, started: float, door: Any) -> None:
        """What a charged visit does: her view, her actions and her note. Each error ends in the save of `visit`."""
        settings = self.settings
        tz = local_zone(settings)
        # Her first visit is the first one that was charged, as its number in the prompt: a world that was made for
        # a visit that did not start is still new to her, and a visit that was cut off was a visit.
        earlier = world.visits[:-1]
        changed = (
            await asyncio.to_thread(engine.what_changed, world, max(earlier), now, tz) if earlier
            else "This is your first visit: your world is new."
        )
        look = await asyncio.to_thread(engine.look_here, world, now, tz, door)
        goal_before = world.goal
        notes = await self._notes(now)
        locale = normalize_locale()
        muted = getattr(settings, "muted_names", ()) or ()
        changed = "\n".join(line for line in changed.split("\n") if not mentions_muted(line, muted))
        look = _shown(world, look, muted)
        notes = [line for line in notes if not mentions_muted(line, muted)]
        # Keep the original numbers and times for the done_wish action.
        wishes = ["" if mentions_muted(w, muted) else w for w in world.wishes]
        own = await self._own(now)
        limit = int(getattr(settings, "world_steps_per_visit", 8))
        record = [f"When you came:\n{changed}\n{look}"]
        day = world_clock(now, tz).day - world_clock(world.created, tz).day + 1
        system = visit_prompt(
            name=self._name(), changed=changed, look=look, wishes=wishes,
            goal="" if mentions_muted(world.goal, muted) else world.goal,
            notes=notes, steps=limit, locale=locale, wished=engine.wish_times(world), now=now,
            visit_no=world.visit_count, day=max(1, day), acts=list(world.acts),
            room=await asyncio.to_thread(engine.room_fact, world, door),
            project=engine.project_text(world), own=own,
        )
        await self._actions(world, visit, limit=limit, tz=tz, muted=muted, started=started, record=record,
                            system=system, door=door)
        visit.goal, visit.goal_changed = world.goal, world.goal != goal_before
        if visit.end != "error" and (visit.steps or visit.end != "time"):
            await self._note(world, visit, record="\n\n".join(record), muted=muted, started=started,
                             now=now, locale=locale, own=own)

    async def _actions(self, world: engine.World, visit: Visit, *, limit: int, tz: Zone, muted: Any,
                       started: float, record: list[str], system: str, door: Any = None) -> None:
        check = words_check(muted)

        async def one(call: Any) -> tuple[str, bool]:
            done = len(visit.steps)
            result = await self._one(world, visit, call, limit=limit, tz=tz, check=check, record=record, door=door)
            return result, len(visit.steps) == done or not result.startswith(engine.NOT_DONE)

        await self.rounds(self.llm, visit, one, system=system, tool=world_tool(), limit=limit,
                          left=lambda: VISIT_SECONDS - NOTE_SECONDS - (self.monotonic() - started))

    @staticmethod
    async def rounds(llm: Any, visit: Visit, one: Callable[[Any], Awaitable[tuple[str, bool]]], *, system: str,
                     tool: dict[str, Any], limit: int, left: Callable[[], float], skipped_text: str = SKIPPED) -> None:
        """The conversation of a visit, until she stops, `limit` steps, no time (`left`) or a model error. `one` runs one
        call: it gives the text for her, and False when the rest of that reply must not run. It adds the step to
        `visit`, and can end her actions with `visit.end`."""
        convo: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": "(You are in your world now.)"},
        ]
        while len(visit.steps) < limit:
            seconds = left()
            if seconds <= 0:
                visit.end = "time"
                return
            try:
                content, calls = await asyncio.wait_for(
                    llm.chat_with_tools(
                        convo, [tool], max_tokens=ROUND_TOKENS, temperature=1.0, thinking=False, kind="world",
                        # Later than the timeout here, so the time limit is a TimeoutError and not a model error.
                        deadline=time.monotonic() + seconds + CLIENT_SLACK,
                    ),
                    timeout=seconds,
                )
            except TimeoutError:
                visit.end = "time"
                return
            except LLMError as exc:
                # An error of the client at the end of the time is the time limit, not a model error.
                if left() <= CLIENT_SLACK:
                    visit.end = "time"
                else:
                    visit.end, visit.error = "error", type(exc).__name__
                return
            if not calls:
                visit.end = "stopped"
                return
            calls = [
                call if call.id else type(call)(id=f"call_{len(visit.steps)}_{n}", name=call.name, arguments=call.arguments)
                for n, call in enumerate(calls)
            ]
            # One call after the other, in their order: a result comes before the next call runs. A call that is
            # refused stops the rest of its reply, and each call that is not run still gets a result.
            results: list[str] = []
            skipped = 0
            stop = False
            for n, call in enumerate(calls):
                if stop or n >= CALLS_PER_REPLY:
                    results.append(skipped_text if stop else OVER_CALLS)
                    skipped += 1
                    continue
                result, go_on = await one(call)
                results.append(result)
                stop = not go_on
            if skipped:
                log.info("World actions skipped count=%d calls=%d steps=%d", skipped, len(calls), len(visit.steps))
            if visit.end != "stopped":
                return
            convo += tool_messages(calls, results, content if isinstance(content, str) else "")
        visit.end = "steps"

    async def _one(self, world: engine.World, visit: Visit, call: Any, *, limit: int, tz: Zone,
             check: Callable[[str], str], record: list[str], door: Any = None) -> str:
        """One tool call: a refusal, or one action of the engine. Never raises on model output."""
        if len(visit.steps) >= limit:
            # A call after the limit is not run: she learns why, and nothing changes.
            return f"{engine.NOT_DONE}: this visit has no more actions."
        arguments = call.arguments if isinstance(call.arguments, dict) else {}
        action, args = arguments.get("action"), arguments.get("args")
        if call.name != TOOL_NAME:
            result = f"{engine.NOT_DONE}: the only tool here is `{TOOL_NAME}`."
        elif args is not None and not isinstance(args, dict):
            result = f'{engine.NOT_DONE}: `args` is an object, for example {{"dir": "north", "steps": 3}}, or {{}}.'
        else:
            before = world.revision
            # Off the event loop: inside her home an action reads and writes room.json (a lock and an fsync).
            result = await asyncio.to_thread(engine.act, world, action, args or {}, now=self.clock(), tz_offset=tz,
                                             words_check=check, room=door)
            if not result.startswith(engine.NOT_DONE) and action != "look" and world.revision != before:
                visit.changed += 1
        key = "_".join(re.sub(r"[_\-]", " ", action).split()).casefold() if isinstance(action, str) else ""
        name = key if key in engine.ACTIONS else "unknown"
        refused = result.startswith(engine.NOT_DONE)
        if refused and visit.refuse(name, args):
            result = f"{result} {STUCK_LINE}"
        if muted := getattr(self.settings, "muted_names", ()):
            result = _shown(world, result, muted)
            if refused and not result.startswith(engine.NOT_DONE):
                result = f"{engine.NOT_DONE}."
        visit.steps.append(Step(name, args, result))
        record.append(f"{len(visit.steps)}. {name} {_args_text(args)}:\n{result[:RESULT_CHARS]}")
        trace("world", "action", step=len(visit.steps), action=name, refused=refused, args=trace_text(args),
              result=trace_text(result))
        return result

    async def _note(self, world: engine.World, visit: Visit, *, record: str, muted: Any, started: float,
                    now: float, locale: str, own: OwnState | None = None) -> None:
        if not visit.steps:
            record += "\n\nYou did no action."
        left = VISIT_SECONDS - (self.monotonic() - started)
        if left <= 0:
            return
        why_not = can_tell(self.settings, world.told, now)
        shown = [w for w in world.wishes if not mentions_muted(w, muted)]
        system = note_prompt(name=self._name(), can_tell=not why_not, locale=locale, wishes=shown, own=own)
        try:
            raw = await asyncio.wait_for(
                self.llm.chat(
                    [
                        {"role": "system", "content": system},
                        {"role": "user", "content": record[-RECORD_CHARS:]},
                    ],
                    max_tokens=NOTE_TOKENS, temperature=0.7, json_mode=True, thinking=False, kind="world",
                    deadline=time.monotonic() + left + CLIENT_SLACK,
                ),
                timeout=left,
            )
        except TimeoutError:
            visit.note = Note(reason="time")
            return
        except LLMError as exc:
            if VISIT_SECONDS - (self.monotonic() - started) <= CLIENT_SLACK:
                visit.note = Note(reason="time")
            else:
                visit.note, visit.error = Note(reason="error"), type(exc).__name__
            return
        names = [p["name"] for p in world.places] + [str(a.get("name") or "") for a in world.animals.values()]
        note = clean_note(parse_object(raw, null_non_finite=True), record, muted, names, len(shown),
                          done=done_kinds(visit.steps))
        visit.note = note
        self._settle(world, visit, shown, why_not, now)

    @staticmethod
    def _settle(world: engine.World, visit: Visit, shown: list[str], why_not: str, now: float) -> None:
        """What her note changes in her record: her wishes (`shown`: as she read them), and the time of a line to tell."""
        note = visit.note
        # Her want for next time stays in her world as a wish (the oldest goes when 5 are kept); the wishes
        # that she did or let go leave the list.
        visit.next, visit.done = settle_wishes(world, shown, note.done, note.replaces, note.next, now)
        if note.next_reason:
            visit.next = f"dropped:{note.next_reason}"
        if visit.next == "replaced" or visit.done:
            trace("world", "wishes changed", next=trace_text(note.next), replaces=note.replaces, done=list(note.done),
                  before=trace_text(" | ".join(shown)), after=trace_text(" | ".join(world.wishes)))
        trace("world", "note", did=trace_text(note.did), felt=trace_text(note.felt), tell=trace_text(note.tell),
              next=trace_text(note.next), reason=note.reason, tell_reason=note.tell_reason,
              next_reason=note.next_reason, goal=trace_text(world.goal))
        if note.tell:
            if why_not:
                visit.wish = why_not
            else:
                # Marked before the one save: a failed save keeps no line, a failed thought never gives a second one.
                engine.note_told(world, now)
                visit.wish = "kept"
        elif note.tell_reason:
            visit.wish = f"dropped:{note.tell_reason}"

    async def _keep(self, visit: Visit, now: float) -> None:
        """Her note into `activities` and the line to tell into her open thoughts, after the save."""
        note = visit.note
        if note.did:
            try:
                await self._on_store(self.store.activities.add, WORLD_KIND, note.did, felt=note.felt,
                                     hours=KEEP_HOURS, now=now)
            except (sqlite3.Error, RuntimeError) as exc:
                log.warning("World note not kept error=%s", type(exc).__name__)
                visit.note = Note(reason="store")
        if visit.wish == "kept":
            try:
                saved = await self._on_store(notes.add, self.store, self._owner(), note.tell,
                                             motivation=TELL_MOTIVATION, hours=TELL_HOURS, now=now, source="world")
            except (sqlite3.Error, RuntimeError) as exc:
                log.warning("World line to tell not kept error=%s", type(exc).__name__)
                saved = 0
                visit.wish = "store"
            if not saved and visit.wish == "kept":
                visit.wish = "repeat"

    def _log(self, visit: Visit) -> None:
        note = visit.note
        note_word = "kept" if note.did else (f"dropped:{note.reason}" if note.reason else "none")
        if visit.end == "error" or visit.error:
            log.warning("World visit ended by a model error error=%s steps=%d", visit.error, len(visit.steps))
        elif visit.end == "time" or note.reason == "time":
            log.warning("World visit cut by its time limit after=%ds steps=%d", int(visit.seconds), len(visit.steps))
        log_event(
            log,
            "World visit steps=%d changed=%d refused=%d end=%s goal_changed=%s note=%s wish=%s next=%s done=%d"
            " same=%d saved=%s took=%ds",
            len(visit.steps), visit.changed, visit.refused, visit.end, visit.goal_changed, note_word, visit.wish,
            visit.next, visit.done, visit.same, visit.saved, int(visit.seconds),
        )


def _args_text(args: Any) -> str:
    try:
        return json.dumps(args if args is not None else {}, ensure_ascii=False)[:300]
    except (TypeError, ValueError):
        return "{}"


def _args_key(args: Any) -> str:
    """The args as one comparable text: the same keys and values give the same text in any order."""
    try:
        return json.dumps(args if args is not None else {}, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return repr(args)
