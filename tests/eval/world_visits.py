#!/usr/bin/env python3
"""Watch her visits to her world of blocks, with the real model.

This program is for the lead before a deploy, not a test. It makes a new world
in a folder of its own, runs N visits through the production code
(`app.world_time.WorldWorker.visit`, the same code as the background job) with
the model settings from the environment, and moves a simulated clock between
the visits so that her plants grow. For each visit it prints each action with
its result, her goal, her note and the line that she wants to tell. At the end
it writes `map.png` and `view.png` to `--out`.

- The gates of the job (her sleep, the gap, the daily cap) are not used: each
  visit runs at its time on the simulated clock.
- The store is in memory. The owner is a synthetic ID (`OWNER`), so a line to
  tell goes to an open thought in that store and nowhere else. No chat text is
  used, and nothing is sent to Telegram.
- It costs model calls: with the defaults at most 9 for each visit.

Run it in the test image, with the model settings of a deploy in the environment:

    python tests/eval/world_visits.py --visits 6 --gap-minutes 45 --out /tmp/world-eval

With `--world <file>`, the run copies the record and terrain or a legacy `world.json` to a temporary folder.
It leaves the input unchanged. At the end it prints counts: build actions, set_goal with a goal, goal changes, steps for
each visit and the end reasons, and the notes kept, dropped, and that name one of the synthetic pages.

With `--day` the store gets a synthetic day before the first visit: 2 pages that the hobby
job read (DAY_PAGES) and a mood curve. Her own view
gives the kind and the age of each page (not its text) and her mood to the visit prompt and to the note.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import os
import sys
import tempfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import world as engine
from app.config import Settings, local_zone
from app.db import Store
from app.world.state import RECORD_FILE, TERRAIN_FILE, snapshot
from app.world_time import Visit, WorldWorker

OWNER = 4242
# The synthetic day of `--day`: (kind, what the page said, how it felt, the site, hours before the first visit),
# and the words that show that a note names that page (zh, zh-tw, ja and en).
DAY_PAGES = (
    ("tech_news", "A new graphics card, the Nova 780, costs 2999 yuan in the shops this week.", "I want one.",
     "https://example.org/card", 2.0, ("显卡", "顯卡", "グラフィック", "graphics card", "780")),
    ("anime", "A review of a fantasy anime: episode 6 on Friday is the best one so far.", "I look forward to it.",
     "https://example.org/anime", 1.0, ("动画", "動畫", "番", "アニメ", "anime", "episode")),
)
# The mood curve of `--day` (48 slots of 30 minutes): good in the day, lower at night.
DAY_MOOD = [0.0] * 16 + [0.3] * 24 + [0.1] * 8


def _start(text: str, tz: timezone) -> float:
    """`YYYY-MM-DD HH:MM` on her clock, or 10:00 today on her clock."""
    if text:
        return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=tz).timestamp()
    return datetime.now(tz).replace(hour=10, minute=0, second=0, microsecond=0).timestamp()


def report(visit: Visit, number: int, tz: timezone) -> str:
    """The text of one visit: each action with its result, her goal, her note and her wish."""
    when = datetime.fromtimestamp(visit.started, tz)
    lines = [f"=== Visit {number} at {when:%Y-%m-%d %H:%M} (end={visit.end}, {visit.seconds:.0f} s) ==="]
    for index, step in enumerate(visit.steps, 1):
        # The whole result: the lead reads what she saw.
        result = "\n      ".join(step.result.splitlines())
        lines.append(f"  {index}. {step.action} {step.args!r}\n      {result}")
    if not visit.steps:
        lines.append("  (no action)")
    lines.append(f"  goal: {visit.goal or '(none)'}{' (changed)' if visit.goal_changed else ''}")
    note = visit.note
    lines.append(f"  note: {note.did or '(none)'}" + (f" / felt: {note.felt}" if note.felt else "")
                 + (f" [not kept: {note.reason}]" if note.reason else ""))
    lines.append(f"  wish to tell: {note.tell or '(none)'} [{visit.wish}]")
    lines.append(f"  next time: {note.next or '(none)'} [{visit.next}]")
    return "\n".join(lines)


def seed_day(store: Store, start: float, tz: timezone) -> None:
    """The synthetic day of `--day`: DAY_PAGES as hobby rows before `start`, and DAY_MOOD for that day and the
    day before (her day starts at PLANNER_HOUR, so a visit before 04:00 reads the day before)."""
    for kind, observed, felt, url, hours, _words in DAY_PAGES:
        store.activities.add(kind, observed, felt=felt, source_url=url, hours=36, now=start - hours * 3600)
    day = datetime.fromtimestamp(start, tz)
    for key in (day, day - timedelta(days=1)):
        store.moods.put(f"{key:%Y-%m-%d}", status="ok", curve=json.dumps(DAY_MOOD))


async def run_visits(
    llm: Any, settings: Any, *, visits: int, gap_minutes: float, out: str, start: float, show: Any = print,
    day: bool = False,
) -> list[Visit]:
    """Run the visits on a simulated clock and write the two pictures. Returns the visits."""
    clock = [start]
    tz = local_zone(settings)
    store = Store(":memory:")
    if day:
        seed_day(store, start, tz)
    try:
        worker = WorldWorker(store, llm, settings, clock=lambda: clock[0])
        done = []
        for number in range(1, visits + 1):
            _NEW_VISIT[0] = True
            visit = await worker.visit(clock[0])
            done.append(visit)
            show(report(visit, number, tz))
            clock[0] += gap_minutes * 60
        world = engine.load(settings)
        if world is not None:
            os.makedirs(out, exist_ok=True)
            now = clock[0] - gap_minutes * 60
            Path(out, "map.png").write_bytes(engine.map_png(world, now, tz))
            Path(out, "view.png").write_bytes(engine.view_png(world, now, tz))
            show(f"Wishes in her world: {world.wishes or '(none)'}")
            show(f"Pictures: {Path(out, 'map.png')} {Path(out, 'view.png')}")
        return done
    finally:
        store.close()


def summary(done: list[Visit]) -> str:
    """The counts of a run: build actions, set_goal with a goal, goal changes, steps for each visit, end reasons."""
    steps = [step for visit in done for step in visit.steps]
    goals = sum(1 for s in steps if s.action == "set_goal" and isinstance(s.args, dict) and s.args.get("goal"))
    ends = Counter(visit.end for visit in done)
    kept = [v.note for v in done if v.note.did]
    words = [w.casefold() for page in DAY_PAGES for w in page[5]]
    named = sum(1 for n in kept if any(w in f"{n.did} {n.felt}".casefold() for w in words))
    return (f"Counts: visits={len(done)} build={sum(1 for s in steps if s.action == 'build')} "
            f"set_goal_with_goal={goals} goal_changes={sum(1 for v in done if v.goal_changed)} "
            f"steps_per_visit={[len(v.steps) for v in done]} ends={dict(ends)} "
            f"notes_kept={len(kept)} notes_dropped={sum(1 for v in done if v.note.reason)} "
            f"notes_name_a_page={named}")


ANSWERS: Counter = Counter()
# For each visit: how the first answer of the model came ("tool", "text" or "error") and whether the prompt had the
# repeat line. Counts only; no chat text is kept.
FIRST: list[tuple[str, bool]] = []
_NEW_VISIT = [True]


class _Watch:
    """Wraps the model client: notes the kind of the first answer of each visit."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def chat_with_tools(self, convo: Any, *args: Any, **kwargs: Any) -> Any:
        first = _NEW_VISIT[0] and kwargs.get("kind") == "world"
        if first:
            _NEW_VISIT[0] = False
            system = str(convo[0].get("content", "")) if convo else ""
            repeat = "last 3 visits were the same" in system
        try:
            result = await self._inner.chat_with_tools(convo, *args, **kwargs)
        except Exception:
            if first:
                FIRST.append(("error", repeat))
            raise
        if first:
            FIRST.append(("tool" if result[1] else "text", repeat))
        return result


