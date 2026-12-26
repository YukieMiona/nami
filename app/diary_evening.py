"""A diary moment before her sleep (2026-11-11).

Before this she wrote only with the `write_diary` tool of a reply, so only
while a member talked to her and the model happened to call it: 5 entries in
2 days, all in the owner's private chat. Her own time (the hobby job, the
planner) had no diary step, and nothing showed her the diary again.

The diary is hers and no duty: she writes when something moved her. She can write
at any time with the tool. One time for each of her days, in the SOON_MINUTES
before her planned night (`_night_from`), or from LATE_HOUR when her plan has no
night before her next day, the planner job shows her a short view of her time and
asks how much one thing in it moves her. The view has her sleep plan, her
activities, how many warm, teasing, rude and hurt moments her chats had (counts
only), a few of her own lines from her chats, and what she wrote in her diary in
the last days (entries with the name of a /forgetme member left out, muted names
masked).
Her chats are `her_chats`, and the diary entries are only those that a group
can be shown (`diary.group_may_read`). So the entry, which is marked
`evening`, has nothing from the private chat of a member, and a group can
read it.
The prompt starts with the part of her persona text that tells who she is and
how she sounds (`persona_text.persona_voice`, without the sections about a chat),
so an entry sounds like her. Then the "who she is" head of her own time
(`own_view.own_head`: who she is, her clock and her mood).

- She writes when something moved her. Asked only "do you want to write", the model wrote on each evening, also on
  one with nothing in it. So the answer first says how much one thing still moves her (`moved`, 0 to 10), and the code
  keeps the entry from MOVED_ENOUGH, or from MOVED_AGAIN when she wrote on this day already. The prompt has the scale
  and not the limit. A day with no entry is a valid day, and the prompt sets no task and no deadline.
- The view starts at the end of the last view that she answered (`_view_start`), and not at the start
  of her day: what comes after an evening is in the view of the next evening. The end of a view is the time
  `updated_at` of its row. A failed try is no answer, so the next evening has that day too.
- She does one thing at a time (`her_record.take`): a visit to her world that runs now is first, because its note comes
  at its end, with the time of its start. Nothing else of her own starts until the entry is written.
- A written entry leaves a row of the kind DIARY_KIND in `activities`, with no text. So she knows later that she
  wrote, in each chat. What she wrote is only in her diary (`read_diary` and its rules).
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
  while the moment is still due: she must still be awake. A day when she sleeps
  from before EARLIEST_HOUR to PLANNER_HOUR gets no moment.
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
  object; `moved` must be a number from 0 to 10; the text must be a string. Tags and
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
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any, NamedTuple

from .access import her_chats, is_group_chat
from .config import local_zone
from .diary import (
    EVENING,
    FULL,
    NOT_WRITTEN,
    WRITTEN,
    clean_entry,
    render_days,
    write_entry,
    wrote_between,
)
from .dm_groups import LINE_CHARS
from .events import log_event
from .her_record import COCOA_KIND, DIARY_KIND, WORLD_KIND, take
from .hobby import KEEP_HOURS, REST
from .i18n import normalize_locale
from .i18n import t as i18n_t
from .input_checks import is_injection_memory
from .llm_types import LLMError
from .local_time import wall_times
from .model_json import parse_object
from .names import mask_muted, mentions_muted
from .own_view import OwnState, own_head, own_view
from .persona_text import DEFAULT_TONE, persona_voice
from .planner import (
    MIN_NIGHT_SLOTS,
    asleep_at,
    asleep_state,
    default_day_blocks,
    expand_blocks_to_slots,
    her_day,
    slots_of,
)
from .prompt_files import build_task
from .trace import text as trace_text
from .trace import trace, trace_change

log = logging.getLogger(__name__)

# The plans-table kind of the result of one day; the key is her day (YYYY-MM-DD).
KIND = "diary_evening"
TRIED = "tried"
FAILED = "failed"
WRITING = "writing"
# How much a thing must move her for an entry (`moved` of the answer, 0 to 10). 18 answers of gemini-3.1-flash-lite
# (2026-12-25): 0 for an evening with nothing, 2 and 3 for a small or funny thing, 6 for a thing that touched her, 8 for
# a hurt. A thing that she wrote about in the day got 6 again, so a second entry of one day needs more.
MOVED_ENOUGH = 6
MOVED_AGAIN = 8
# With these results she read the view and answered: the next view starts where that one ended.
ANSWERED = ("declined", WRITING, "written", "full")
# A view starts at most this many days before the start of her day.
LOOK_BACK_DAYS = 2
# The moment when her plan has no night before her next day.
LATE_HOUR = 23
# A sleep from this hour is a night, and no sleep of the afternoon.
EARLIEST_HOUR = 18
# Awake for at most this many half hours between two sleeps: a waking in the night, not its end.
WAKING_SLOTS = 2
SOON_MINUTES = 60
# The second try must be in the same SOON_MINUTES.
RETRY_SECONDS = 1200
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


class Answer(NamedTuple):
    """What the model answered. Outcomes: write, declined, unparsed (no JSON object: a failed try), invalid,
    directive, muted_name. Only `write` has an entry."""

    outcome: str
    entry: str = ""
    moved: float = 0


def parse_answer(data: Any, muted: Any = (), *, enough: float = MOVED_ENOUGH) -> Answer:
    """The model's JSON. She declines when `moved` is less than `enough`, or when she gives no words.

    A text that is too long is cut to ENTRY_CHARS, as the tool does.
    """
    if not isinstance(data, dict) or not data:
        return Answer("unparsed")
    moved, words = data.get("moved"), data.get("text")
    # The range check refuses NaN and an infinite number too.
    if isinstance(moved, bool) or not isinstance(moved, (int, float)) or not 0 <= moved <= 10:
        return Answer("invalid")
    if moved < enough or words is None:
        return Answer("declined", moved=moved)
    if not isinstance(words, str):
        return Answer("invalid", moved=moved)
    # A `|||` (the bubble mark of a chat message) is not diary text.
    entry = clean_entry(re.sub(r"\s*\|{3,}\s*", " ", _TAG_RE.sub("", words)))
    if not entry:
        return Answer("declined", moved=moved)
    if is_injection_memory(entry):
        return Answer("directive", moved=moved)
    if mentions_muted(entry, muted or ()):
        return Answer("muted_name", moved=moved)
    return Answer("write", entry, moved)


def _day_slots(store: Any, settings: Any, day_key: str) -> Any:
    """The slots of her day: the plan, or the planner's template when the schedule is off."""
    if not getattr(settings, "planner_schedule", True):
        return expand_blocks_to_slots(default_day_blocks(date.fromisoformat(day_key))["blocks"])
    return slots_of(store.plans.get("day", day_key))


