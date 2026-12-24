"""A diary moment in her own evening (2026-11-11).

Before this she wrote only with the `write_diary` tool of a reply, so only
while a member talked to her and the model happened to call it: 5 entries in
2 days, all in the owner's private chat. Her own time (the hobby job, the
planner) had no diary step, and nothing showed her the diary again.

One time for each of her days, in her evening (from EVENING_HOUR by TZ_OFFSET,
or in the SOON_MINUTES before her planned sleep from EARLIEST_HOUR), when she
is awake, the planner job asks her if she wants to write the day's entry. She
gets a short view of her day: her sleep plan, her activities, how many warm,
teasing, rude and hurt moments her chats had (counts only), a few of her own
lines from her chats, and what she wrote in her diary in the last days
(entries with the name of a /forgetme member left out, muted names masked).
Her chats are `her_chats`, and the diary entries are only those that a group
can be shown (`diary.group_may_read`). So the entry, which is marked
`evening`, has nothing from the private chat of a member, and a group can
read it.
The prompt starts with the part of her persona text that tells who she is and
how she sounds (`persona_text.persona_voice`, without the sections about a chat),
so an entry sounds like her. Then the "who she is" head of her own time
(`own_view.own_head`: who she is, her clock and her mood).

- She can decline. A day with no entry is a valid day.
- The entry goes through `diary.write_entry`, the writer of the tool, so the
  limits and the file format are the same.
- One answer for one day: the plans table keeps the result under
  (KIND, her day). A restart reads it. Each try is counted in that row before
  the model call, so an error of any type and a restart keep the count. At
  most MAX_TRIES model calls for one day. The row is `writing` before the
  entry is written and `written` after it, so a store error between the two
  never gives a second entry.
- A model error, an answer that does not parse (for example one cut by the
  token limit), or a file error is tried again after RETRY_SECONDS, but only
  while the moment is still due: she must still be awake in her evening. A
  day when she sleeps from before EARLIEST_HOUR to PLANNER_HOUR gets no moment.
- Asleep means asleep by the planner (`planner.asleep_state`, `asleep_at`): a
  meeting is not sleep. The view and the timing use the same test.
- Privacy: the chat lines are read with `recent_rows_by_chat`, which hides the
  messages of members who used /forgetme, her lines that answer them, and the
  text before a /reset. Only her own lines are shown, never the words of a
  member, and a line with a muted name is left out. The feeling counts come
  from `Store.felt_events.since`, which leaves out /forgetme members.
- The settings are read from the app context at each tick, so a change in the
  panel (DIARY_ENABLED, DIARY_EVENING_ENABLED, MUTED_NAMES) applies.
- Model output is untrusted (AGENTS.md rule 4): the answer must be a JSON
  object; `write` must be true or false; the text must be a string. Tags and
  `|||` are removed, the text is cleaned and cut to ENTRY_CHARS as the tool does, and an
  entry with instruction text or a muted name is refused.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

from .access import her_chats, is_group_chat
from .config import local_zone
from .diary import EVENING, FULL, NOT_WRITTEN, WRITTEN, clean_entry, render_days, write_entry
from .dm_groups import LINE_CHARS
from .events import log_event
from .her_record import COCOA_KIND, WORLD_KIND
from .hobby import REST
from .i18n import normalize_locale
from .i18n import t as i18n_t
from .input_checks import is_injection_memory
from .llm_types import LLMError
from .model_json import parse_object
from .names import mask_muted, mentions_muted
from .own_view import OwnState, own_head, own_view
from .persona_text import DEFAULT_TONE, persona_voice
from .planner import (
    asleep_at,
    asleep_state,
    default_day_blocks,
    expand_blocks_to_slots,
    her_day,
    slots_of,
)
from .prompt_files import build_task
from .trace import text as trace_text
from .trace import trace

log = logging.getLogger(__name__)

# The plans-table kind of the result of one day; the key is her day (YYYY-MM-DD).
KIND = "diary_evening"
TRIED = "tried"
FAILED = "failed"
WRITING = "writing"
EVENING_HOUR = 21
EARLIEST_HOUR = 18
SOON_MINUTES = 60
RETRY_SECONDS = 3600
MAX_TRIES = 2
# Room for an entry of ENTRY_CHARS (CJK) and the JSON around it.
MAX_TOKENS = 1200
# The view of her day.
ACTIVITIES_MAX = 5
# Of these, at most this many are her visits to her world (up to 48 a day).
WORLD_LINES = 2
ACTIVITY_CHARS = 160
CHAT_ROWS = 20
CHAT_MAX = 5
LINES_PER_CHAT = 2
CHAT_LINES = 6
PAST_CHARS = 600
# Feeling events of one chat on one day, at most.
FELT_EVENTS_MAX = 2000
FEELINGS = ("warm", "tease", "rude", "hurt")

_TAG_RE = re.compile(r"\[\[[^\[\]]{0,80}\]\]|</?[A-Za-z][^<>]{0,40}>")

# The task text of the evening is the file `prompts/en/diary_evening.txt`.


# Before her persona text: the voice of a reply, so that an entry sounds like her.
PERSONA_HEAD = "This is who you are and how you talk in your chats. Write your diary in this voice."


def evening_prompt(locale: str, bot_name: str, tone: str = DEFAULT_TONE, own: OwnState | None = None) -> str:
    """Her persona text (`persona_voice`), then the "who she is" head of her own time (`own_view.own_head`:
    who she is, her clock, her mood), then the task file `diary_evening.txt`, then the output-language line."""
    voice = persona_voice(bot_name, tone, locale)
    head = own_head(bot_name, own or OwnState())
    return build_task("diary_evening.txt", head=f"{PERSONA_HEAD}\n{voice}\n\n{head}", gap="\n\n", locale=locale,
                      values="the text")


def parse_answer(data: Any, muted: Any = ()) -> tuple[str, str]:
    """(outcome, entry) from the model's JSON.

    Outcomes: write, declined, unparsed (no JSON object: a failed try), invalid, directive,
    muted_name. A text that is too long is cut to ENTRY_CHARS, as the tool does.
    """
    if not isinstance(data, dict) or not data:
        return "unparsed", ""
    wants = data.get("write")
    if wants is False:
        return "declined", ""
    if wants is not True or not isinstance(data.get("text"), str):
        return "invalid", ""
    # A `|||` (the bubble mark of a chat message) is not diary text.
    entry = clean_entry(re.sub(r"\s*\|{3,}\s*", " ", _TAG_RE.sub("", data["text"])))
    if not entry:
        return "invalid", ""
    if is_injection_memory(entry):
        return "directive", ""
    if mentions_muted(entry, muted or ()):
        return "muted_name", ""
    return "write", entry


def _day_slots(store: Any, settings: Any, day_key: str) -> Any:
    """The slots of her day: the plan, or the planner's template when the schedule is off."""
    if not getattr(settings, "planner_schedule", True):
        return expand_blocks_to_slots(default_day_blocks(date.fromisoformat(day_key))["blocks"])
    return slots_of(store.plans.get("day", day_key))


