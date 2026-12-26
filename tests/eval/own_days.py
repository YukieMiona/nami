#!/usr/bin/env python3
"""Run whole synthetic days of her own time, and count what she did.

Her own time has four jobs: a visit to her world, a page of the hobby job, the evening diary, and her first message
to the owner. Each job has its own loop in `app/main.py`. This program runs these four loops, with their intervals,
gates and limits, on a simulated clock: 14 days take some seconds. Run it before and after a change of these jobs,
and compare the counts.

    python tests/eval/own_days.py --seed 1
    python tests/eval/own_days.py --seed 1 --json > before.json
    python tests/eval/own_days.py --seed 1 --set world_gap_minutes=45 --json > after.json
    python tests/eval/own_days.py --compare before.json after.json

- The clock: an event loop whose time goes to the next timer when nothing else can run (`SimLoop`). `time.time()` has
  the same clock. The code of the app decides each tick, so this file has no copy of a gate, a gap or a limit.
- The facts of each day come from `--seed`: when she wakes and sleeps, when the owner writes, and the notes that she
  can tell. The settings are the defaults, with the four switches on. `--set` changes a setting.
- The model is a fake with valid answers from the same seed. The web is always a fake. Bot, store and folders are
  temporary. So the same seed gives the same days.
- `--real` asks the model of the environment, as `nami_cli.py say --real` does. A call then takes its measured time.
  It prints the number of requests of the same days with the fake model, and stops at `--max-requests`.
- An activity is a thing that she did and that left a record: `world` (a saved visit), `read` (a kept page), `rest`,
  `diary` (a written entry), `owner` (a sent first message). A try that left no record is in the timeline, not in the
  counts. A day is her day: it starts at PLANNER_HOUR.
- Not in the run: replies (the owner lines and her answers are rows only), groups, follow-ups, memory, and the model
  calls of the planner (the day plans come from the seed).

It needs aiogram: run it in the test image (`tests/README.md`). The exit code is 1 when a job logged an error.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import random
import selectors
import statistics
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.eval.nami_cli import IN_IMAGE, TURN, CliError, _overrides

OWNER = 4242
BOT_ID = 999
START = "2026-03-02"
HOUR = 3600.0
#: The activities, in the order of the tables.
ACTIVITIES = ("world", "read", "rest", "diary", "owner")
#: The seconds of a diary call and of a first-message call of the fake model.
DIARY_SECONDS = 60.0
OWNER_SECONDS = 20.0
LAST_HOURS = 4


# ---------------------------------------------------------------- the simulated clock
class _SimSelector(selectors.DefaultSelector):
    """A selector that does not wait: it adds the time that the loop wants to wait to `now`."""

    now = 0.0

    def select(self, timeout: float | None = None) -> list[Any]:
        ready = super().select(0)
        if ready or (timeout is not None and timeout <= 0):
            return ready
        if timeout is None:
            raise RuntimeError("the simulation has no timer and no task that can run")
        self.now += max(timeout, 1e-6)
        return ready


class SimLoop(asyncio.SelectorEventLoop):
    """An event loop on a simulated clock. Work for a thread (`Store.run`, `asyncio.to_thread`) runs at once and takes
    no simulated time, so the order of the events is the same in each run."""

    def __init__(self, start: float) -> None:
        self._sim = _SimSelector()
        self._start = start
        super().__init__(self._sim)

    def time(self) -> float:
        return self._sim.now

    def wall(self) -> float:
        """The simulated Unix time."""
        return self._start + self._sim.now

    def run_in_executor(self, executor: Any, func: Callable[..., Any], *args: Any) -> asyncio.Future:
        done = self.create_future()
        try:
            done.set_result(func(*args))
        except Exception as exc:
            done.set_exception(exc)
        return done


# ---------------------------------------------------------------- the facts of the days
_OWNER_LINES = ("the train was late again", "lunch was noodles", "this bug makes no sense", "the rain stopped",
                "my keyboard has a loud space key", "the meeting moved to Friday", "I found my old camera")
_HER_LINES = ("ha, of course it was", "that sounds good", "hm, show me later", "finally", "I like that")
_THINGS = ("camera", "bicycle", "teapot", "keyboard", "umbrella", "backpack", "lamp", "guitar", "blanket", "notebook")
_PLACES = ("station", "library", "harbour", "bakery", "museum", "garden", "bridge", "market", "cinema", "park")
_DOINGS = ("repair", "photograph", "paint", "borrow", "clean", "sell", "find", "carry", "draw", "replace")


def _topic(rng: random.Random) -> str:
    return f"{rng.choice(_DOINGS)} the {rng.choice(_THINGS)} near the {rng.choice(_PLACES)}"


def make_facts(seed: int, days: int, first: float) -> list[dict[str, Any]]:
    """The facts of `days` days from `seed`. `first` is the midnight before the first of her days (Unix time).

    Times are Unix times. She sleeps from `sleep` to `wake` of the next day, on the half-hour grid of her plan. One
    day of three is a late night. On one day of five the owner does not write."""
    found = []
    for number in range(days):
        rng = random.Random(f"{seed}:facts:{number}")
        midnight = first + number * 24 * HOUR
        late = rng.random() < 1 / 3
        wake = midnight + rng.choice((8.0, 8.5, 9.0, 9.5, 10.0)) * HOUR
        sleep = midnight + rng.choice((25.0, 25.5, 26.0, 26.5) if late else (23.0, 23.5, 24.0, 24.5)) * HOUR
        owner = []
        if rng.random() >= 0.2:
            for _ in range(rng.randint(1, 3)):
                at = rng.uniform(wake, sleep - HOUR)
                for _ in range(rng.randint(1, 5)):
                    owner.append([at, rng.choice(_OWNER_LINES), rng.choice(_HER_LINES)])
                    at += rng.uniform(60, 300)
        notes = [[rng.uniform(wake, sleep - HOUR), f"ask how they want to {_topic(rng)}"] for _ in range(rng.randint(0, 2))]
        found.append({"wake": wake, "sleep": sleep, "late": late, "owner": sorted(owner), "notes": sorted(notes)})
    return found


def _plan_day(store: Any, day: dict[str, Any], seed: int, when: datetime) -> None:
    """The day plan, the week plan and the mood of the day `when`, as the planner keeps them: it then asks no model."""
    from app.planner import expand_blocks_to_slots

    wake, sleep = (f"{datetime.fromtimestamp(day[key], when.tzinfo):%H:%M}" for key in ("wake", "sleep"))
    if sleep > wake:
        blocks = [["00:00", wake, "Asleep"], [wake, sleep, "Awake"], [sleep, "24:00", "Asleep"]]
    else:  # she sleeps after midnight
        blocks = [["00:00", sleep, "Awake"], [sleep, wake, "Asleep"], [wake, "24:00", "Awake"]]
    key = f"{when:%Y-%m-%d}"
    store.plans.put("day", key, status="done", payload=json.dumps({"slots": expand_blocks_to_slots(blocks)}))
    level = random.Random(f"{seed}:mood:{key}").uniform(-0.3, 0.6)
    store.moods.put(key, status="done", curve=json.dumps([round(level, 2)] * 48))
    for ahead in (0, 7):
        year, week, _ = (when + timedelta(days=ahead)).isocalendar()
        store.plans.put("week", f"{year}-W{week:02d}", status="done", payload="{}")


# ---------------------------------------------------------------- the model and the web
class _Model:
    """What the fake and the real model share: the list of the calls, the limit, and the methods that the jobs call."""

    def __init__(self, loop: SimLoop, limit: int, stop: Callable[[], None]) -> None:
        self.loop, self.limit, self._stop = loop, limit, stop
        #: (Unix time, kind) of each request.
        self.calls: list[tuple[float, str]] = []
        self.problems: list[str] = []

    def made(self, kind: str) -> int:
        return sum(1 for _, one in self.calls if one == kind)

    def _allow(self) -> None:
        from app.llm_types import LLMError

        if self.limit and len(self.calls) >= self.limit:
            self._stop()
            raise LLMError("the run is at --max-requests")


class FakeModel(_Model):
    """Valid answers for each kind of call. Each kind has its own random source, so a change of one job does not
    change the answers of another job."""

    def __init__(self, loop: SimLoop, store: Any, settings: Any, options: Options, stop: Callable[[], None]) -> None:
        super().__init__(loop, options.max_requests, stop)
        self.store, self.settings, self.options = store, settings, options
        self._rng = {kind: random.Random(f"{options.seed}:{kind}") for kind in ("world", "hobby", "diary", "owner")}
        self._round = self._rounds = 0
        self._call_seconds = self._note_seconds = 0.0

    async def _takes(self, kind: str, seconds: float) -> None:
        from app.llm import _CHAT_ID

        self._allow()
        self.calls.append((self.loop.wall(), kind))
        # As the recorder of `LLMClient`: a gate counts these rows.
        self.store.llm.record_call(kind=kind, model="fake", input_tokens=0, output_tokens=0,
                                   duration_ms=int(seconds * 1000), chat_id=_CHAT_ID.get())
        await asyncio.sleep(seconds)

    async def chat_with_tools(self, messages: list[dict[str, Any]], tools: Any, *, kind: str = "", **_: Any) -> Any:
        from app.llm_types import ToolCall

        rng = self._rng["world"]
        if len(messages) == 2:  # the first call of a visit
            self._round = 0
            self._rounds = min(rng.randint(*self.options.rounds), self.settings.world_steps_per_visit)
            seconds = rng.uniform(*self.options.visit_minutes) * 60
            self._call_seconds = seconds * 0.7 / (self._rounds + 1)
            self._note_seconds = seconds * 0.3
        await self._takes(kind, self._call_seconds)
        if self._round >= self._rounds:
            return "", []
        self._round += 1
        steps = sum(1 for one in messages if one.get("role") == "tool")
        spare = self.settings.world_steps_per_visit - steps - (self._rounds - self._round) - 1
        count = 1 + rng.randint(0, min(2, max(0, spare)))
        return "", [ToolCall(id=f"call_{steps + n}", name=tools[0]["function"]["name"], arguments=self._action(rng))
                    for n in range(count)]

    @staticmethod
    def _action(rng: random.Random) -> dict[str, Any]:
        way = rng.choice(("north", "east", "south", "west"))
        return rng.choice((
            {"action": "look", "args": {}},
            {"action": "look", "args": {"far": way}},
            {"action": "move", "args": {"dir": way, "steps": rng.randint(1, 8)}},
            {"action": "move", "args": {"to": rng.choice(("home", "tree", "water"))}},
            {"action": "dig", "args": {"what": rng.choice(("log", "sand", "dirt"))}},
            {"action": "set_goal", "args": {"wish": f"look at the {rng.choice(_PLACES)} side in the {way}"}},
        ))

    async def chat(self, messages: list[dict[str, Any]], *, kind: str = "", **_: Any) -> str:
        rng = self._rng["world"]
        await self._takes(kind, self._note_seconds)
        return json.dumps({
            "did": rng.choice(("I walked around for a while.", "I looked around and came back.", "I went a little further.")),
            "felt": rng.choice(("It was quiet.", "I liked the air.", "It was slow, and that was good.")),
            "tell": f"I had an idea in my world: {_topic(rng)}" if rng.random() < 0.2 else "",
            "next": "", "next_replaces": 0, "done_wishes": [],
        })

    async def complete(self, system: Any, user: str, *, kind: str = "", **_: Any) -> str:
        if kind == "hobby":
            rng = self._rng["hobby"]
            await self._takes(kind, self.options.page_minutes * 60)
            if rng.random() < 0.1:
                return '{"observed": "", "felt": "", "date": ""}'
            return json.dumps({"observed": f"The page tells how people {_topic(rng)}.", "felt": "I want to see it.", "date": ""})
        if kind == "diary":
            rng = self._rng["diary"]
            await self._takes(kind, DIARY_SECONDS)
            if rng.random() < 0.1:
                return '{"what": "", "moved": 1, "text": ""}'
            return json.dumps({"what": "a calm day", "moved": 9, "text": f"A calm day. Tomorrow I want to {_topic(rng)}."})
        if kind == self.settings.proactive_kind:
            rng = self._rng["owner"]
            await self._takes(kind, OWNER_SECONDS)
            if rng.random() < 0.5:
                return rng.choice(("[[pass]]", "[[pass]] [[wake 3h]]"))
            return f"I still think we can {_topic(rng)}, and then {_topic(rng)}"
        self.problems.append(f"the fake model has no answer for kind={kind or '-'}")
        from app.llm_types import LLMError

        raise LLMError("no fake answer")


class RealModel(_Model):
    """The model client of production in a thread with a real event loop. The simulated clock stands still during a
    call, and then goes on by the measured time of the call."""

    def __init__(self, loop: SimLoop, store: Any, settings: Any, options: Options, stop: Callable[[], None]) -> None:
        from app.main import build_llm

        super().__init__(loop, options.max_requests, stop)
        self._client = build_llm(settings)

        def record(row: dict[str, Any]) -> None:
            # Each HTTP attempt has a row, also a retry.
            self.calls.append((self.loop.wall(), str(row.get("kind") or "")))
            store.llm.record_call(**row)

        self._client.set_recorder(record)
        self._real = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._real.run_forever, daemon=True)
        self._thread.start()

    async def _ask(self, method: str, *args: Any, **kwargs: Any) -> Any:
        self._allow()
        began = time.monotonic()
        try:
            return asyncio.run_coroutine_threadsafe(getattr(self._client, method)(*args, **kwargs), self._real).result()
        finally:
            await asyncio.sleep(time.monotonic() - began)

    async def chat_with_tools(self, *args: Any, **kwargs: Any) -> Any:
        return await self._ask("chat_with_tools", *args, **kwargs)

    async def chat(self, *args: Any, **kwargs: Any) -> str:
        return await self._ask("chat", *args, **kwargs)

    async def complete(self, *args: Any, **kwargs: Any) -> str:
        return await self._ask("complete", *args, **kwargs)

    def close(self) -> None:
        asyncio.run_coroutine_threadsafe(self._client.aclose(), self._real).result()
        self._real.call_soon_threadsafe(self._real.stop)
        self._thread.join()
        self._real.close()


def _web(seed: int) -> tuple[Any, Any]:
    """The search and the page reader of the hobby job, with no network. One search of ten finds nothing."""
    rng = random.Random(f"{seed}:web")

    async def search_items(_base: str, query: str, **_: Any) -> list[dict[str, str]]:
        if rng.random() < 0.1:
            return []
        host = "www.hltv.org" if "hltv.org" in query else "www.example.org"
        return [{"title": f"A page about {query}", "content": "", "url": f"https://{host}/news/{rng.randrange(10**9)}/page"}
                for _ in range(3)]

    async def page_text(_url: str) -> str:
        parts = [f"In this article we tell how some people {_topic(rng)} on a quiet morning." for _ in range(6)]
        return " ".join(parts)

    return search_items, page_text


# ---------------------------------------------------------------- the run
@dataclasses.dataclass(frozen=True)
class Options:
    seed: int = 1
    days: int = 14
    start: str = START
    visit_minutes: tuple[float, float] = (1.0, 4.0)
    page_minutes: float = 1.0
    #: The replies with an action in one visit of the fake model, from and to.
    rounds: tuple[int, int] = (3, 8)
    sets: tuple[str, ...] = ()
    real: bool = False
    max_requests: int = 0


class _Errors(logging.Handler):
    """The WARN count, and each ERROR line: a loop of the bot logs the error of a tick and goes on."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.warnings: Counter = Counter()
        self.errors: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        # Without the turn ID: it is random, and the same seed must give the same output.
        if record.levelno >= logging.ERROR:
            self.errors.append(TURN.sub("", record.getMessage()))
        else:
            self.warnings[TURN.sub("", str(record.msg))] += 1