def _count_answers() -> None:
    """Count which model answered each call (the primary or the fallback), for the end of the run."""
    import app.llm as llm_module

    original = llm_module.note_answer_route

    def note(model: str, fallback: bool) -> None:
        ANSWERS[f"{model}{' (fallback)' if fallback else ''}"] += 1
        original(model, fallback)

    llm_module.note_answer_route = note


def _client(settings: Settings) -> Any:
    from app.llm import LLMClient

    _count_answers()

    from app.providers import plans_for

    llm = LLMClient(
        api_key=settings.llm_api_key, base_url=settings.llm_base_url, model=settings.llm_model,
        effort=settings.llm_effort, timeout=settings.llm_timeout, total_timeout=settings.llm_total_timeout,
        max_tokens=settings.llm_max_tokens, penalty=settings.llm_penalty,
        thinking_cooldown=settings.llm_thinking_cooldown, fallback_base_url=settings.llm_fallback_base_url,
        fallback_model=settings.llm_fallback_model, fallback_api_key=settings.llm_fallback_api_key,
        fallback_cooldown=settings.llm_fallback_cooldown,
    )
    # This tool selects the default world order only. An app order must not send its input to a new provider.
    world = dataclasses.replace(settings, reply_provider="", model_use_reply="", model_use_world="",
                                model_use_background="", model_use_vision="")
    plans, _ = plans_for(world)
    llm.set_plans(plans)
    return llm