def _plan_line(slots: Any) -> str:
    """Her sleep plan of the day, as the spans when she sleeps (her day runs 04:00 to 04:00).

    Asleep is the planner's `asleep_at`, the test that the timing uses too.
    """
    if not isinstance(slots, list) or not slots:
        return "You have no plan for today."
    order = [*range(8, 48), *range(8)]
    asleep = [asleep_at(slots, index) for index in order]
    spans: list[str] = []
    start = None
    for pos, sleeping in enumerate([*asleep, False]):
        if sleeping and start is None:
            start = pos
        elif not sleeping and start is not None:
            first, end = order[start], order[pos % 48]
            spans.append(f"{first // 2:02d}:{first % 2 * 30:02d}-{end // 2:02d}:{end % 2 * 30:02d}")
            start = None
    if not spans:
        return "Your plan: awake all day."
    return "Your plan: asleep " + ", ".join(spans) + "; awake at the other times."


def _day_rows(rows: list[dict]) -> list[dict]:
    """The newest ACTIVITIES_MAX rows (newest first in, oldest first out), with at most WORLD_LINES
    of her visits to her world, so that the other things of her day keep their lines."""
    kept: list[dict] = []
    worlds = 0
    for row in rows:
        if row.get("kind") == WORLD_KIND:
            if worlds >= WORLD_LINES:
                continue
            worlds += 1
        kept.append(row)
        if len(kept) >= ACTIVITIES_MAX:
            break
    return list(reversed(kept))