class _Watch:
    """The four workers of production with a record of each tick: an event when she did or tried a thing, else a count
    of the word that `tick` gave (the gate)."""

    def __init__(self, loop: SimLoop, model: _Model, store: Any, sent: list[str]) -> None:
        self.loop, self.model, self.store, self.sent = loop, model, store, sent
        self.events: list[dict[str, Any]] = []
        #: (Unix time, job, gate) of each tick that did nothing.
        self.stops: list[tuple[float, str, str]] = []

    def add(self, kind: str, start: float, what: str, *, did: bool = False) -> None:
        self.events.append({"kind": kind, "start": start, "end": self.loop.wall(), "did": did, "what": what})

    def world(self, worker: Any) -> Any:
        tick, visit = worker.tick, worker.visit

        async def watched_visit(now: float) -> Any:
            start = self.loop.wall()
            done = await visit(now)
            note = "kept" if done.note.did else (done.note.reason or "none")
            self.add("world", start, f"{len(done.steps)} actions, end={done.end}, note={note}", did=done.saved)
            return done

        async def watched_tick() -> str:
            start, before = self.loop.wall(), len(self.events)
            word = await tick()
            if not any(one["kind"] == "world" for one in self.events[before:]):
                self.stops.append((start, "world", word))
            return word

        worker.visit, worker.tick = watched_visit, watched_tick
        return worker

    def hobby(self, worker: Any) -> Any:
        tick = worker.tick

        async def watched() -> str:
            start, before = self.loop.wall(), self.model.made("hobby")
            word = await tick()
            if word == "rest":
                self.add("rest", start, "", did=True)
            elif word == "saved":
                rows = self.store.activities.since(int(start))
                self.add("read", start, next((f"{r['kind']} {r['source_url']}" for r in rows if r["source_url"]), ""), did=True)
            elif self.model.made("hobby") > before:
                self.add("read", start, word)
            else:
                self.stops.append((start, "read", word))
            return word

        worker.tick = watched
        return worker

    def diary(self, worker: Any) -> Any:
        tick = worker.tick

        async def watched() -> str:
            start, before = self.loop.wall(), self.model.made("diary")
            word = await tick()
            if self.model.made("diary") > before:
                self.add("diary", start, word, did=word == "written")
            else:
                self.stops.append((start, "diary", word))
            return word

        worker.tick = watched
        return worker

    def owner(self, worker: Any, gates: list[str]) -> Any:
        tick, note = worker.tick, worker._note
        kind = worker.settings.proactive_kind
        outcomes: list[str] = []

        def watched_note(chat_id: int, outcome: str, now: float) -> None:
            outcomes.append(outcome)
            note(chat_id, outcome, now)

        async def watched() -> int:
            gates.clear()
            outcomes.clear()
            start, before, sent = self.loop.wall(), self.model.made(kind), len(self.sent)
            count = await tick()
            if self.model.made(kind) > before:
                did = len(self.sent) > sent
                self.add("owner", start, " ".join(self.sent[sent:]) if did else " ".join([*outcomes, *gates]), did=did)
            else:
                self.stops += [(start, "owner", gate) for gate in gates]
            return count

        worker._note, worker.tick = watched_note, watched
        return worker