def _sleep_spans(slots: Any, hour: int = 4) -> list[tuple[int, int]]:
    """The spans of her day in which she sleeps, each as (start, end) in half hours after `hour`, the start of
    her day.

    Asleep is the planner's `asleep_at`, the test that `asleep_state` uses too.
    """
    if not isinstance(slots, list) or not slots:
        return []
    spans: list[tuple[int, int]] = []
    start = None
    for pos in range(49):
        sleeping = pos < 48 and asleep_at(slots, (hour * 2 + pos) % 48)
        if sleeping and start is None:
            start = pos
        elif not sleeping and start is not None:
            spans.append((start, pos))
            start = None
    return spans


def _night_from(slots: Any, hour: int) -> int | None:
    """The start of her night in half hours after `hour`, or None when the plan has no night before her next day.

    Her night starts at EARLIEST_HOUR or later. It goes on into her next day, or it has MIN_NIGHT_SLOTS or more:
    a shorter sleep in the evening is a nap. A waking of WAKING_SLOTS or less is a part of the night.
    """
    evening = (EARLIEST_HOUR - hour) % 24 * 2
    spans: list[tuple[int, int]] = []
    for first, end in _sleep_spans(slots, hour):
        if spans and first - spans[-1][1] <= WAKING_SLOTS:
            first = spans.pop()[0]
        spans.append((first, end))
    nights = [first for first, end in spans
              if first >= evening and (48 - end <= WAKING_SLOTS or end - first >= MIN_NIGHT_SLOTS)]
    return nights[-1] if nights else None