def _activity_lines(rows: list[dict], tz: timezone, muted: Any) -> list[str]:
    lines = []
    for row in _day_rows(rows):
        when = datetime.fromtimestamp(int(row.get("started_at") or 0), tz)
        kind = str(row.get("kind") or "")
        if kind == REST:
            lines.append(f"{when:%H:%M} you rested.")
        elif kind == COCOA_KIND:
            lines.append(f"{when:%H:%M} you made yourself a cup of hot cocoa.")
        elif kind == WORLD_KIND:
            # Her note from a visit to her world: what she did there, then how it felt.
            did = " ".join(str(row.get("observed") or "").split())[:ACTIVITY_CHARS]
            felt = " ".join(str(row.get("felt") or "").split())[:ACTIVITY_CHARS]
            line = f"{when:%H:%M} in your world of blocks: {did}" + (f" (you felt: {felt})" if felt else "")
            lines.append(mask_muted(line, muted))
        else:
            seen = " ".join(str(row.get("observed") or "").split())[:ACTIVITY_CHARS]
            felt = " ".join(str(row.get("felt") or "").split())[:ACTIVITY_CHARS]
            line = f"{when:%H:%M} {kind}: {seen}" + (f" (you felt: {felt})" if felt else "")
            lines.append(mask_muted(line, muted))
    return lines


def _feeling_counts(store: Any, chats: set[int], since: float) -> Counter:
    """How many feeling events her chats had since `since`, by kind. No member, no text.

    `Store.felt_events.since` leaves out the events of members who used /forgetme.
    """
    counts: Counter = Counter()
    for chat_id in sorted(chats):
        for event in store.felt_events.since(chat_id, int(since), limit=FELT_EVENTS_MAX):
            if event.get("felt") in FEELINGS:
                counts[event["felt"]] += 1
    return counts


def _own_lines(store: Any, chats: set[int], since: float, bot_id: int, tz: timezone, muted: Any) -> list[str]:
    """A few of her own lines of the day, the newest chats first. Never a member's words."""
    if not bot_id or not chats:
        return []
    found = store.messages.recent_rows_by_chat(chats, since, CHAT_ROWS, max_chats=CHAT_MAX, bot_id=int(bot_id))
    lines: list[str] = []
    for chat_id, _earlier, rows in found:
        mine = [
            row
            for row in rows
            if int(row.get("user_id") or 0) == int(bot_id) and not mentions_muted(str(row.get("text") or ""), muted)
        ][-LINES_PER_CHAT:]
        where = "in a group" if is_group_chat(chat_id) else "in a private chat"
        for row in mine:
            when = datetime.fromtimestamp(float(row.get("ts") or 0), tz)
            text = " ".join(str(row.get("text") or "").split())
            lines.append(f"{when:%H:%M} you said {where}: {text}"[:LINE_CHARS])
        if len(lines) >= CHAT_LINES:
            break
    return lines[:CHAT_LINES]