@contextlib.contextmanager
def _environment(folder: str, real: bool) -> Iterator[None]:
    """The variables of the run. The fake run has none of the shell, so the settings are the defaults. DATA_DIR is the
    temporary folder: no override file and no key file of a deploy is read."""
    keep = dict(os.environ) if real else {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR", "TZ")}
    with patch.dict(os.environ, {**keep, "DATA_DIR": folder}, clear=True):
        yield


def _settings(folder: str, options: Options) -> Any:
    from app.config import Settings

    base = Settings.load()
    changes: dict[str, Any] = {
        "data_dir": folder, "world_dir": f"{folder}/world", "diary_dir": f"{folder}/diary", "room_dir": f"{folder}/room",
        "world_enabled": True, "hobby_enabled": True, "diary_enabled": True, "proactive_enabled": True,
        "proactive_owner_dm": True, "owner_ids": frozenset({OWNER}), "allowed_chat_ids": frozenset(),
        "proactive_chat_ids": frozenset(), "allow_any_chat": False, "searxng_base_url": "http://search.invalid",
        # No other service: the model is the only one that a run can ask.
        "jev_api_key": "", "search_backup_enabled": False, "tools_enabled": False,
    }
    changes.update(_overrides(base, list(options.sets)))
    settings = dataclasses.replace(base, **changes)
    if options.real and not (settings.llm_base_url and settings.llm_api_key):
        raise CliError("--real needs the model settings in the environment (LLM_BASE_URL, LLM_API_KEY, LLM_MODEL)",
                       "see `say --real` in AGENTS.md, \"See what she does, with no suite run\"")
    return settings


async def _owner_writes(store: Any, facts: list[dict[str, Any]], loop: SimLoop, watch: _Watch) -> None:
    """The lines of the owner, her answers (rows only) and her new notes, each at its time."""
    from app import notes

    todo = [(at, "chat", (text, answer)) for day in facts for at, text, answer in day["owner"]]
    todo += [(at, "note", (text, "")) for day in facts for at, text in day["notes"]]
    for at, kind, (text, answer) in sorted(todo):
        await asyncio.sleep(max(0.0, at - loop.wall()))
        start = loop.wall()
        if kind == "note":
            kept = notes.add(store, OWNER, text, motivation=3, now=start, source="own_days")
            watch.add("note", start, text if kept else "not kept: a repeat or a full list")
            continue
        store.messages._add(OWNER, OWNER, "Mio", text)
        await asyncio.sleep(20)
        store.messages.add_her(OWNER, BOT_ID, "Nami", answer)
        watch.add("chat", start, "the owner wrote, and she answered")


async def _run(options: Options, settings: Any, facts: list[dict[str, Any]], loop: SimLoop, store: Any) -> dict[str, Any]:
    """The loops of `app/main.py` with the workers that `main` makes, until the end of the last day."""
    from app import hobby, main, proactive
    from app.config import local_zone
    from app.diary_evening import DiaryEvening
    from app.handlers.core import AppContext
    from app.planner import PlannerWorker
    from app.world_time import WorldWorker

    begin = loop.wall()
    first_day = datetime.fromtimestamp(begin, local_zone(settings))
    stop = asyncio.Event()
    sent: list[str] = []
    gates: list[str] = []
    model = (RealModel if options.real else FakeModel)(loop, store, settings, options, stop.set)
    ctx = AppContext(settings=settings, store=store, llm=model, memory=None, bot_name="Nami", bot_id=BOT_ID)
    watch = _Watch(loop, model, store, sent)
    trace_change = proactive.trace_change

    def gate_stopped(topic: str, what: str, key: Any, state: str, **values: Any) -> None:
        gates.append(state)
        trace_change(topic, what, key, state, **values)

    async def send_message(_chat: int, text: str, **_: Any) -> Any:
        sent.append(text)
        return SimpleNamespace(message_id=9000 + len(sent))

    async def send_chat_action(_chat: int, _action: str) -> bool:
        return True

    planner = PlannerWorker(store=store, llm=model, tz=local_zone(settings), hour=settings.planner_hour)
    planner_tick = planner.tick
    planned: set[int] = set()

    async def plan_then_tick() -> None:
        """The plan of a day comes at the first tick of that day, as in production, and not before: her hours after
        midnight are in the plan of the day before."""
        number = int((loop.wall() - begin) // (24 * HOUR))
        if number not in planned:
            planned.add(number)
            # The last tick can be at the start of the day after the run.
            _plan_day(store, facts[min(number, len(facts) - 1)], options.seed, first_day + timedelta(days=number))
        # The one read of the clock that `time.time` does not reach.
        await planner_tick(datetime.fromtimestamp(loop.wall(), UTC))

    planner.tick = plan_then_tick
    evening = watch.diary(DiaryEvening(store, model, ctx, bot_id=BOT_ID, clock=loop.wall))
    pages = watch.hobby(hobby.HobbyWorker(store, model, settings, ctx=ctx, clock=loop.wall,
                                          rng=random.Random(f"{options.seed}:choice")))
    visits = watch.world(WorldWorker(store, model, settings, ctx=ctx, clock=loop.wall, monotonic=loop.time,
                                     rng=random.Random(f"{options.seed}:gap")))
    first = watch.owner(proactive.ProactiveWorker(
        store=store, llm=model, settings=settings, ctx=ctx,
        bot=SimpleNamespace(send_message=send_message, send_chat_action=send_chat_action),
    ), gates)
    search_items, page_text = _web(options.seed)
    with (
        patch.object(hobby, "search_items", search_items), patch.object(hobby, "page_text", page_text),
        patch.object(proactive, "trace_change", gate_stopped),
        patch.object(proactive, "random", random.Random(f"{options.seed}:wait")),
    ):
        jobs = [asyncio.create_task(job) for job in (
            # The order of `main`.
            main._planner_loop(planner, stop, settings.planner_tick_seconds, evening),
            main._hobby_loop(pages, stop),
            main._world_loop(visits, stop),
            main._proactive_loop(first, stop, settings.proactive_tick_seconds),
        )]
        owner = asyncio.create_task(_owner_writes(store, facts, loop, watch))
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=len(facts) * 24 * HOUR)
        ended = loop.wall()
        stop.set()
        owner.cancel()
        done = await asyncio.gather(*jobs, owner, return_exceptions=True)
    if options.real:
        model.close()
    problems = [*model.problems, *(f"a loop ended: {type(one).__name__}" for one in done if isinstance(one, Exception))]
    return {"events": watch.events, "stops": watch.stops, "calls": model.calls, "problems": problems,
            "complete": int((ended - begin) // (24 * HOUR)),
            "ledger": {row["kind"]: row["calls"] for row in store.llm.usage_by_kind_since(0)}}


def simulate(options: Options) -> dict[str, Any]:
    """The days of `options`, as plain data: `days` (the facts, the events, the gates and the calls of each day),
    `counts`, `problems`, and `ledger` (the rows of `llm_calls` by kind)."""
    try:
        from app import her_record
        from app.config import local_zone
        from app.db import Store
        from app.main import build_llm  # noqa: F401 - the import shows that aiogram is there
    except ImportError as exc:
        raise CliError(f"own_days cannot import the bot: {type(exc).__name__}: {exc.name}", IN_IMAGE) from None

    grab = _Errors()
    root = logging.getLogger()
    with tempfile.TemporaryDirectory(prefix="nami-own-days-") as folder, _environment(folder, options.real):
        settings = _settings(folder, options)
        first = datetime.fromisoformat(options.start).replace(tzinfo=local_zone(settings))
        facts = make_facts(options.seed, options.days, first.timestamp())
        loop = SimLoop(first.timestamp() + settings.planner_hour * HOUR)
        her_record.clear_summary()
        root.addHandler(grab)
        try:
            with patch("time.time", loop.wall), asyncio.Runner(loop_factory=lambda: loop) as runner:
                store = Store(":memory:")
                try:
                    # One old talk: with no line of a person she never writes first.
                    store.messages._add(OWNER, OWNER, "Mio", "good night", ts=int(loop.wall() - 6 * HOUR))
                    ran = runner.run(_run(options, settings, facts, loop, store))
                finally:
                    store.close()
        finally:
            root.removeHandler(grab)
            her_record.clear_summary()
        days = _by_day(facts, ran, settings)
    return {
        "options": {**dataclasses.asdict(options), "sets": list(options.sets)}, "days": days, "counts": counts(days),
        "problems": [*ran["problems"], *grab.errors], "warnings": dict(grab.warnings), "ledger": ran["ledger"],
    }


def _by_day(facts: list[dict[str, Any]], ran: dict[str, Any], settings: Any) -> list[dict[str, Any]]:
    """Each complete day with its facts, events (in the order of their start), gates and calls."""
    from app.config import local_zone
    from app.planner import her_day

    def clock(at: float) -> str:
        return f"{datetime.fromtimestamp(at, local_zone(settings)):%H:%M}"

    days = [{"day": her_day(day["wake"], settings)[0], "awake": f"{clock(day['wake'])}-{clock(day['sleep'])}",
             "wake": day["wake"], "sleep": day["sleep"], "late": day["late"], "events": [], "stopped": {}, "calls": {}}
            for day in facts[:ran["complete"]]]
    by_key = {day["day"]: day for day in days}
    for event in sorted(ran["events"], key=lambda one: (one["start"], one["end"])):
        if day := by_key.get(her_day(event["start"], settings)[0]):
            day["events"].append({"clock": clock(event["start"]), **event})
    for at, job, gate in ran["stops"]:
        if day := by_key.get(her_day(at, settings)[0]):
            words = day["stopped"].setdefault(job, {})
            words[gate] = words.get(gate, 0) + 1
    for at, kind in ran["calls"]:
        if day := by_key.get(her_day(at, settings)[0]):
            day["calls"][kind] = day["calls"].get(kind, 0) + 1
    return days


# ---------------------------------------------------------------- the counts
def _overlap(first: dict[str, Any], second: dict[str, Any]) -> bool:
    """Whether two activities are at the same time. `first` starts first. A rest has no length: it is one moment."""
    return second["start"] == first["start"] or second["start"] < first["end"]


def _longest(flags: list[bool]) -> int:
    best = run = 0
    for flag in flags:
        run = run + 1 if flag else 0
        best = max(best, run)
    return best


def _spread(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    return {"median": round(statistics.median(values), 1), "min": round(min(values), 1), "max": round(max(values), 1)}


def counts(days: list[dict[str, Any]]) -> dict[str, Any]:
    """The counts over all days, from the events and the calls of `days` only."""
    did = [[one for one in day["events"] if one["did"]] for day in days]
    flat = [one for events in did for one in events]
    pairs: Counter = Counter()
    for n, one in enumerate(flat):
        for two in flat[n + 1:]:
            if not _overlap(one, two):
                break  # `flat` is in the order of the starts, so no later one overlaps
            pairs["+".join(sorted((one["kind"], two["kind"]), key=ACTIVITIES.index))] += 1
    calls = [sum(day["calls"].values()) for day in days]
    kinds = sorted({kind for day in days for kind in day["calls"]})
    share = Counter(one["kind"] for one in flat).most_common(1)
    longest: tuple[int, str] = (0, "")
    run = 0
    for n, one in enumerate(flat):
        run = run + 1 if n and flat[n - 1]["kind"] == one["kind"] else 1
        longest = max(longest, (run, one["kind"]), key=lambda pair: pair[0])
    late, last, before_sleep, to_sleep = 0, [], [], []
    asleep = Counter(one["kind"] for day, events in zip(days, did, strict=True) for one in events
                     if not day["wake"] <= one["start"] < day["sleep"])
    after: Counter = Counter()
    evenings = 0
    for day, events in zip(days, did, strict=True):
        since = day["sleep"] - LAST_HOURS * HOUR
        late += any(one["kind"] in ("world", "read") and since <= one["start"] < day["sleep"] for one in events)
        if visits := [one["start"] for one in events if one["kind"] == "world"]:
            last.append((visits[-1] - day["wake"]) / HOUR)
            before_sleep.append((day["sleep"] - visits[-1]) / HOUR)
        if entry := next((one for one in events if one["kind"] == "diary"), None):
            to_sleep.append((day["sleep"] - entry["end"]) / HOUR)
            later = [one["kind"] for one in day["events"]
                     if (one["did"] or one["kind"] == "chat") and entry["end"] <= one["start"] < day["sleep"]]
            after.update(later)
            evenings += bool(later)
    total = max(1, len(days))
    return {
        "days": len(days),
        "activities": {kind: sum(1 for one in flat if one["kind"] == kind) for kind in ACTIVITIES},
        "overlaps": {"total": sum(pairs.values()), **dict(sorted(pairs.items()))},
        "while_she_sleeps": {kind: asleep[kind] for kind in ACTIVITIES},
        "calls_a_day": {"mean": round(sum(calls) / total, 1), "max": max(calls, default=0)},
        "calls_a_day_by_kind": {
            kind: {"mean": round(sum(day["calls"].get(kind, 0) for day in days) / total, 1),
                   "max": max(day["calls"].get(kind, 0) for day in days)} for kind in kinds},
        "days_with_a_visit_or_page_in_the_last_4_h_awake": late,
        "most_frequent": {"activity": share[0][0], "percent": round(100 * share[0][1] / len(flat))} if share else None,
        "longest_run": {"activity": longest[1], "length": longest[0]},
        "days_in_a_row": {
            f"no_{kind}": _longest([not any(one["kind"] == kind for one in events) for events in did])
            for kind in ("read", "diary")},
        "last_visit_hours_after_she_wakes": _spread(last),
        "last_visit_hours_before_she_sleeps": _spread(before_sleep),
        "diary_hours_before_she_sleeps": _spread(to_sleep),
        "after_the_diary_entry": {"evenings_with_more": evenings, **dict(sorted(after.items()))},
    }


# ---------------------------------------------------------------- the output
def _lines(value: Any, name: str = "") -> dict[str, str]:
    """`counts` as flat lines: {"overlaps.total": "3", ...}."""
    if isinstance(value, dict):
        out: dict[str, str] = {}
        for key, item in value.items():
            out |= _lines(item, f"{name}.{key}" if name else str(key))
        return out
    return {name: "-" if value is None else str(value)}


def timeline(result: dict[str, Any]) -> list[str]:
    """One line for each event of each day, then the gates and the calls of the day."""
    out = []
    for day in result["days"]:
        out.append(f"== {day['day']}  awake {day['awake']}{' (a late night)' if day['late'] else ''}")
        out += [_event_line(one) for one in day["events"]]
        for job, words in sorted(day["stopped"].items()):
            shown = " ".join(f"{word}={n}" for word, n in sorted(words.items(), key=lambda pair: (-pair[1], pair[0])))
            out.append(f"   no {job}, ticks by reason: {shown}")
        calls = " ".join(f"{kind}={n}" for kind, n in sorted(day["calls"].items()))
        out.append(f"   model calls: {sum(day['calls'].values())} ({calls})")
    return out


def _event_line(one: dict[str, Any]) -> str:
    """A try that left no record has its kind in brackets."""
    seconds = one["end"] - one["start"]
    took = f"{seconds / 60:.1f} min" if seconds >= 1 else ""
    kind = one["kind"] if one["did"] or one["kind"] in ("chat", "note") else f"({one['kind']})"
    return f"{one['clock']}  {kind:<8}{took:>8}  {one['what']}".rstrip()


def show(result: dict[str, Any]) -> str:
    out = [*timeline(result), "", "== the counts"]
    out += [f"{name:<58}{value}" for name, value in _lines(result["counts"]).items()]
    out += [f"log line WARN x{n}: {text}" for text, n in result["warnings"].items()]
    out += [f"problem: {text}" for text in result["problems"]]
    return "\n".join(out)


def compare(before: dict[str, Any], after: dict[str, Any], names: tuple[str, str] = ("before", "after")) -> str:
    """The counts of two runs next to each other. `*` marks a line that differs."""
    one, two = _lines(before["counts"]), _lines(after["counts"])
    out = [f"  {'':<56}{names[0]:>14}{names[1]:>14}"]
    out += [f"{'*' if one.get(name) != two.get(name) else ' '} {name:<56}{one.get(name, '-'):>14}{two.get(name, '-'):>14}"
            for name in [*one, *(name for name in two if name not in one)]]
    changed = [key for key in before["options"] if before["options"][key] != after["options"].get(key)]
    out += [f"option {key}: {before['options'][key]} -> {after['options'].get(key)}" for key in changed]
    return "\n".join(out)


def _range(kind: type) -> Callable[[str], tuple[Any, Any]]:
    def read(raw: str) -> tuple[Any, Any]:
        low, _, high = raw.partition("-")
        pair = (kind(low), kind(high or low))
        if not 0 < pair[0] <= pair[1]:
            raise argparse.ArgumentTypeError(f"{raw!r} is not LOW-HIGH")
        return pair

    return read


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="own_days.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--days", type=int, default=Options.days)
    parser.add_argument("--seed", type=int, default=Options.seed)
    parser.add_argument("--start", default=START, help=f"the first day, YYYY-MM-DD (default {START})")
    parser.add_argument("--visit-minutes", type=_range(float), default=Options.visit_minutes, metavar="LOW-HIGH",
                        help="the length of a visit with the fake model (default 1-4)")
    parser.add_argument("--page-minutes", type=float, default=Options.page_minutes, help="the length of a page (default 1)")
    parser.add_argument("--rounds", type=_range(int), default=Options.rounds, metavar="LOW-HIGH",
                        help="the replies with an action in a visit of the fake model (default 3-8; 12-12 gives the most calls)")
    parser.add_argument("--set", action="append", default=[], dest="sets", metavar="NAME=VALUE",
                        help="a settings field of app/config.py for the run")
    parser.add_argument("--real", action="store_true", help="ask the model of the environment (it costs requests)")
    parser.add_argument("--max-requests", type=int, default=0, help="stop at this many requests (default 300 with --real)")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    parser.add_argument("--compare", nargs=2, metavar=("A.json", "B.json"), help="print the counts of two results")
    return parser


def _read(path: str) -> dict[str, Any]:
    try:
        found = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(found, dict) and isinstance(found.get("counts"), dict) and isinstance(found.get("options"), dict):
            return found
    except (OSError, ValueError) as exc:
        raise CliError(f"cannot read {path}: {type(exc).__name__}", "give a file from `own_days.py --json`") from None
    raise CliError(f"{path} has no counts", "give a file from `own_days.py --json`")


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.compare:
            one, two = args.compare
            print(compare(_read(one), _read(two), (Path(one).stem[:13], Path(two).stem[:13])))
            return 0
        if args.days < 1:
            raise CliError("--days is less than 1", "give 1 or more days")
        try:
            date.fromisoformat(args.start)
        except ValueError:
            raise CliError(f"--start {args.start!r} is not YYYY-MM-DD", f"give for example --start {START}") from None
        options = Options(
            seed=args.seed, days=args.days, start=args.start, visit_minutes=args.visit_minutes,
            page_minutes=args.page_minutes, rounds=args.rounds, sets=tuple(args.sets), real=args.real,
            max_requests=args.max_requests or (300 if args.real else 0),
        )
        if options.real:
            fake = simulate(dataclasses.replace(options, real=False, max_requests=0))
            print(f"The same days with the fake model make {sum(fake['ledger'].values())} requests. "
                  f"This run stops at {options.max_requests}.", file=sys.stderr, flush=True)
        result = simulate(options)
    except CliError as exc:
        print(json.dumps({"error": str(exc), "next": exc.next_step}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False) if args.json else show(result))
    if len(result["days"]) < options.days:
        print(f"The run stopped after {len(result['days'])} complete days of {options.days}.", file=sys.stderr)
    return 1 if result["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
