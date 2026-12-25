"""When a visit to her world can start, and when a line from it can go to the owner.

- `closed_gate`: the visits of her day (WORLD_VISITS_PER_DAY), the gap since the last visit (WORLD_GAP_MINUTES
  and a random part of up to GAP_SPREAD of it), her sleep (`planner.asleep_for_own_time`), the cost budget
  (`over_budget`) and the pause after a page or a rest (`_just_read`). The cheap gates come first.
- `can_tell`: the owner's private chat (PROACTIVE_OWNER_DM, OWNER_IDS) and TELLS_PER_DAY on her day.

Her day starts at PLANNER_HOUR (`day_start`). The worker of her visits (`app/world_time.py`) keeps the start
times of her visits and gives them here; each log line goes to the logger of the worker.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Awaitable, Callable
from typing import Any

from .cost import background_limit
from .hobby import JOB_KINDS
from .planner import asleep_for_own_time, her_day

# A random part of the gap, from 0 to this part of WORLD_GAP_MINUTES, so visits do not come on a grid.
GAP_SPREAD = 0.5
# A visit waits until her last page or rest is this old: "2 minutes ago: you took a rest" and "you are in your world" do
# not go together.
PAUSE_SECONDS = 600
# Lines from the world for the owner's private chat, on one of her days.
TELLS_PER_DAY = 1


def day_start(now: float, settings: Any) -> float:
    """The start of her day (PLANNER_HOUR, 04:00 with the defaults), as the evening diary counts it."""
    return her_day(now, settings)[1]


def over_budget(store: Any, settings: Any, now: float, *, logger: Any) -> bool:
    """With COST_GATE=on, a day over COST_BUDGET_DAILY less COST_REPLY_RESERVE has no visit: the reserve
    stays for replies (as the proactive and phone workers)."""
    if getattr(settings, "cost_gate", "off") != "on" or float(getattr(settings, "cost_budget_daily", 0) or 0) <= 0:
        return False
    try:
        spent = store.llm.spend_since(int(day_start(now, settings)), overrides=getattr(settings, "cost_prices", None))
    except (sqlite3.Error, OSError) as exc:
        logger.warning("World cost read unavailable error=%s; over budget is assumed", type(exc).__name__)
        return True
    return spent >= background_limit(settings.cost_budget_daily, float(getattr(settings, "cost_reply_reserve", 0.0)))


def _just_read(store: Any, now: float, *, logger: Any) -> bool:
    """Whether a page or a rest of the hobby job started less than PAUSE_SECONDS ago. A row after `now` (the clock was
    ahead for a time) is no pause."""
    try:
        return bool(store.activities.since(int(now) - PAUSE_SECONDS + 1, before=int(now) + 1, limit=1, kinds=JOB_KINDS))
    except sqlite3.Error as exc:
        logger.warning("World activity read unavailable error=%s; a pause is assumed", type(exc).__name__)
        return True


async def closed_gate(store: Any, settings: Any, visits: list[float], now: float, *, spread: float,
                      run: Callable[..., Awaitable[Any]], logger: Any) -> str:
    """"" when a visit can start at `now`, else the gate that is closed: cap, too_soon, asleep, budget or pause.

    `visits` are the start times of her last visits. `spread` is the random part of the gap (0 to GAP_SPREAD).
    `run` runs a store read (the store thread of the worker).
    """
    per_day = int(getattr(settings, "world_visits_per_day", 12))
    start = day_start(now, settings)
    if sum(1 for t in visits if t >= start) >= per_day:
        return "cap"
    gap = int(getattr(settings, "world_gap_minutes", 45)) * 60 * (1 + spread)
    if visits and now - max(visits) < gap:
        return "too_soon"
    # After the cheap gates: the sleep check reads and parses her plan.
    if await run(asleep_for_own_time, store, settings, now, job="World", logger=logger):
        return "asleep"
    if await run(over_budget, store, settings, now, logger=logger):
        return "budget"
    # Last: a rest takes no time, and the caller must take her turn directly after this read.
    if await run(_just_read, store, now, logger=logger):
        return "pause"
    return ""


def can_tell(settings: Any, told: float, now: float) -> str:
    """"" when a line to tell can go to the owner's private chat now, else why not. `told` is the time of the
    last line (0: none)."""
    if not getattr(settings, "proactive_owner_dm", False):
        return "off"
    if not getattr(settings, "owner_ids", None):
        return "no_owner"
    if TELLS_PER_DAY <= 0 or (told and told >= day_start(now, settings)):
        return "day_cap"
    return ""