def _view_start(store: Any, settings: Any, now: float) -> int:
    """Where the view of this evening starts: the end of the last view that she answered, at most LOOK_BACK_DAYS days
    before the start of her day. With no evening before this one, the start of her day."""
    day_key, day_start = her_day(now, settings)
    rows = store.plans.before(KIND, day_key, LOOK_BACK_DAYS)
    if not rows:
        return int(day_start)
    ends = [int(row["updated_at"]) for row in rows if row["status"] in ANSWERED]
    return min(max([int(day_start) - LOOK_BACK_DAYS * 86400, *ends]), int(day_start))


def _plan_line(slots: Any) -> str:
    """Her sleep plan of the day, as the spans when she sleeps (her day runs 04:00 to 04:00)."""
    if not isinstance(slots, list) or not slots:
        return "You have no plan for today."
    clock = [f"{index // 2:02d}:{index % 2 * 30:02d}" for index in (*range(8, 48), *range(9))]
    spans = [f"{clock[first]}-{clock[end]}" for first, end in _sleep_spans(slots)]
    if not spans:
        return "Your plan: awake all day."
    return "Your plan: asleep " + ", ".join(spans) + "; awake at the other times."


def _activities(store: Any, since: int, until: int) -> list[dict]:
    """Her activities from `since` to before `until`, newest first. Her diary has its own part of the view, so its
    rows take no place here."""
    rows = store.activities.since(since, before=until, not_kinds=(WORLD_KIND, DIARY_KIND)) + store.activities.since(
        since, before=until, limit=WORLD_LINES, kinds=(WORLD_KIND,)
    )
    return sorted(rows, key=lambda r: (int(r["started_at"]), int(r["id"])), reverse=True)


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


def _clock(at: float, tz: tzinfo, day: date) -> str:
    """`23:05`, with the weekday in front when the date is not `day`, the date of her day."""
    when = datetime.fromtimestamp(at, tz)
    return f"{when:%H:%M}" if when.date() == day else f"{when:%A %H:%M}"


def _activity_lines(rows: list[dict], tz: tzinfo, day: date, muted: Any) -> list[str]:
    lines = []
    for row in _day_rows(rows):
        when = _clock(int(row.get("started_at") or 0), tz, day)
        kind = str(row.get("kind") or "")
        if kind == REST:
            lines.append(f"{when} you rested.")
        elif kind == COCOA_KIND:
            lines.append(f"{when} you made yourself a cup of hot cocoa.")
        elif kind == WORLD_KIND:
            # Her note from a visit to her world: what she did there, then how it felt.
            did = " ".join(str(row.get("observed") or "").split())[:ACTIVITY_CHARS]
            felt = " ".join(str(row.get("felt") or "").split())[:ACTIVITY_CHARS]
            line = f"{when} in your world of blocks: {did}" + (f" (you felt: {felt})" if felt else "")
            lines.append(mask_muted(line, muted))
        else:
            seen = " ".join(str(row.get("observed") or "").split())[:ACTIVITY_CHARS]
            felt = " ".join(str(row.get("felt") or "").split())[:ACTIVITY_CHARS]
            line = f"{when} {kind}: {seen}" + (f" (you felt: {felt})" if felt else "")
            lines.append(mask_muted(line, muted))
    return lines


def _feeling_counts(store: Any, chats: set[int], since: int, until: int) -> Counter:
    """How many feeling events her chats had from `since` to before `until`, by kind. No member, no text.

    `Store.felt_events.since` leaves out the events of members who used /forgetme.
    """
    counts: Counter = Counter()
    for chat_id in sorted(chats):
        for event in store.felt_events.since(chat_id, since, limit=FELT_EVENTS_MAX):
            if event.get("felt") in FEELINGS and int(event["ts"]) < until:
                counts[event["felt"]] += 1
    return counts


