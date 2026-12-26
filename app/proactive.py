"""Proactive engagement: autonomous initiative when chat remains silent.

Deliberately isolated from PlannerWorker to maintain independent polling schedules
and without direct aiogram dependency for clean unit testing.
Defaults to disabled (PROACTIVE_ENABLED=false) with fail-closed gates.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import enum
import logging
import random
import re
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Iterable
from datetime import datetime
from typing import Any

from . import notes
from .access import her_groups, is_group_chat, is_private_chat
from .chat_settings import chat_configured, is_paused, panel_state
from .closure import PROACTIVE_GATE_MIN, proactive_gate_score
from .config import Settings, local_zone
from .cost import background_limit, day_start
from .db import Store
from .db.messages import forward_mark, member_parts, page_source_text
from .db.search import near_duplicate
from .events import log_event
from .her_record import activities_on, take
from .her_state import attach_link, chosen_link, has_page, notes_for_prompt, recent_activities
from .her_state import build as build_state
from .i18n import (
    current_locale,
    get_chat_locale,
    her_names,
    normalize_locale,
)
from .jev import looks_like_a_plan
from .llm import LLMClient, answer_route, chat_scope, direct_reply, error_text, reply_model_for_all
from .llm_types import LLMError
from .local_time import Zone
from .names import mask_muted, mentions_muted
from .near_text import repeats_topic, same_topic
from .outbound import prepare_text
from .own_prompts import RECENT_WINDOW_SECONDS, dm_task, group_task, member_count, opening_hint
from .pacing import window_since
from .planner import asleep_for_own_time
from .prompt_builder import OwnParts, build_own
from .quotes import NO_NAME
from .reply_parse import (
    drop_reasoning_lines,
    is_pass,
    is_reasoning_leak,
    mend_directives,
    parse_reply,
    parse_reply_bubbles,
    said_thought,
    wake_hours,
)
from .tools import TOOLS_SECTION, PageSources, ask_with_tools
from .trace import forget_change, trace, trace_change, trace_poll
from .trace import text as trace_text
from .voice import (
    VOICE_CALL_TOKENS,
    VOICE_NOTE,
    VoiceBox,
    VoiceNote,
    late_voice,
    own_message,
    send_voice_spec,
    voice_box,
)

log = logging.getLogger("tgbot")

# ``__init__`` 的形参也叫 log，会把模块级这个名字遮住；内部统一用这个别名。
_LOG = log

# 判断「群里还有没有人说话」时往前翻几条。她连着说过好几句的群，翻不到人话
# 本来也就等于这屋里没人。
HUMAN_LOOKBACK = 12
# The rows that the member count of a first message reads.
_MEMBER_COUNT_ROWS = 100

# 拼提示词时带上的近况：条数与每条截断长度。
_RECENT_LINES = 6
_RECENT_CHARS = 80

# A note about a member waits while that member talks about another topic: the member wrote
# in this many seconds, and none of these lines is near the note. Then the note is not chosen.
NOTE_TOPIC_QUIET_SECONDS = 1800
# The newest lines of the member that are read for this.
_NOTE_MEMBER_LINES = 12

# Her first message is not sent when it repeats one of her messages of this many seconds in the chat.
OWN_REPEAT_SECONDS = 86400
# Her newest lines that are read for this. Her rows less than _BURST_SECONDS after the first row of a burst are
# also compared as one message (her bubbles of one message come 1 to 2.5 seconds apart, TYPING_SECONDS). The
# time counts from the first row, so a run of her replies in a busy hour does not become one long message.
_HER_LINES_READ = 200
_BURST_SECONDS = 30
# At most this many open notes of her groups go into the task of her first message in an owner's private chat
#. Her notes of that private chat come first; the total stays at the limit of `_ready_thoughts`.
GROUP_NOTES_MAX = 2

# plans kind: the activities that she told in a chat (key: chat id, payload: activity IDs, oldest first).
_TOLD_KIND = "activity_told"
_TOLD_KEEP = 40

# Keep complete openings, newest first. Only row IDs and send times persist (2026-12-26).
_OPENING_KIND = "opening_rows"
_OPENING_ROWS = 12
_OPENING_AGE = 3 * 86400
_OPENING_CHARS = 160

# Light life-oriented proactive conversation seeds:
# Used as optional inspiration prompts for casual group chat revival.


def is_novel_proactive(candidate: str, recent_topics: list[str], threshold: float = 0.50) -> bool:
    """Determine whether candidate proactive topic possesses sufficient novelty against recent history."""
    cand = re.sub(r"[\s，,。！？!?…、~～]+", "", candidate or "")
    if not cand or not recent_topics:
        return True
    cand_grams = {cand[i : i + 2] for i in range(len(cand) - 1)}
    if not cand_grams:
        return True
    for past in recent_topics:
        past_clean = re.sub(r"[\s，,。！？!?…、~～]+", "", past or "")
        if not past_clean:
            continue
        past_grams = {past_clean[i : i + 2] for i in range(len(past_clean) - 1)}
        if not past_grams:
            continue
        inter = len(cand_grams & past_grams)
        min_len = min(len(cand_grams), len(past_grams))
        if min_len > 0 and (inter / min_len) >= threshold:
            return False
    return True


def daily_outcome_counters(store: Any, chat_id: int, now: float, tz_offset: Zone) -> dict[str, int]:
    """Return today's proactive outcome counts (sent, passed, dropped, failed)."""
    ts = day_start(now, tz_offset)
    return {
        outcome: store.counters.get(chat_id, f"proactive_{outcome}_{ts}")
        for outcome in ("sent", "passed", "dropped", "failed")
    }


_WAKE_KIND = "self_wake"
_SEND_FAILURES_MAX = 3
_SEND_PAUSE_SECONDS = 1800
# Failed tries are about an hour apart, because of the wait after each one.
_OUTAGE_WINDOW_SECONDS = 10800
try:
    from aiogram.exceptions import TelegramNetworkError, TelegramServerError

    _OUTAGE_ERRORS: tuple[type[BaseException], ...] = (
        TelegramNetworkError,
        TelegramServerError,
        TimeoutError,
        OSError,
    )
except ImportError:
    _OUTAGE_ERRORS = (TimeoutError, OSError)
_WAKE_MIN_HOURS = 1.0
# plans kind: when she last wrote first in a private chat (key: chat id, payload: unix time).
_DM_SENT_KIND = "proactive_dm_sent"
# How long "typing…" shows before a bubble that she starts herself (seconds, from and to).
TYPING_SECONDS = (1.0, 2.5)
_WAKE_MAX_HOURS = 24.0


class SpeakOutcome(enum.Enum):
    """The outcome of an unprompted outbound message delivery attempt."""

    SENT = "sent"
    DISCARDED = "discarded"
    # Not sent: it repeats one of her messages of the last OWN_REPEAT_SECONDS. Its source is told.
    REPEATED = "repeated"
    # Not sent: her own lines could not be read, so the repeat check did not run. Not her choice.
    UNCHECKED = "unchecked"
    # Not sent: in a group, her bubbles do not fit in what is left of a reply-rate window. Not her choice.
    DEFERRED = "deferred"
    SEND_FAILED = "send_failed"


def _stopped(chat_id: int, gate: str, **values: Any) -> bool:
    """One DEBUG line for a gate that stops her own turn in a chat. Returns False for the call site.

    `gate` is a stable name, so the lines of some days give a count for each gate. The values are
    numbers only (seconds, counts, limits): no chat text.

    The line goes to `debug.log` once for each change of the gate of a chat (a tick each minute wrote
    about 120 KB a day of the same lines). The next line after some repeats has `repeats=` and `for_seconds=`.
    The flight recorder and the page Activity get each stop. `Gate open` (`_gate_opened`) starts it again.
    """
    trace_change("proactive", "Gate stopped", chat_id, gate, chat=chat_id, gate=gate, **values)
    return False


def _gate_opened(chat_id: int, **values: Any) -> None:
    """The `Gate open` line of a chat. The next `Gate stopped` line of the chat goes to `debug.log`."""
    forget_change("proactive", "Gate stopped", chat_id)
    trace("proactive", "Gate open", chat=chat_id, gate="open", **values)


@dataclasses.dataclass
class SendPause:
    """Outage errors of her own messages, and the pause of sending after 3 close together."""

    outages: int = 0
    first_outage: float = 0.0
    until: float = 0.0


@dataclasses.dataclass
class Delivery:
    """The preview sources for this turn and the words and page that Telegram accepted."""

    sources: PageSources = dataclasses.field(repr=False)
    selected_page: str = dataclasses.field(default="", repr=False)

    texts: list[str] = dataclasses.field(default_factory=list)
    linked: str = ""
    partial: bool = False
    row_ids: list[int] = dataclasses.field(default_factory=list)


