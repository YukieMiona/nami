"""Her second thought in an owner's private chat: the follow-up path.

`ProactiveWorker` (`app/proactive.py`) has her first messages. This module has the
follow-up: its timing, its tick, its prompt and its check before the send. Both workers
get the model call, the send step, the outcome counts and the send pause from
`proactive.OwnMessages`, so the two paths share one copy of them.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from typing import Any

from . import notes
from .access import is_private_chat
from .closure import CLOSE, LINGER, assess
from .db.messages import statement_kind
from .i18n import get_chat_locale
from .jev import looks_like_a_plan
from .llm_types import LLMError
from .own_prompts import follow_up_task
from .proactive import Delivery, OwnMessages, SendPause, SpeakOutcome
from .reply_parse import is_pass, is_reasoning_leak, said_thought
from .tools import PageSources
from .trace import forget_change, trace, trace_poll
from .trace import text as trace_text
from .watch import WATCH_THOUGHT_HEAD, watch_thought_waiting

# In a private conversation she spoke only when a message came.
# Now, when she answered the owner and they stay quiet, she gets one turn to add a second
# thought, or to stay quiet. One per owner message, so the owner's lines bound it.
# Timing: lines in a live exchange are less than 1 minute apart, and a longer
# gap is the end of it. So the turn comes 30 to 90 seconds after her reply (follow_up_delay),
# and nothing is sent later than about 2 minutes after it.
FOLLOW_UP_AFTER_SECONDS = 30
FOLLOW_UP_SPREAD_SECONDS = 60
FOLLOW_UP_BEFORE_SECONDS = 120
# How often the private chats are looked at (store reads only, until a turn is due).
FOLLOW_UP_POLL_SECONDS = 10
# "A conversation": the owner's last line is at most this old.
FOLLOW_UP_ACTIVE_SECONDS = 600
FOLLOW_UP_KIND = "followup"
# The lines of the private chat in the follow-up prompt, and the characters of each.
FOLLOW_UP_LINES = 10
FOLLOW_UP_LINE_CHARS = 400


FOLLOW_UP_KEY = "dm_follow_up"


def follow_up_delay(turn_ts: int) -> int:
    """Seconds of quiet after her reply before the turn: 30 to 90, fixed for one owner line."""
    return FOLLOW_UP_AFTER_SECONDS + (int(turn_ts) * 2654435761) % (FOLLOW_UP_SPREAD_SECONDS + 1)


def _timing_stop(now: float, last_human_ts: int, last_bot_ts: int) -> str:
    """The timing rule that stops a follow-up, or an empty string when due."""
    # She answered the owner's last line, and the owner wrote in the last 10 minutes.
    if last_human_ts <= 0 or last_bot_ts <= last_human_ts:
        return "no_exchange"
    if now - last_human_ts > FOLLOW_UP_ACTIVE_SECONDS:
        return "inactive"
    # The owner has been quiet since her last line: for the delay of this turn, and for
    # no more than 2 minutes and one poll.
    quiet = now - last_bot_ts
    if not follow_up_delay(last_human_ts) <= quiet:
        return "early"
    return "" if quiet <= FOLLOW_UP_BEFORE_SECONDS + FOLLOW_UP_POLL_SECONDS else "late"


def follow_up_timing(*, now: float, last_human_ts: int, last_bot_ts: int) -> bool:
    """Whether the times fit a follow-up turn now."""
    return not _timing_stop(now, last_human_ts, last_bot_ts)


def follow_up_due(
    *,
    now: float,
    last_human_ts: int,
    last_bot_ts: int,
    followed_turn: int,
    pending: int,
    busy: bool,
    budget_over: bool,
) -> bool:
    """Whether she may add one line to an active private conversation now. Pure.

    The reply-window caps are not a condition. They count each bubble of her direct
    replies, which do not obey them, so in a live private exchange they are used up nearly
    all the time. One turn for each owner line and the day budget bound a follow-up.
    """
    if not follow_up_timing(now=now, last_human_ts=last_human_ts, last_bot_ts=last_bot_ts):
        return False
    # One try for each owner line.
    if followed_turn == last_human_ts:
        return False
    return not (pending or busy or budget_over)


def repeats_her_line(line: str, recent: list[str]) -> bool:
    """Whether `line` is one of her last lines again. Pure.

    `recent` is from Store.messages.recent_of_bot, which keeps the first 40 characters of
    each line: a kept text of 40 characters is compared as a prefix.
    """
    said = " ".join(line.split())
    for prev in recent:
        kept = " ".join(str(prev or "").split())
        if kept and (said == kept or (len(kept) >= 40 and said.startswith(kept))):
            return True
    return False


def _waiting(chat_id: int, reason: str, **values: Any) -> None:
    trace_poll("Follow-up waiting", chat_id, reason, chat=chat_id, **values)


# The rows of one exchange: a comment, an album of 10 forwards or more, and the bubbles of her answer.
_EXCHANGE_ROWS = 40


class FollowUpWorker(OwnMessages):
    """One more line of hers in an active private conversation with an owner.

    Give it the ``pause`` of the ``ProactiveWorker``: a send pause stops both. The argument is
    required, so that a new caller cannot make a second pause by mistake.
    """

    def __init__(self, *, pause: SendPause, **kwargs: Any) -> None:
        super().__init__(pause=pause, **kwargs)

    def _exchange_times(self, chat_id: int) -> tuple[int, int]:
        """(the time of the owner's last line, the time of her last line) from one read of the
        last _EXCHANGE_ROWS messages. (0, 0) when they cannot be read: then no turn."""
        bot_id = int(getattr(self.ctx, "bot_id", 0) or 0)
        if not bot_id:
            return 0, 0
        try:
            rows = self.store.messages.recent(chat_id, _EXCHANGE_ROWS)
        except (sqlite3.Error, OSError) as exc:
            self._log.info("Follow-up read unavailable chat=%s: %s", chat_id, type(exc).__name__)
            return 0, 0
        # The newest group of member lines is one turn. Several bubbles of her answer can follow it.
        human = her = 0
        statement = False
        for row in reversed(rows):
            at = int(row.get("ts") or 0)
            if int(row.get("user_id") or 0) == bot_id:
                if human:
                    break
                her = max(her, at)
            else:
                human = max(human, at)
                statement = statement or statement_kind(row.get("kind"))
        return (human if statement else 0), her

    def _follow_up_facts(self, chat_id: int, now: float, times: tuple[int, int] | None = None) -> dict[str, Any]:
        state = self.ctx.state(chat_id)
        last_human_ts, last_bot_ts = times or self._exchange_times(chat_id)
        return {
            "last_human_ts": last_human_ts,
            "last_bot_ts": last_bot_ts,
            "pending": len(state.pending),
            "busy": state.busy.locked(),
            "budget_over": self._over_budget(now),
        }

    def _followed_turn(self, chat_id: int) -> int:
        """The owner line that this chat last had a follow-up try for; in the store, so a restart keeps it.

        Unreadable counts as "already tried": a second line is worse than a missed one.
        """
        try:
            row = self.store.plans.get(FOLLOW_UP_KEY, str(chat_id))
            return int(str(row["payload"])) if row else 0
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            self._log.info("Follow-up mark read unavailable chat=%s error=%s; tried is assumed", chat_id, type(exc).__name__)
            return -1

    async def tick(self, now: float | None = None) -> int:
        """Give each owner's private chat its turn for a second thought, if one is due.

        Returns the number of lines sent. Until a turn is due this is store reads only, so
        it can run every FOLLOW_UP_POLL_SECONDS. The caller catches and logs.
        """
        if not (self.settings.proactive_enabled and self.settings.proactive_dm_follow_up):
            _waiting(0, "off")
            return 0
        forget_change("proactive", "Follow-up waiting", 0)
        sent = 0
        for chat_id in self.chat_ids():
            # A turn for one owner can take a model call: the next owner gets the time of now.
            current = time.time() if now is None else float(now)
            # Sending is down, so a model call would be wasted.
            if not is_private_chat(chat_id):
                continue
            if current < self.pause.until:
                _waiting(chat_id, "send_pause", left=self.pause.until - current)
                continue
            # No reply of hers in the window: no store read at all. A read on the event loop
            # each 10 seconds waited for the store lock about one time a minute (production,
            # 2026-11-11: 10 waits of 109 to 195 ms in 20 minutes after the first deploy).
            last_reply = float(getattr(self.ctx.state(chat_id), "last_reply", 0.0) or 0.0)
            if current - last_reply > FOLLOW_UP_BEFORE_SECONDS + 2 * FOLLOW_UP_POLL_SECONDS:
                forget_change("proactive", "Follow-up waiting", chat_id)
                continue
            try:
                if not self._chat_allowed(chat_id):
                    _waiting(chat_id, "chat_off")
                elif await self._follow_up(chat_id, current):
                    sent += 1
            except (sqlite3.Error, OSError, LLMError) as exc:
                # One owner's chat that cannot be read or answered does not stop the next owner.
                self._log.warning("Follow-up unavailable chat=%s: %s", chat_id, type(exc).__name__)
        return sent

    async def _topic_done(self, chat_id: int) -> bool:
        """The closure check (Jev; the local rules without it) says that the exchange ended, or
        that the owner is in the middle of a thought. Unsure or unavailable is not "done":
        then she decides."""
        bot_id = int(getattr(self.ctx, "bot_id", 0) or 0)
        try:
            # Longer than the HTTP limit, so that a slow Jev still falls back to the local rules.
            hint = await asyncio.wait_for(
                assess(self.store, self.settings, chat_id, bot_id, owner_private=True),
                timeout=self.settings.closure_timeout * 2,
            )
        except TimeoutError:
            trace("proactive", "Follow-up closure timed out", chat=chat_id, reason="closure_timeout")
            return False
        except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError) as exc:
            # As handlers.gates.stop_offer_holds: a check that cannot run stops nothing.
            self._log.info("Follow-up closure check unavailable chat=%s: %s", chat_id, type(exc).__name__)
            return False
        return (
            hint is not None
            and hint.label in (CLOSE, LINGER)
            and hint.confidence >= self.settings.closure_min_confidence
            # As closure.should_offer_stop: an open question is never "done".
            and not hint.open_question
        )

    async def _follow_up(self, chat_id: int, now: float) -> bool:
        """One more line in an active private conversation. False: not due, or not sent."""
        # One read first: nearly all polls end here.
        last_human_ts, last_bot_ts = self._exchange_times(chat_id)
        if reason := _timing_stop(now, last_human_ts, last_bot_ts):
            _waiting(chat_id, reason, since_member=now - last_human_ts, since_reply=now - last_bot_ts)
            return False
        facts = self._follow_up_facts(chat_id, now, times=(last_human_ts, last_bot_ts))
        followed = self._followed_turn(chat_id)
        if followed < 0 or not follow_up_due(now=now, followed_turn=followed, **facts):
            if followed < 0 or followed == last_human_ts:
                reason = "mark_unreadable" if followed < 0 else "already_tried"
            else:
                reason = "pending" if facts["pending"] else "busy" if facts["busy"] else "budget"
            _waiting(chat_id, reason, pending=facts["pending"], busy=facts["busy"], budget=facts["budget_over"])
            return False
        turn = int(facts["last_human_ts"])
        if watch_thought_waiting(chat_id):
            # A video of this chat is still being watched after her reply: the try for this
            # owner line waits for the next poll, so that the line can carry the video.
            _waiting(chat_id, "watch", since_her_reply=now - last_bot_ts)
            return False
        # One try for this owner line, also when the model passes or fails. It is saved
        # before the model call; when it cannot be saved, there is no try.
        forget_change("proactive", "Follow-up waiting", chat_id)
        try:
            self.store.plans.put(FOLLOW_UP_KEY, str(chat_id), payload=str(turn))
        except (sqlite3.Error, OSError) as exc:
            self._log.warning("Follow-up mark not saved chat=%s: %s; no follow-up is tried", chat_id, exc)
            return False
        if await self._topic_done(chat_id):
            self._note(chat_id, "follow_up_closed", now)
            return False
        loc = get_chat_locale(self.store, chat_id)
        # A video in this chat that she finished watching after her reply (handlers.core
        # _think_after_watch): the follow-up can carry what she thought of it.
        watched = [
            t for t in self._thoughts(chat_id, now, limit=self.store.thoughts.OPEN_MAX)
            if str(t.get("text") or "").startswith(WATCH_THOUGHT_HEAD)
        ][:1]
        delivery = Delivery(PageSources.for_chat(self.ctx, chat_id))
        prompt = self._follow_up_prompt(chat_id, now - int(facts["last_bot_ts"]), loc, watched=watched, sources=delivery.sources)
        raw = await self._compose(chat_id, now, [], prompt=prompt, kind=FOLLOW_UP_KIND, delivery=delivery)
        trace(
            "proactive", "follow-up answer", chat=chat_id, since_her_reply=now - int(facts["last_bot_ts"]),
            chars=len(raw or ""), is_pass=bool(raw) and is_pass(raw), answer=trace_text(raw or ""),
        )
        if not raw or (passed := is_pass(raw)) or is_reasoning_leak(raw, self.ctx.bot_name):
            rule = "empty" if not raw else "pass" if passed else "reasoning"
            trace("proactive", "Follow-up stopped", chat=chat_id, stage="guards", verdict="drop", rule=rule)
            self._note(chat_id, "follow_up_passed" if raw else "follow_up_failed", now)
            return False
        raw = self._without_persona_note(chat_id, raw)
        if await looks_like_a_plan(raw, self.settings, chat_id, self.settings.proactive_max_segments,
                                   store=self.store, owner_private=True):
            trace("proactive", "Follow-up stopped", chat=chat_id, stage="guards", verdict="drop", rule="plan")
            self._note(chat_id, "follow_up_dropped", now)
            return False
        state = self.ctx.state(chat_id)
        async with state.busy:
            # The owner may have written during the model call: then the line is not sent.
            later = time.time()
            fresh = {**self._follow_up_facts(chat_id, later), "busy": False}
            if int(fresh["last_human_ts"]) != turn or not follow_up_due(now=later, followed_turn=0, **fresh):
                rule = "new_turn" if int(fresh["last_human_ts"]) != turn else "follow_up_recheck"
                trace("proactive", "Follow-up stopped", chat=chat_id, stage="guards", verdict="drop", rule=rule,
                      pending=fresh["pending"], budget=fresh["budget_over"], since_reply=later - fresh["last_bot_ts"])
                self._note(chat_id, "follow_up_dropped", now)
                return False
            outcome = await self._speak(chat_id, raw, delivery=delivery)
        sent = outcome in (SpeakOutcome.SENT, True)
        self._note(chat_id, "follow_up_sent" if sent else "follow_up_dropped", now)
        if sent and watched and said_thought(raw) == int(watched[0]["id"]):
            # The line was about the video (it named the note by its tag): the note is closed.
            try:
                notes.said(self.store, int(watched[0]["id"]), how="tag")
            except (sqlite3.Error, OSError) as exc:
                self._log.warning(
                    "Follow-up video note close not saved chat=%s error=%s", chat_id, type(exc).__name__
                )
        return sent

    async def _speak(self, chat_id: int, raw: str, *, delivery: Delivery | None = None) -> SpeakOutcome:
        """The check of a follow-up, then the send step that her first messages use too (`OwnMessages._send`).

        A second thought builds on her own words, so the topic check of first messages would
        drop it; only a plain repeat is refused. It is not a first message, so her first
        messages do not wait for an answer to it.
        """
        segments = self._segments(chat_id, raw)
        if not segments:
            return SpeakOutcome.DISCARDED
        recent_bot = self._recent_bot_topics(chat_id, with_hidden=True)
        if repeats_her_line(segments[0], recent_bot):
            self._log.info("Proactive line discarded chat=%s reason=repeats_her_line follow_up=yes", chat_id)
            trace("proactive", "discarded", chat=chat_id, reason="repeats one of her last lines", line=trace_text(segments[0]), her_last=trace_text(recent_bot[:3]))
            return SpeakOutcome.DISCARDED
        outcome, _started = await self._send(chat_id, segments, delivery=delivery)
        return outcome

    def _follow_up_prompt(self, chat_id: int, quiet: float, loc: str, watched: list[dict] | None = None,
                          sources: PageSources | None = None) -> str:
        """The prompt for a follow-up line: the lines of the chat, then `own_prompts.follow_up_task`."""
        # More and longer lines than a first message gets: she must see what she said.
        lines = self._recent_lines(chat_id, FOLLOW_UP_LINES, FOLLOW_UP_LINE_CHARS, sources=sources)
        return follow_up_task(lines, quiet, loc, watched)