def _own_lines(
    store: Any, chats: set[int], since: int, until: int, bot_id: int, tz: tzinfo, day: date, muted: Any
) -> list[str]:
    """A few of her own lines from `since` to before `until`, the newest chats first. Never a member's words."""
    if not bot_id or not chats:
        return []
    found = store.messages.recent_rows_by_chat(
        chats, since, CHAT_ROWS, max_chats=CHAT_MAX, bot_id=int(bot_id), before_ts=until
    )
    lines: list[str] = []
    for chat_id, _earlier, rows in found:
        mine = [
            row
            for row in rows
            if int(row.get("user_id") or 0) == int(bot_id) and not mentions_muted(str(row.get("text") or ""), muted)
        ][-LINES_PER_CHAT:]
        where = "in a group" if is_group_chat(chat_id) else "in a private chat"
        for row in mine:
            text = " ".join(str(row.get("text") or "").split())
            lines.append(f"{_clock(float(row.get('ts') or 0), tz, day)} you said {where}: {text}"[:LINE_CHARS])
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
    """The view for the evening prompt: from `_view_start` to before `now`. It reads the store and the diary folder.

    A time of another date than her day has its weekday (`_clock`).
    """
    day_key, day_start = her_day(now, settings)
    start, end = _view_start(store, settings, now), int(now)
    tz = local_zone(settings)
    muted = getattr(settings, "muted_names", ()) or ()
    day = date.fromisoformat(day_key)
    since = f"since {_clock(start, tz, day)}" if start < day_start else "today"
    parts = [f"Today is {day_key} ({day:%A}). It is {_clock(now, tz, day)} now."]
    parts.append(_plan_line(_day_slots(store, settings, day_key)))
    # The time before her day has its own places: the talk and the activities of today must not push it out.
    spans = [span for span in ((start, int(day_start)), (int(day_start), end)) if span[0] < span[1]]
    done = [line for span in spans for line in _activity_lines(_activities(store, *span), tz, day, muted)]
    parts.append(f"What you did {since}:\n" + "\n".join(done) if done else f"You did nothing special {since}.")
    chats = her_chats(settings)
    counts = _feeling_counts(store, chats, start, end)
    if counts:
        parts.append(
            f"How your chats felt {since} (moments that you marked): "
            + ", ".join(f"{counts[kind]} {kind}" for kind in FEELINGS if counts[kind])
            + "."
        )
    else:
        parts.append(f"No moment in your chats {since} was more than ordinary talk.")
    own = [line for span in spans for line in _own_lines(store, chats, *span, bot_id, tz, day, muted)]
    if own:
        parts.append(f"A few of your own lines from your chats {since}:\n" + "\n".join(own))
    past = _past_entries(store, settings, day, datetime.fromtimestamp(now, tz).date())
    parts.append(f"Your diary of the last days:\n{past}" if past else "Your diary has nothing from the last days.")
    trace("proactive", "diary view", day=day_key, start=start, end=end, activities=len(done), lines=len(own))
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
        """Whether it is the moment before her night now, and she is awake (a meeting is not sleep).

        The plan is read at each look, so a plan that comes late or changes in the evening moves the moment.
        """
        hour = int(getattr(settings, "planner_hour", 4))
        day_key, _ = her_day(now, settings)
        night = _night_from(_day_slots(self.store, settings, day_key), hour)
        # Count slots from the nominal start, even when the clock skips that hour.
        start = datetime.fromisoformat(day_key).replace(hour=hour, tzinfo=local_zone(settings))
        slots = (LATE_HOUR - hour) % 24 * 2 if night is None else night
        target = wall_times(start + timedelta(minutes=slots * 30))[0]
        due = now >= target if night is None else 0 < target - now <= SOON_MINUTES * 60
        return due and not asleep_state(
            self.store,
            now=datetime.fromtimestamp(now, UTC),
            tz=local_zone(settings),
            hour=hour,
            schedule=bool(getattr(settings, "planner_schedule", True)),
        )

    async def tick(self) -> str:
        settings = self.ctx.settings
        if not (getattr(settings, "diary_enabled", False) and getattr(settings, "diary_evening_enabled", True)):
            trace_change("proactive", "Diary gate", 0, "off", reason="off")
            return "off"
        now = self.clock()
        if now < self._next_try:
            trace_change("proactive", "Diary gate", 0, "retry_wait", reason="retry_wait", left=self._next_try - now)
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
        day_key, day_start = her_day(now, settings)
        row = await self._on_store(store.plans.get, KIND, day_key)
        tries = 0
        if row:
            if row.get("status") != TRIED:
                trace_change("proactive", "Diary gate", 0, "done", reason="done")
                return "done"
            payload = str(row.get("payload") or "0")
            tries = int(payload) if payload.isascii() and payload.isdigit() else MAX_TRIES
            if tries >= MAX_TRIES:
                trace_change("proactive", "Diary gate", 0, "attempt_limit", reason="attempt_limit", tries=tries)
                return "done"
        if not await self._on_store(self._evening, now, settings):
            trace_change("proactive", "Diary gate", 0, "outside_evening", reason="outside_evening")
            return "not_yet"
        with take(DIARY_KIND, now) as free:
            reason = "ready" if free else "busy"
            trace_change("proactive", "Diary gate", 0, reason, reason=reason, tries=tries)
            return await self._ask(now, settings, day_key, day_start, tries) if free else "busy"

    async def _ask(self, now: float, settings: Any, day_key: str, day_start: float, tries: int) -> str:
        """The question and the entry of this evening, after `tries` tries. `day_start`: the start of her day (`her_day`)."""
        store = self.store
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
        again = await self._on_store(wrote_between, settings, day_start, now)
        enough = MOVED_AGAIN if again else MOVED_ENOUGH
        outcome, entry, moved = parse_answer(parse_object(raw), getattr(settings, "muted_names", ()), enough=enough)
        trace("proactive", "diary evening", day=day_key, outcome=outcome, moved=moved, enough=enough,
              view_chars=len(view), text=trace_text(entry))
        if outcome == "unparsed":
            return await self._failed(day_key, tries, "unparsed")
        # The rows of ANSWERED have the `now` of the view: a line that comes during the call is in the next view.
        if outcome == "declined":
            await self._on_store(store.plans.put, KIND, day_key, status="declined", now=now)
            log_event(log, "Diary evening declined moved=%g enough=%d", moved, enough)
            return "declined"
        if outcome != "write":
            await self._on_store(store.plans.put, KIND, day_key, status=outcome)
            log.warning("Diary evening not written error=%s", outcome)
            return outcome
        # `writing` first: a store error after the write must not lead to a second entry.
        await self._on_store(store.plans.put, KIND, day_key, status=WRITING, payload=str(tries), now=now)
        result = await self._on_store(
            write_entry, settings, entry, now=datetime.fromtimestamp(now, local_zone(settings)), source=EVENING
        )
        if result == WRITTEN:
            await self._on_store(store.plans.put, KIND, day_key, status="written", now=now)
            log_event(log, "Diary evening written chars=%d moved=%g enough=%d", len(entry), moved, enough)
            await self._leave_row(now)
            return "written"
        if result == FULL:
            await self._on_store(store.plans.put, KIND, day_key, status="full", now=now)
            log.warning("Diary evening not written error=full")
            return "full"
        # NOT_WRITTEN: write_entry caught an OSError (and logged it).
        return await self._failed(day_key, tries, "OSError" if result == NOT_WRITTEN else "write")

    async def _leave_row(self, now: float) -> None:
        """The record that she wrote: the kind and the time only. A group and a visit to her world read this table."""
        try:
            await self._on_store(self.store.activities.add, DIARY_KIND, "", hours=KEEP_HOURS, now=now)
        except (sqlite3.Error, RuntimeError) as exc:
            log.warning("Diary evening activity not kept error=%s", type(exc).__name__)

    async def _failed(self, day_key: str, tries: int, error: str) -> str:
        """A failed try (already counted). Tried again after RETRY_SECONDS while the moment is due,
        at most MAX_TRIES calls for one day."""
        status = TRIED if tries < MAX_TRIES else FAILED
        await self._on_store(self.store.plans.put, KIND, day_key, status=status, payload=str(tries))
        log.warning("Diary evening not written error=%s tries=%d", error, tries)
        return "error"