def _past_entries(store: Any, settings: Any, day: date, today: date) -> str:
    """What she wrote yesterday and today (by file date), whole entries within PAST_CHARS, newest kept.

    Entries with the name of a /forgetme member are left out; muted names are masked. Only the entries
    that a group can be shown: the evening entry is marked `evening`, and a group can read it.
    """
    body, _shown, left, _unread = render_days(
        settings,
        sorted({day - timedelta(days=1), day, today}),
        limit=PAST_CHARS,
        hidden=store.forgetme.names(shared=True),
        group=True,
    )
    return f"({left} older entries are not shown.)\n{body}" if body and left else body


def day_view(store: Any, settings: Any, *, bot_id: int, now: float) -> str:
    """The view of her day for the evening prompt. It reads the store and the diary folder."""
    day_key, day_start = her_day(now, settings)
    tz = local_zone(settings)
    muted = getattr(settings, "muted_names", ()) or ()
    day = date.fromisoformat(day_key)
    parts = [f"Today is {day_key} ({day:%A}). It is {datetime.fromtimestamp(now, tz):%H:%M} now."]
    parts.append(_plan_line(_day_slots(store, settings, day_key)))
    rows = store.activities.since(day_start, not_kinds=(WORLD_KIND,)) + store.activities.since(
        day_start, limit=WORLD_LINES, kinds=(WORLD_KIND,)
    )
    rows.sort(key=lambda r: (int(r.get("started_at") or 0), int(r.get("id") or 0)), reverse=True)
    done = _activity_lines(rows, tz, muted)
    parts.append("What you did today:\n" + "\n".join(done) if done else "You did nothing special today.")
    chats = her_chats(settings)
    counts = _feeling_counts(store, chats, day_start)
    if counts:
        parts.append(
            "How your chats felt today (moments that you marked): "
            + ", ".join(f"{counts[kind]} {kind}" for kind in FEELINGS if counts[kind])
            + "."
        )
    else:
        parts.append("No moment in your chats today was more than ordinary talk.")
    own = _own_lines(store, chats, day_start, bot_id, tz, muted)
    if own:
        parts.append("A few of your own lines from your chats today:\n" + "\n".join(own))
    past = _past_entries(store, settings, day, datetime.fromtimestamp(now, tz).date())
    parts.append(f"Your diary of the last days:\n{past}" if past else "Your diary has nothing from the last days.")
    return "\n\n".join(parts)