class OwnMessages:
    """What her first messages and her follow-ups share.

    The chats, the gate of one chat, the day budget, the model call, the send step,
    the outcome counts and the send pause. ``ProactiveWorker`` has her first messages;
    ``follow_up.FollowUpWorker`` has her follow-ups. Give both the same ``pause``.
    """

    def __init__(
        self,
        *,
        store: Store,
        llm: LLMClient,
        settings: Settings,
        ctx: Any,
        bot: Any,
        log: logging.Logger | None = None,
        pause: SendPause | None = None,
    ) -> None:
        self.store = store
        self.llm = llm
        self.settings = settings
        # ctx 是 handlers.AppContext、bot 是 aiogram.Bot：两个都只在真正的发送
        # 路径上用到，类型标注刻意留 Any —— import handlers 会把 aiogram 拉进来。
        self.ctx = ctx
        self.bot = bot
        self._log = log or _LOG
        # One pause for her first messages and her follow-ups: Telegram is down for both.
        self.pause = pause or SendPause()
        # The names at the start of the lines of the last prompt, for each chat (`_recent_lines`).
        self._shown_names: dict[int, set[str]] = {}

    def chat_ids(self) -> list[int]:
        """这一轮要巡检的群。

        ``PROACTIVE_CHAT_IDS`` 非空时只认它，且不会越权：不在
        ``ALLOWED_CHAT_IDS`` 里的群，进站消息本来就被 access guard 拦着。
        ``ALLOWED_CHAT_IDS=*`` 时名单里一个具体 id 都没有 —— 除非显式打开
        ``PROACTIVE_ALLOW_ANY_CHAT``，否则一个群都不看：挨个群试是要花钱的，
        连群 id 都不知道就别开口。
        """
        settings = self.settings
        if settings.proactive_chat_ids:
            groups = settings.proactive_chat_ids if settings.allow_any_chat else settings.proactive_chat_ids & settings.allowed_chat_ids
        elif settings.allow_any_chat:
            groups = frozenset()
        else:
            groups = her_groups(settings)
        # A private chat is only an owner's (chat_configured), and each chat is looked at once.
        owners = settings.owner_ids if settings.proactive_owner_dm else frozenset()
        return sorted(c for c in groups if is_group_chat(c)) + sorted(owners)

    def _chat_allowed(self, chat_id: int) -> bool:
        """Whether this chat lets her speak unprompted (config, then the panel pause)."""
        return chat_configured(self.settings, chat_id) and not is_paused(self.store, chat_id)

    def _owner_private(self, chat_id: int) -> bool:
        """Whether `chat_id` is the private chat of an owner (OWNER_IDS)."""
        return is_private_chat(chat_id) and int(chat_id) in self.settings.owner_ids

    def _thoughts(self, chat_id: int, now: float, limit: int = 3) -> list[dict]:
        """What is on her mind. Unreadable means nothing, so she stays quiet."""
        try:
            # A note with a muted name is left out, as in a reply (her_state.notes_for_prompt). All
            # open notes are read, so a left-out note does not take the place of another one.
            rows = self.store.thoughts.open(chat_id, now=now, limit=self.store.thoughts.OPEN_MAX)
            return notes_for_prompt(rows, self.settings.muted_names)[:limit]
        except (sqlite3.Error, OSError) as exc:
            self._log.info("Proactive thoughts read unavailable chat=%s: %s", chat_id, exc)
            return []

    def _note_outage(self, now: float) -> None:
        """Three outage errors close together pause every wake-up."""
        if now - self.pause.first_outage > _OUTAGE_WINDOW_SECONDS:
            self.pause.first_outage = now
            self.pause.outages = 0
        self.pause.outages += 1
        if self.pause.outages >= _SEND_FAILURES_MAX:
            self.pause.until = now + _SEND_PAUSE_SECONDS
            self.pause.outages = 0
            self._log.warning("Proactive paused seconds=%d reason=send_failures count=%d", _SEND_PAUSE_SECONDS, _SEND_FAILURES_MAX)

    def _without_persona_note(self, chat_id: int, raw: str) -> str:
        """Her answer without a note on her persona at the start of a line.

        A line that is only a plan is silence before this (`is_reasoning_leak`); a line with a note
        and words to the chat keeps the words.
        """
        if (mended := mend_directives(raw)) != raw:
            self._log.warning("Directive in another form mended chat=%s chars=%d", chat_id, len(raw))
            raw = mended
        kept = drop_reasoning_lines(raw, self.ctx.bot_name)
        if kept != raw:
            self._log.warning(
                "Proactive plan note removed chat=%s chars=%d kept_chars=%d", chat_id, len(raw), len(kept)
            )
        return kept

    def _outcome_counter(self, outcome: str, now: float) -> str:
        return f"proactive_{outcome}_{day_start(now, local_zone(self.settings))}"

    def _note(self, chat_id: int, outcome: str, now: float) -> None:
        """Count one attempt: sent, passed, dropped or failed."""
        log_event(self._log, "Proactive outcome chat=%s outcome=%s", chat_id, outcome)
        trace("proactive", "outcome", chat=chat_id, outcome=outcome)
        try:
            self.store.counters.bump(chat_id, self._outcome_counter(outcome, now))
        except (sqlite3.Error, OSError) as exc:
            self._log.warning("Proactive outcome count not saved chat=%s: %s", chat_id, exc)

    def _mark_dm_sent(self, chat_id: int, now: float) -> None:
        """Remember her first message in a private chat, so she waits for an answer."""
        if not is_private_chat(chat_id):
            return
        try:
            self.store.plans.put(_DM_SENT_KIND, str(chat_id), payload=str(int(now)))
        except (sqlite3.Error, OSError) as exc:
            self._log.warning("Proactive private send not saved chat=%s: %s", chat_id, exc)

    def _told_ids(self, chat_id: int) -> list[int]:
        """The IDs of the activities that she told in this chat, oldest first. A store error raises."""
        row = self.store.plans.get(_TOLD_KIND, str(chat_id))
        parts = str(row.get("payload") or "").split(",") if row else []
        return [int(p) for p in parts if p.strip().isdigit()]

    def _told_activities(self, chat_id: int) -> list[int]:
        """`_told_ids`, or none when they cannot be read: then the guard of `_speak` stops a repeat.

        In an owner's private chat, also those of the groups that she opens talks in: the owner reads them there.
        """
        chats = [chat_id]
        if self._owner_private(chat_id):
            chats += [c for c in self.chat_ids() if is_group_chat(c)]
        try:
            return [i for c in chats for i in self._told_ids(c)]
        except (sqlite3.Error, OSError) as exc:
            self._log.warning("Proactive told activities read unavailable chat=%s error=%s", chat_id, type(exc).__name__)
            return []

    def _said_text(self, chat_id: int, raw: str) -> str:
        """The words of her message, as the bubbles have them (no tags)."""
        return " ".join(self._parse(chat_id, raw))

    def _mark_activities_told(
        self, chat_id: int, text: str, now: float, linked: str = "", shown: Iterable[int] = ()
    ) -> None:
        """Mark each recent activity that `text` tells (`near_text.repeats_topic`) as told in this chat,
        and the activity of the link ID `linked` (`a<row ID>`) that her message linked. A row with no text (a rest,
        an evening with her diary) cannot be compared: it counts as told when its ID is in `shown`, the rows of the
        prompt of a sent message with words (a sticker alone tells nothing).

        Blocking: call it through `Store.run`.
        """
        if not text and not linked:
            return
        try:
            rows = recent_activities(self.store, now=now)
            told = [
                int(r["id"]) for r in rows
                if f"a{int(r['id'])}" == linked
                or (int(r["id"]) in shown and not (r.get("observed") or r.get("felt")))
                or (text and repeats_topic(text, f"{r.get('observed') or ''} {r.get('felt') or ''}"))
            ]
            if not told:
                return
            ids = [i for i in self._told_ids(chat_id) if i not in told] + told
            self.store.plans.put(_TOLD_KIND, str(chat_id), payload=",".join(map(str, ids[-_TOLD_KEEP:])))
        except (sqlite3.Error, OSError) as exc:
            self._log.warning("Proactive told activities not saved chat=%s error=%s", chat_id, type(exc).__name__)
            return
        trace("proactive", "activities told", chat=chat_id, activities=told)

    def _over_budget(self, now: float) -> bool:
        """True when the spend of today reached the budget less COST_REPLY_RESERVE: her own
        messages are background work, so the reserve stays for replies. Not with ``COST_GATE != on``."""
        settings = self.settings
        if settings.cost_gate != "on" or settings.cost_budget_daily <= 0:
            return False
        try:
            spent = self.store.llm.spend_since(
                day_start(now, local_zone(settings)), overrides=settings.cost_prices
            )
        except (sqlite3.Error, OSError) as exc:
            self._log.info("Proactive cost read unavailable: %s; over budget is assumed", exc)
            return True
        return spent >= background_limit(settings.cost_budget_daily, settings.cost_reply_reserve)

    async def _compose(
        self,
        chat_id: int,
        now: float,
        thoughts: list[dict] | None = None,
        *,
        prompt: str | None = None,
        kind: str | None = None,
        links: list[tuple[str, str]] | None = None,
        shown: list[int] | None = None,
        voice: VoiceBox | None = None,
        delivery: Delivery | None = None,
    ) -> str:
        """让模型写一句主动开口的话。失败返回空串，就当她没想好。

        `links` gets the (link ID, address) of each activity in her prompt (`HerState.links`), and `shown` the row
        ID of each activity in it.
        With `voice` she can choose a voice message; its caption is then the message.
        """
        settings = self.settings
        local_now = datetime.fromtimestamp(now, local_zone(settings))
        # `build` raises no error of its sources: a part that fails is empty and has its own log line.
        # What she did and where she is go only into her own prompt; a given `prompt` (the follow-up) has neither.
        # An activity that the reader of this chat heard from her first message (`_told_activities`) is not
        # offered to her next one.
        told: frozenset[int] = frozenset()
        if not prompt and activities_on(settings):
            told = frozenset(await self.store.run(self._told_activities, chat_id))
        state = await build_state(
            self.store, settings, chat_id=chat_id, bot_name=self.ctx.bot_name, muted=settings.muted_names,
            now=local_now, parts=frozenset({"now"} if prompt else {"now", "did", "where"}), planner_gate=False,
            hide_activities=told,
        )
        if links is not None:
            links[:] = state.links
        if shown is not None:
            shown[:] = state.activity_ids
        self_state = state.now
        memories: list[str] = []
        muted = settings.muted_names
        try:
            boundary = self.store.messages.context_reset_boundary(chat_id)
            for row in self.store.summaries.latest(
                chat_id, 1, since_ts=boundary.ts, after_message_id=boundary.max_id, muted=muted,
            ):
                text = str(row.get("text") or "").strip()
                if text:
                    memories.append(text)
        except (sqlite3.Error, OSError) as exc:
            self._log.warning("Proactive summary read failed chat=%s error=%s; the prompt has no summary", chat_id, type(exc).__name__)
        # The 3 newest memories that a reply in this chat can use: live, privacy 'public',
        # not from a /forgetme member, and no muted name (store.memories.newest). The store
        # resolves user placeholders to names, so muted names are checked again here, as in
        # handlers/compose.py; 9 rows are read so that 3 can be left after this check.
        kept = 0
        try:
            candidates = self.store.memories.newest(chat_id, 9, exclude=muted)
            similar = 0
            for m_txt in candidates:
                m_txt = m_txt.strip()
                if kept >= 3 or not m_txt or m_txt in memories or mentions_muted(m_txt, muted):
                    continue
                # These facts have no dates in the prompt. Keep the newest wording only.
                if kept and any(near_duplicate(m_txt, other) for other in memories[-kept:]):
                    similar += 1
                    continue
                memories.append(m_txt)
                kept += 1
            if kept != len(candidates):
                trace("proactive", "Memory selection", chat=chat_id, candidates=len(candidates), kept=kept,
                      similar=similar, limit=3)
        except (sqlite3.Error, OSError) as exc:
            self._log.warning("Proactive memory read failed chat=%s error=%s; the prompt has no memories", chat_id, type(exc).__name__)
        taboos = self.store.plans.list_taboos(chat_id)
        chat_loc = get_chat_locale(getattr(self, "store", None), chat_id)
        # A private chat is not a group (as handlers/compose.py since 2026-11-11): the scene line names
        # the other person and has no group mood line. 拿不到群对象，群名就不填。
        private = is_private_chat(chat_id)
        # The prompt builder makes the 2 messages. A follow-up brings its own task.
        # The builder is outside the `try` of the model call: an error of the builder is a defect of
        # the code, and it goes to the `except Exception` of the tick.
        built = build_own(
            "follow_up" if prompt else "first_message", self_state,
            OwnParts(
                chat_id=chat_id,
                bot_name=self.ctx.bot_name,
                task=prompt or self._idle_prompt(
                    chat_id, now, locale=chat_loc, thoughts=thoughts, did=state.did, where=state.where,
                    sources=delivery.sources if delivery else None),
                tool_note="" if voice is None else VOICE_NOTE,
                chat_title=self._private_title(chat_id) if private else "",
                tone=settings.persona_tone,
                taboos=taboos,
                memories=tuple(memories),
                now=local_now,
                locale=chat_loc,
            ),
            settings=settings,
        )
        # A follow-up has its own kind, so it does not count for the day cap.
        call_kind = kind or settings.proactive_kind
        # What the prompt holds, by ID: a line of hers that names a wrong note or page can be traced to it.
        trace(
            "proactive", "prompt context", chat=chat_id, kind=call_kind,
            notes=[int(t["id"]) for t in thoughts or ()], activities=list(state.activity_ids),
            links=[link for link, _ in state.links], summaries=len(memories) - kept, memories=kept,
            taboos=len(taboos), system_chars=len(str(built.messages[0]["content"])),
            user_chars=len(str(built.messages[1]["content"])),
        )
        # With REPLY_MODEL_FOR=all the reply model writes this message first, as it writes a direct
        # reply; the call keeps its kind, so the day cap counts it. Else the primary writes it.
        scope = direct_reply(kinds=(call_kind,)) if reply_model_for_all(settings) else contextlib.nullcontext()
        try:
            # With chat_id, the llm_calls row counts for this chat. The day cap counts these rows.
            with chat_scope(chat_id), scope, answer_route() as route:
                # The system message goes as the object of the builder, not as a copy: it has the
                # place of the cache breakpoint of the reply model (`SystemPrompt.stable_chars`).
                system, user = built.messages[0]["content"], str(built.messages[1]["content"])
                # One ID for the two calls: the think cap (`_thought_today`) counts one decision to speak.
                request_id = f"req_{uuid.uuid4().hex}"
                asked = None if voice is None else await ask_with_tools(
                    self.llm, list(built.messages), [send_voice_spec(voice.bot_name, voice.locale)], chat_id,
                    max_tokens=settings.proactive_max_tokens + VOICE_CALL_TOKENS, temperature=0.4, thinking=False, kind=call_kind,
                    request_id=request_id,
                )
                if asked is not None:
                    text = await own_message(voice, *asked)
                else:
                    system = system.without(TOOLS_SECTION)
                    text = await self.llm.complete(
                        system, user, max_tokens=settings.proactive_max_tokens, thinking=False, kind=call_kind,
                        request_id=request_id,
                    )
            # The answer of the model, before the guards: it can be a pass, and it can be dropped.
            log_event(
                self._log, "Proactive model answered chat=%s kind=%s model=%s fallback=%s chars=%d",
                chat_id, call_kind, route.model, route.fallback, len(text or ""),
            )
            trace("proactive", "model answered", chat=chat_id, kind=call_kind, model=route.model, answer=trace_text(text or ""))
            return text
        except (TimeoutError, ValueError, KeyError, RuntimeError, LLMError) as exc:
            self._log.warning("Proactive generation failed chat=%s error=%s", chat_id, error_text(exc))
            return ""

    def _private_title(self, chat_id: int) -> str:
        """The name of the other person in a private chat, from their newest stored line.

        Muted names are masked. No line, an opted-out person or a failed read gives "":
        then the scene line has no name.
        """
        try:
            rows = self.store.messages.recent(chat_id, HUMAN_LOOKBACK)
            name = next((str(r.get("name") or "") for r in reversed(rows) if int(r.get("user_id") or 0) == chat_id), "")
            if not name or self.store.forgetme.opted_out(chat_id):
                return ""
        except (sqlite3.Error, OSError) as exc:
            self._log.info("Proactive private name read unavailable chat=%s: %s", chat_id, type(exc).__name__)
            return ""
        return mask_muted(name.strip(), self.settings.muted_names)

    def _recent_bot_topics(self, chat_id: int, *, with_hidden: bool = False) -> list[str]:
        """The start of each of her last lines in the chat, newest first (`Messages.recent_of_bot`): for her
        prompt, or `with_hidden` for the check that a new line does not repeat one of them."""
        bot_id = int(getattr(self.ctx, "bot_id", 0) or 0)
        if not bot_id:
            return []
        try:
            return self.store.messages.recent_of_bot(chat_id, bot_id, limit=5, with_hidden=with_hidden,
                                                     muted=() if with_hidden else self.settings.muted_names)
        except (sqlite3.Error, OSError) as exc:
            self._log.info("Proactive recent topics read unavailable chat=%s: %s", chat_id, exc)
            return []

    def _idle_prompt(
        self, chat_id: int, now: float, locale: str | None = None, thoughts: list[dict] | None = None,
        did: str = "", where: str = "", sources: PageSources | None = None,
    ) -> str:
        """The task of a first message (`ProactiveWorker`). A follow-up gives its own `prompt`."""
        raise NotImplementedError

    def _recent_lines(self, chat_id: int, rows_max: int = _RECENT_LINES, chars: int = _RECENT_CHARS,
                      *, sources: PageSources | None = None) -> list[str]:
        """最近几条对话，拼成提示词里的「近况」。

        Her own lines are marked "(you)", so she does not take her unanswered question
        for a member's. The lines from before a /reset and the lines that ``Messages.visible``
        hides for /forgetme are left out, and muted names are masked. The names of the lines are kept for the parse of
        her answer (`_parse_options`).
        """
        shown_names = self._shown_names[chat_id] = set()
        bot_id = int(getattr(self.ctx, "bot_id", 0) or 0)
        try:
            boundary = self.store.messages.context_reset_boundary(chat_id)
            # A note in the prompt can have the name of a member with no line in it.
            shown_names |= self.store.messages.speaker_names(chat_id)
            shown = self.store.messages.visible(chat_id, rows_max, read="proactive")
            rows = [r for r in shown if not boundary.hides(r)]
        except (sqlite3.Error, OSError) as exc:
            self._log.info("Proactive recent context read unavailable chat=%s: %s", chat_id, exc)
            return []
        muted = self.settings.muted_names
        lines: list[str] = []
        for row in rows:
            user_id = int(row.get("user_id") or 0)
            text = str(row.get("text") or "").strip().replace("\n", " ")
            if not text:
                continue
            name = str(row.get("name") or NO_NAME)
            if bot_id and user_id == bot_id:
                name = f"{name} (you)"
            shown, speaker = mask_muted(text, muted), mask_muted(name, muted)
            if sources is not None and shown == text and speaker == name:
                sources.member(user_id, page_source_text(text, row.get("kind"))[:chars])
            shown_names.add(speaker)
            lines.append(f"{speaker}：{forward_mark(row)}{shown[:chars]}")
        return lines

    def _max_bubbles(self, chat_id: int) -> int:
        """The most bubbles of one message of hers: PROACTIVE_MAX_SEGMENTS. In a group also not more than the cap
        of a reply-rate window, so that the whole message fits in an empty window."""
        most = self.settings.proactive_max_segments
        if is_private_chat(chat_id):
            return most
        return min([most, *(cap for _seconds, cap in self._rate_windows())])

    def _rate_windows(self) -> list[tuple[int, int]]:
        """The reply-rate windows with a cap, as (seconds, cap). A window with 0 seconds or a cap of 0 is off."""
        settings = self.settings
        windows = ((settings.reply_window_short, settings.reply_window_short_cap),
                   (settings.reply_window_long, settings.reply_window_long_cap))
        return [(seconds, cap) for seconds, cap in windows if seconds and cap]

    def _window_room(self, chat_id: int, now: float) -> int | None:
        """How many more bubbles of hers fit in each reply-rate window, the smallest of them (the same count as
        ``handlers.gates.window_counts``: each bubble counts). None: no window has a cap. 0 when the bot ID is
        not known or her messages cannot be counted: over the window is assumed."""
        bot_id = int(getattr(self.ctx, "bot_id", 0) or 0)
        if not bot_id:
            return 0
        windows = self._rate_windows()
        if not windows:
            return None
        try:
            used = [len(self.store.messages.bot_message_times(chat_id, bot_id, window_since(now, seconds)))
                    for seconds, _cap in windows]
        except (sqlite3.Error, OSError) as exc:
            self._log.info("Proactive window count unavailable chat=%s: %s; over the window is assumed", chat_id, exc)
            return 0
        return min(cap - count for (_seconds, cap), count in zip(windows, used, strict=True))

    def _parse_options(self, chat_id: int) -> dict[str, Any]:
        """The options of each parse of a message that she starts, as `_parse_options` of a reply. With names, the parse
        takes a name off the start of a bubble and keeps a label of hers: `提醒：明天降温` went out as `明天降温`. The
        names are hers, those of the chat and of her prompt (the model can copy `Name：text` and `Name (you)：text`), and
        the muted ones."""
        names = her_names(self.ctx.bot_name, self.settings) | self._shown_names.get(chat_id, set()) | set(self.settings.muted_names)
        return {"max_segments": self._max_bubbles(chat_id), "names": names}

    def _parse(self, chat_id: int, raw: str) -> list[str]:
        """The draft for the gates and the lock selection."""
        return parse_reply(raw, sticker_enabled=False, **self._parse_options(chat_id))[0]

    def _segments(self, chat_id: int, raw: str) -> list[str]:
        return self._bubbles(chat_id, raw, "")[0]

    def _bubbles(self, chat_id: int, raw: str, link_id: str) -> tuple[list[str], int]:
        """The words and the page position from the same parse as a reply."""
        bubbles, _ = parse_reply_bubbles(raw, sticker_enabled=False, changes=(changes := []), link_id=link_id,
                                         **self._parse_options(chat_id))
        segments = [b.text for b in bubbles]
        if self.settings.muted_names and any("◯◯" in text for text in segments):
            self._log.info("Proactive line discarded chat=%s reason=copied_name_mask", chat_id)
            return [], -1
        if changes:
            log_event(self._log, "Proactive line changed by the parse chat=%s changes=%s", chat_id, ",".join(changes))
        if not segments:
            self._log.info("Proactive line discarded chat=%s reason=empty_after_parse chars=%d", chat_id, len(raw or ""))
            trace("proactive", "discarded", chat=chat_id, reason="empty after the parse", answer=trace_text(raw or ""))
        return segments, next((i for i, b in enumerate(bubbles) if b.linked), -1)

    async def _send(self, chat_id: int, segments: list[str], *, voice: VoiceNote | None = None,
                    delivery: Delivery | None = None) -> tuple[SpeakOutcome, float]:
        """The send step of her own messages: send the bubbles and record each one in the chat log.
        `voice` is the sound for the first bubble.

        Returns the outcome and the time before the first bubble (an owner's answer to the
        message must count as an answer).
        """
        bot_id = int(getattr(self.ctx, "bot_id", 0) or 0)
        permanent: tuple[type[BaseException], ...]
        try:
            from aiogram.exceptions import (
                TelegramAPIError,
                TelegramBadRequest,
                TelegramForbiddenError,
            )
            permanent = (TelegramForbiddenError, TelegramBadRequest)
        except ImportError:
            TelegramAPIError = Exception  # type: ignore[misc, assignment]
            permanent = ()
        # Before the first bubble: an owner's answer to it must count as an answer.
        started = time.time()

        sent = 0
        send_failed = False
        for index, segment in enumerate(segments):
            # "typing…" before each bubble, as before a reply (2026-11-11). A status
            # that cannot be sent does not stop the message.
            try:
                await self.bot.send_chat_action(chat_id, "typing")
                pause = random.uniform(*TYPING_SECONDS)
                trace("proactive", "typing shown", chat=chat_id, site="own", index=index, pause_ms=int(pause * 1000))
                await asyncio.sleep(pause)
            except (TelegramAPIError, TimeoutError, OSError) as exc:
                self._log.info("Typing status unavailable chat=%s: %s", chat_id, type(exc).__name__)
            try:
                prepared = prepare_text(segment, delivery.sources, delivery.selected_page) if delivery else prepare_text(segment)
                message = await prepared.send(self.bot, chat_id, voice=voice if index == 0 else None,
                                              disable_notification=index > 0)
            except (TelegramAPIError, TimeoutError, OSError) as exc:
                self._log.warning("Proactive bubble not sent chat=%s bubble=%d: %s", chat_id, index + 1, exc)
                trace("proactive", "bubble not sent", chat=chat_id, index=index, of=len(segments),
                      error=type(exc).__name__, text=trace_text(segment))
                send_failed = True
                # In a private chat a 403 (blocked, never started) or a 400 (chat not
                # found, deleted account) does not change by retrying, so she waits for the owner.
                if isinstance(exc, permanent):
                    self._mark_dm_sent(chat_id, started)
                # One bad chat says nothing about Telegram as a whole.
                if isinstance(exc, _OUTAGE_ERRORS):
                    self._note_outage(time.time())
                break
            message_id = int(getattr(message, "message_id", 0) or 0)
            trace("proactive", "bubble sent", chat=chat_id, index=index, of=len(segments), message=message_id,
                  text=trace_text(segment))
            # A row of hers, as for a reply: the short window counts it.
            row_id = self.store.messages.add_her(
                chat_id,
                bot_id,
                self.ctx.bot_name,
                segment,
                kind="voice" if index == 0 and voice is not None and voice.sent else "text",
                message_id=message_id,
            )
            if delivery is not None:
                delivery.row_ids.append(row_id)
                delivery.texts.append(segment)
                delivery.sources.delivered([segment], delivery.selected_page)
            sent += 1
        if not sent:
            return (SpeakOutcome.SEND_FAILED if send_failed else SpeakOutcome.DISCARDED), started
        if delivery is not None:
            delivery.partial = sent < len(segments)
        self.pause.outages = 0
        # Only "she just spoke": the hourly counts are for replies (`Pacing.note_own_line`).
        self.ctx.state(chat_id).pacing.note_own_line()
        self._log.info("Proactive care sent chat=%s segments=%d", chat_id, sent)
        return SpeakOutcome.SENT, started