async def _main(args: argparse.Namespace) -> int:
    base = Settings.load()
    if not base.llm_api_key:
        print("LLM_API_KEY is empty: set the model settings of a deploy in the environment.")
        return 2
    with tempfile.TemporaryDirectory(prefix="world-eval-") as folder:
        settings = dataclasses.replace(
            base, world_enabled=True, world_dir=os.path.join(folder, "world"), data_dir=folder,
            world_steps_per_visit=args.steps or base.world_steps_per_visit,
            proactive_owner_dm=True, owner_ids=frozenset({OWNER}),
        )
        llm = _Watch(_client(settings))
        try:
            if args.world:
                os.makedirs(settings.world_dir, exist_ok=True)
                engine.save(settings, snapshot(Path(args.world)))
            done = await run_visits(llm, settings, visits=args.visits, gap_minutes=args.gap_minutes, out=args.out,
                             start=_start_after(args, local_zone(settings)), day=args.day)
            print(summary(done))
            print(f"Answers: {dict(ANSWERS)}")
            print(f"First answers: {Counter(kind for kind, _ in FIRST)} with_repeat_line={sum(1 for _, r in FIRST if r)}")
        finally:
            await llm.aclose()
    return 0


def _newest_time(path: str) -> float:
    """The newest Unix time in a world file (its visits, wishes and plants), or 0. Numbers above 1e9 count."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return 0.0
    newest = 0.0

    def walk(value: object) -> None:
        nonlocal newest
        if isinstance(value, bool):
            return
        if isinstance(value, (int, float)) and 1e9 < value < 1e11:
            newest = max(newest, float(value))
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(data)
    return newest


def _start_after(args: argparse.Namespace, tz: timezone) -> float:
    """The first visit. With `--world` and no `--start`: one gap after the newest time in the copied file,
    so that her prompt never sees a time before her last visit (a clock before the file gave
    negative ages, and she left at once)."""
    start = _start(args.start, tz)
    if args.world and not args.start:
        newest = _newest_time(args.world)
        if Path(args.world).name == RECORD_FILE:
            newest = max(newest, _newest_time(str(Path(args.world).with_name(TERRAIN_FILE))))
        if newest >= start:
            start = newest + args.gap_minutes * 60
    return start


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--visits", type=int, default=6)
    parser.add_argument("--gap-minutes", type=float, default=45.0)
    parser.add_argument("--steps", type=int, default=0, help="actions in one visit (default: WORLD_STEPS_PER_VISIT)")
    parser.add_argument("--start", default="", help="the first visit, YYYY-MM-DD HH:MM on her clock (default 10:00 today)")
    parser.add_argument("--world", default="", help="copy visits.json with terrain, or a legacy world.json (read only)")
    parser.add_argument("--out", default="/tmp/world-eval")
    parser.add_argument("--day", action="store_true", help="give the store a synthetic day: 2 pages and a mood curve")
    return asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