class DiaryEvening:
    """Her evening diary moment. The planner job calls `tick`; it returns an outcome word.

    `ctx` is the app context: its `settings` are read at each tick (the panel replaces them).
    """

    def __init__(
        self, store: Any, llm: Any, ctx: Any, *, bot_id: int = 0, clock: Callable[[], float] = time.time
    ) -> None:
        self.store = store
        self.llm = llm
        self.ctx = ctx
        self.bot_id = int(bot_id or 0)
        self.clock = clock
        self._next_try = 0.0

    async def _on_store(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        runner = getattr(self.store, "run", None)
        return fn(*args, **kwargs) if runner is None else await runner(fn, *args, **kwargs)

    def _evening(self, now: float, settings: Any) -> bool:
        """Whether it is her evening now and she is awake (a meeting is not sleep)."""
        local = datetime.fromtimestamp(now, local_zone(settings))

        def asleep(at: float) -> bool:
            return asleep_state(
                self.store,
                now=datetime.fromtimestamp(at, UTC),
                tz=float(getattr(settings, "tz_offset", 8) or 0),
                hour=int(getattr(settings, "planner_hour", 4)),
                schedule=bool(getattr(settings, "planner_schedule", True)),
            )

        late = local.hour >= EVENING_HOUR or local.hour < int(getattr(settings, "planner_hour", 4))
        if not late and local.hour < EARLIEST_HOUR:
            return False
        if asleep(now):
            return False
        return late or asleep(now + SOON_MINUTES * 60)

    async def tick(self) -> str:
        settings = self.ctx.settings
        if not (getattr(settings, "diary_enabled", False) and getattr(settings, "diary_evening_enabled", True)):
            return "off"
        now = self.clock()
        if now < self._next_try:
            return "wait"
        try:
            return await self._tick(now, settings)
        except (sqlite3.Error, RuntimeError) as exc:
            # sqlite3 from the store; RuntimeError from a store that is closing.
            self._next_try = now + RETRY_SECONDS
            log.warning("Diary evening not written error=%s", type(exc).__name__)
            return "error"

    async def _tick(self, now: float, settings: Any) -> str:
        """The entry goes into the file of the date when she writes it, as with the tool."""
        store = self.store
        day_key, _start = her_day(now, settings)
        row = await self._on_store(store.plans.get, KIND, day_key)
        tries = 0
        if row:
            if row.get("status") != TRIED:
                return "done"
            payload = str(row.get("payload") or "0")
            tries = int(payload) if payload.isascii() and payload.isdigit() else MAX_TRIES
            if tries >= MAX_TRIES:
                return "done"
        if not await self._on_store(self._evening, now, settings):
            return "not_yet"
        # Set first: an error that is not listed here must not give a model call on each tick.
        self._next_try = now + RETRY_SECONDS
        # The try counts before the call: an exception of any type, or a restart, keeps it.
        tries += 1
        await self._on_store(store.plans.put, KIND, day_key, status=TRIED, payload=str(tries))
        view = await self._on_store(day_view, store, settings, bot_id=self.bot_id, now=now)
        # Her own view: her clock and her mood. Her activities are in `view`.
        own = await self._on_store(own_view, store, settings, now=now, did=False)
        locale = normalize_locale()
        name = getattr(self.ctx, "bot_name", "") or i18n_t("bot_name_fallback", locale=locale)
        try:
            raw = await self.llm.complete(
                evening_prompt(locale, name, getattr(settings, "persona_tone", DEFAULT_TONE), own=own),
                view,
                max_tokens=MAX_TOKENS,
                temperature=0.7,
                json_mode=True,
                thinking=False,
                kind="diary",
            )
        except LLMError as exc:
            return await self._failed(day_key, tries, type(exc).__name__)
        outcome, entry = parse_answer(parse_object(raw), getattr(settings, "muted_names", ()))
        trace("proactive", "diary evening", day=day_key, outcome=outcome, view_chars=len(view), text=trace_text(entry))
        if outcome == "unparsed":
            return await self._failed(day_key, tries, "unparsed")
        if outcome == "declined":
            await self._on_store(store.plans.put, KIND, day_key, status="declined")
            log_event(log, "Diary evening declined")
            return "declined"
        if outcome != "write":
            await self._on_store(store.plans.put, KIND, day_key, status=outcome)
            log.warning("Diary evening not written error=%s", outcome)
            return outcome
        # `writing` first: a store error after the write must not lead to a second entry.
        await self._on_store(store.plans.put, KIND, day_key, status=WRITING, payload=str(tries))
        result = await self._on_store(
            write_entry, settings, entry, now=datetime.fromtimestamp(now, local_zone(settings)), source=EVENING
        )
        if result == WRITTEN:
            await self._on_store(store.plans.put, KIND, day_key, status="written")
            log_event(log, "Diary evening written chars=%d", len(entry))
            return "written"
        if result == FULL:
            await self._on_store(store.plans.put, KIND, day_key, status="full")
            log.warning("Diary evening not written error=full")
            return "full"
        # NOT_WRITTEN: write_entry caught an OSError (and logged it).
        return await self._failed(day_key, tries, "OSError" if result == NOT_WRITTEN else "write")

    async def _failed(self, day_key: str, tries: int, error: str) -> str:
        """A failed try (already counted). Tried again after RETRY_SECONDS while the moment is due,
        at most MAX_TRIES calls for one day."""
        status = TRIED if tries < MAX_TRIES else FAILED
        await self._on_store(self.store.plans.put, KIND, day_key, status=status, payload=str(tries))
        log.warning("Diary evening not written error=%s tries=%d", error, tries)
        return "error"
