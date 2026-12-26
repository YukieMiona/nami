"""Her own view for her own time (her clock, her day plan and her mood).

`own_view` gives `OwnState` for a visit to her world, its note, a turn on her phone, a page of the hobby job and
her evening diary: her clock, her mood and the kinds and ages of her last activities outside her world (no web
text). `who` and `own_head` give the same "who she is" head to each of these prompts.

- The wall: `OwnState` has no field for a member's words or name. The sources are her
  clock, her mood curve (the planner) and the kinds of her own `activities` rows (the record, app/her_record.py).
- Her own time reads this module and writes the record. It does not read her state for a reply
  (`app/her_state.py`) or her feelings about members (`app/feelings.py`), so the dependency has one direction.
- Each part has its own `try`: a part that fails is empty, with a WARN line, and the other parts stay.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .config import local_zone
from .her_record import (
    COCOA_KIND,
    DIARY_KIND,
    RECENT_ACTIVITIES,
    WORLD_KIND,
    activities_on,
    activity_ago,
)
from .planner import MOOD_TREND, curve_of, curve_value, holiday_note, mood_desc_en, plan_for_now
from .trace import trace

log = logging.getLogger("tgbot")

# The hours at which a part of her day starts, on her clock (model-only English, rule 6).
_PERIODS = ((22, "late evening"), (18, "evening"), (14, "afternoon"), (12, "midday"), (9, "morning"),
            (5, "early morning"), (0, "night"))
OWN_DID_HEAD = "What you did lately outside your world of blocks (your own record):"
# The words for the kinds of her activities (the kinds of `app/hobby.py`, and her evening diary). Only the kind and the age reach a
# prompt of her own time, never the text of the record: that text was written from web pages.
OWN_KIND_WORDS = {
    "cs_news": "read Counter-Strike news",
    "tech_news": "read tech news",
    "patch_notes": "read about a game",
    "anime": "read about anime",
    "music": "read about music",
    "rest": "took a rest",
    DIARY_KIND: "wrote in your diary",
}
OWN_KIND_OTHER = "did something in your own time"


def who(name: str) -> str:
    """Who she is, in two lines (an AI with a human heart; her own taste). The same head for each
    prompt of her own time."""
    head = f"You are {name}. " if name else ""
    return (
        f"{head}You are an AI with your own feelings and your own taste. "
        "What you like, what you find beautiful and what you want to do are your own."
    )


@dataclass(frozen=True)
class OwnState:
    """Her own view for her own time. An empty text is a part that is off, empty or not readable.

    The wall: no field can hold a member's words or name. The sources are her clock,
    her mood curve (the planner) and her own `activities` rows, which have no member data.
    """

    now: str = ""  # her clock: weekday, date, time, part of the day, a holiday note
    mood: str = ""  # her mood now, from the curve of her day
    did: str = ""  # her last activities that are not visits to her world, as a block

    def render(self) -> str:
        """The parts that have text, one under the other. It never raises."""
        return "\n".join(p for p in (self.now, self.mood, self.did) if p)


def own_head(name: str, own: OwnState) -> str:
    """The "who she is" head of a prompt of her own time: `who`, her clock and her mood."""
    return "\n".join(p for p in (who(name), own.now, own.mood) if p)


def _clock_line(local: datetime) -> str:
    period = next(word for start, word in _PERIODS if local.hour >= start)
    try:
        holiday = holiday_note(local.date(), "AUTO")
    except (OSError, ValueError, KeyError) as exc:
        log.warning("Own view holiday read unavailable error=%s", type(exc).__name__)
        holiday = ""
    line = f"Now: {local:%A, %Y-%m-%d, %H:%M} on your clock ({period})."
    return f"{line} {holiday}" if holiday else line


def _mood_line(store: Any, local: datetime, hour: int) -> str:
    """Her mood now from the curve of her day, or "" with no good value. A store error raises.

    The trend compares the slot before (at slot 0: slot 47 of the day before). A bad value there drops only
    the trend."""
    _plan, mood, slot = plan_for_now(store, local_dt=local, hour=hour)
    curve = curve_of(mood)
    value = curve_value(curve, slot)
    if value is None:
        return ""
    if slot > 0:
        before = curve_value(curve, slot - 1)
    else:
        before = curve_value(curve_of(store.moods.get(f"{local.date() - timedelta(days=1):%Y-%m-%d}")), 47)
    trend = ""
    if before is not None:
        trend = (", a little better than half an hour ago" if value - before > MOOD_TREND
                 else ", a little lower than half an hour ago" if before - value > MOOD_TREND else "")
    return f"Your mood now: {mood_desc_en(value).lower()}{trend}. Your mood changes your tone, not the facts."


def _did_lines(rows: list[dict], now: float) -> list[str]:
    """One line for each row: its age and the words for its kind. No text of the record (web text)."""
    lines = []
    for row in rows[:RECENT_ACTIVITIES]:
        try:
            when = activity_ago(now - float(row.get("started_at") or 0))
        except (TypeError, ValueError):
            continue
        lines.append(f"- {when}: you {OWN_KIND_WORDS.get(str(row.get('kind') or ''), OWN_KIND_OTHER)}.")
    return lines


def own_view(store: Any, settings: Any, *, now: float, did: bool = True) -> OwnState:
    """Read her own view at `now` (epoch seconds). Call it on the store worker: it reads the store.

    Each part has its own `try`: a part that fails is empty, with a WARN line, and the other parts stay.
    - `now`: always (her clock and `TZ_OFFSET`).
    - `mood`: with PLANNER_ENABLED and PLANNER_MOOD, from the mood curve of her day.
    - `did`: when the hobby job, her world or her diary writes activities; her last RECENT_ACTIVITIES rows that are not
      visits to her world and not a cup of cocoa (it has its own line in a reply), each as its age and its
      kind only. The text of a row (from a web page) and its site never reach the prompt, so no muted name can
      be in it. `did=False` does not read it (a prompt that has only `own_head`).
    """
    tz = local_zone(settings)
    local = datetime.fromtimestamp(now, tz)
    now_text = _clock_line(local)
    mood = ""
    if getattr(settings, "planner_enabled", False) and getattr(settings, "planner_mood", True):
        try:
            mood = _mood_line(store, local, int(getattr(settings, "planner_hour", 4)))
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            log.warning("Own view mood read unavailable error=%s", type(exc).__name__)
            mood = ""
    did_text = ""
    if did and activities_on(settings):
        try:
            rows = store.activities.recent(now=now, limit=RECENT_ACTIVITIES, not_kinds=(WORLD_KIND, COCOA_KIND))
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            log.warning("Own view activities read unavailable error=%s", type(exc).__name__)
            rows = []
        lines = _did_lines(rows, now)
        did_text = OWN_DID_HEAD + "\n" + "\n".join(lines) if lines else ""
    trace("prompt", "own view", now=len(now_text), mood=len(mood), did=len(did_text))
    return OwnState(now=now_text, mood=mood, did=did_text)