class ProactiveWorker(OwnMessages):
    """没人叫她时自己开口说话。

    一轮 ``tick`` 只做三件事：把每个群的事实读出来、问一次 ``should_speak``、
    真要开口了才去发模型请求。判断和生成都在锁外，真正发出去之前在
    ``state.busy`` 里用刚读到的事实再判一次（那几秒里群里可能已经说话了）。
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._lock = asyncio.Lock()

    async def tick(self, now: float | None = None) -> int:
        """巡检一轮，返回这一轮真的开口了几次。

        单条聊天里的异常只记日志：一个群读不出来，不该连累后面的群。
        """
        if not self.settings.proactive_enabled:
            trace_poll("First message worker", 0, "off")
            return 0
        if self._lock.locked():
            trace_poll("First message worker", 0, "busy")
            return 0
        forget_change("proactive", "First message worker", 0)
        async with self._lock:
            current = time.time() if now is None else float(now)
            sent = 0
            chats = self.chat_ids()
            for n, chat_id in enumerate(chats):
                # Sending is down, so a model call would be wasted.
                if current < self.pause.until:
                    _stopped(chat_id, "send_pause", wait=int(self.pause.until - current), chats=len(chats) - n)
                    break
                try:
                    if await self._tick_chat(chat_id, current):
                        sent += 1
                except Exception as exc:
                    self._log.error("Proactive tick failed chat=%s error=%s", chat_id, type(exc).__name__)
            return sent

    def should_speak(
        self,
        *,
        chat_id: int,
        now: float,
        last_human_ts: int,
        last_bot_ts: int,
        bot_msgs_today: int,
        asleep: bool,
        pending: int,
        window_over: bool,
        budget_over: bool,
        last_reply: float = 0.0,
        busy: bool = False,
        thoughts_today: int = 0,
        wait_until: float = 0.0,
        open_thoughts: int = 1,
        unanswered: bool = False,
        check: str = "first",
    ) -> bool:
        """要不要开口。任何一条闸门不满足就 False —— 拿不准就不说。

        No network and no bot here: the caller reads each fact and passes it in. So a test is easy, and the
        caller can check again under the lock with fresh facts.

        ``pending`` 传排队中的话术条数（非零即视为有人在等回复），``busy``
        传「有没有别的回合正占着这个群」。

        Each stop writes one DEBUG line with its gate name; ``check`` is ``first`` before the
        model call and ``recheck`` in the lock before the send.
        """
        settings = self.settings
        # The main switch. Off by default.
        if not settings.proactive_enabled:
            return _stopped(chat_id, "disabled", check=check)
        # Can she speak first in this chat?
        if not self._chat_allowed(chat_id):
            return _stopped(chat_id, "chat_off", check=check)
        # Sleep is no gate. Since 2026-11-05 it is her own choice:
        # render_state tells her it is her sleep time, and she can answer [[pass]].
        # A person spoke before, and the chat is quiet long enough. A chat that is quiet too long is stale.
        if last_human_ts <= 0:
            return _stopped(chat_id, "no_human_line", check=check)
        silence = now - last_human_ts
        if silence > settings.proactive_stale_seconds:
            return _stopped(chat_id, "stale", check=check, silence=int(silence), limit=settings.proactive_stale_seconds)
        if silence < settings.proactive_idle_seconds:
            return _stopped(chat_id, "idle", check=check, silence=int(silence), limit=settings.proactive_idle_seconds)
        # The cooldown after her last line. The same check holds the cooldown in a group.
        if last_bot_ts and now - last_bot_ts < settings.proactive_self_cooldown:
            return _stopped(chat_id, "cooldown", check=check, since=int(now - last_bot_ts), limit=settings.proactive_self_cooldown)
        # The day cap. It counts the llm_calls rows of kind=PROACTIVE_KIND, so a restart does not reset it.
        cap = settings.proactive_owner_dm_daily_cap if is_private_chat(chat_id) else settings.proactive_daily_cap
        if cap > 0 and bot_msgs_today >= cap:
            return _stopped(chat_id, "day_cap", check=check, count=bot_msgs_today, cap=cap)
        # In a private chat, one unanswered first message is enough.
        if unanswered:
            return _stopped(chat_id, "unanswered", check=check)
        # Nothing on her mind: no model call, so a quiet day costs nothing.
        if open_thoughts <= 0:
            return _stopped(chat_id, "no_note", check=check, notes=open_thoughts)
        # Model calls spent on thinking today, and the wait after her last pass.
        if thoughts_today >= settings.proactive_think_cap:
            return _stopped(chat_id, "think_cap", check=check, count=thoughts_today, cap=settings.proactive_think_cap)
        if now < wait_until:
            return _stopped(chat_id, "pass_wait", check=check, wait=int(wait_until - now))
        # The message count of the short or the long rate window is full.
        # The windows keep her from flooding a group (as
        # handlers.core._gate since 2026-11-11). In a private chat her direct replies
        # fill them, and the cooldown and the caps above bound her first messages there.
        if window_over:
            trace("proactive", "rate window full", chat=chat_id, applies=not is_private_chat(chat_id))
            if not is_private_chat(chat_id):
                return _stopped(chat_id, "rate_window", check=check)
        # A person waits for a reply, another turn holds the chat, or she has just spoken.
        if pending:
            return _stopped(chat_id, "pending", check=check, pending=pending)
        if busy:
            return _stopped(chat_id, "busy", check=check)
        if last_reply and now - last_reply < settings.focus_window:
            return _stopped(chat_id, "focus", check=check, since=int(now - last_reply), limit=int(settings.focus_window))
        # The spend of the day is at the limit. Shadow mode does not count.
        if budget_over:
            return _stopped(chat_id, "budget", check=check)
        return True

    async def _tick_chat(self, chat_id: int, now: float) -> bool:
        """一个群的一轮：先判断，真要开口才生成，发送前在锁内复判。"""
        state = self.ctx.state(chat_id)
        facts = await self._snapshot(chat_id, now)
        if not self.should_speak(
            chat_id=chat_id, now=now, busy=state.busy.locked(), **facts
        ):
            return False
        thoughts = self._ready_thoughts(chat_id, now)
        if not thoughts:
            return _stopped(chat_id, "note_waits")
        # The newest row of the chat when she decides: a line after it is one that her message did not see.
        mark = self._newest_row(chat_id)
        if mark is None:
            return _stopped(chat_id, "history_unreadable")
        # She does one thing at a time. The note keeps its passes, and the next tick asks again.
        with take("first message", now) as free:
            if not free:
                return _stopped(chat_id, "own_time")
            return await self._first_message(chat_id, now, thoughts, mark)

    async def _first_message(self, chat_id: int, now: float, thoughts: list[dict], mark: int) -> bool:
        """The model call and the send of `_tick_chat`, for `thoughts`. `mark` is the newest row before it."""
        state = self.ctx.state(chat_id)
        if not await self._gate_open(chat_id):
            # No model call. Not her choice, so the note keeps its passes.
            self._hold(state, now)
            return _stopped(chat_id, "jev")
        # A note of a group in an owner's private chat: its ID and its home chat.
        from_groups = {"group_notes": [(t["id"], t["home"]) for t in thoughts if "home" in t]}
        _gate_opened(chat_id, notes=len(thoughts), **(from_groups if from_groups["group_notes"] else {}))
        links: list[tuple[str, str]] = []
        shown: list[int] = []
        voice = voice_box(
            self.settings, chat_id, llm=self.llm, locale=get_chat_locale(self.store, chat_id), bot_name=self.ctx.bot_name,
        )
        delivery = Delivery(PageSources.for_chat(self.ctx, chat_id))
        raw = await self._compose(chat_id, now, thoughts, links=links, shown=shown, voice=voice, delivery=delivery)
        wake = wake_hours(raw)
        # A wake with no words is a pass too.
        passed = is_pass(raw) or (wake is not None and not self._parse(chat_id, raw))
        if (
            not raw
            or passed
            or (reasoning := is_reasoning_leak(raw, self.ctx.bot_name))
            or await looks_like_a_plan(raw, self.settings, chat_id, self.settings.proactive_max_segments, store=self.store)
        ):
            rule = "empty" if not raw else "pass" if passed else "reasoning" if reasoning else "plan"
            trace("proactive", "First message stopped", chat=chat_id, stage="guards", verdict="drop", rule=rule)
            self._hold(state, now)
            if passed:
                self._set_wake(chat_id, wake, now)
            self._note(chat_id, "passed" if raw else "failed", now)
            if raw:
                self._let_go(thoughts[0])
            return False
        raw = self._without_persona_note(chat_id, raw)
        # The chat can have new lines from the time of the model call.
        # Check again under the lock, with fresh facts.
        async with state.busy, contextlib.AsyncExitStack() as home_locks:
            later = time.time()
            snapshot = await self._snapshot(chat_id, later)
            # After the last await before the send: a member line stored during the snapshot is seen here.
            # A line in the chat after her decision started: the message is for a chat that moved on.
            # Before this, the idle gate below stopped it with no line (silence < PROACTIVE_IDLE_SECONDS).
            moved = self._lines_after(chat_id, mark)
            if moved:
                self._log.info("Proactive line discarded chat=%s reason=moved_on lines=%d", chat_id, moved)
                trace("proactive", "discarded", chat=chat_id, reason="the chat moved on", lines=moved)
                # The model call is spent: the wait of a pass, as on the other drops after it.
                self._hold(state, now)
                self._note(chat_id, "dropped", now)
                return False
            # The think cap and the wait gate the model call, which is already spent.
            fresh = {**snapshot, "thoughts_today": 0, "wait_until": 0.0}
            if not self.should_speak(
                chat_id=chat_id, now=later, busy=False, check="recheck", **fresh
            ):
                trace("proactive", "First message stopped", chat=chat_id, reason="recheck")
                return False
            # A message that tells a note of a group takes the lock of that group too: a turn there can be telling the
            # note. A held lock is not waited for, so two chat locks cannot deadlock.
            told, how = self._told_by(chat_id, raw, thoughts)
            homes = [self.ctx.state(home).busy for home in {t["home"] for t in thoughts if "home" in t and int(t["id"]) in told}]
            if any(lock.locked() for lock in homes):
                self._hold(state, now)
                self._note(chat_id, "dropped", now)
                return _stopped(chat_id, "home_busy")
            for lock in homes:
                await home_locks.enter_async_context(lock)
            # A /forgetme, a reset or a pause of the group during the model call must stop a line built on
            # that note. All open notes: a new stronger note must not look like a withdrawn one.
            still_open = {int(t["id"]) for t in self._open_notes(chat_id, later, limit=self.store.thoughts.OPEN_MAX)}
            named = said_thought(raw)
            if (named and named not in still_open) or not {int(t["id"]) for t in thoughts} <= still_open:
                self._hold(state, now)
                self._note(chat_id, "dropped", now)
                if int(thoughts[0]["id"]) in still_open:
                    self._let_go(thoughts[0])
                return _stopped(chat_id, "note_withdrawn")
            quiet_until = state.told_quiet_until
            outcome = await self._speak(chat_id, raw, links=links, voice=voice, delivery=delivery)
            if outcome in (SpeakOutcome.SENT, True):
                # The day of the send (after the typing pauses of `_speak`): a tick that starts before midnight and
                # sends after it counts on the new day, so that day has no extra message.
                self._note(chat_id, "sent", time.time())
                # Under the locks: the next turn of a group sees its note as said.
                if delivery.partial:
                    # A draft tag can belong to a rejected bubble. Require a topic match inside the locked set.
                    heard = self._notes_told(" ".join(delivery.texts), thoughts)
                    told, how = [note for note in told if note in heard], "topic"
                await self._notes_said(told, how=how)
        if outcome in (SpeakOutcome.SENT, True):
            if voice is not None and voice.note is not None and voice.note.waking is not None:
                # The members of the notes that she told: she answers nobody here.
                members = {int(t.get("source_user_id") or 0) for t in thoughts if int(t["id"]) in told}
                self.ctx.keep_task(asyncio.create_task(late_voice(
                    self.bot, self.store, self.settings, state, chat_id, voice.note, members=members, quiet_until=quiet_until,
                    allowed=lambda: panel_state(self.settings, self.store, chat_id) == "on",
                )))
            # After the locks: it asks Jev, and no chat waits for that.
            await self._close_same_topic(told)
            if not told and not delivery.partial:
                self._let_go(thoughts[0])
            await self.store.run(self._mark_activities_told, chat_id, " ".join(delivery.texts), now, delivery.linked, shown)
            return True
        self._hold(state, now)
        self._note(chat_id, "dropped", now)
        if outcome is SpeakOutcome.REPEATED:
            # She told this topic before: its source is marked as told, so it does not come back.
            text = self._said_text(chat_id, raw)
            await self.store.run(self._mark_activities_told, chat_id, text, now)
            told = self._notes_told(text, thoughts)
            if told:
                await self._notes_said(told, how="topic")
                await self._close_same_topic(told)
            else:
                self._let_go(thoughts[0])
        # A failed send, an unchecked line or a deferred round was not her choice, so the note keeps its passes.
        elif outcome in (SpeakOutcome.DISCARDED, False):
            self._let_go(thoughts[0])
        return False

    def _ready_thoughts(self, chat_id: int, now: float, limit: int = 3) -> list[dict]:
        """The open notes that she can bring up now: a note that waits (`_note_waits`) is left out.

        A note that waits counts no pass and stays open. A waiting note does not take the place of another
        note, so all open notes are read, and the limit of the group notes (GROUP_NOTES_MAX) comes after.
        """
        rows = self._open_notes(chat_id, now, limit=self.store.thoughts.OPEN_MAX)
        # A note of a group waits on the lines of its member in that group (`home`).
        ready = [t for t in rows if not self._note_waits(int(t.get("home") or chat_id), t, now)]
        own = [t for t in ready if "home" not in t]
        picked = (own + [t for t in ready if "home" in t][:GROUP_NOTES_MAX])[:limit]
        if len(picked) < len(ready):
            trace_poll("Note selection", chat_id, "limited", chat=chat_id, ready=len(ready),
                       kept=len(picked), limit=limit, group_limit=GROUP_NOTES_MAX)
        else:
            forget_change("proactive", "Note selection", chat_id)
        return picked

    def _open_notes(self, chat_id: int, now: float, limit: int = 3) -> list[dict]:
        """`_thoughts` of the chat (at most `limit`). In an owner's private chat, then the open notes of her groups.

        Decision (2026-12-04): the private chat of an owner has little talk, so it has few notes of its
        own; the owner already gets the names and the recent text of her groups there (`dm_groups`). A group
        note keeps its ID and its home chat: when she tells it or passes it here, `notes.said` or
        `notes.passed` changes the same row, so the group does not get it again. Each note goes through
        `store.thoughts.open` of its home chat, which hides the notes of /forgetme members, and through the
        muted names (`_thoughts`). No other private chat gets a group note.
        """
        rows = self._thoughts(chat_id, now, limit=limit)
        return rows + self._group_notes(now) if self._owner_private(chat_id) else rows

    def _group_notes(self, now: float) -> list[dict]:
        """The open notes of her groups, strongest first, each with its `home` chat and `group` title.

        Only of a group that lets her speak unprompted (`_chat_allowed`): a note keeps the gates of its group.
        """
        found: list[dict] = []
        for group in sorted(filter(self._chat_allowed, her_groups(self.settings))):
            found += [{**t, "home": group} for t in self._thoughts(group, now, limit=self.store.thoughts.OPEN_MAX)]
        found.sort(key=lambda t: (-int(t.get("motivation") or 0), -int(t.get("id") or 0)))
        titles = self.store.group_titles.known({t["home"] for t in found})
        for t in found:
            t["group"] = mask_muted(titles.get(t["home"], ""), self.settings.muted_names)
        return found

    def _note_waits(self, chat_id: int, thought: dict, now: float) -> bool:
        """True when the member of the note wrote in the last NOTE_TOPIC_QUIET_SECONDS about another topic.

        Decision (2026-11-29): when the member has just changed the topic, she does not bring the
        old topic back at once. A note with no member, or with a member line near the note
        (`near_text.same_topic`), does not wait. An unreadable history makes the note wait.
        """
        member = int(thought.get("source_user_id") or 0)
        if member <= 0:
            return False
        try:
            rows = self.store.messages.recent_of_user(chat_id, member, _NOTE_MEMBER_LINES)
        except (sqlite3.Error, OSError) as exc:
            self._log.warning("Proactive member lines read unavailable chat=%s error=%s; the note waits",
                              chat_id, type(exc).__name__)
            return True
        fresh = [r for r in rows if now - int(r.get("ts") or 0) < NOTE_TOPIC_QUIET_SECONDS]
        if not fresh:
            return False
        note = str(thought.get("text") or "")
        if any(same_topic(note, str(r.get("text") or "")) for r in fresh):
            return False
        trace(
            "proactive", "note waits", chat=chat_id, thought=thought.get("id"), member=member,
            reason="the member talks about another topic", lines=len(fresh),
            quiet_seconds=int(now - max(int(r.get("ts") or 0) for r in fresh)), wait_seconds=NOTE_TOPIC_QUIET_SECONDS,
        )
        return True

    async def _gate_open(self, chat_id: int) -> bool:
        """PROACTIVE_JEV_GATE: Jev reads the end of a group before the model call.

        The gate closes only on a low score: a line from her is then very unlikely (she
        decides). A private chat, no key or a failed call keeps it open.
        """
        if not self.settings.proactive_jev_gate or is_private_chat(chat_id):
            return True
        bot_id = int(getattr(self.ctx, "bot_id", 0) or 0)
        score = await proactive_gate_score(self.store, self.settings, chat_id, bot_id)
        is_open = score is None or score >= PROACTIVE_GATE_MIN
        log_event(
            self._log, "Proactive gate chat=%s kind=%s score=%s open=%s", chat_id, self.settings.proactive_kind,
            "none" if score is None else f"{score:.2f}", "yes" if is_open else "no",
        )
        return is_open

    def _let_go(self, thought: dict) -> None:
        """Only the strongest note counts a pass: the others were not her reason to stay quiet."""
        try:
            notes.passed(self.store, int(thought["id"]))
        except (sqlite3.Error, OSError) as exc:
            self._log.warning("Proactive thought pass not saved thought=%s: %s", thought.get("id"), exc)

    def _told_by(self, chat_id: int, raw: str, thoughts: list[dict]) -> tuple[list[int], str]:
        """The IDs of the notes that her message tells, and how: the note that she named (`tag`), else the notes that its
        text tells (`topic`, `_notes_told`)."""
        named = said_thought(raw)
        if named in {int(t["id"]) for t in thoughts}:
            return [named], "tag"
        return self._notes_told(self._said_text(chat_id, raw), thoughts), "topic"

    @staticmethod
    def _notes_told(text: str, thoughts: list[dict]) -> list[int]:
        """The IDs of the notes that `text` tells (`near_text.repeats_topic`)."""
        if not text:
            return []
        return [int(t["id"]) for t in thoughts if repeats_topic(text, str(t.get("text") or ""))]

    async def _notes_said(self, note_ids: list[int], *, how: str) -> None:
        """Close each note that she told. `how` (`_told_by`) is for the debug line of `notes.said`."""
        for note_id in note_ids:
            await self._close(note_id, self.store.run(notes.said, self.store, note_id, how=how))

    async def _close_same_topic(self, note_ids: list[int]) -> None:
        """After `_notes_said`: close the other notes of the member of each note on its topic (Jev)."""
        for note_id in note_ids:
            await self._close(note_id, notes.close_same_topic(self.store, self.settings, note_id))

    async def _close(self, note_id: int, job: Awaitable[Any]) -> None:
        try:
            await job
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            # RuntimeError: the store executor was shut down.
            self._log.warning("Proactive thought close not saved thought=%s error=%s", note_id, type(exc).__name__)

    def _hold(self, state: Any, now: float) -> None:
        """Wait before she looks again. Ticks are short, so a pass must not repeat each tick."""
        wait = self.settings.proactive_pass_wait * random.uniform(0.75, 1.5)
        state.proactive_wait_until = now + wait

    def _set_wake(self, chat_id: int, hours: float | None, now: float) -> None:
        """She picks when to look again. It can only add to the wait, and every gate still applies."""
        if hours is None:
            return
        bounded = min(max(hours, _WAKE_MIN_HOURS), _WAKE_MAX_HOURS)
        log_event(self._log, "Wake set chat=%s hours=%.1f", chat_id, bounded)
        try:
            self.store.plans.put(_WAKE_KIND, str(chat_id), payload=f"{int(now + bounded * 3600)},{int(now)}")
        except (sqlite3.Error, OSError) as exc:
            self._log.warning("Proactive wake not saved chat=%s: %s", chat_id, exc)

    def _saved_wake(self, chat_id: int, last_human_ts: int) -> float:
        """Her wake, kept over a restart. It was for a quiet chat, so it ends when someone talks."""
        try:
            row = self.store.plans.get(_WAKE_KIND, str(chat_id))
            if not row:
                return 0.0
            until, set_at = str(row["payload"]).split(",")
            return float(until) if last_human_ts <= int(set_at) else 0.0
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            self._log.info("Proactive wake read unavailable chat=%s error=%s", chat_id, type(exc).__name__)
            return 0.0

    async def _snapshot(self, chat_id: int, now: float) -> dict[str, Any]:
        """判断要用到的全部事实。读不出来的地方各自 fail-closed。

        The store reads run on the store thread (`Store.run`), so the event loop serves the other
        chats meanwhile. The chat state is in memory and is read here, on the loop.
        """
        stored = await self.store.run(self._stored_facts, chat_id, now)
        state = self.ctx.state(chat_id)
        return {
            "last_human_ts": stored["last_human_ts"],
            "last_bot_ts": stored["last_bot_ts"],
            "bot_msgs_today": stored["bot_msgs_today"],
            "thoughts_today": stored["thoughts_today"],
            "wait_until": max(state.proactive_wait_until, stored["saved_wake"]),
            "open_thoughts": stored["open_thoughts"],
            "asleep": stored["asleep"],
            "pending": len(state.pending),
            "window_over": stored["window_over"],
            "budget_over": stored["budget_over"],
            "last_reply": state.last_reply,
            "unanswered": stored["unanswered"],
        }

    def _stored_facts(self, chat_id: int, now: float) -> dict[str, Any]:
        """The facts of `_snapshot` that come from the store. Blocking: call it through `Store.run`."""
        last_human_ts = self._last_human_ts(chat_id)
        return {
            "last_human_ts": last_human_ts,
            "last_bot_ts": self._last_bot_ts(chat_id),
            "bot_msgs_today": self._said_today(chat_id, now),
            "thoughts_today": self._thought_today(chat_id, now),
            "saved_wake": self._saved_wake(chat_id, last_human_ts),
            "open_thoughts": len(self._open_notes(chat_id, now)),
            "asleep": self._asleep(now),
            "window_over": self._over_window(chat_id, now),
            "budget_over": self._over_budget(now),
            "unanswered": self._unanswered(chat_id, last_human_ts),
        }

    def _unanswered(self, chat_id: int, last_human_ts: int) -> bool:
        """In a private chat: her last first message (or a 403) came after the owner's last line."""
        if not is_private_chat(chat_id):
            return False
        try:
            row = self.store.plans.get(_DM_SENT_KIND, str(chat_id))
            sent_at = int(str(row["payload"])) if row else 0
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            self._log.info("Proactive private send read unavailable chat=%s error=%s; sent is assumed", chat_id, type(exc).__name__)
            return True
        # Strictly after: a line in the same second as her first bubble counts as an answer.
        return sent_at > 0 and sent_at > last_human_ts

    def _last_human_ts(self, chat_id: int) -> int:
        """群里最后一句人话的时间戳。

        只往前翻 ``HUMAN_LOOKBACK`` 条：她一个人连着说了好几句的群，翻不到人话
        本来也就等于这屋里没人。翻不动就当没有。
        """
        bot_id = int(getattr(self.ctx, "bot_id", 0) or 0)
        try:
            rows = self.store.messages.recent(chat_id, HUMAN_LOOKBACK)
        except (sqlite3.Error, OSError) as exc:
            self._log.info("Proactive chat messages read unavailable chat=%s: %s", chat_id, exc)
            return 0
        for row in reversed(rows):
            if int(row.get("user_id") or 0) != bot_id:
                return int(row.get("ts") or 0)
        return 0

    def _newest_row(self, chat_id: int) -> int | None:
        """The ID of the newest stored row of the chat (0: no row), or None when it cannot be read."""
        try:
            rows = self.store.messages.recent(chat_id, 1)
        except (sqlite3.Error, OSError) as exc:
            self._log.warning("Proactive chat messages read unavailable chat=%s: %s", chat_id, type(exc).__name__)
            return None
        return int(rows[-1].get("id") or 0) if rows else 0

    def _lines_after(self, chat_id: int, mark: int) -> int:
        """The lines of others stored in the chat after the row `mark` (up to `HUMAN_LOOKBACK`).

        A read that fails counts as one line: she does not speak on facts that she cannot read.
        """
        bot_id = int(getattr(self.ctx, "bot_id", 0) or 0)
        try:
            rows = self.store.messages.recent(chat_id, HUMAN_LOOKBACK)
        except (sqlite3.Error, OSError) as exc:
            self._log.warning("Proactive chat messages read unavailable chat=%s: %s; a new line is assumed",
                           chat_id, type(exc).__name__)
            return 1
        return sum(1 for row in rows if int(row.get("id") or 0) > mark and int(row.get("user_id") or 0) != bot_id)

    def _last_bot_ts(self, chat_id: int) -> int:
        """她自己在这个群最后一条消息的时间戳；没说过是 0。

        读不出来当作「刚说过」：冷却是防她刷屏的，算不准就别开口。
        """
        bot_id = int(getattr(self.ctx, "bot_id", 0) or 0)
        if not bot_id:
            return int(time.time())
        try:
            times = self.store.messages.bot_message_times(chat_id, bot_id, 0)
        except (sqlite3.Error, OSError) as exc:
            self._log.info("Proactive bot messages read unavailable chat=%s: %s", chat_id, exc)
            return int(time.time())
        return int(times[-1]) if times else 0

    def _said_today(self, chat_id: int, now: float) -> int:
        """今天在这个群已经主动开口过几次。

        Counts sent attempts, not model calls: a pass must not use up her daily cap.
        """
        try:
            return self.store.counters.get(chat_id, self._outcome_counter("sent", now))
        except (sqlite3.Error, OSError) as exc:
            self._log.info("Proactive daily count read unavailable chat=%s: %s; the cap is assumed", chat_id, exc)
            # The cap of this chat type: a private chat has its own cap, which can be the higher one.
            settings = self.settings
            cap = settings.proactive_owner_dm_daily_cap if is_private_chat(chat_id) else settings.proactive_daily_cap
            return cap or 1

    def _thought_today(self, chat_id: int, now: float) -> int:
        """Model calls spent on thinking about speaking today, by ``llm_calls`` kind."""
        settings = self.settings
        try:
            rows = self.store.llm.usage_by_kind_since(
                day_start(now, local_zone(settings)), chat_id
            )
        except (sqlite3.Error, OSError) as exc:
            self._log.info("Proactive think count read unavailable chat=%s: %s; the cap is assumed", chat_id, exc)
            return settings.proactive_think_cap
        kind = settings.proactive_kind
        for row in rows:
            if str(row.get("kind", "")) == kind:
                return int(row.get("requests") if "requests" in row else (row.get("calls") or 0))
        return 0

    def _asleep(self, now: float) -> bool:
        """她这会儿是不是在睡。

        ``planner.sleep_state`` 读计划失败时返回 False（把「读不到」当「醒着」）
        —— 对入站回复无所谓，有人叫她她总得应；主动开口不能这么大方：这里任何
        异常都当成睡着，宁可一天不说话（``planner.asleep_for_own_time``）。
        """
        return asleep_for_own_time(self.store, self.settings, now, job="Proactive", logger=self._log)

    def _over_window(self, chat_id: int, now: float) -> bool:
        """短窗/长窗条数额度是否已满（与 ``handlers.gates.window_counts`` 同口径）。"""
        room = self._window_room(chat_id, now)
        return room is not None and room < 1

    def _idle_prompt(
        self, chat_id: int, now: float, locale: str | None = None, thoughts: list[dict] | None = None,
        did: str = "", where: str = "", sources: PageSources | None = None,
    ) -> str:
        """给模型说清楚「现在是什么情况」：没人叫她，她可以说话，也可以不说。

        It reads the facts of the chat; `own_prompts.group_task` or `dm_task` writes the text.
        `did` is what she did lately and `where` is where she is, as a reply has them (`HerState`, read by
        `her_state.build` in `_compose`).
        """
        loc = normalize_locale(locale) if locale else current_locale()
        silence = now - self._last_human_ts(chat_id)
        lines = self._recent_lines(chat_id, sources=sources)
        muted = self.settings.muted_names
        recent_bot = self._recent_bot_topics(chat_id)
        recent = self._member_lines_recent(chat_id, now)

        hint = opening_hint(self._opening_lines(chat_id, now))
        did = "\n\n".join(f"({part})" for part in (did, where, hint) if part)
        if is_private_chat(chat_id):
            return dm_task(lines, recent_bot, silence, loc, thoughts, f"\n\n{did}" if did else "", muted, recent)
        return group_task(lines, recent_bot, silence, loc, thoughts, did, muted, recent)

    def _openings(self, chat_id: int, now: float) -> list[tuple[int, list[int]]]:
        """Each space-separated entry is timestamp:row,row. Expired entries leave on the next write."""
        row = self.store.plans.get(_OPENING_KIND, str(chat_id))
        entries = []
        payload = str(row.get("payload") or "") if row else ""
        for entry in payload.split():
            stamp, _, values = entry.partition(":")
            if not stamp.isdecimal() or len(stamp) > 12 or not 0 <= int(now) - int(stamp) <= _OPENING_AGE:
                continue
            ids = [int(i) for i in values.split(",") if i.isdecimal() and len(i) <= 19 and 0 < int(i) < 2**63]
            if ids:
                entries.append((int(stamp), ids))
        return entries

    def _save_opening(self, chat_id: int, now: float, rows: list[int]) -> None:
        if not rows:
            return
        try:
            kept = []
            left = _OPENING_ROWS
            for stamp, ids in [(int(now), rows), *self._openings(chat_id, now)]:
                if len(ids) > left:
                    break
                kept.append(f"{stamp}:" + ",".join(map(str, ids)))
                left -= len(ids)
            self.store.plans.put(_OPENING_KIND, str(chat_id), payload=" ".join(kept))
        except (sqlite3.Error, OSError) as exc:
            self._log.warning("Opening IDs not saved chat=%s error=%s", chat_id, type(exc).__name__)

    def _opening_lines(self, chat_id: int, now: float) -> list[str]:
        """Resolve sent rows under the current chat, reset, opt-out and muted name rules."""
        bot_id = int(getattr(self.ctx, "bot_id", 0) or 0)
        try:
            entries = self._openings(chat_id, now)
            if not entries or not bot_id:
                return []
            messages = self.store.messages
            boundary = messages.context_reset_boundary(chat_id)
            ids = tuple(i for _, group in entries for i in group)
            rows = messages.visible(chat_id, len(ids), read="opening", sender=bot_id, row_ids=ids)
            shown = {r["id"]: r for r in rows if not boundary.hides(r)}
            if not shown:
                return []
            answers = [
                (r["id"], r["reply_to_id"], member_parts(r)[0])
                for r in messages.visible(chat_id, _MEMBER_COUNT_ROWS, read="opening_answers")
                if r["id"] > min(ids) and r["user_id"] != bot_id and not boundary.hides(r)
                and not mentions_muted(r["text"], self.settings.muted_names)
            ]
        except (sqlite3.Error, OSError) as exc:
            self._log.warning("Opening history unavailable chat=%s error=%s", chat_id, type(exc).__name__)
            return []
        lines = []
        for stamp, group in entries:
            if not all(i in shown for i in group):
                continue
            mids = {shown[i]["message_id"] for i in group} - {0}
            text = " ".join(" ".join(shown[i]["text"] for i in group).split())
            text = mask_muted(text, self.settings.muted_names)
            text = re.sub(r"https?://\S+", "", text, flags=re.I).strip()[:_OPENING_CHARS]
            if not text or any(i > group[0] and (reply in mids or repeats_topic(words, text)) for i, reply, words in answers):
                continue
            day = datetime.fromtimestamp(stamp, local_zone(self.settings)).date()
            lines.append(f"- {day}: {text}")
        return lines

    def _member_lines_recent(self, chat_id: int, now: float) -> str:
        """The member lines of the last RECENT_WINDOW_SECONDS for her prompt (`own_prompts.member_count`).

        It reads the newest _MEMBER_COUNT_ROWS rows. When all of them are inside the window, the count is a floor.
        Only the count goes to the prompt, no text. A read that fails gives "an unknown number of messages".
        """
        bot_id = int(getattr(self.ctx, "bot_id", 0) or 0)
        try:
            rows = self.store.messages.recent(chat_id, _MEMBER_COUNT_ROWS)
        except (sqlite3.Error, OSError) as exc:
            self._log.info("Proactive member count unavailable chat=%s error=%s", chat_id, type(exc).__name__)
            return "an unknown number of messages"
        since = now - RECENT_WINDOW_SECONDS
        inside = [r for r in rows if int(r.get("ts") or 0) >= since]
        count = sum(1 for r in inside if int(r.get("user_id") or 0) != bot_id)
        return member_count(count, more=len(rows) >= _MEMBER_COUNT_ROWS and len(inside) == len(rows))

    def _her_message_repeated(self, chat_id: int, text: str, now: float) -> tuple[int, str] | None:
        """(age in seconds, text) of her message of the last OWN_REPEAT_SECONDS in this chat that `text`
        repeats (`near_text.repeats_topic`), or None. A store error raises. Blocking: call it through
        `Store.run`.

        The check of `is_novel_proactive` sees only her last 5 lines, so a line of hers from 7 hours before was
        outside it. Each row is compared, and each burst of her rows less than _BURST_SECONDS after its first row.
        """
        bot_id = int(getattr(self.ctx, "bot_id", 0) or 0)
        if not bot_id:
            return None
        rows = [
            r for r in self.store.messages.recent_of_user(chat_id, bot_id, _HER_LINES_READ)
            if now - int(r.get("ts") or 0) <= OWN_REPEAT_SECONDS
        ]
        bursts: list[tuple[int, list[str]]] = []
        for row in rows:
            ts, line = int(row.get("ts") or 0), str(row.get("text") or "")
            if repeats_topic(text, line):
                return (int(now - ts), line)
            if not bursts or ts - bursts[-1][0] >= _BURST_SECONDS:
                bursts.append((ts, []))
            bursts[-1][1].append(line)
        for ts, lines in bursts:
            earlier = " ".join(lines)
            if len(lines) > 1 and repeats_topic(text, earlier):
                return (int(now - ts), earlier)
        return None

    async def _speak(self, chat_id: int, raw: str, *, links: list[tuple[str, str]] | None = None,
                     voice: VoiceBox | None = None, delivery: Delivery | None = None) -> SpeakOutcome:
        """Send her first message: the parse, the topic check, then the send step.

        A sent first message in a private chat waits for an answer. The follow-up
        (`follow_up.FollowUpWorker._speak`) has its own check before the same send step. With `links` (the
        activities of her prompt), a [[link:ID]] of `raw` puts the page under its bubble
        (`her_state.attach_link`) after the topic checks, so the address does not count as words of the topic.
        """
        linked = chosen_link(raw, links, topic="proactive", chat_id=chat_id) if links else ""
        segments, index = self._bubbles(chat_id, raw, linked)
        if not segments:
            if linked:
                trace("proactive", "link lost", chat=chat_id, link=linked, reason="empty_after_parse")
            return SpeakOutcome.DISCARDED
        recent_bot = self._recent_bot_topics(chat_id, with_hidden=True)
        if not is_novel_proactive(segments[0], recent_bot):
            # The line is chat text: it goes to the debug log, not to app.log.
            self._log.info("Proactive line discarded chat=%s reason=same_topic_as_a_recent_line", chat_id)
            trace("proactive", "discarded", chat=chat_id, reason="same topic as a recent line", line=trace_text(segments[0]), her_last=trace_text(recent_bot[:3]))
            return SpeakOutcome.DISCARDED
        text = " ".join(segments)
        try:
            repeated = await self.store.run(self._her_message_repeated, chat_id, text, time.time())
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            # Not a repeat: nothing is marked as told. She does not send on lines that she cannot read.
            self._log.info("Proactive line discarded chat=%s reason=own_lines_unreadable error=%s", chat_id, type(exc).__name__)
            trace("proactive", "discarded", chat=chat_id, reason="her lines of the last 24 hours cannot be read",
                  error=type(exc).__name__)
            return SpeakOutcome.UNCHECKED
        if repeated is not None:
            age, earlier = repeated
            self._log.info("Proactive line discarded chat=%s reason=repeats_her_message age_seconds=%d", chat_id, age)
            trace("proactive", "discarded", chat=chat_id, reason="repeats her message of the last 24 hours",
                  age_seconds=age, window_seconds=OWN_REPEAT_SECONDS, line=trace_text(text), her_message=trace_text(earlier))
            return SpeakOutcome.REPEATED
        note = voice.note_for(segments, **self._parse_options(chat_id)) if voice is not None else None
        words = segments
        url = dict(links)[linked] if linked and links else ""
        if url:
            segments = attach_link(words, url, index)
        if not is_private_chat(chat_id):
            # The rate window holds for the whole message: the bubbles go out together
            # or not at all, so a message is never
            # cut by the window. `_max_bubbles` keeps a message small enough for an empty window.
            room = self._window_room(chat_id, time.time())
            if room is not None and len(segments) > room:
                self._log.info("Proactive round deferred chat=%s reason=rate_window bubbles=%d room=%d",
                               chat_id, len(segments), max(room, 0))
                return SpeakOutcome.DEFERRED
        if delivery is None:
            delivery = Delivery(PageSources.for_chat(self.ctx, chat_id))
        delivery.selected_page = url
        outcome, started = await self._send(chat_id, segments, voice=note, delivery=delivery)
        if outcome is SpeakOutcome.SENT:
            if url:
                if any(has_page(text, url) for text in delivery.texts):
                    delivery.linked = linked
                    if segments != words:
                        log_event(self._log, "Proactive link added chat=%s link=%s", chat_id, linked)
                # The send stops at the first rejection. An added address is not part of the topic.
                delivery.texts = words[:len(delivery.texts)]
            self._mark_dm_sent(chat_id, started)
            self._save_opening(chat_id, started, delivery.row_ids)
        return outcome


