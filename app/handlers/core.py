"""Message handlers: decide when the bot speaks, and how."""

from __future__ import annotations

import asyncio
import contextlib
import enum
import html
import ipaddress
import logging
import math
import random
import sqlite3
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

try:
    from datetime import UTC
except ImportError:
    UTC = timezone.utc  # noqa: UP017 - Python 3.10 compatibility
from typing import Any
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.enums import ChatAction, ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Message,
    MessageReactionUpdated,
    ReactionTypeEmoji,
    TelegramObject,
)

from .. import chat_settings, notes
from ..access import chat_allowed, is_group_chat, is_private_chat
from ..canned import pick as canned_pick
from ..clip_frames import FFMPEG_SEM, own_sound
from ..config import Settings, local_zone
from ..cost import day_spend, day_start
from ..db import Store
from ..decide import (
    ArousalTracker,
    RepeatDetector,
    is_good_night,
    is_question,
    is_shutup_directive,
)
from ..events import log_event, raised_at
from ..feelings import end_quiet, quiet_left, start_quiet
from ..health import (
    health_alert_plan,
    health_alert_text,
    health_recovered_text,
)
from ..i18n import (
    CANNED_I18N,
    DEFAULT_LOCALE,
    current_locale,
    get_chat_locale,
    locale_from_text,
    normalize_locale,
    set_context_locale,
)
from ..i18n import t as i18n_t
from ..input_checks import thought_text_blocked
from ..llm import LLMClient, error_text, reply_pictures
from ..llm_types import LLMError
from ..media import harvest_animation, harvest_sticker, sticker_line
from ..memory import MemoryWorker
from ..messages import (
    ANONYMOUS_BOT_ID,
    actor_id,
    addressed_other_bot,
    chat_type_of,
    display_name,
    group_event,
    is_anonymous_sender,
    is_at_bot,
    is_bare_call,
    is_named_bot,
    is_reply_to_bot,
    is_statement,
    stored_kind,
    topic_of,
    without_forgotten_answered,
    without_forgotten_forward,
    without_forgotten_pin,
)
from ..names import FoldedMutedNames, mask_muted
from ..near_text import repeats_topic
from ..outbound import prepare_text
from ..pacing import Pacing
from ..persona import (
    ack_bucket,
    ack_recent,
    ack_remember,
    normalize_reaction,
    pick_ack_reaction,
    reaction_repeat,
    reaction_weight,
)
from ..price_hook import match_hardware_benchmarks
from ..quotes import NO_NAME, Quote, build_quote, clip, describe_attachment, poll_line, user_name
from ..refusal import Refusal
from ..say_across import TARGET_BUSY, SaySender
from ..speech import ja_style, spoken_text, synthesize_ja, synthesize_speech, transcribe_voice
from ..sticker_note import StickerNow, talking_about
from ..textutil import emoji_of, first_pause
from ..tg_errors import TELEGRAM_ERRORS
from ..tools import TOOLS_RAN, PageSources
from ..trace import in_turn, trace
from ..trace import text as trace_text
from ..voice import VoiceNote, caption_of
from ..watch import Watched, watch_thought_jobs, watch_thought_text
from . import batching, game_transport, gates, reading, record, sending
from .anchors import Anchor, choose_anchor, default_anchor
from .bg import (
    STOP_OFFER_NOTE,
    keep_task,
    maybe_unpin_channel_post,
    spawn_closure,
    spawn_memory,
    spawn_sticker_tag,
)
from .cards import card_html
from .commands import Command
from .compose import (
    ChoseSilence,
    EmptyAnswer,
    ReplyContext,
    compose_reply,
    enrich_quote_from_store,
    guard_empty,
)
from .diag import on_id as _mod_on_id
from .diag import on_metrics as _mod_on_metrics
from .diag import on_optimize as _mod_on_optimize
from .diag import on_ping as _mod_on_ping
from .diag import on_probe as _mod_on_probe
from .games import (
    on_choose_command,
    on_fortune_command,
    on_game_command,
    on_guess_command,
)
from .hub import router as hub_router
from .memory import router as memory_router
from .panel import build_panel_content, model_lines
from .panel import router as panel_router
from .reply_trace import Decision
from .reply_trace import note as note_decision
from .stats import HEALTH
from .stats import router as stats_router
from .stream import Streamer, compute_segment_delay
from .topic import reset_topic
from .whoami import router as whoami_router
from .world import router as world_router

log = logging.getLogger(__name__)

router = Router(name="chat")
fallback_router = Router(name="chat_fallback")

router.include_router(hub_router)
router.include_router(panel_router)
router.include_router(whoami_router)
router.include_router(memory_router)
router.include_router(stats_router)
router.include_router(world_router)
router.include_router(fallback_router)


class _DynamicFallbacks(list):
    """Dynamic localized fallbacks delegating to active locale canned catalog."""

    def __len__(self) -> int:
        cands = CANNED_I18N.get(current_locale(), {}).get("fallbacks") or CANNED_I18N.get(
            DEFAULT_LOCALE, {}
        ).get("fallbacks", ())
        return len(cands) if cands else super().__len__()

    def __getitem__(self, idx: Any) -> Any:
        cands = CANNED_I18N.get(current_locale(), {}).get("fallbacks") or CANNED_I18N.get(
            DEFAULT_LOCALE, {}
        ).get("fallbacks", ())
        if cands:
            return cands[idx]
        return super().__getitem__(idx)

    def __iter__(self) -> Any:
        cands = CANNED_I18N.get(current_locale(), {}).get("fallbacks") or CANNED_I18N.get(
            DEFAULT_LOCALE, {}
        ).get("fallbacks", ())
        if cands:
            return iter(cands)
        return super().__iter__()


_FALLBACKS = _DynamicFallbacks()

# In-process telemetry tracking consecutive failures and alert cooldowns.
_START_TIME: float = time.time()


@dataclass
class PendingTurn:
    """One recorded message waiting for the aggregation window to close."""

    message: Message
    row_id: int
    direct: bool
    quote: Quote | None
    media_kind: str
    text: str
    stored: str
    at: float = 0.0
    # True when a late line stopped the answer of this turn one time (`_let_go_for_late_line`):
    # a batch with such a turn is not stopped again.
    redone: bool = False
    # A good night to the group that she can answer in this night: the join gates do not stop it.
    good_night: bool = False


# These change what she keeps about a member, so a restart must not lose them.
_CATCHUP_COMMANDS = frozenset({"forgetme", "rememberme", "forget_id"})
# These only show something to the person who asks: no model call, no change, nothing deleted. One that waited for the
# start (`Backlog.WAITED`) runs in a private chat. Two runs of it do no harm: no row tells that a command ran.
_SHOWING_COMMANDS = frozenset({
    "start", "help", "menu", "ping", "id", "status", "whoami", "profile", "me", "stats", "metrics", "panel", "settings",
    "price", "world",
})
# A line older than this is backlog also while the process runs: after a network outage Telegram delivers all that
# it held. An answer after 10 minutes still fits the chat, and most outages are some lost polls of 75 seconds each.
# A restart has the same limit: the person who waits does not see what the reason of the silence was.
BACKLOG_AGE_SECONDS = 600.0
# In this time after the start, late lines are the usual backlog of the restart, and no WARN line tells them.
START_BACKLOG_SECONDS = 60.0


# She chose silence: same wait as when a member tells her to be quiet.
PASS_SILENCE_SECONDS = 600.0
# She passed on one line of an open chat: a short wait, not the silence of a closed exchange.
JOIN_PASS_SILENCE_SECONDS = 60.0


@dataclass
class _Answering:
    """A direct batch from the merge after its typing pause until its model answer is back.

    A direct line from a member of the batch that comes in this time stops the answer: the batch goes
    back to `pending`, and the flush of the new line answers all the lines in one reply
    (`_take_late_line`). This is not done when the model call ended (`answered`: the answer is paid for,
    and its `[[felt]]` can be applied), when the first bubble started to go out (`streamer`), when a
    tool that can write or send started (`tools`, `app.tools.TOOLS_RAN`), or when a turn of the batch
    already took a late line one time (`redone`): then the new line gets its own reply, as before.
    """

    members: frozenset[int]
    redone: bool
    at: float
    tools: list[str] = field(default_factory=list)
    streamer: Any = None
    compose: asyncio.Task | None = None
    # The `took` of `compose_reply`: it has the key `model` when the model call returned or raised.
    took: dict[str, float] = field(default_factory=dict)
    late: bool = False
    released: asyncio.Event = field(default_factory=asyncio.Event)

    def why_not(self) -> str:
        """Empty when a late line can stop this answer; else the reason that it cannot."""
        if self.redone:
            return "redone"
        if "model" in self.took or (self.compose is not None and self.compose.done()):
            return "answered"
        if self.tools:
            return "tool_ran"
        if self.streamer is not None and (self.streamer.started or self.streamer.message_id):
            return "on_screen"
        return ""


def _close_answering(state: ChatState, answering: _Answering) -> None:
    if state.answering is answering:
        state.answering = None
    answering.released.set()


@dataclass
class ChatState:
    """Per-chat pacing bookkeeping."""

    # When she last spoke and the counters that limit how often: one writer, `app/pacing.py`.
    _pacing: Pacing = field(default_factory=Pacing)
    busy: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Held while a voice message of the chat is read (`_transcribe_voice_attachment`).
    sound: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: list[PendingTurn] = field(default_factory=list)
    flush_task: asyncio.Task | None = None
    # Flushes that have started: one composing or sending, others waiting for
    # `busy`. flush_task is cleared when a flush starts, so a topic reset
    # needs this set to reach them all.
    active_flushes: set[asyncio.Task] = field(default_factory=set)
    # The turns of each flush of `active_flushes`: an echo does not repeat a line that she is answering.
    flush_turns: dict[asyncio.Task, batching.CancelRestore] = field(default_factory=dict)
    # Bumped by /new. A flush started under an older value must not answer.
    topic_gen: int = 0
    # Link -> the time a prompt of this chat last carried it as watched (`_mark_watched_link`).
    watched_links: dict[str, float] = field(default_factory=dict)
    shared_pages: dict[str, tuple[float, str]] = field(default_factory=dict, repr=False)
    # Set while a flush is in its typing pause, until its merge (`_merge_after_pause`) takes
    # the turns that arrived. Another flush of the chat waits for it before it takes a batch.
    merge_open: asyncio.Event | None = None
    # Set while a direct batch is answered, from its merge to its model answer (`_Answering`).
    answering: _Answering | None = None
    self_title: str = ""
    self_title_at: float = 0.0
    pending_title_notice: str = ""
    last_ack: str = ""
    ack_history: dict[int, list[tuple[float, str]]] = field(default_factory=dict)
    # Previous welcome timestamp in chat bounding rapid consecutive greeting triggers.
    # Prevents welcome message spam when multiple members join consecutively.
    last_welcome: float = 0.0
    # Previous budget alert timestamp in chat, managed as ephemeral state.
    # Maintained in memory to avoid polluting persistent telemetry store.
    cost_alert_at: float = 0.0
    # Recent human message timestamps within 120s window detecting burst activity.
    human_msg_times: list[float] = field(default_factory=list)
    # Repetition detector triggering fun echoes when 2 users send identical text.
    repeat_detector: RepeatDetector = field(default_factory=RepeatDetector)
    # The ID and the text of the newest message of a member, "" for a message with no text (a photo, a sticker, a
    # poll). An echo goes out only while this is its line.
    newest: tuple[int, str] = (0, "")
    # The ID of the newest message of a member in each forum topic (`topic_of`): a late voice message reads it.
    newest_in: dict[int, int] = field(default_factory=dict)
    # The ID of a voice message with no caption -> the ID of her text with its words (`voice.late_voice`). Unpersisted.
    spoken: dict[int, int] = field(default_factory=dict)
    # Real-time emotional arousal and group vibe tracker measuring excitation levels.
    arousal_tracker: ArousalTracker = field(default_factory=ArousalTracker)
    # Timestamp of latest human message used for icebreaker silence detection.
    last_human_msg: float = 0.0
    # Silence deadline timestamp suppressing interjections following shutup directives.
    silence_until: float = 0.0
    # The end of a silence that a member asked for. A pass of hers also sets `silence_until`: that holds her
    # joins, and an echo is not a join, so only this one stops an echo.
    told_quiet_until: float = 0.0
    # She passed on a good night: the next one waits until then, so a row of them is not a row of model calls.
    good_night_hold_until: float = 0.0
    # Last strong feeling in chat for decaying in-memory mood tint.
    # Format: (felt, timestamp, user_id, user_name). Unpersisted, decays in ~30m.
    last_felt: tuple[str, float, int, str] | None = None
    # Her quiet time toward a member: user ID -> Unix time until which she does not answer
    # that member. She chose it with [[quiet:N]]. By user ID only, no name. Unpersisted.
    quiet_until: dict[int, float] = field(default_factory=dict)
    # Unix time before which she does not think about speaking again. Unpersisted.
    proactive_wait_until: float = 0.0
    # Messages from members that reached the reply path (`_handle`), and the ones of them that were
    # direct to her. They only go up: a join compares them before and after its model call.
    lines_in: int = 0
    direct_in: int = 0
    # Unix time until which the hint "this exchange ended" stays valid. Unpersisted.
    stop_offer_until: float = 0.0
    # Join-or-pass: the local odds and the time of the last Jev check.
    join_odds: float = 0.0
    join_open: bool = True
    last_join_check: float = 0.0
    # Rises when a pass or a recheck happens, so a slow closure check can see that it is old.
    closure_gen: int = 0
    # Recent photo messages in chat (message, kind, timestamp) for unquoted photo questions
    recent_photos: list[tuple[Message, str, float]] = field(default_factory=list)
    # The same for stickers. A line just after a sticker is often about it.
    recent_stickers: list[tuple[Message, str, float]] = field(default_factory=list)

    @property
    def pacing(self) -> Pacing:
        """The pacing record of this chat. Report an event to it; it is the only writer of the values below."""
        return self._pacing

    # The pacing values, read-only. Write them through `pacing` (`note_reply`, `note_own_line`, ...).
    last_reply = property(lambda self: self._pacing.last_reply)
    hour_start = property(lambda self: self._pacing.hour_start)
    hour_count = property(lambda self: self._pacing.hour_count)
    direct_hour_count = property(lambda self: self._pacing.direct_hour_count)
    hour_seen = property(lambda self: self._pacing.hour_seen)
    since_reply = property(lambda self: self._pacing.since_reply)
    interject_streak = property(lambda self: self._pacing.interject_streak)
    last_interject = property(lambda self: self._pacing.last_interject)

    def note_human_msg(self, at: float) -> None:
        """记录人类发言时刻，用于群速爆发感知。"""
        cutoff = time.time() - 120.0
        self.human_msg_times = [t for t in (*self.human_msg_times, at) if t >= cutoff]

    def is_chat_burst(self, threshold: int, window: float = 60.0) -> bool:
        """判断过去 window 秒内人类发言是否达到爆发阈值（人类正在快速对聊）。"""
        if threshold <= 0:
            return False
        now = time.time()
        cutoff = now - window
        count = sum(1 for t in self.human_msg_times if t >= cutoff)
        return count >= threshold


# Keep at most this many idle chats. Work in progress can exceed the limit.
_MAX_CHAT_STATES = 512
# Bounds active user cache size while individual user emoji histories are capped at 8.
_MAX_ACK_USERS = 512


@dataclass
class AppContext:
    settings: Settings
    store: Store
    llm: LLMClient
    memory: MemoryWorker
    bot_id: int = 0
    # Set again just before polling. Messages dated before this are backlog (`backlog_of`).
    started_at: float = field(default_factory=time.time)
    # When a WARN line last told that messages come late (`_handle`).
    late_warned_at: float = 0.0
    bot_name: str = "机器人"
    bot_username: str = ""
    can_read_all_group_messages: bool = True
    pending_joins: dict[int, asyncio.Task] = field(default_factory=dict)
    states: dict[int, ChatState] = field(default_factory=dict)
    # An idle state can still belong to a caller across an await. Keep its identity while it lives.
    # After appending a turn, the caller hands it back to the cache through _schedule_flush or
    # _flush_and_assess before releasing its reference.
    _evicted: WeakValueDictionary[int, ChatState] = field(
        default_factory=WeakValueDictionary, init=False, repr=False, compare=False,
    )
    unpin_disabled: set[int] = field(default_factory=set)
    proactive: Any = None
    # Her follow-ups in an owner's private chat (follow_up.FollowUpWorker); None when they are off.
    follow_up: Any = None
    embedding_session: Any = None
    # The address of the control app (PANEL_URL) when its server runs; else "". `control_api.start()` sets it.
    panel_app_url: str = ""
    # The registry of the background tasks, for a worker in a layer below this package (`proactive`).
    keep_task = staticmethod(keep_task)

    def state(self, chat_id: int) -> ChatState:
        state = self.states.get(chat_id)
        if state is None:
            state = self._evicted.pop(chat_id, None)
            if state is None:
                state = ChatState()
            self.states[chat_id] = state

        # A timer looks up its queue by chat ID alone. Keep the queue and its lock together.
        # If every other chat has work, try again on the next lookup, including a cache hit.
        excess = len(self.states) - _MAX_CHAT_STATES
        if excess > 0:
            idle = []
            for key, other in self.states.items():
                if key == chat_id or other.busy.locked() or other.pending or other.active_flushes:
                    continue
                if other.flush_task is not None and not other.flush_task.done():
                    continue
                idle.append(key)
                if len(idle) == excess:
                    break
            for key in idle:
                self._evicted[key] = self.states.pop(key)
        return state

    def answer_names(self) -> tuple[str, ...]:
        """Every spelling that should count as calling the bot by name.

        ``SELF_ALIASES`` stays out of here on purpose: it holds the bot's former
        *display* names for transcript role mapping. An alias can be a member's own
        username; then "@that name" in a group would count as a call to her.
        """
        names = [self.bot_name, *self.settings.bot_names]
        return tuple(dict.fromkeys(n for n in names if n))


def _say_elsewhere(ctx: AppContext, bot: Bot, sources: PageSources | None = None) -> SaySender:
    """The sender for `say_in_chat` (app/say_across.py): her line goes to another chat and into its history."""

    async def say(chat_id: int, text: str) -> bool | Refusal:
        # The caller already holds the source lock. Never wait for a busy destination.
        state = ctx.state(chat_id)
        if state.busy.locked():
            log.info("Line for another chat skipped chat=%s reason=busy", chat_id)
            return TARGET_BUSY
        # The owner invited this line. It can go out even when the window is full.
        async with state.busy:
            return await send(chat_id, text)

    async def send(chat_id: int, text: str) -> bool:
        try:
            sent = await prepare_text(text, sources).send(bot, chat_id)
        except TELEGRAM_ERRORS as exc:
            log.warning("Line for another chat not sent chat=%s: %s", chat_id, type(exc).__name__)
            return False
        log_event(log, "Said in another chat chat=%s chars=%d", chat_id, len(text))
        try:
            # kind="text", as a reply: the short reply window counts this line.
            ctx.store.messages.add_her(
                chat_id,
                ctx.bot_id,
                ctx.bot_name,
                text,
                kind="text",
                topic_id=topic_of(sent),
                message_id=int(getattr(sent, "message_id", 0) or 0),
            )
        except sqlite3.Error as exc:
            # The line is in the chat. Without the row she only does not remember it.
            log.warning("Line for another chat not recorded chat=%s: %s", chat_id, type(exc).__name__)
        return True

    return say


def _note_owner(turns: list[PendingTurn]) -> int:
    """The one member of this batch, as the owner of a note she keeps (set_reminder).

    A single sender can add a forward or poll to a request. A shared ID cannot identify a member for /forgetme.
    """
    if any(is_anonymous_sender(turn.message) for turn in turns):
        return 0
    ids = {actor_id(turn.message) for turn in turns}
    return ids.pop() if len(ids) == 1 and any(is_statement(turn.message) for turn in turns) else 0


# A private chat: a short line with no end punctuation ("Hey", "那个") is often followed by
# the real question a few seconds later (11-09: 7 s). It waits this much more than
# AGGREGATE_DELAY before she answers, so both lines get one reply.
PRIVATE_SHORT_LINE_WAIT = 4.0
_LINE_END = ("。", "！", "？", "!", "?", "~", "～")


def _short_open_line(text: str) -> bool:
    """2 to 12 characters and no end punctuation: probably more is coming."""
    line = (text or "").strip()
    return 2 <= len(line) <= 12 and not line.endswith(_LINE_END)


def _compute_same_speaker_burst_bonus(pending: list[PendingTurn], base_delay: float) -> float:
    """同人短时连发防抖延长（MaiBot typist_debounce）：同一群友在 5s 内连发多条时延长 0.8s 等待窗口。"""
    if base_delay < 2.0 or len(pending) < 2:
        return 0.0
    t_last = pending[-1]
    t_prev = pending[-2]
    uid_last = actor_id(t_last.message)
    uid_prev = actor_id(t_prev.message)
    if uid_last > 0 and uid_last == uid_prev and (t_last.at - t_prev.at) <= 5.0:
        return 0.8
    return 0.0


def _schedule_flush(ctx: AppContext, bot: Bot, chat_id: int, delay: float | None = None) -> None:
    """(Re)start the aggregation timer for one chat.

    Every new message pushes the deadline back, so a burst from three people
    turns into one answer instead of three. A chat that never goes quiet would
    push it back forever, so the oldest buffered line also caps the wait.

    An explicit `delay` skips that arithmetic. A batch put back by `_requeue`
    is waiting on a pacing gate rather than on the group going quiet, so it has
    to retry on the gate's own clock — and it may already be older than
    `aggregate_max_wait`, which would otherwise compute a zero delay.
    """
    state = ctx.state(chat_id)
    if state.flush_task is not None and not state.flush_task.done():
        state.flush_task.cancel()
    if delay is None:
        delay = ctx.settings.aggregate_delay
        # Adaptive debounce waiting 1.2s on short incomplete utterances (2-12 chars)
        # without terminal punctuation to avoid interrupting multi-line typing.
        if state.pending and delay > 0:
            last_t = state.pending[-1]
            if not last_t.direct and _short_open_line(last_t.text):
                delay += 1.2
            delay += _compute_same_speaker_burst_bonus(state.pending, ctx.settings.aggregate_delay)
        ceiling = ctx.settings.aggregate_max_wait
        if ceiling > 0 and state.pending:
            now = time.time()
            oldest = min(turn.at or now for turn in state.pending)
            delay = max(0.0, min(delay, ceiling - (now - oldest)))
    else:
        delay = max(gates.REQUEUE_MIN_DELAY, delay)
    task = asyncio.create_task(_flush_later(ctx, bot, chat_id, delay))
    state.flush_task = task
    keep_task(task)


# A watch that ends after her reply: one open note in the chat of the link, for her next reply
# to the member who shared it, a first message, or the follow-up of a private chat (proactive).
WATCH_THOUGHT_HOURS = 12
WATCH_THOUGHT_MOTIVATION = 4


def _think_after_reply(
    ctx: AppContext,
    chat_id: int,
    state: ChatState,
    turns: list[PendingTurn],
    link_running: dict[int, tuple[str, asyncio.Task]],
    topic_gen: int,
) -> None:
    """Start one background task for each link whose watch still ran when her reply went out.

    Call it only after a reply was delivered. One task for one member and one link in one
    chat (`watch.watch_thought_jobs`).
    """
    for turn in turns:
        entry = link_running.get(id(turn))
        if entry is None:
            continue
        if not ctx.settings.planner_enabled:
            # No reply reads open notes with the planner off.
            log_event(log, "Watch thought not stored chat=%s reason=planner_off", chat_id)
            continue
        url, task = entry
        mark = (chat_id, url, actor_id(turn.message))
        if mark in watch_thought_jobs:
            log_event(log, "Watch thought not stored chat=%s reason=duplicate", chat_id)
            continue
        watch_thought_jobs.add(mark)
        job = asyncio.create_task(
            _think_after_watch(ctx, chat_id, state, turn, url, task, topic_gen, mark, time.time()),
            name=f"watch-thought:{chat_id}",
        )
        keep_task(job)


def _keep_watch_thought(store: Store, chat_id: int, text: str, sharer: int, replied_at: float) -> str:
    """Store the note of a watch. Returns "" when it is stored, else the reason. Blocking: use Store.run."""
    # One transaction: a /forgetme or a reset in another thread comes before all of it, or after all of it.
    with store.transaction():
        # A new topic (/new, the hub and the panel button: topic.reset_topic) changes topic_gen and the boundary.
        if store.messages.context_reset_boundary(chat_id).ts >= replied_at:
            return "reset"
        if sharer > 0 and store.forgetme.opted_out(sharer):
            return "forgetme"
        # notes.add refuses the same text within a day, and a chat with Thoughts.OPEN_MAX open notes.
        stored = notes.add(
            store, chat_id, text, motivation=WATCH_THOUGHT_MOTIVATION,
            source_user_id=max(0, sharer), hours=WATCH_THOUGHT_HOURS, source="watch",
        )
    return "" if stored else "limit"


async def _think_after_watch(
    ctx: AppContext,
    chat_id: int,
    state: ChatState,
    turn: PendingTurn,
    url: str,
    task: asyncio.Task,
    topic_gen: int,
    mark: tuple[int, str, int],
    replied_at: float,
) -> None:
    """Wait for the watch, then keep its note as an open thought of this chat. Never raises.

    The note is web text (title, description, speech) and model text, so it passes
    `thought_text_blocked`. The thought belongs to the member who shared the link
    (`source_user_id`): a reply shows it only to that member, and `/forgetme` hides
    and deletes it. No thought after a reset of the chat (`/new` or the panel), for a
    member who used `/forgetme`, or when a later reply already had the watched link.
    `replied_at` is the time when her reply went out.
    """
    store = ctx.store
    try:
        try:
            # `wait` does not cancel the shared watch task and does not raise its result.
            await asyncio.wait([task])
            result = None if task.cancelled() or task.exception() is not None else task.result()
            sharer = actor_id(turn.message)
            reason = ""
            text = ""
            if not isinstance(result, Watched):
                reason = "no_result"
            elif state.topic_gen != topic_gen:
                reason = "reset"
            elif state.watched_links.get(url, 0.0) >= replied_at:
                reason = "already_said"
            else:
                text = watch_thought_text(mask_muted(display_name(turn.message), ctx.settings.muted_names), result)
                if thought_text_blocked(text):
                    reason = "blocked"
            if not reason:
                reason = await store.run(_keep_watch_thought, store, chat_id, text, sharer, replied_at)
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            # RuntimeError: the store executor was shut down.
            log.error("Watch thought not stored chat=%s reason=store error=%s", chat_id, type(exc).__name__)
            return
        trace(
            "reply", "Watch thought decision", chat=chat_id, sharer=sharer, reason=reason or "stored",
            waited=round(time.time() - replied_at, 1), chars=len(text), text=trace_text(text),
        )
        if reason:
            log_event(log, "Watch thought not stored chat=%s reason=%s", chat_id, reason)
        else:
            log_event(log, "Watch ended after the reply, thought stored chat=%s", chat_id)
    except Exception as exc:
        # One catch-all for this background task (AGENTS.md rule 3).
        log.error("Watch thought task stopped chat=%s error=%s", chat_id, type(exc).__name__)
    finally:
        watch_thought_jobs.discard(mark)


@in_turn("reply")
async def _flush_and_assess(ctx: AppContext, bot: Bot, chat_id: int) -> None:
    """Flush, then check the closure if she spoke. _flush has many return paths."""
    state = ctx.state(chat_id)
    before = state.last_reply
    await _flush(ctx, bot, chat_id)
    # Private chats are always direct, so the stop hint has no use there, and this check sends
    # no private text. (With PROACTIVE_DM_FOLLOW_UP, FollowUpWorker._topic_done does send the
    # end of an owner's private chat to the closure check.)
    if state.last_reply != before and is_group_chat(chat_id):
        spawn_closure(ctx, chat_id)


@in_turn("reply")
async def _flush_later(ctx: AppContext, bot: Bot, chat_id: int, delay: float) -> None:
    if delay > 0:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            trace("reply", "Flush timer cancelled", chat=chat_id)
            return
    try:
        await _flush_and_assess(ctx, bot, chat_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # The text and the traceback of an unknown exception can hold chat text: the type and the place only.
        log.error("Reply flush failed chat=%s error=%s at=%s", chat_id, type(exc).__name__, raised_at(exc))


async def _react(bot: Bot, chat_id: int, message_id: int, emoji: str, *, big: bool = False) -> bool:
    """Set a single emoji reaction on one message.

    Returns False when Telegram refuses, so the caller can fall back to text
    instead of dropping the turn.

    `big` 让表情放大播一次，目前只用在一个场合：模型被叫到时主动点的那个表情。
    ACK 走小号，免得每次被叫到都在群里放一遍大动画。
    """
    try:
        await bot.set_message_reaction(
            chat_id=chat_id,
            message_id=message_id,
            reaction=[ReactionTypeEmoji(emoji=emoji)],
            is_big=big,
        )
    except TelegramBadRequest as exc:
        # The emoji allow-list is fixed by Telegram, so an invented one lands
        # here.
        log.info("Reaction refused chat=%s message=%s emoji=%s: %s", chat_id, message_id, emoji, exc)
        return False
    except TELEGRAM_ERRORS as exc:
        log.warning("Reaction failed chat=%s message=%s: %s", chat_id, message_id, exc)
        return False
    return True


def _requeue(
    ctx: AppContext,
    bot: Bot,
    chat_id: int,
    state: ChatState,
    turns: list[PendingTurn],
    *,
    delay: float,
) -> None:
    """Put an unanswered batch back so a later flush answers it.

    A mention that lands inside the cooldown window used to disappear: the
    batch had already been taken off `pending`, and nothing put it back. Once
    it was put back, nothing re-armed the timer either, so in a group that had
    gone quiet the batch sat there until somebody else happened to speak.
    """
    state.pending[:0] = turns
    _schedule_flush(ctx, bot, chat_id, delay=delay)


async def _health_alert(ctx: AppContext, bot: Bot) -> None:
    """模型连续故障告警：给所有 owner 私聊通知。

    范式照 _cost_alert：health_alert_plan 放行后先置 last_alert_at 与 alerted，
    再遍历 sorted(ctx.settings.owner_ids) 逐个私聊。发送失败只记 log.info，
    保障主回复流程持续执行（Telegram 不允许 bot 主动私聊未发起过对话的人）。
    """
    settings = ctx.settings
    now = time.time()
    if not health_alert_plan(HEALTH.failures, HEALTH.last_alert_at, now):
        return
    HEALTH.last_alert_at = now
    HEALTH.alerted = True
    # Defensively read configuration using getattr to guard against mock objects.
    fallback_configured = bool(
        getattr(settings, "llm_fallback_model", "")
        and getattr(settings, "llm_fallback_base_url", "")
        and getattr(settings, "llm_fallback_api_key", "")
    )
    for owner_id in sorted(getattr(settings, "owner_ids", frozenset())):
        text = health_alert_text(
            HEALTH.failures,
            HEALTH.last_error,
            fallback_configured=fallback_configured,
            no_money=HEALTH.no_money,
            locale=chat_settings.owner_locale(ctx.store, owner_id),
        )
        try:
            await bot.send_message(owner_id, text)
        except TELEGRAM_ERRORS as exc:  # Alert failure does not interrupt reply workflow.
            log.info("Model failure alert to owner not sent owner=%s: %s", owner_id, exc)


async def _health_recovered(
    ctx: AppContext,
    bot: Bot,
    *,
    failures: int = 0,
    minutes: float = 0.0,
) -> None:
    """模型恢复通知：此前已触发告警、首次调用成功后通知 owner。"""
    settings = ctx.settings
    actual_failures = failures or getattr(HEALTH, "_last_recovered_failures", 0)
    if minutes <= 0.0:
        if HEALTH.last_alert_at > 0:
            minutes = max(0.1, (time.time() - HEALTH.last_alert_at) / 60.0)
        else:
            minutes = 0.0
    for owner_id in sorted(getattr(settings, "owner_ids", frozenset())):
        text = health_recovered_text(actual_failures, minutes, locale=chat_settings.owner_locale(ctx.store, owner_id))
        try:
            await bot.send_message(owner_id, text)
        except TELEGRAM_ERRORS as exc:  # Recovery notification failure does not interrupt reply workflow.
            log.info("Model recovery note to owner not sent owner=%s: %s", owner_id, exc)


def _spawn_pre_ack(bot: Bot, message: Message, chat_id: int) -> None:
    """被叫到时立刻挂「正在输入」，不等 `_flush` 那一串闸门。

    `_pre_typing` 要等 `_flush` 过完冷却/额度/窗口闸门、解析完引用锚点才轮得到，
    中间是若干次 DB 往返；这几百毫秒里群里是全静音的。这个只管发 Telegram 的
    打字动作、发完就走，不 await、不影响回复路径，纯装饰性，出错只记一行日志。
    """

    async def run() -> None:
        try:
            await bot.send_chat_action(
                chat_id,
                ChatAction.TYPING,
                message_thread_id=getattr(message, "message_thread_id", None),
            )
            trace("reply", "typing shown", chat=chat_id, site="pre_ack")
        except Exception as exc:
            log.warning("Early typing action failed chat=%s error=%s: %s", chat_id, type(exc).__name__, exc)

    task = asyncio.create_task(run())
    keep_task(task)


async def _pre_typing(bot: Bot, message: Message, chat_id: int, seconds: float, *, show: bool = True) -> None:
    """先挂上「正在输入」，再等一会儿。

    以前是一串消息进来后几秒内蹦出整段回答，节奏上像机器。把停顿放在模型开口
    之前，对方看到的就是「在读、在想、在打字」。

    With `show` False only the pause runs: nobody called her, and she can still choose to say nothing. The members
    then see "typing" when she has an answer (`_deliver`).
    """
    if show:
        await _type_for(bot, message, chat_id, seconds, site="pause")
    elif seconds > 0:
        await asyncio.sleep(seconds)


async def _type_for(bot: Bot, message: Message, chat_id: int, seconds: float, *, site: str) -> None:
    """Show "typing" and wait `seconds`."""
    if seconds <= 0:
        return

    async def send() -> None:
        try:
            await bot.send_chat_action(
                chat_id,
                ChatAction.TYPING,
                message_thread_id=getattr(message, "message_thread_id", None),
            )
        except TELEGRAM_ERRORS as exc:
            trace("reply", "typing not shown", chat=chat_id, site=site, error=type(exc).__name__)
            return
        trace("reply", "typing shown", chat=chat_id, site=site, pause_ms=int(seconds * 1000))

    # The action runs beside the pause, not before it: a slow call to Telegram (aiogram waits up to
    # 60 s) cannot make the pause longer than planned.
    action = asyncio.create_task(send())
    try:
        await asyncio.sleep(seconds)
    except asyncio.CancelledError:
        action.cancel()
        trace("reply", "typing stopped", chat=chat_id, site=site, why="cancelled")
        raise
    trace("reply", "typing stopped", chat=chat_id, site=site, why="pause_over")
    if action.done():
        action.result()
        return
    action.cancel()
    log.warning("Typing action not done at the end of the pause chat=%s pause_ms=%d", chat_id, int(seconds * 1000))


# The read of her admin title waits at most this many seconds. It runs during the typing pause.
# (2026-11-15: a read that failed after 4 s held a reply in a private chat.)
ADMIN_TITLE_READ_SECONDS = 3.0


async def _refresh_admin_title(bot: Bot, chat_id: int, state: ChatState) -> None:
    """Read the admin title on Telegram once an hour to keep the self card honest.

    Only in a group (a negative chat ID): a private chat has no admin title, so no read.
    The read waits at most `ADMIN_TITLE_READ_SECONDS`; a failed read gives a WARN line,
    and the title is read again at the next reply.
    """
    if is_private_chat(chat_id):
        return
    now = time.time()
    if now - state.self_title_at >= 3600:
        started = time.monotonic()
        try:
            async with asyncio.timeout(ADMIN_TITLE_READ_SECONDS):
                member = await bot.get_chat_member(chat_id, bot.id)
            new_title = (getattr(member, "custom_title", "") or "").strip()
            # Detect title updates and acknowledge dynamically.
            if state.self_title_at > 0.0 and new_title != state.self_title:
                if new_title and not state.self_title:
                    state.pending_title_notice = i18n_t("prompt_title_granted", title=new_title)
                elif not new_title and state.self_title:
                    state.pending_title_notice = i18n_t("prompt_title_revoked", title=state.self_title)
                elif new_title and state.self_title:
                    state.pending_title_notice = i18n_t("prompt_title_changed", old=state.self_title, new=new_title)
            state.self_title = new_title
            # Stamp the clock only after a real read. Stamping first meant a
            # single failure locked the title for a whole hour.
            state.self_title_at = now
        except Exception as exc:
            log.warning(
                "Admin title read unavailable chat=%s error=%s took=%d ms", chat_id, type(exc).__name__,
                int((time.monotonic() - started) * 1000),
            )


# The chat action "typing" lasts about 5 s on Telegram: a direct batch sends it again at this interval
# from the take of the batch to the first bubble.
TYPING_REPEAT_SECONDS = 4.5


async def _keep_typing(bot: Bot, message: Message, chat_id: int, done: Callable[[], bool]) -> None:
    """Send "typing" now and each `TYPING_REPEAT_SECONDS` until `done()` (the first bubble is out). The flush cancels it at its end.

    One debug line when it starts and one when it stops: the count of actions, the time and why
    (`first_bubble`: `done()` became true; `flush_end`: the flush cancelled it)."""
    started = time.monotonic()
    sent = failed = 0
    why = "first_bubble"
    try:
        while not done():
            try:
                await bot.send_chat_action(
                    chat_id, ChatAction.TYPING, message_thread_id=getattr(message, "message_thread_id", None),
                )
                sent += 1
                if sent == 1:
                    trace("reply", "typing shown", chat=chat_id, site="keep")
            except TELEGRAM_ERRORS:
                failed += 1
            await asyncio.sleep(TYPING_REPEAT_SECONDS)
    except asyncio.CancelledError:
        # The flush cancels this task at its end (the reply is out, or it stopped).
        why = "flush_end"
        raise
    finally:
        trace("reply", "typing stopped", chat=chat_id, site="keep", why=why, actions=sent, failed=failed,
              took_ms=int((time.monotonic() - started) * 1000))


async def _take_late_line(state: ChatState, chat_id: int) -> bool:
    """The `batch` stage, before the take: a direct line that came while a direct batch of its member is answered.

    A second direct line in a fast exchange got a second reply when it came after the merge of the first
    one. Now, when `state.answering` can still be stopped (`_Answering.why_not`), this stops its
    answer and waits until its turns are back in `pending`; the take after this has all the lines.
    The answer is stopped one time for the turns of a batch: `_let_go_for_late_line` marks them `redone`.

    Exits, each with one debug `Decision` of the stage `batch`:
    - `wait`, rule `late_line`: returns True after the other flush let its turns go.
    - `go`, rule `late_line_own_reply`: the answer cannot be stopped; returns False.
    No decision when no answer is open or no pending line is direct from one of its members.
    """
    answering = state.answering
    if answering is None:
        return False
    late = [t for t in state.pending if t.direct and actor_id(t.message) in answering.members]
    if not late:
        return False
    if not answering.late:
        why = answering.why_not()
        if why:
            note_decision(Decision("batch", "go", "late_line_own_reply", "late line gets its own reply", {
                "reason": why, "late": len(late),
            }), chat_id=chat_id)
            return False
        answering.late = True
        if answering.compose is not None:
            answering.compose.cancel()
    note_decision(Decision("batch", "wait", "late_line", "late line stops the answer", {
        "late": len(late), "after": round(time.monotonic() - answering.at, 1),
    }), chat_id=chat_id)
    await answering.released.wait()
    return True


def _let_go_for_late_line(
    state: ChatState, chat_id: int, answering: _Answering, restore: batching.CancelRestore, *, direct: bool,
    title_notice: str = "",
) -> None:
    """The other side of `_take_late_line`: the turns of this flush go back to `pending`, and nothing is sent.

    The turns are marked `redone`, so that the batch with them is not stopped again. The admin-title
    notice that this flush took goes back to `state`, for the reply that answers the turns.
    """
    for turn in restore.turns:
        turn.redone = True
    state.pending = list(restore.turns) + list(state.pending)
    if title_notice and not state.pending_title_notice:
        state.pending_title_notice = title_notice
    log_event(
        log, "Reply restarted chat=%s reason=late_line turns=%d after=%.1fs tools=%d",
        chat_id, len(restore.turns), time.monotonic() - answering.at, len(answering.tools),
    )
    record.record_reply(state, chat_id, record.ReplyExit.LATE_LINE, direct=direct)
    _close_answering(state, answering)


@dataclass(frozen=True)
class Answer:
    """The output of the `model` stage: the bubbles and the reaction of the answer, before the guards.

    After a failed model call of a direct batch it is the fallback line. `answered_by` and
    `by_fallback` name the provider ("" when no model answer recorded it).
    """

    segments: list[str]
    emotion: str | None
    quote_ref: Any
    reaction: str
    react_big: bool
    quote_ids: list[int]
    reply_prefixes: list[Any]
    answered_by: str
    by_fallback: bool
    # The sound for the first bubble, when she chose a voice message.
    voice: VoiceNote | None = None


@dataclass
class ReplyRun:
    """The state of one run of `_flush` (one reply): what the stages of `_flush` give to each other.

    Each group of fields below has the stage that writes it; the later stages only read it. A
    field with no default has no value before its stage: a read before that raises AttributeError.
    """

    # `_flush`, at its start. `settings` is the object of that moment, for the whole reply.
    ctx: AppContext
    bot: Bot
    chat_id: int
    settings: Settings
    state: ChatState
    current: asyncio.Task | None
    # `_take`. `batch` is written again by `_hold_links` and `_pause_and_merge` (a step of the
    # `batch` stage gives a new `Batch`), and the batch stage keeps `restore` and the link tables.
    # `direct` is the direct of the batch of the take until `_fix_batch` sets that of the final batch.
    batch: batching.Batch = field(init=False)
    taken_at: float = field(init=False)
    topic_gen: int = field(init=False)
    direct: bool = field(init=False)
    restore: batching.CancelRestore = field(init=False)
    # Watching a link calls the paid vision model, so it needs vision on as well.
    watch_links_on: bool = field(init=False)
    link_watch: dict[int, Watched] = field(default_factory=dict)
    link_partial: dict[int, tuple[int, int]] = field(default_factory=dict)
    link_tried: set[int] = field(default_factory=set)
    # Direct batch only: the watches that still ran when the batch was answered (turn id -> (link, task)).
    link_running: dict[int, tuple[str, asyncio.Task]] = field(default_factory=dict)
    # True from the first bubble or reaction that went out. The streamer (`on_first_sent`), the
    # `model` stage (a failed call after a streamed bubble) and the `send` stage write it.
    sent_marker: dict[str, bool] = field(default_factory=lambda: {"sent": False})
    # `_gate`.
    reply_cap: Any = field(init=False)
    # `_pause_and_merge`: the context read that runs during the typing pause.
    early: reading.EarlyRead = field(init=False)
    # `_fix_batch`: the message counts and the time at which the batch was fixed, and the
    # record that lets a late line stop the answer of a direct batch.
    fixed: tuple[int, int, float] = field(init=False)
    answering: _Answering | None = None
    # `_prepare`: the prompt lines of the batch and the streamer of the reply.
    lines: list[str] = field(init=False)
    sources: PageSources = field(init=False, repr=False)
    batch_mids: dict[int, int] = field(init=False)
    start: Anchor = field(init=False)
    streamer: Streamer | None = None
    # The pictures of the stickers in the batch, for a reply model that reads images; None: none.
    pictures: Callable[[], Any] | None = None
    # The sticker that the words of the batch can be about (the tool `remember_sticker`).
    sticker: StickerNow | None = None
    on_text: Callable[[str, int, tuple[str, str]], Awaitable[None]] | None = None
    title_notice: str = ""
    user_line: str = field(init=False)
    note_owner: int = field(init=False)
    read: ReplyContext | None = None
    took: dict[str, float] = field(init=False)
    # `_ask_model`: the answer of `compose_reply` (None after a failed call: the fallback line has none).
    composed: Any = None
    # The notes of hers that the prompt showed (`compose_reply`), and the notes that the delivered answer told
    # (`after_delivery`). At the end of the turn each shown note that was not told counts a pass.
    notes_shown: set[int] = field(default_factory=set)
    notes_told: set[int] = field(default_factory=set)

    @property
    def turns(self) -> list[PendingTurn]:
        return self.batch.turns

    @property
    def primary(self) -> PendingTurn:
        return self.batch.primary

    @property
    def numbered(self) -> bool:
        return self.batch.numbered

    def requeue(self, turns: list[PendingTurn], delay: float) -> None:
        _requeue(self.ctx, self.bot, self.chat_id, self.state, turns, delay=delay)

    def on_first_sent(self) -> None:
        self.sent_marker["sent"] = True

    def after_delivery(self, texts: Sequence[str] = ()) -> None:
        """A reply went out: her [[quiet]] choice and the quotes of the answer apply now.
        `texts` has the bubbles that Telegram accepted (`sending.send_reply`); a reaction alone has none."""
        if self.composed is not None:
            _apply_quiet(self.state, self.chat_id, self.composed)
            if self.batch.good_night:
                gates.note_good_night(self.ctx, self.chat_id, min(t.at for t in self.turns if t.good_night))
            self.notes_told.update(_close_notes_told(self.ctx, self.chat_id, self.composed, texts))
        # A link that she was still watching gets an open note when its
        # watch ends, so she can speak about it later. Nothing delivered: no note.
        if self.link_running:
            _think_after_reply(self.ctx, self.chat_id, self.state, self.turns, self.link_running, self.topic_gen)


async def _wait_for_turns(run: ReplyRun) -> None:
    """The `batch` stage, before the take: wait for a flush of this chat that will take or give back turns."""
    state, chat_id = run.state, run.chat_id
    merge_open = state.merge_open
    if merge_open is not None and not merge_open.is_set():
        # A flush of this chat with a direct batch is in its typing pause: its merge takes the
        # turns that are pending, so they get one reply with its batch (a second direct line
        # in a fast exchange was a second reply). This flush takes what is left after that merge.
        note_decision(Decision("batch", "wait", "merge_open", "batch waits for the merge of the flush in its pause", {
            "pending": len(state.pending),
        }), chat_id=chat_id)
        await merge_open.wait()
    await _take_late_line(state, chat_id)


def _take(run: ReplyRun) -> bool:
    """The `batch` stage, the take: the pending turns become the batch of this reply. False: nothing to answer."""
    batch = batching.take_batch(run.ctx, run.requeue, run.chat_id, run.state, run.current)
    if batch is None:
        return False
    run.batch = batch
    run.taken_at = time.time()
    run.watch_links_on = run.settings.watch_links_enabled and run.settings.vision_enabled
    run.topic_gen = run.state.topic_gen
    run.direct = batch.direct
    # The batch stage updates `restore` each time it changes the turns (batching.CancelRestore).
    run.restore = batching.CancelRestore(list(batch.turns))
    return True


def _watch_cancel(run: ReplyRun) -> None:
    """Register this flush as active, and restore its turns to `state.pending` if its task is cancelled
    prior to output generation. The callback reads `run` at the time of the cancel."""
    current, state, chat_id = run.current, run.state, run.chat_id
    if current is None:
        return

    def _on_cancel_restore(t: asyncio.Task) -> None:
        if not t.cancelled():
            return
        streamer, sent_marker = run.streamer, run.sent_marker
        streamer_sent = bool(streamer and getattr(streamer, "message_id", 0))
        if (
            state.topic_gen == run.topic_gen
            and not streamer_sent
            and not sent_marker["sent"]
        ):
            state.pending = run.restore.turns + list(state.pending)
            record.record_reply(state, chat_id, record.ReplyExit.CANCELLED_RESTORED, direct=run.direct)
        elif streamer_sent and streamer is not None:
            streamer.record_partial()
            record.record_reply(state, chat_id, record.ReplyExit.CANCELLED_AFTER_STREAM, direct=run.direct, delivered=1,
                          streamed=True)
        elif not sent_marker["sent"]:
            record.record_reply(state, chat_id, record.ReplyExit.CANCELLED_DROPPED, direct=run.direct)

    current.add_done_callback(_on_cancel_restore)
    state.active_flushes.add(current)
    current.add_done_callback(state.active_flushes.discard)
    state.flush_turns[current] = run.restore
    current.add_done_callback(lambda task: state.flush_turns.pop(task, None))


async def _gate(run: ReplyRun) -> bool:
    """The `gate` stage, with the lock of the chat held. False: the batch gets no reply from this flush."""
    ctx, chat_id, state, batch = run.ctx, run.chat_id, run.state, run.batch
    if state.topic_gen != run.topic_gen:
        # /new came while this flush waited for the lock: its turns are
        # from the old topic.
        note_decision(Decision("batch", "drop", "topic_changed", "batch dropped: new topic", {
            "turns": len(batch.turns),
        }), chat_id=chat_id)
        return False
    if batch.good_night and not gates.good_night_free(ctx, chat_id, min(t.at for t in batch.turns if t.good_night)):
        # She answered one while this batch waited for the lock. These turns passed no join gate, so they go.
        rest = [turn for turn in batch.turns if not turn.good_night]
        note_decision(Decision("gate", "change" if rest else "drop", "good_night_used", "gate: a good night was answered", {
            "turns": len(batch.turns), "left": len(rest),
        }), chat_id=chat_id)
        if not rest:
            log_event(log, "Flush skipped chat=%s reason=good_night_used turns=%d direct=False", chat_id, len(batch.turns))
            return False
        run.batch = batch = replace(batch, turns=rest)
        run.restore.keep(rest)
    gate = await gates.gate_batch(
        ctx, run.bot, chat_id, state, batch.turns, direct=run.direct, requeue=run.requeue, good_night=batch.good_night,
    )
    if not gate.allowed:
        log_event(
            log, "Flush skipped chat=%s reason=%s turns=%d direct=%s",
            chat_id, gate.skipped_for, len(batch.turns), run.direct,
        )
        return False
    run.reply_cap = gate.reply_cap
    return True


async def _hold_links(run: ReplyRun) -> bool:
    """The `batch` stage, the link hold. False: each turn waits for its link.

    A shared video link is watched too (2026-11-05). It
    runs after the gates, so the daily budget is checked before any paid
    step, and this flush is already registered, so /new cancels it and
    _on_cancel_restore puts the turns back. The download is a shared,
    shielded task: a cancelled flush never stops it.
    """
    if not run.watch_links_on:
        return True
    batch = await batching.hold_for_links(
        run.ctx, run.requeue, run.chat_id, run.batch, run.link_watch, run.link_partial, run.link_tried, run.restore,
        run.link_running,
    )
    if batch is None:
        return False
    run.batch = batch
    return True


async def _pause_and_merge(run: ReplyRun) -> bool:
    """The typing pause, then the merge of the turns that came during it. False: nothing is left to answer.

    In-flight turn merging: set typing status and absorb incoming pending turns.
    Absorb supplementary lines arriving in state.pending during typing pause.
    Merges pending turns prior to model invocation to prevent duplicate replies.
    The admin title (a group only) and the context of the batch are read during the pause.
    For a direct batch, a turn that arrives until the merge is in this reply (`state.merge_open`);
    a join batch does not take a direct turn that way, so the mention gets the gate of a direct reply.
    """
    ctx, bot, chat_id, state, current, batch = run.ctx, run.bot, run.chat_id, run.state, run.current, run.batch
    early = run.early = reading.EarlyRead.start(ctx, chat_id, batch)
    title_read = asyncio.create_task(_refresh_admin_title(bot, chat_id, state))
    typing = (
        asyncio.create_task(_keep_typing(
            bot, batch.primary.message, chat_id,
            lambda: run.sent_marker["sent"] or bool(run.streamer is not None and run.streamer.message_id),
        ))
        if run.direct and current is not None else None
    )
    if current is not None:
        # On each exit of the flush: the reads and the typing stop.
        current.add_done_callback(lambda _t: (early.cancel(), title_read.cancel(), typing and typing.cancel()))
    merge_open = asyncio.Event()
    if run.direct:
        state.merge_open = merge_open
    try:
        raw_preview = "\n".join(t.text or "" for t in batch.turns)
        await _pre_typing(bot, batch.primary.message, chat_id, first_pause(raw_preview, run.settings), show=run.direct)
        await title_read
    finally:
        # No await from here to the merge: a turn that is pending now is in the merge.
        merge_open.set()
        if state.merge_open is merge_open:
            state.merge_open = None
    merged = await batching.merge_after_pause(
        ctx, run.requeue, chat_id, state, batch, watch_links_on=run.watch_links_on,
        link_watch=run.link_watch, link_partial=run.link_partial, link_tried=run.link_tried, restore=run.restore,
        link_running=run.link_running,
    )
    if merged is None:
        return False
    run.batch = merged
    return True


async def _fix_batch(run: ReplyRun) -> None:
    """Just after the merge, with no await before `settle`: the batch is fixed, and a direct batch can take a late line.

    A message after this one is not in the batch that the model answers (`_join_moved_on`).
    """
    state, current, batch = run.state, run.current, run.batch
    run.fixed = (state.lines_in, state.direct_in, time.monotonic())
    if batch.direct and current is not None:
        answering = _Answering(
            frozenset(m for m in (actor_id(t.message) for t in batch.turns if t.direct) if m),
            any(t.redone for t in batch.turns), run.fixed[2],
        )
        run.answering = state.answering = answering
        current.add_done_callback(lambda _t, a=answering: _close_answering(state, a))
    await run.early.settle(run.ctx, run.chat_id, batch)
    # The cancel callback reads `direct` once a bubble streamed: it is the direct of the final batch.
    run.direct = batch.direct


async def _prepare(run: ReplyRun) -> bool:
    """The prompt lines of the batch, the streamer and the second look of the `gate` stage. False: no model call."""
    ctx, chat_id, state, settings = run.ctx, run.chat_id, run.state, run.settings
    turns, direct = run.turns, run.direct
    run.pictures = batching.look_at_stickers(ctx, run.bot, chat_id, turns, state.recent_stickers, direct=direct)
    run.sticker = batching.sticker_in_talk(turns, state.recent_stickers, time.time())
    run.sources = PageSources.for_chat(ctx, chat_id)
    run.lines = await batching.build_batch_lines(
        ctx, run.bot, chat_id, state, turns, direct=direct, watch_links_on=run.watch_links_on, sources=run.sources,
        link_watch=run.link_watch, link_partial=run.link_partial, link_running=run.link_running,
    )
    numbered, primary = run.numbered, run.primary
    # Map direct model reply references back to conversational message turns.
    run.batch_mids = {
        int(getattr(t.message, "message_id", 0) or 0): i
        for i, t in enumerate(turns, start=1)
        if int(getattr(t.message, "message_id", 0) or 0) > 0
    }
    run.start = default_anchor(ctx, chat_id, turns, numbered=numbered)
    run.streamer = Streamer(
        run.bot,
        primary.message,
        store=ctx.store,
        bot_name=ctx.bot_name,
        anchor=run.start.message_id,
        quote=run.start.quote,
        interval=settings.stream_interval,
        on_first_sent=run.on_first_sent,
        sources=run.sources,
        sent_marker=run.sent_marker,
    )
    # Single direct messages stream immediately; aggregated batches wait for completion.
    stream_now = settings.stream_enabled and not numbered and direct
    run.on_text = run.streamer.on_text if stream_now else None
    run.title_notice = state.pending_title_notice
    state.pending_title_notice = ""
    recheck = await gates.gate_recheck(ctx, chat_id, state, direct=direct, good_night=run.batch.good_night)
    if recheck.note:
        run.lines.append(recheck.note)
    if not recheck.allowed:
        return False
    run.user_line = "\n".join(run.lines)
    if run.title_notice:
        notice = mask_muted(run.title_notice, settings.muted_names)
        run.user_line = f"{run.user_line}\n{notice}".strip()
    run.note_owner = _note_owner(turns)
    run.read = run.early.result(ctx)
    run.took = {}
    answering = run.answering
    if answering is not None:
        if answering.late:
            _let_go_for_late_line(state, chat_id, answering, run.restore, direct=direct, title_notice=run.title_notice)
            return False
        answering.streamer = run.streamer
        answering.took = run.took
    return True


async def _ask_model(run: ReplyRun) -> Answer | None:
    """The `model` stage: call the model through `compose_reply` in its own task, and handle a late line,
    a pass and a failed call. None: `_flush` ends here (the exit is already booked).

    `run.user_line` is the user line of the prompt (the batch lines, the offer note and the title
    notice). `run.lines` are the batch lines alone: a stop offer among them sets the wait after a pass.
    """
    ctx, bot, chat_id, state, streamer = run.ctx, run.bot, run.chat_id, run.state, run.streamer
    primary, turns, direct, numbered = run.primary, run.turns, run.direct, run.numbered
    note_owner, answering, current = run.note_owner, run.answering, run.current
    # The quote ID and the prefix of each bubble, index for index with `segments`.
    seg_quote_ids: list[int] = []
    seg_reply_prefixes: list[Any] = []
    # The provider that gave the answer of this reply (empty: no model answer recorded it).
    answered_by, by_fallback = "", False
    voice: VoiceNote | None = None
    # The model call runs in its own task, so a late line can stop it (`_take_late_line`).
    # It sees the list of the tools that ran (`TOOLS_RAN`); this task does not keep the list set.
    tools_token = TOOLS_RAN.set(answering.tools if answering is not None else None)
    try:
        composing = compose_reply(
            ctx,
            primary.message,
            bot_name=ctx.bot_name,
            direct=direct,
            quote=primary.quote,
            incoming=batching.incoming_for(primary, ""),
            turns=tuple(turns),
            user_line=run.user_line,
            line_count=len(turns) if numbered else 0,
            batch_mids=run.batch_mids,
            self_title=state.self_title,
            on_text=run.on_text,
            sources=run.sources,
            note_owner=note_owner,
            # The feeling of a numbered batch goes to its member only when each line is to her.
            one_member=bool(note_owner) and all(t.direct for t in turns),
            # Only when an owner spoke to her: not when she joins a talk on her own.
            say=_say_elsewhere(ctx, bot, run.sources) if direct and note_owner in ctx.settings.owner_ids else None,
            # The echo guard of the `guards` stage reads each member message of the batch. It calls
            # this after the model call, and not when the first bubble is on screen.
            said=lambda: [batching.incoming_for(turn, "") for turn in turns],
            streamed=lambda: bool(streamer.message_id),
            read=run.read,
            took=run.took,
            # The topic of the tools reads only the members' own words, not the user line.
            topic_texts=tuple(turn.text for turn in turns if turn.text),
            own_lines=batching.own_lines(turns) if note_owner else (),
            shown=run.notes_shown,
        )
        with reply_pictures(run.pictures), talking_about(run.sticker):
            compose_task = asyncio.create_task(composing)
    finally:
        TOOLS_RAN.reset(tools_token)
    if answering is not None:
        answering.compose = compose_task
    try:
        stopped = False
        try:
            composed = await compose_task
        except asyncio.CancelledError:
            if answering is None or not answering.late or (current is not None and current.cancelling()):
                raise
            stopped = True
        except LLMError as exc:
            if answering is None or not answering.late:
                raise
            # The call failed while a late line stopped it: the restart calls the model again.
            HEALTH.note_failure(exc, time.time())
            await _health_alert(ctx, bot)
            log.warning("Model call failed chat=%s error=%s; the reply restarts for a late line",
                        chat_id, type(exc).__name__)
            stopped = True
        except ChoseSilence:
            if answering is None or not answering.late:
                raise
            stopped = True
        finally:
            if answering is not None and not stopped:
                # Also when a late line came: an answer that is complete is sent, and that line gets
                # its own reply (`_Answering.why_not`, `answered`).
                _close_answering(state, answering)
        if stopped and answering is not None:
            # A late line stopped the answer: nothing of it is sent.
            _let_go_for_late_line(
                state, chat_id, answering, run.restore, direct=direct, title_notice=run.title_notice,
            )
            return None
        segments, emotion, quote_ref = composed.segments, composed.emotion, composed.quote_ref
        reaction, react_big = composed.reaction, composed.react_big
        seg_quote_ids, seg_reply_prefixes = list(composed.quote_ids), list(composed.reply_prefixes)
        answered_by, by_fallback = composed.model, composed.fallback
        voice = composed.voice
        run.composed = composed
        if HEALTH.note_success(time.time()):
            await _health_recovered(ctx, bot)
    except ChoseSilence:
        if HEALTH.note_success(time.time()):
            await _health_recovered(ctx, bot)
        log_event(log, "She chose not to speak chat=%s", chat_id)
        state.stop_offer_until = 0.0
        state.closure_gen += 1
        wait = PASS_SILENCE_SECONDS if STOP_OFFER_NOTE in run.lines else JOIN_PASS_SILENCE_SECONDS
        state.silence_until = max(state.silence_until, time.time() + wait)
        if run.batch.good_night:
            state.good_night_hold_until = time.time() + wait
        # A bubble that streamed before the silence stays on screen, and
        # it is not stored and not booked.
        record.record_reply(state, chat_id, record.ReplyExit.SILENCE, direct=direct, streamed=bool(streamer.message_id))
        return None
    except LLMError as exc:
        HEALTH.note_failure(exc, time.time())
        await _health_alert(ctx, bot)
        # A failed call used to leave the whole batch on the floor. Say
        # something short instead, so being called never goes unanswered.
        # error_text: the text of an LLMError can quote the response body.
        log.error(
            "Model call failed chat=%s error=%s; %s", chat_id, error_text(exc),
            "a short fallback line is sent" if direct else "nobody asked her, so she says nothing",
        )
        note_decision(Decision("model", "change" if direct else "drop", "model_error", "model call failed", {
            "error": trace_text(str(exc)), "direct": direct,
        }), chat_id=chat_id)
        if streamer.message_id:
            # Finalize and persist initial streamed segment if partially delivered.
            await streamer.finish("")
            run.sent_marker["sent"] = True
            record.record_reply(state, chat_id, record.ReplyExit.LLM_ERROR_AFTER_STREAM, direct=direct, delivered=1,
                          streamed=True)
            run.after_delivery()
            return None
        if not direct:
            # A join that nobody asked for: a fixed line ("哦", "懒得理你") after a failed call
            # reads as a rude remark from nowhere (2026-11-12: "哦" in a group, 195 s after
            # the message). Only a member who spoke to her gets the fallback line.
            record.record_reply(state, chat_id, record.ReplyExit.MODEL_ERROR_JOIN, direct=direct)
            return None
        segments, emotion, quote_ref, reaction, react_big = (
            [random.choice(_FALLBACKS)],
            None,
            None,
            "",
            False,
        )
    return Answer(
        segments, emotion, quote_ref, reaction, react_big, seg_quote_ids, seg_reply_prefixes,
        answered_by, by_fallback, voice,
    )


async def _deliver(run: ReplyRun, answer: Answer) -> None:
    """After the model: the look at a join that moved on, the anchor, the reaction, the empty-answer
    guard, and the `send` stage. Each exit is booked here or in `sending.send_reply`."""
    ctx, bot, chat_id, state, streamer = run.ctx, run.bot, run.chat_id, run.state, run.streamer
    turns, direct = run.turns, run.direct
    segments, emotion = answer.segments, answer.emotion
    if run.batch.good_night:
        # It is not late when other members talk on, and often the next ones say good night too. But a member can ask
        # for quiet during the model call.
        if gates.held_by_silence(state, direct, time.time(), good_night=True):
            log_event(log, "She stays quiet on a good night chat=%s", chat_id)
            record.record_reply(state, chat_id, record.ReplyExit.SILENCE, direct=direct)
            return
    elif not direct and record.join_moved_on(state, chat_id, run.fixed):
        # A join is not streamed: nothing of it is on screen, and no bubble and no reaction go out.
        # The short wait of a pass: the next line does not start a new paid join at once.
        state.silence_until = max(state.silence_until, time.time() + JOIN_PASS_SILENCE_SECONDS)
        record.record_reply(state, chat_id, record.ReplyExit.MOVED_ON, direct=direct)
        return
    if not direct and segments and (answer.voice is None or answer.voice.waking is not None):
        # The members did not see "typing" while she thought about it, because a join can end with no answer. Now she
        # has one. A cancel in this pause gives the turns back: nothing is sent yet.
        settings = ctx.settings
        delay = compute_segment_delay(segments[0], settings.segment_delay_min, settings.segment_delay_max)
        await _type_for(bot, run.primary.message, chat_id, delay, site="answer")

    # A later mark can name the reaction target, but it does not address bubble 1.
    later_mark = answer.quote_ref and any(answer.quote_ids) and not answer.quote_ids[0]
    pick = choose_anchor(
        ctx.store, ctx.bot_id, run.primary.message, streamer.sent_anchor or run.start,
        turns=turns, segments=segments, quote_ref=None if later_mark else answer.quote_ref, direct=direct,
        streamed=bool(streamer.message_id),
    )

    # The group only offers a fixed set of reactions, so bend the model's
    # pick onto that set instead of eating a TelegramBadRequest.
    reaction = normalize_reaction(answer.reaction, ctx.settings.reaction_emoji)
    reaction_mid = run.start.message_id if streamer.message_id else pick.message_id
    if later_mark and not streamer.message_id:
        kind, number, _ = answer.quote_ref
        if kind == "history":
            reaction_mid = number
        elif 1 <= number <= len(turns):
            reaction_mid = turns[number - 1].message.message_id
    reacted = bool(reaction) and await _react(bot, chat_id, reaction_mid, reaction, big=answer.react_big)

    # The `guards` stage, part 3: an answer with no bubble and no emotion. It runs after the
    # reaction, because a reaction that landed is the answer.
    empty = guard_empty(segments, emotion, reacted=reacted, direct=direct, chat_id=chat_id)
    if empty is EmptyAnswer.REACTION_ONLY:
        # A lone reaction is already a complete answer.
        record.record_reply(state, chat_id, record.ReplyExit.REACTION_ONLY, direct=direct, reacted=True)
        run.after_delivery()
        return
    if empty is EmptyAnswer.EMPTY_JOIN:
        # An empty answer to a join that nobody asked for: she says nothing (as for a failed call).
        log_event(log, "Join dropped chat=%s reason=empty_answer", chat_id)
        record.record_reply(state, chat_id, record.ReplyExit.EMPTY_JOIN, direct=direct)
        return
    if empty is EmptyAnswer.EMPTY_FALLBACK:
        segments = [random.choice(_FALLBACKS)]
    elif empty is not EmptyAnswer.KEPT:
        log.error("Empty-answer guard result not known chat=%s type=%s; nothing is sent", chat_id,
                  type(empty).__name__)
        record.record_reply(state, chat_id, record.ReplyExit.GUARD_UNKNOWN, direct=direct, reacted=reacted)
        return

    await sending.send_reply(
        ctx, bot, chat_id, state, streamer,
        sending.Reply(
            turns=turns, primary=run.primary, direct=direct, segments=segments, quote_ids=answer.quote_ids,
            reply_prefixes=answer.reply_prefixes, emotion=emotion,
            anchor=pick, reacted=reacted, reply_cap=run.reply_cap,
            answered_by=answer.answered_by, by_fallback=answer.by_fallback, taken_at=run.taken_at, took=run.took,
            early_read=run.read is not None, voice=answer.voice,
            page=run.composed.page if run.composed is not None else None,
            sources=run.sources if run.composed is not None else None,
        ),
        sent_marker=run.sent_marker, after_delivery=run.after_delivery,
    )


@in_turn("reply")
async def _flush(ctx: AppContext, bot: Bot, chat_id: int) -> None:
    """Answer everything buffered for this chat in a single turn: the stages of one reply, in their order.

    A stage that returns False or None ended the reply (its exit is already booked or logged).
    No stage starts with an await that the code before 2026-11-29 did not have at that point.
    """
    run = ReplyRun(ctx, bot, chat_id, ctx.settings, ctx.state(chat_id), asyncio.current_task())
    await _wait_for_turns(run)
    if not _take(run):
        return
    _watch_cancel(run)
    async with run.state.busy:
        try:
            if not await _gate(run) or not await _hold_links(run) or not await _pause_and_merge(run):
                return
            await _fix_batch(run)
            if not await _prepare(run):
                return
            answer = await _ask_model(run)
            if answer is not None:
                await _deliver(run, answer)
        finally:
            _count_note_passes(run)


def _count_note_passes(run: ReplyRun) -> None:
    """The end of a reply turn: each note of hers that the prompt showed and the delivered answer did not
    tell counts one pass (`notes.shown`). The count comes after the delivery, so the answer of the last pass
    can still close the note as said (`_close_notes_told`). Also after a failed or stopped model call: the
    prompt showed the note."""
    for note_id in sorted(run.notes_shown - run.notes_told):
        with contextlib.suppress(sqlite3.Error, OSError):
            notes.shown(run.ctx.store, note_id)


class _DynamicWelcomes(tuple):
    """Dynamic localized welcome phrases delegating to active locale canned catalog."""

    def __len__(self) -> int:
        cands = CANNED_I18N.get(current_locale(), {}).get("welcomes") or CANNED_I18N.get(
            DEFAULT_LOCALE, {}
        ).get("welcomes", ())
        return len(cands) if cands else super().__len__()

    def __getitem__(self, idx: Any) -> Any:
        cands = CANNED_I18N.get(current_locale(), {}).get("welcomes") or CANNED_I18N.get(
            DEFAULT_LOCALE, {}
        ).get("welcomes", ())
        if cands:
            return cands[idx]
        return super().__getitem__(idx)

    def __iter__(self) -> Any:
        cands = CANNED_I18N.get(current_locale(), {}).get("welcomes") or CANNED_I18N.get(
            DEFAULT_LOCALE, {}
        ).get("welcomes", ())
        if cands:
            return iter(cands)
        return super().__iter__()


# Welcome message template interpolates name with zero token consumption.
_WELCOMES = _DynamicWelcomes()


async def _welcome_newcomers(ctx: AppContext, bot: Bot, message: Message, chat_id: int) -> None:
    """给刚进群的人一句模板问候。

    连着进来几个人是几个独立事件，靠 `WELCOME_COOLDOWN` 打卡，安静期里只欢迎
    第一个；一次加进来多人则合并成一句。
    """
    if not ctx.settings.welcome_enabled:
        if getattr(message, "new_chat_members", None):
            note_decision(Decision("admit", "drop", "welcome_off", "Welcome skipped"), chat_id=chat_id)
        return
    members = [
        member
        for member in (getattr(message, "new_chat_members", None) or ())
        if not getattr(member, "is_bot", False)
    ]
    if not members:
        if getattr(message, "new_chat_members", None):
            note_decision(Decision("admit", "drop", "welcome_bots", "Welcome skipped"), chat_id=chat_id)
        return
    state = ctx.state(chat_id)
    now = time.time()
    window = ctx.settings.welcome_cooldown
    if window > 0 and now - state.last_welcome < window:
        note_decision(Decision("admit", "drop", "welcome_cooldown", "Welcome skipped", {"seconds": window}), chat_id=chat_id)
        return
    if len(members) > 3:
        note_decision(Decision("admit", "change", "welcome_limit", "Welcome names limited", {"members": len(members)}), chat_id=chat_id)
    names = "、".join(filter(None, (user_name(m) for m in members[:3])))
    fallback_name = i18n_t("quote_someone") or ("新朋友" if current_locale() == "zh" else "friend")
    text = random.choice(_WELCOMES).format(names=names or fallback_name)
    try:
        sent = await bot.send_message(
            chat_id,
            text,
            reply_to_message_id=message.message_id,
            allow_sending_without_reply=True,
            message_thread_id=getattr(message, "message_thread_id", None),
        )
    except TELEGRAM_ERRORS as exc:
        log.info("Welcome not sent chat=%s: %s", chat_id, exc)
        return
    state.last_welcome = now
    ctx.store.messages.add_her(
        chat_id,
        ctx.bot_id,
        ctx.bot_name,
        text,
        kind="text",
        reply_to_id=int(getattr(message, "message_id", 0) or 0),
        topic_id=topic_of(message),
        message_id=getattr(sent, "message_id", 0) if sent else 0,
    )


async def _handle_edit(ctx: AppContext, message: Message) -> None:
    """群友改错字后，把窗口里那条旧正文就地更正。

    只改文本，不走回复、也不重算记忆：同一条消息被「重新读到」第二次，等于让
    小鲸把同一句话答两遍，顺带把窗口撑大。
    """
    user = message.from_user
    is_anon = is_anonymous_sender(message)
    if not is_anon and (user is None or getattr(user, "is_bot", False)):
        return
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP, ChatType.PRIVATE):
        return
    _note_newest(ctx.state(message.chat.id), message, edited=True)
    text = (message.text or message.caption or "").strip()
    if not text or without_forgotten_forward(message, ctx.store.forgetme) is not message:
        return
    message_id = int(getattr(message, "message_id", 0) or 0)
    if not message_id:
        return
    # Through the same ordered worker as record_message, so an edit can never
    # overtake the insert of the message it corrects.
    await ctx.store.run(ctx.store.messages.update_by_message_id, message.chat.id, message_id, text)


# Tailscale hands out 100.64.0.0/10 addresses, which `is_private` does not cover.
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_paid_stt_endpoint(base_url: str, api_key: str) -> bool:
    """True if an STT endpoint looks like a billed cloud API, not a self-hosted engine.

    Only the host is inspected: loopback and private addresses, mDNS/Tailscale
    names and single-label hosts (Docker service names such as
    `faster-whisper`) count as self-hosted. A keyless endpoint is never billed.
    """
    if not (api_key or "").strip():
        return False
    host = (urlsplit((base_url or "").strip()).hostname or "").lower()
    if not host:
        return False
    with contextlib.suppress(ValueError):
        addr = ipaddress.ip_address(host)
        local = addr.is_private or addr.is_loopback or addr.is_link_local
        return not (local or addr in _CGNAT_NET)
    if host == "localhost" or "." not in host:
        return False
    return not host.endswith((".local", ".ts.net", ".internal", ".lan"))


def _is_paid_stt(settings: Any) -> bool:
    """True if either primary or fallback STT is configured with a paid remote API."""
    return _is_paid_stt_endpoint(
        getattr(settings, "stt_base_url", ""), getattr(settings, "stt_api_key", "")
    ) or _is_paid_stt_endpoint(
        getattr(settings, "stt_fallback_base_url", ""),
        getattr(settings, "stt_fallback_api_key", ""),
    )


def _written(message: Message) -> str:
    return (message.text or message.caption or "").strip() if is_statement(message) else ""


def _note_newest(state: ChatState, message: Message, *, edited: bool = False) -> None:
    """Keep the ID and the text of the newest message of a member, as it comes: the chat moves on then, not when a
    transcript or a write is ready. An edit changes the text of that message only. A message of another bot does not count."""
    if getattr(message.from_user, "is_bot", False) and not is_anonymous_sender(message):
        return
    message_id = int(getattr(message, "message_id", 0) or 0)
    if not edited:
        state.newest_in[topic_of(message)] = message_id
        # A direct or withheld forward never reaches the repeat detector below. End the row at arrival.
        if not is_statement(message):
            state.repeat_detector.observe(0, "", time.time(), topic=topic_of(message))
    if not edited or state.newest[0] == message_id:
        state.newest = (message_id, _written(message))


def _echo_window_full(ctx: AppContext, chat_id: int, now: float) -> bool:
    """An echo is a line that nobody asked for, so the rate windows of an interjection apply to it too.

    A count that cannot be read is a full window: she does not echo on facts that she cannot read."""
    try:
        short, long = gates.window_counts(ctx, chat_id, ctx.settings, now)
    except sqlite3.Error as exc:
        log.warning("Echo window count unavailable chat=%s error=%s; a full window is assumed", chat_id, type(exc).__name__)
        return True
    if not gates.window_over(ctx.settings, short, long):
        return False
    log.info("Echo skipped chat=%s reason=rate_window short=%d long=%d", chat_id, short, long)
    return True


#: The longest line that she repeats: a chorus is short, and a longer line is a statement that two accounts put in her mouth.
_ECHO_CHARS = 20
#: What Telegram makes of a part of a line, where a repeat acts again or shows a hidden text.
_NO_ECHO_ENTITIES = frozenset({"text_mention", "url", "text_link", "bot_command", "spoiler", "phone_number"})


def _can_echo(ctx: AppContext, message: Message, text: str) -> bool:
    """Whether a line of a member can start a repeat. Not a command, a mention or a link (it would act again), not a
    question (it needs an answer), not a muted name, a topic to avoid or a stop word, not a mark of the prompt or the line
    of a voice message (it has one), and not a line of a channel or an anonymous administrator (one person can write as
    both). A good night gets her own answer."""
    if not text or len(text) > _ECHO_CHARS or _written(message) != text:
        return False
    return bool(
        not text.startswith("/") and not any(mark in text for mark in ("@", "://", "[[", "|||"))
        and not any(getattr(e, "type", "") in _NO_ECHO_ENTITIES for e in message.entities or message.caption_entities or ())
        and not (is_question(text) and any(c.isalnum() for c in text))
        and not is_good_night(text) and not is_shutup_directive(text) and not is_anonymous_sender(message)
        and not FoldedMutedNames(ctx.settings).matches(text)
        and not any(topic.casefold() in text.casefold() for topic in ctx.store.plans.list_taboos(message.chat.id))
    )


def _has_answer(state: ChatState, line: str) -> bool:
    """Whether the first member with `line` has her answer already, or gets it: she wrote since, or the line is in a turn."""
    turns = [*state.pending, *(turn for flush in state.flush_turns.values() for turn in flush.turns)]
    return state.last_reply > state.repeat_detector.started or any((turn.text or "").strip() == line for turn in turns)


def _echo_stopped(ctx: AppContext, state: ChatState, message: Message, line: str, topic: int) -> str:
    """Why an echo of `line`, the text of `message`, must not go out now, or "". A stopped echo gives its cooldown back.

    The chat goes on in the pause and in the wait for a running reply, so this runs before them and again with
    the lock held."""
    reason, chat_id, written = "", message.chat.id, _written(message)
    if state.topic_gen != topic:
        reason = "topic_reset"
    elif state.newest[1] != written:
        reason = "moved_on"
    elif time.time() < state.told_quiet_until:
        reason = "silence"
    elif chat_settings.pacing_of(ctx.store, chat_id, ctx.settings.interject_probability)[0] <= 0:
        reason = "pace_zero"  # she answers only when someone calls her
    elif not state.pacing.allow_hourly(ctx.settings.interject_hourly_cap):
        reason = "hourly_cap"
    if reason:
        log.info("Echo skipped chat=%s reason=%s", chat_id, reason)
    elif _echo_window_full(ctx, chat_id, time.time()):
        reason = "rate_window"
    if reason:
        state.repeat_detector.release(line)
    return reason


async def _check_instant_interceptors(
    bot: Bot,
    message: Message,
    state: ChatState,
    ctx: AppContext,
    *,
    text: str,
    chat_id: int,
    is_group: bool,
    direct: bool,
    user: object,
    now: float,
) -> bool:
    """第二段：零 Token 即时响应拦截（休闲小游戏与人类复读机跟风）。若已响应则返回 True。"""
    # 1. Casual game action routing (idioms, number bombs, rock-paper-scissors).
    if await game_transport.handle_instant_game_move(
        ctx=ctx,
        message=message,
        state=state,
        text=text,
        chat_id=chat_id,
        is_group=is_group,
        direct=direct,
        user=user,
        now=now,
    ):
        note_decision(Decision("admit", "change", "instant_game", "Game handled line"), chat_id=chat_id)
        return True

    # 3. Zero-token human repetition detection and fun echo.
    if is_group and not direct:
        # Each other line breaks the row.
        should_echo, echo_text = state.repeat_detector.observe(
            getattr(user, "id", 0) if user else 0, text if _can_echo(ctx, message, text) else "", now, topic=topic_of(message),
        )
        if should_echo and _has_answer(state, echo_text):
            log.info("Echo skipped chat=%s reason=answered", chat_id)
            state.repeat_detector.release(echo_text)
            should_echo = False
        topic = state.topic_gen
        if should_echo and not _echo_stopped(ctx, state, message, text, topic):
            await asyncio.sleep(random.uniform(0.6, 1.5))
            async with state.busy:
                if stopped := _echo_stopped(ctx, state, message, text, topic):
                    # A line that the chat left starts no join either.
                    return stopped in ("topic_reset", "moved_on")
                try:
                    sent_echo = await prepare_text(echo_text).send(
                        bot, chat_id, message_thread_id=getattr(message, "message_thread_id", None),
                    )
                except TELEGRAM_ERRORS as exc:
                    # The cooldown stays: after a lost connection Telegram can have the message.
                    log.warning("Echo send unavailable chat=%s error=%s", chat_id, type(exc).__name__)
                    return False
                state.pacing.note_reply(direct=False)
                try:
                    ctx.store.messages.add_her(
                        chat_id,
                        ctx.bot_id,
                        ctx.bot_name,
                        echo_text,
                        kind="text",
                        topic_id=topic_of(message),
                        message_id=getattr(sent_echo, "message_id", 0) if sent_echo else 0,
                    )
                except sqlite3.Error as exc:
                    log.error("Sent echo not saved chat=%s error=%s", chat_id, type(exc).__name__)
                log.info("Echo sent chat=%s chars=%d tokens=0", chat_id, len(echo_text))
                return True

    return False


def _voice_permission(store: Store, message: Message, user_id: int) -> Callable[[], bool]:
    """False after a /forgetme of the sender or of the writer of a forward in the wait. A member who used it before the
    message still gets answers in this chat."""
    was_out = store.forgetme.opted_out(user_id)

    def allowed() -> bool:
        if not was_out and store.forgetme.opted_out(user_id):
            return False
        return without_forgotten_forward(message, store.forgetme) is message

    return allowed


async def _transcribe_voice_attachment(
    ctx: AppContext,
    bot: Bot,
    voice_obj: Any,
    chat_id: int,
    is_group: bool,
    still_allowed: Callable[[], bool] | None = None,
) -> str | None:
    """Download and transcribe a voice/audio message with budget and bounds gating. At most 2 at a time, for all chats
    together: each download is in memory, and polling starts a task for each message. The others wait here.
    A chat has one of the 2 at most, so its voice messages keep their order and do not hold those of another chat."""
    if _sound_over_limit(getattr(voice_obj, "file_size", 0) or 0, getattr(voice_obj, "duration", 0) or 0):
        note_decision(Decision("intake", "change", "sound_limit", "Transcription skipped"), chat_id=chat_id)
        return None
    # Keep the state, not its lock alone: a state that nothing holds can leave the cache, and the next one has a free lock.
    state = ctx.state(chat_id)
    async with state.sound, _STT_SLOTS:
        if still_allowed and not still_allowed():
            return None
        words = await _transcribe_in_slot(ctx, bot, voice_obj, chat_id, is_group, still_allowed)
    if words and len(words) > _TRANSCRIPT_MAX_CHARS:
        log.info("Transcript cut chat=%s chars=%d limit=%d", chat_id, len(words), _TRANSCRIPT_MAX_CHARS)
        words = clip(words, _TRANSCRIPT_MAX_CHARS)
    return words


def _sound_over_limit(size: int, seconds: float) -> bool:
    """Whether a sound is too large or too long for a transcript. Telegram gives whole seconds, so a part of a second is free.
    0 is unknown."""
    return size > _STT_MAX_FILE_SIZE or seconds >= _STT_MAX_DURATION_SECONDS + 1


async def _transcribe_in_slot(
    ctx: AppContext,
    bot: Bot,
    voice_obj: Any,
    chat_id: int,
    is_group: bool,
    still_allowed: Callable[[], bool] | None = None,
) -> str | None:
    """The budget check, the download, the check of the real size and length, and the transcript of one sound."""
    # Cost and admission gating for voice transcription
    primary_url = getattr(ctx.settings, "stt_base_url", "")
    primary_key = getattr(ctx.settings, "stt_api_key", "")
    fallback_url = getattr(ctx.settings, "stt_fallback_base_url", "")
    fallback_key = getattr(ctx.settings, "stt_fallback_api_key", "")

    primary_paid = _is_paid_stt_endpoint(primary_url, primary_key)
    fallback_paid = _is_paid_stt_endpoint(fallback_url, fallback_key)

    budget_blocked = False
    if primary_paid or fallback_paid:
        if not chat_allowed(ctx.settings, chat_id, is_private=not is_group):
            budget_blocked = True
        elif ctx.settings.cost_budget_daily > 0 and ctx.settings.cost_gate == "on":
            # A transcript is the input of a reply: the same count as the reply gate.
            spent = day_spend(
                ctx.store, day_start(time.time(), local_zone(ctx.settings)), overrides=ctx.settings.cost_prices,
            ).for_replies(ctx.settings.cost_budget_daily, ctx.settings.cost_reply_reserve)
            if spent >= ctx.settings.cost_budget_daily:
                log.warning("Paid STT skipped chat=%s spent=%.2f budget=%.2f", chat_id, spent, ctx.settings.cost_budget_daily)
                budget_blocked = True

    effective_primary_url = "" if (primary_paid and budget_blocked) else primary_url
    effective_primary_key = "" if (primary_paid and budget_blocked) else primary_key
    effective_fallback_url = "" if (fallback_paid and budget_blocked) else fallback_url
    effective_fallback_key = "" if (fallback_paid and budget_blocked) else fallback_key

    if not (effective_primary_url or effective_fallback_url):
        rule = "speech_blocked" if budget_blocked else "speech_unavailable"
        note_decision(Decision("intake", "change", rule, "Transcription skipped"), chat_id=chat_id)
        return None

    try:
        import io

        buf = io.BytesIO()
        await bot.download(voice_obj, destination=buf)
        voice_bytes = buf.getvalue()
        if not voice_bytes:
            note_decision(Decision("intake", "change", "empty_download", "Transcription skipped"), chat_id=chat_id)
            return None
        # The sender declares the length. The service gets a sound of ours, and its length is counted.
        async with FFMPEG_SEM:
            sound, seconds = await asyncio.to_thread(own_sound, voice_bytes, _STT_MAX_DURATION_SECONDS + 2)
        over = _sound_over_limit(len(voice_bytes), seconds)
        if over or not sound:
            rule = "sound_limit" if over else "sound_unreadable"
            log.info("Transcript skipped chat=%s reason=%s bytes=%d seconds=%.0f declared=%s", chat_id, rule, len(voice_bytes),
                     seconds, getattr(voice_obj, "duration", 0))
            note_decision(Decision("intake", "change", rule, "Transcription skipped"), chat_id=chat_id)
            return None

        t0 = time.monotonic()
        voice_transcription = await transcribe_voice(
            sound,
            still_allowed=still_allowed,
            base_url=effective_primary_url,
            api_key=effective_primary_key,
            model=getattr(ctx.settings, "stt_model", "whisper-large-v3"),
            fallback_base_url=effective_fallback_url,
            fallback_api_key=effective_fallback_key,
            fallback_model=getattr(ctx.settings, "stt_fallback_model", "") or None,
            # Empty STT_LANGUAGE: hint the chat's language (zh-tw -> zh).
            language=getattr(ctx.settings, "stt_language", "") or current_locale().split("-")[0],
            prompt=getattr(ctx.settings, "stt_prompt", "") or None,
            connect_timeout=getattr(ctx.settings, "stt_connect_timeout", 3.0),
            timeout=getattr(ctx.settings, "stt_timeout", 15.0),
        )
    except Exception as exc:
        log.warning("Voice transcription failed chat=%s error=%s", chat_id, type(exc).__name__)
        return None
    dur_ms = int((time.monotonic() - t0) * 1000)
    # Telemetry must not cost the caller a transcript it already has.
    try:
        ctx.store.llm.record_call(
            kind="stt",
            model=getattr(ctx.settings, "stt_model", "whisper-large-v3"),
            input_tokens=0,
            output_tokens=0,
            usage_known=False,
            duration_ms=dur_ms,
            status="ok" if voice_transcription else "empty",
            chat_id=chat_id,
        )
    except Exception as exc:
        log.warning("STT usage not recorded chat=%s error=%s: %s", chat_id, type(exc).__name__, exc)
    if not voice_transcription:
        note_decision(Decision("intake", "change", "empty_transcript", "No transcript returned"), chat_id=chat_id)
    return voice_transcription


async def _handle_direct_turn(
    ctx: AppContext,
    bot: Bot,
    turn: PendingTurn,
    state: ChatState,
    *,
    chat_id: int,
    user_id: int,
    user: Any,
    is_anon: bool,
    now: float,
    waited: bool,
) -> None:
    """Acknowledge a turn that addressed the bot, then answer it now.

    The message, its text and its media kind come from `turn`. A turn that `waited` for the start of the process
    gets no acknowledgement of its own: all of them come together, and one timer gives one answer for the chat.

    Anything already buffered rides along instead of waiting out its own
    timer. Pacing is decided in `_flush`, not here: checks used to sit here
    before `state.pending.append(turn)`, so a mention inside DIRECT_COOLDOWN
    or over DIRECT_HOURLY_CAP was stored and then never answered. `_flush`
    sees both the batch and the clock, so it owns the gate and requeues.
    """
    settings = ctx.settings
    store = ctx.store
    message, media_kind, text = turn.message, turn.media_kind, turn.text
    # A short open text line in a private chat waits for the next line, with no typing
    # and no reaction yet. Only typed text: a voice note, a file or a caption is a whole turn.
    hold = (
        is_private_chat(chat_id)
        and settings.aggregate_delay > 0
        and not media_kind
        and bool(getattr(message, "text", None))
        and _short_open_line(text)
    )
    at_once = not hold and not waited
    if at_once and settings.pre_ack_typing and state.pacing.allow_hourly(settings.direct_hourly_cap, direct=True):
        _spawn_pre_ack(bot, message, chat_id)
    if at_once and settings.ack_reactions and state.pacing.allow_hourly(settings.direct_hourly_cap, direct=True):
        ack_window = settings.ack_user_dedup_seconds
        ack_hist = state.ack_history.get(user_id, ()) if (not is_anon and user_id) else ()
        if (
            settings.ack_rule_exclude_last
            or settings.ack_rule_type_priority
            or settings.ack_rule_user_dedup
        ):
            ack = pick_ack_reaction(
                settings.ack_reactions,
                allowed=settings.reaction_emoji,
                bucket=ack_bucket(media_kind, text),
                last=state.last_ack,
                recent=(
                    ack_recent(ack_hist, now, ack_window)
                    if settings.ack_rule_user_dedup
                    else ()
                ),
                exclude_last=settings.ack_rule_exclude_last,
                type_priority=settings.ack_rule_type_priority,
            )
        else:
            ack = normalize_reaction(
                random.choice(settings.ack_reactions), settings.reaction_emoji
            )
        if ack and await _react(bot, chat_id, message.message_id, ack):
            state.last_ack = ack
            if settings.ack_rule_user_dedup and not is_anon and user_id:
                state.ack_history[user_id] = ack_remember(ack_hist, now, ack, ack_window)
                while len(state.ack_history) > _MAX_ACK_USERS:
                    oldest = next(iter(state.ack_history))
                    if oldest == getattr(user, "id", 0):
                        break
                    state.ack_history.pop(oldest, None)
    if not is_anon and user_id and is_statement(message):
        store.profiles.bump_affinity(chat_id, user_id, 1)
    state.pending.append(turn)
    if waited:
        note_decision(Decision("batch", "wait", "catch_up", "Catch-up line queued"), chat_id=chat_id)
        _schedule_flush(ctx, bot, chat_id)
        return
    if hold:
        # The next line flushes at once and cancels this timer (_flush), so both get one reply.
        # AGGREGATE_MAX_WAIT from the oldest waiting line still caps it, as in a group.
        wait = settings.aggregate_delay + PRIVATE_SHORT_LINE_WAIT
        if settings.aggregate_max_wait > 0:
            oldest = min(t.at or now for t in state.pending)
            wait = min(wait, settings.aggregate_max_wait - (now - oldest))
        note_decision(Decision("batch", "wait", "short_line", "Short line held", {"delay": wait}), chat_id=chat_id)
        _schedule_flush(ctx, bot, chat_id, delay=wait)
        return
    await _flush_and_assess(ctx, bot, chat_id)


def is_before(message: Any, moment: float) -> bool:
    """Telegram got `message` before `moment`."""
    date = getattr(message, "date", None)
    return date is not None and date.timestamp() < moment


class Backlog(enum.Enum):
    """What the time of a message says about it (`backlog_of`)."""

    #: It is new.
    NONE = "none"
    #: It waited for the start of this process. A message to her gets an answer; any other one is context.
    WAITED = "waited"
    #: It is context: she answers nothing from it.
    OLD = "old"


def backlog_of(message: Any, started_at: float) -> Backlog:
    """Telegram got the message in the last `BACKLOG_AGE_SECONDS` before this process started (`WAITED`), or it is older
    than that (`OLD`), also when a network outage held it.

    Both times are of different clocks: `date` is of Telegram, the other ones of the host. When the host is behind, the
    messages of the stop look as if they come from the future. In the first seconds nothing else tells them from new
    ones, so there a message more than `BACKLOG_AGE_SECONDS` ahead is `OLD` too: she does not answer a day of them."""
    date = getattr(message, "date", None)
    if date is None:
        return Backlog.NONE
    now = time.time()
    age = now - date.timestamp()
    if age > BACKLOG_AGE_SECONDS or (age < -BACKLOG_AGE_SECONDS and now - started_at < START_BACKLOG_SECONDS):
        return Backlog.OLD
    return Backlog.WAITED if is_before(message, started_at) else Backlog.NONE


class CommandCatchupMiddleware(BaseMiddleware):
    """Drop a command from the backlog. Privacy commands still run, and in a private chat the ones that only show
    something, when they waited for the start. A command does not go through `_handle`, and it is a message of a member
    too (`_note_newest`)."""

    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self._ctx = ctx

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        command = getattr(data.get("command"), "command", "")
        if command:
            _note_newest(self._ctx.state(event.chat.id), event)
        backlog = backlog_of(event, self._ctx.started_at) if command else Backlog.NONE
        if backlog is Backlog.NONE:
            return await handler(event, data)
        shows = backlog is Backlog.WAITED and command in _SHOWING_COMMANDS and is_private_chat(event.chat.id)
        runs = shows or command in _CATCHUP_COMMANDS
        log_event(
            log, "%s catch-up command %r id=%s age=%ds chat=%s", "Ran" if runs else "Dropped", command,
            getattr(event, "message_id", 0), time.time() - event.date.timestamp(), event.chat.id,
        )
        return await handler(event, data) if runs else None


def _note_line(state: ChatState, message: Message, *, direct: bool, now: float, sent_at: float) -> None:
    """A line of a member: the burst clock (`note_human_msg`, at the time when it was sent) and the arousal of the chat."""
    state.note_human_msg(sent_at)
    if hasattr(state, "arousal_tracker"):
        state.arousal_tracker.stimulate(0.10 if direct else 0.03, now)
        dice_boost = game_transport.get_dice_arousal_stimulus(message)
        if dice_boost > 0.0:
            state.arousal_tracker.stimulate(dice_boost, now)
        is_voice_msg = bool(getattr(message, "voice", None) or getattr(message, "video_note", None))
        if is_voice_msg:
            state.arousal_tracker.stimulate(0.12, now)


def _withhold(chat_id: int, user_id: int, left: float, *, direct: bool) -> None:
    """A line of a member toward whom she is quiet gets no reply: the INFO line for a direct one, a trace else."""
    if direct:
        log_event(log, "Reply withheld chat=%s user=%s reason=chose_quiet left=%d", chat_id, user_id, int(left))
    else:
        trace("reply", "Line skipped", chat=chat_id, user=user_id, reason="chose_quiet", left=int(left))


def _close_notes_told(ctx: AppContext, chat_id: int, composed: Any, texts: Sequence[str]) -> list[int]:
    """After a delivered answer: close each note of hers that the prompt showed and that the answer
    tells (`near_text.repeats_topic`, the test of her own messages). Without this the note stays open
    with one pass, and her next own message can tell the same thing again.

    `texts` has only the bubbles that went out. A bubble that Telegram refused, or that the limit of a
    reply cut, closes no note: she did not tell it.

    It gives the IDs of the notes that it closed. A note that the answer does not tell gets its pass at the
    end of the turn (`_count_note_passes`). The read is `thoughts.open`, so a
    note that was dropped or hidden by a /forgetme during the model call is not touched. The other notes of
    the member on the topic of a told note close in a task (`_close_same_topic`)."""
    shown = set(getattr(composed, "notes_shown", ()) or ())
    text = " ".join(texts)
    if not shown or not text:
        return []
    told: list[int] = []
    try:
        for row in ctx.store.thoughts.open(chat_id, limit=ctx.store.thoughts.OPEN_MAX):
            if int(row["id"]) in shown and repeats_topic(text, str(row.get("text") or "")):
                notes.said(ctx.store, int(row["id"]), how="topic")
                told.append(int(row["id"]))
    except (sqlite3.Error, OSError) as exc:
        log.warning("Note close not saved chat=%s error=%s", chat_id, type(exc).__name__)
    if told:
        log_event(log, "Notes closed chat=%s count=%d reason=told_in_reply", chat_id, len(told))
        # The notes of the same member on the same topic: Jev decides, in a task of its own, so the
        # delivery does not wait for Jev. The task starts in the turn of the reply and keeps its turn ID.
        keep_task(asyncio.create_task(_close_same_topic(ctx, chat_id, told)))
    return told


async def _close_same_topic(ctx: AppContext, chat_id: int, told: list[int]) -> None:
    """For each note that the reply told: close the other notes of its member on its topic (`notes.close_same_topic`)."""
    try:
        for note_id in told:
            await notes.close_same_topic(ctx.store, ctx.settings, note_id)
    except Exception as exc:
        # One catch-all for this background task (AGENTS.md rule 3).
        log.error("Note topic close stopped chat=%s error=%s", chat_id, type(exc).__name__)


def _apply_quiet(state: ChatState, chat_id: int, composed: Any) -> None:
    """After a delivered answer: end the quiet time toward each member whose line she answered, then
    start the one that she chose in this answer. A quote in the same answer does not end the time that it starts.
    A pending line of the member that she is now quiet toward is dropped (`_withhold`)."""
    choice = getattr(composed, "quiet", None)
    started = choice[0] if choice else 0
    for user_id in getattr(composed, "answered", ()) or ():
        if user_id != started:
            end_quiet(state, chat_id, user_id, reason="she_replied")
    if not choice:
        return
    until = start_quiet(state, chat_id, *choice)
    if not until:
        return
    kept: list[PendingTurn] = []
    for turn in state.pending:
        if actor_id(turn.message) == started:
            _withhold(chat_id, started, until - time.time(), direct=turn.direct)
        else:
            kept.append(turn)
    state.pending[:] = kept


@dataclass(frozen=True)
class LineRead:
    """What `_read_line` made of one message: the text for the reply, the stored line and its kind."""

    text: str
    stored: str
    kind: str
    media_kind: str
    voice_transcription: str | None


async def _read_line(
    ctx: AppContext,
    bot: Bot,
    message: Message,
    *,
    text: str,
    chat_id: int,
    is_group: bool,
    is_old: bool,
    sent_at: float,
    message_id: int,
    still_allowed: Callable[[], bool] | None,
    label: str,
) -> LineRead | None:
    """The `record` step of `_handle`, part 1: read a photo, a GIF, a sticker, a video, a voice note,
    a text, a poll or another attachment as one line. None: nothing to record. An old line (`Backlog.OLD`) starts no
    model call, and is not one of the last photos or stickers of the talk."""
    store = ctx.store
    user = message.from_user
    media_kind = ""
    stored = ""
    kind = "text"
    doc = getattr(message, "document", None)
    is_image_doc = bool(doc and (getattr(doc, "mime_type", "") or "").startswith("image/"))
    voice_transcription: str | None = None
    voice_obj = getattr(message, "voice", None) or getattr(message, "audio", None)

    if getattr(message, "photo", None) or is_image_doc:
        media_kind = "photo"
        stored = text or i18n_t("tag_photo")
        kind = "photo"
        if not is_old:
            st = ctx.state(chat_id)
            st.recent_photos.append((message, "photo", sent_at))
            if len(st.recent_photos) > 5:
                st.recent_photos.pop(0)
    elif message.animation:
        # GIFs are a different Telegram media type from stickers, so they are
        # filed under kind='animation' and never offered to the sticker picker.
        media_kind = "animation"
        harvest_animation(store, message)
        if not is_old:
            spawn_sticker_tag(ctx, bot, message)
        seen = store.stickers.by_unique(message.animation.file_unique_id or "")
        tags = ((seen or {}).get("tags") or "").strip()
        stored = text or (i18n_t("tag_animation_tags", tags=tags) if tags else i18n_t("tag_animation"))
        kind = "animation"
    elif message.sticker:
        media_kind = "sticker"
        harvest_sticker(store, message)
        if not is_old:
            spawn_sticker_tag(ctx, bot, message)
            recent = ctx.state(chat_id).recent_stickers
            recent.append((message, "sticker", sent_at))
            del recent[:-5]
        stored = sticker_line(message.sticker, store.stickers.words(message.sticker.file_unique_id or "", chat_id=chat_id))
        kind = "sticker"
    elif getattr(message, "video", None) or getattr(message, "video_note", None):
        v_obj = getattr(message, "video", None) or getattr(message, "video_note", None)
        media_kind = "video"
        dur = int(getattr(v_obj, "duration", 0) or 0)
        is_note = getattr(message, "video_note", None) is not None
        if is_note:
            stored = text or (i18n_t("quote_video_note_dur", dur=dur) if dur > 0 else i18n_t("quote_video_note"))
        else:
            stored = text or (i18n_t("quote_video_dur", dur=dur) if dur > 0 else i18n_t("quote_video"))
        kind = "video"
    elif voice_obj:
        # An old voice message that only an outage held gets no answer, but it is new: its words go into the history and
        # her memory. An old one from before the start can be a second delivery.
        if not is_old or not is_before(message, ctx.started_at):
            voice_transcription = await _transcribe_voice_attachment(
                ctx, bot, voice_obj, chat_id, is_group, still_allowed
            )
        caption = (getattr(message, "caption", None) or "").strip()
        # An edit in the wait corrected the stored line already.
        now = store.messages.anchor_labels(chat_id, message_id)[1]
        if now and now != label:
            caption = now
        if voice_transcription:
            spoken = None if is_group else locale_from_text(voice_transcription, getattr(user, "language_code", None))
            if spoken:
                # A private voice message: the transcript shows the language
                # that the text hint above could not see.
                set_context_locale(chat_settings.effective_locale(store, chat_id, spoken))
            transcript_tag = i18n_t("tag_voice_transcript", text=voice_transcription)
            text = f"{caption}\n{transcript_tag}" if caption else transcript_tag
            stored = text
            kind = "text"
        else:
            stored = caption or describe_attachment(message) or i18n_t("quote_voice")
            kind = "media"
    elif text:
        stored = text
    elif poll_text := poll_line(getattr(message, "poll", None)):
        # A poll reads as a text line: the question and the options.
        text = stored = poll_text
        kind = "poll"
        trace("reply", "Poll read", chat=chat_id, mid=message_id, chars=len(poll_text),
              text=trace_text(poll_text))
    else:
        # Non-audio attachments without text (e.g. video, files, empty polls, group events)
        stored = describe_attachment(message) or ""
        if not stored:
            return None
        kind = "event" if group_event(message) else "media"
    return LineRead(text, stored, kind, media_kind, voice_transcription)


@dataclass(frozen=True)
class Addressing:
    """How one message calls her (`_addressing`). `direct`: the message is to her."""

    has_at: bool
    has_mention: bool
    has_call: bool
    addressed_elsewhere: bool
    is_reply_or_quote_bot: bool
    direct: bool


def _addressing(
    ctx: AppContext,
    message: Message,
    *,
    text: str,
    kind: str,
    voice_transcription: str | None,
    quote: Quote | None,
    is_group: bool,
) -> Addressing:
    """The `decide` step of `_handle`, part 1: an @mention, her name in the text, a bare call, a reply to her."""
    bot_username = ctx.bot_username
    # Check direct address across both caption and transcribed speech content
    effective_spoken_text = text if voice_transcription else None
    if kind == "poll":
        # Only the question of a poll can call her; an option with her name is not a call.
        question = getattr(getattr(message, "poll", None), "question", None)
        effective_spoken_text = question if isinstance(question, str) else ""
    has_at = is_at_bot(message, bot_username, ctx.answer_names())
    has_mention = is_named_bot(message, ctx.answer_names(), text_override=effective_spoken_text)
    # Check bare calls independently against raw caption and raw transcript
    raw_caption = (getattr(message, "caption", None) or "").strip()
    has_call = is_bare_call(message, ctx.answer_names(), text_override=raw_caption or None) or (
        bool(voice_transcription and is_bare_call(message, ctx.answer_names(), text_override=voice_transcription))
    )
    addressed_elsewhere = addressed_other_bot(message, bot_username, ctx.bot_id)
    is_reply_or_quote_bot = is_reply_to_bot(message, ctx.bot_id) or (
        quote is not None and quote.is_bot
    )
    direct = not is_group or is_reply_or_quote_bot or has_at or has_mention or has_call
    return Addressing(has_at, has_mention, has_call, addressed_elsewhere, is_reply_or_quote_bot, direct)


async def _decide_reply(
    ctx: AppContext,
    bot: Bot,
    message: Message,
    *,
    chat_id: int,
    user: Any,
    user_id: int,
    is_anon: bool,
    is_group: bool,
    read: LineRead,
    quote: Quote | None,
    row_id: int,
    addr: Addressing,
    waited: bool,
    sent_at: float,
) -> None:
    """The `decide` step of `_handle`, part 2, after the line is recorded: a quiet member, the stop
    word, the instant games, a direct turn, or the join gates and the wait for more lines. A line that `waited` for
    the start (`Backlog.WAITED`) is always a direct one here."""
    settings = ctx.settings
    text, stored, media_kind = read.text, read.stored, read.media_kind
    has_at, has_mention, addressed_elsewhere = addr.has_at, addr.has_mention, addr.addressed_elsewhere
    is_reply_or_quote_bot, direct = addr.is_reply_or_quote_bot, addr.direct
    state = ctx.state(chat_id)
    now = time.time()
    # She chose not to answer this member for a time ([[quiet:N]]). Never for an owner. The line
    # still counts for the pace of the chat, and not for a join that is being made (`_join_moved_on`).
    left = 0.0 if is_anon else quiet_left(state, chat_id, user_id, owner_ids=settings.owner_ids, now=now)
    if left > 0:
        _note_line(state, message, direct=direct, now=now, sent_at=sent_at)
        _withhold(chat_id, user_id, left, direct=direct)
        return
    # A message from a member: a join that is being made checks these counts before its send.
    state.lines_in += 1
    state.direct_in += int(direct)

    if is_group and gates.stop_requested(state, message, text, now, reply=is_reply_or_quote_bot):
        return
    turn = PendingTurn(
        message=message,
        row_id=row_id,
        direct=direct,
        quote=quote,
        media_kind=media_kind,
        text=text,
        stored=stored,
        at=now,
    )
    _note_line(state, message, direct=direct, now=now, sent_at=sent_at)

    # 3.9 Zero-token casual game interception guards. Each of them answers one line at once, so a line that waited for
    # the start goes to the one answer of its chat.
    if not waited and await _check_instant_interceptors(
        bot,
        message,
        state,
        ctx,
        text=text,
        chat_id=chat_id,
        is_group=is_group,
        direct=direct,
        user=user,
        now=now,
    ):
        return

    if direct:
        await _handle_direct_turn(
            ctx, bot, turn, state, chat_id=chat_id, user_id=user_id, user=user, is_anon=is_anon, now=now,
            waited=waited,
        )
        return

    line = gates.GroupLine(
        text=text,
        user=user,
        is_group=is_group,
        direct=direct,
        addressed_elsewhere=addressed_elsewhere,
        has_at=has_at,
        has_mention=has_mention,
        now=now,
        good_night=is_group and is_statement(message) and is_good_night(text) and gates.good_night_free(ctx, chat_id, now),
    )
    if not gates.evaluate_interjection_gates(ctx, chat_id, state, line):
        return
    turn.good_night = line.good_night
    if not turn.good_night and not await gates.she_joins(ctx, chat_id, state, now):
        return

    # 4. Hold the line briefly so a burst of lines becomes one answer.
    state.pending.append(turn)
    if settings.aggregate_max and len(state.pending) >= settings.aggregate_max:
        await _flush_and_assess(ctx, bot, chat_id)
    else:
        note_decision(Decision("admit", "wait", "join_scheduled", "Join queued"), chat_id=chat_id)
        _schedule_flush(ctx, bot, chat_id)


def _log_repeat(message: Message, sent_at: float) -> None:
    """Telegram delivered a message again that the process before this one stored: she does not answer it a second time."""
    log_event(
        log, "Skipped catch-up message id=%s age=%ds chat=%s reason=stored_before", getattr(message, "message_id", 0),
        time.time() - sent_at, message.chat.id,
    )


async def _handle(ctx: AppContext, bot: Bot, message: Message) -> None:
    sound = getattr(message, "voice", None) or getattr(message, "audio", None)
    # The line of a forward from a member who used /forgetme has no words to wait for.
    if sound and without_forgotten_forward(message, ctx.store.forgetme) is message:
        with ctx.store.messages.listening(message.chat.id, int(getattr(message, "message_id", 0) or 0)):
            await _receive(ctx, bot, message, sound=True)
    else:
        await _receive(ctx, bot, message, sound=bool(sound))


async def _receive(ctx: AppContext, bot: Bot, message: Message, *, sound: bool) -> None:
    store = ctx.store
    chat = message.chat
    user = message.from_user
    backlog = backlog_of(message, ctx.started_at)
    # The clocks of the chat take a line at the time when it was sent; a new one, when it comes.
    sent_at = time.time() if backlog is Backlog.NONE else message.date.timestamp()
    pinned = getattr(message, "pinned_message", None)
    if pinned is not None:
        # Service messages from auto-pinned channel posts have empty from_user; handle prior to early exit.
        # Pass service event to evaluate unpin logic.
        await maybe_unpin_channel_post(ctx, bot, int(chat.id), pinned, service=message)
        message = without_forgotten_pin(message, store.forgetme)

    # Telegram automatically pins forwarded channel posts in discussion groups.
    # Unpin forwarded channel post immediately upon arrival.
    sender_chat = getattr(message, "sender_chat", None)
    if (
        sender_chat is not None
        and chat_type_of(sender_chat) == "channel"
        and getattr(message, "is_automatic_forward", False)
    ):
        await maybe_unpin_channel_post(ctx, bot, int(chat.id), message, service=None)

    is_anon = is_anonymous_sender(message)
    if not is_anon and (user is None or getattr(user, "is_bot", False)):
        note_decision(Decision("intake", "drop", "no_member", "Line ignored", {"bot": user is not None}), chat_id=chat.id)
        return
    if getattr(message, "edit_date", None) is not None:
        # Edits are handled by `on_edited`, which only rewrites the stored text.
        # This guard is the belt to that suspenders: re-running the whole pipeline
        # would inflate the window and answer the same message a second time.
        note_decision(Decision("intake", "drop", "edited_line", "Edit starts no reply"), chat_id=chat.id)
        return

    chat_id = chat.id
    # Before the first wait.
    _note_newest(ctx.state(chat_id), message)
    is_group = chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
    # Replies, stored tags and prompt fragments follow the chat's language:
    # the saved chat setting, else (private chats only) the user's client
    # language, else the deployment default. Tasks spawned below inherit it.
    # In a private chat the message's own script comes before the client
    # language (11-08: a Chinese message from an English client got English).
    private_hint = None
    if not is_group:
        client_lang = getattr(user, "language_code", None)
        private_hint = locale_from_text(message.text or message.caption or "", client_lang) or client_lang
    set_context_locale(chat_settings.effective_locale(store, chat_id, private_hint))

    if is_group:
        # For the note in a private chat: the groups she is in (dm_groups).
        store.group_titles.remember(chat_id, getattr(chat, "title", ""))

    # 1. Always record what the group is saying, and what it was answering.
    text = (message.text or message.caption or "").strip()
    message_id = int(getattr(message, "message_id", 0) or 0)
    display = display_name(message)
    user_id = getattr(user, "id", 0) if user else int(getattr(sender_chat, "id", 0) or 0)
    username = getattr(user, "username", "") or (getattr(sender_chat, "username", "") or "")
    if backlog is Backlog.WAITED and store.messages.has(chat_id, message_id):
        # Before the read, because the transcript of a voice message can cost money.
        _log_repeat(message, sent_at)
        return
    msg_kwargs: dict = {"message_id": message_id, "username": username, "profile": not is_anon, "once": sound,
                        "topic_id": topic_of(message)}
    if backlog is not Backlog.NONE:
        # Do not give a row a future time when the host clock is behind Telegram.
        msg_kwargs.update(ts=int(min(sent_at, time.time())), once=True)
    shown = without_forgotten_forward(message, store.forgetme)
    voice_row = 0
    if shown is message:
        still_allowed, label = None, ""
        if sound:
            # The row comes before the wait, so a restart does not lose the line. The caption, the title and the quote stay
            # out until the check after the wait.
            label = i18n_t("quote_audio" if getattr(message, "audio", None) else "quote_voice")
            still_allowed = _voice_permission(store, message, user_id)
            voice_row = await store.run(
                store.messages.record, chat_id, user_id, display, label, kind=stored_kind(message, "media", ctx.bot_id), **msg_kwargs,
            )
            if not voice_row:
                _log_repeat(message, sent_at)
                return
        read = await _read_line(
            ctx, bot, message, text=text, chat_id=chat_id, is_group=is_group, is_old=backlog is Backlog.OLD,
            sent_at=sent_at, message_id=message_id, still_allowed=still_allowed, label=label,
        )
        # The transcript of a voice message is a wait: the writer of the forward can use /forgetme in it.
        shown = without_forgotten_forward(message, store.forgetme)
        if still_allowed and shown is message and not still_allowed():
            read = LineRead("", label, "media", "", None)
            log.info("Voice kept without words chat=%s message=%s reason=forgetme", chat_id, message_id)
    if shown is not message:
        message, read = shown, LineRead("", i18n_t("tag_forward_hidden"), "media", "", None)
        log_event(log, "Forward stored without its content chat=%s message=%s reason=writer_used_forgetme", chat_id, message_id)
    if read is None:
        note_decision(Decision("intake", "drop", "no_content", "Line ignored", {"mid": message_id}), chat_id=chat_id)
        return
    # After the transcript of a voice message: a member can use /forgetme in that wait, and the stored line that this
    # message answers then changes (`Stickers.take_out_of_lines`).
    message, writer = without_forgotten_answered(message, store.forgetme)
    quote = build_quote(message, bot_id=ctx.bot_id)
    reply_kwargs: dict = {}
    if quote is not None:
        origin = message.reply_to_message
        origin_mid = int(origin.message_id) if origin is not None else 0
        text_mid = ctx.state(chat_id).spoken.get(origin_mid, 0)
        origin_mid = text_mid or origin_mid
        if writer is None:
            # A row from before the /forgetme can have the words of a forward, so it does not fill a quote without them.
            quote = enrich_quote_from_store(store, chat_id, quote, origin_mid, no_words=bool(text_mid))
        reply_kwargs = {
            "reply_to_id": origin_mid,
            "reply_to_name": writer or quote.author,
            "reply_to_text": quote.text,
        }

    text, stored, kind = read.text, read.stored, read.kind
    voice_transcription = read.voice_transcription
    saved_kind = stored_kind(message, kind, ctx.bot_id)
    if voice_row:
        row_id = voice_row
        if not await store.run(
            store.messages.finish_voice, chat_id, message_id, voice_row, stored, saved_kind, **reply_kwargs,
        ):
            log.info("Transcript discarded chat=%s message=%s reason=line_removed", chat_id, message_id)
            return
    else:
        # Off the event loop: a slow fsync, or a maintenance pass with the store lock, stalls this chat only.
        row_id = await store.run(
            store.messages.record, chat_id, user_id, display, stored, kind=saved_kind, **reply_kwargs, **msg_kwargs,
        )
        if msg_kwargs["once"] and not row_id:
            _log_repeat(message, sent_at)
            return

    # Record newcomer identity into roster upon arrival.
    for member in getattr(message, "new_chat_members", None) or ():
        member_id = int(getattr(member, "id", 0) or 0)
        member_name = user_name(member)
        if not member_id or not member_name or getattr(member, "is_bot", False):
            continue
        store.profiles.touch(chat_id, member_id, member_name, getattr(member, "username", "") or "")

    # 2. Is it to her? The two ways of being called are kept apart:
    # `has_at` came in through a Telegram entity, `has_mention` is the name
    # typed out in the text. Either one makes the message direct, so both are
    # always False by the time the score below is read; they are still passed
    # through so the scorer's relevance table stays honest rather than silently
    # pinned at zero.
    addr = _addressing(
        ctx, message, text=text, kind=kind, voice_transcription=voice_transcription, quote=quote,
        is_group=is_group,
    )

    # The backlog is context. She answers nothing from it but a message to her that waited for the start.
    waited = backlog is Backlog.WAITED and addr.direct
    if waited:
        log_event(log, "Catch-up message gets a turn id=%s age=%ds chat=%s", message_id, time.time() - sent_at, chat_id)
    elif backlog is not Backlog.NONE:
        now = time.time()
        log_event(
            log, "Recorded catch-up message id=%s age=%ds without reply chat=%s reason=%s", message_id, now - sent_at,
            chat_id, "old" if backlog is Backlog.OLD else "not_to_her",
        )
        if sent_at - now > BACKLOG_AGE_SECONDS and not 0 <= now - ctx.late_warned_at < 3600:
            ctx.late_warned_at = now
            log.warning("Host clock is behind, so the messages of the first minute get no reply behind_seconds=%d", sent_at - now)
        elif now - ctx.started_at > START_BACKLOG_SECONDS and not 0 <= now - ctx.late_warned_at < 3600:
            # With a clock that is ahead, each message is late and she answers nobody: the owner must see the reason.
            ctx.late_warned_at = now
            log.warning("Messages come late and get no reply age_seconds=%d reason=network_outage_or_host_clock_ahead", now - sent_at)
        # Pruning can drop a large backlog, so memory must still read it.
        if not is_anon and user_id:
            spawn_memory(ctx, chat_id, user_id, display, chat.title or "")
        return

    # Dispatch instant zero-cost welcome message upon newcomer arrival.
    await _welcome_newcomers(ctx, bot, message, chat_id)

    # 3. Self-improvement runs for every recorded message, off the reply path.
    if not is_anon and user_id:
        spawn_memory(ctx, chat_id, user_id, display, chat.title or "")

    # 4. Decide whether to talk.
    await _decide_reply(
        ctx, bot, message, chat_id=chat_id, user=user, user_id=user_id, is_anon=is_anon, is_group=is_group,
        read=read, quote=quote, row_id=row_id, addr=addr, waited=waited, sent_at=sent_at,
    )


# Commands MUST be registered before the catch-all handlers below, otherwise the
# generic group/private handler swallows them and the bot just snarks at /ping.

# ---------------------------------------------------------------- reactions
# Telegram only pushes reaction updates to bots that are group admins, and only
# for update types listed in allowed_updates. Which emoji the group reaches for
# is a free signal about what landed, so it is worth keeping as a ledger.


async def _handle_reaction(ctx: AppContext, event: MessageReactionUpdated) -> None:
    if not ctx.settings.reaction_enabled:
        return
    user = event.user
    name = NO_NAME if user is None else user_name(user)
    old = emoji_of(event.old_reaction)
    new = emoji_of(event.new_reaction)
    if old == new:
        return
    user_id = int(getattr(user, "id", 0) or 0)
    # A reaction to a voice message with no caption belongs to her line with its words.
    message_id = ctx.state(event.chat.id).spoken.get(event.message_id, event.message_id)
    # Prevent duplicated reaction updates from inflating telemetry scores.
    if reaction_repeat(ctx.store.reactions.for_message(event.chat.id, message_id), user_id, old, new):
        log.info(
            "Reaction repeat skipped message=%s user=%s old=%s new=%s",
            event.message_id,
            user_id,
            old or "none",
            new or "none",
        )
        return
    ctx.store.reactions.add(
        chat_id=event.chat.id,
        message_id=message_id,
        user_id=user_id,
        name=name,
        old_emoji=old,
        new_emoji=new,
        ts=int(event.date.timestamp()),
    )
    # Score reactions exclusively on bot-originated stickers.
    sticker_id = ctx.store.stickers.id_for_message(event.chat.id, event.message_id)
    delta = reaction_weight(new) - reaction_weight(old)
    if sticker_id and delta:
        score = ctx.store.stickers.bump_score(sticker_id, delta)
        log.info(
            "Sticker score changed sticker=%s delta=%+d old=%s new=%s score=%s message=%s",
            sticker_id,
            delta,
            old or "none",
            new or "none",
            score,
            event.message_id,
        )
    # Affinity flow: user reactions influence affinity scores and emotional arousal.
    is_anon_reaction = user_id == ANONYMOUS_BOT_ID or getattr(user, "is_bot", False)
    if not is_anon_reaction and user_id and delta:
        ctx.store.profiles.bump_affinity(event.chat.id, user_id, delta)
    if delta > 0 and hasattr(ctx, "state") and callable(ctx.state):
        with contextlib.suppress(AttributeError, TypeError):
            st = ctx.state(event.chat.id)
            if hasattr(st, "arousal_tracker"):
                st.arousal_tracker.stimulate(0.08 * delta, time.time())


@router.message_reaction()
async def on_reaction(event: MessageReactionUpdated, ctx: AppContext) -> None:
    await _handle_reaction(ctx, event)


_STT_MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB limit for voice/audio STT
_STT_MAX_DURATION_SECONDS = 120        # 2 minutes max duration for voice/audio STT
# A transcript in the prompt and in the history. A text message has 4,096 characters at most, and 2 minutes of fast speech have
# less than this. Only a service that makes words up gives more.
_TRANSCRIPT_MAX_CHARS = 4000
# The sounds that are downloaded and transcribed at the same time (`_transcribe_voice_attachment`).
_STT_SLOTS = asyncio.Semaphore(2)

_SAY_LAST_INVOKED: dict[int, float] = {}
_SAY_COOLDOWN_SECONDS = 10.0
_SAY_MAX_CHARS = 200
# The voice lines that the members of one chat can ask for in 24 hours: a paid voice service has no other limit. In memory only.
_SAY_PER_DAY = 30
_SAY_TIMES: dict[int, list[float]] = {}


@router.message(Command("say"))
async def on_say_command(message: Message, ctx: AppContext, bot: Bot) -> None:
    """Synthesize text into a voice note and transmit via Telegram Voice."""
    args = (message.text or "").split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        await message.reply(
            i18n_t("say_usage") + (f"\n{i18n_t('say_usage_ja')}" if getattr(ctx.settings, "tts_ja_base_url", "") else ""),
            parse_mode="HTML",
        )
        return

    content = args[1].strip()
    ja_url = getattr(ctx.settings, "tts_ja_base_url", "")
    # The style of her Japanese voice, or "" for text that the usual voice reads.
    style = ""
    if ja_url:
        style, spoken = ja_style(spoken_text(content), getattr(ctx.settings, "tts_ja_voice", ""))
        content = spoken if style else content
    muted = FoldedMutedNames(ctx.settings)
    if muted.matches(content):
        log.info("/say refused chat=%s reason=muted_name", message.chat.id)
        # A reply preview can show the name again in the group.
        await message.answer(i18n_t("say_muted"))
        return
    if len(content) > _SAY_MAX_CHARS:
        await message.reply(i18n_t("say_too_long", limit=_SAY_MAX_CHARS))
        return

    tts_url = getattr(ctx.settings, "tts_base_url", "edge-tts") or "edge-tts"

    # Rate limiting: enforce 10s cooldown per chat for non-owner users
    user_id = message.from_user.id if message.from_user else 0
    chat_id = message.chat.id
    now = time.time()
    is_owner = bool(ctx.settings.owner_ids and user_id in ctx.settings.owner_ids)
    if not is_owner:
        if chat_id in _SAY_LAST_INVOKED:
            elapsed = now - _SAY_LAST_INVOKED[chat_id]
            if elapsed < _SAY_COOLDOWN_SECONDS:
                await message.reply(i18n_t("say_cooldown", seconds=int(_SAY_COOLDOWN_SECONDS - elapsed) + 1))
                return
        _SAY_TIMES[chat_id] = [t for t in _SAY_TIMES.get(chat_id, ()) if now - t < 86400]
        if len(_SAY_TIMES[chat_id]) >= _SAY_PER_DAY:
            log.info("/say refused chat=%s reason=day_limit limit=%d", chat_id, _SAY_PER_DAY)
            await message.reply(i18n_t("say_day_limit", limit=_SAY_PER_DAY))
            return
        # Reserve cooldown slot before awaiting synthesis to shield against concurrency bursts
        _SAY_LAST_INVOKED[chat_id] = now
        # Each request counts, also one that fails: the service can take longer than the pause, and it can make (and bill)
        # a line after the time-out here.
        _SAY_TIMES[chat_id].append(now)

    try:
        # Tone-adaptive voice styling aligned with dynamic chat mood
        current_tone = chat_settings.get_chat_effective_tone(
            ctx.store,
            chat_id,
            default_tone=getattr(ctx.settings, "persona_tone", getattr(ctx.settings, "tone", "normal")),
        )

        caption = ""
        if style:
            # With no answer she says so. Another engine is another voice, and she keeps hers. The caption is made at
            # the same time, so it adds no wait of its own.
            audio_bytes, caption = await asyncio.gather(
                synthesize_ja(content, base_url=ja_url, voice=getattr(ctx.settings, f"tts_ja_{style}")),
                caption_of(ctx.llm, content, get_chat_locale(ctx.store, chat_id)),
            )
            if muted.matches(caption):
                log.info("/say caption left out chat=%s reason=muted_name", chat_id)
                caption = ""
        else:
            audio_bytes = await synthesize_speech(
                content,
                base_url=tts_url or "edge-tts",
                api_key=getattr(ctx.settings, "tts_api_key", ""),
                model=getattr(ctx.settings, "tts_model", "tts-1"),
                voice=getattr(ctx.settings, "tts_voice", "alloy"),
                tone=current_tone,
                ssml=getattr(ctx.settings, "tts_ssml", False),
                rate=getattr(ctx.settings, "tts_rate", "") or None,
                pitch=getattr(ctx.settings, "tts_pitch", "") or None,
            )
    except Exception as exc:
        if not is_owner and _SAY_LAST_INVOKED.get(chat_id) == now:
            _SAY_LAST_INVOKED.pop(chat_id, None)
        log.warning("/say speech synthesis failed chat=%s error=%s", chat_id, type(exc).__name__)
        await message.reply(i18n_t("say_failed"))
        return

    if not audio_bytes:
        if not is_owner and _SAY_LAST_INVOKED.get(chat_id) == now:
            _SAY_LAST_INVOKED.pop(chat_id, None)
        await message.reply(i18n_t("say_ja_unavailable" if style else "say_failed"))
        return

    # Synthesis succeeded (quota consumed): preserve cooldown slot regardless of delivery failures
    try:
        from aiogram.types import BufferedInputFile
        voice_file = BufferedInputFile(audio_bytes, filename="voice.ogg")
        await message.reply_voice(voice=voice_file, caption=caption or None)
    except TELEGRAM_ERRORS as exc:
        log.warning("/say voice not sent chat=%s: %s", chat_id, exc)
        await message.reply(i18n_t("say_send_failed"))


@router.message(Command("ping"))
async def on_ping(message: Message, ctx: AppContext) -> None:
    await _mod_on_ping(message, ctx)


@router.message(Command("id"))
async def on_id(message: Message) -> None:
    await _mod_on_id(message)


@router.message(Command("new", "clear", "reset_context"))
async def on_new_topic(message: Message, ctx: AppContext) -> None:
    """开启全新话题，重置当前群的短期会话上下文（所有人可用，零 LLM 纯本地回显）。"""
    reset_topic(ctx, message.chat.id)
    await message.reply(i18n_t("new_chat_cleared"))


router.message.register(on_game_command, Command("game", "idiom"))
router.message.register(on_guess_command, Command("guess", "bomb", "猜数字", "数字炸弹"))
router.message.register(on_fortune_command, Command("fortune", "jrrp", "运势"))
router.message.register(on_choose_command, Command("choose", "pick", "选择"))


@router.message(Command("taboo"))
async def on_taboo(message: Message, ctx: AppContext) -> None:
    """管理或查看本群敏感雷区与禁忌话题（保护群友心理舒适区，支持增删查）。"""
    chat_id = message.chat.id
    parts = (message.text or "").split(maxsplit=2)
    taboos = ctx.store.plans.list_taboos(chat_id)

    if len(parts) <= 1:
        if not taboos:
            await message.reply(
                i18n_t("taboo_empty_hint"),
                parse_mode="HTML",
            )
            return
        lines = [i18n_t("taboo_list_header"), _DIVIDER]
        for idx, (t, r) in enumerate(taboos.items(), start=1):
            lines.append(f"{idx}. <b>「{card_html(ctx, t)}」</b>：{card_html(ctx, r)}")
        lines.extend(
            [
                _DIVIDER,
                i18n_t("taboo_list_footer"),
            ]
        )
        await message.reply("\n".join(lines), parse_mode="HTML")
        return

    sub = parts[1].strip().lower()
    if sub in ("add", "set", "添加", "+"):
        if actor_id(message) not in ctx.settings.owner_ids:
            await message.reply(i18n_t("taboo_admin_only_add"))
            return
        if len(parts) < 3:
            await message.reply(i18n_t("taboo_usage_add"), parse_mode="HTML")
            return
        rest = parts[2].strip().split(maxsplit=1)
        topic = rest[0].strip()
        reason = rest[1].strip() if len(rest) > 1 else i18n_t("taboo_default_reason")
        ctx.store.plans.set_taboo(chat_id, topic, reason)
        await message.reply(
            i18n_t("taboo_added", topic=html.escape(topic)),
            parse_mode="HTML",
        )
        return

    if sub in ("del", "rm", "delete", "删除", "-"):
        if actor_id(message) not in ctx.settings.owner_ids:
            await message.reply(i18n_t("taboo_admin_only_del"))
            return
        if len(parts) < 3:
            await message.reply(i18n_t("taboo_usage_del"), parse_mode="HTML")
            return
        topic = parts[2].strip()
        if ctx.store.plans.delete_taboo(chat_id, topic):
            await message.reply(
                i18n_t("taboo_deleted", topic=html.escape(topic)),
                parse_mode="HTML",
            )
        else:
            await message.reply(i18n_t("taboo_not_found", topic=html.escape(topic)))
        return

    await message.reply(i18n_t("taboo_subcommand_invalid"), parse_mode="HTML")


@router.message(Command("price"))
async def on_price(message: Message) -> None:
    """查阅常见硬件/数码二手基准行情与避坑要点。"""
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) <= 1:
        await message.reply(
            i18n_t("price_usage"),
            parse_mode="HTML",
        )
        return

    target = parts[1].strip()
    loc = current_locale()
    hits = match_hardware_benchmarks(target, locale=loc)
    if not hits:
        await message.reply(
            i18n_t("price_not_found", target=html.escape(target)), parse_mode="HTML"
        )
        return

    lines = [i18n_t("price_header", target=html.escape(target.upper())), _DIVIDER]
    for hw, pr, tips in hits:
        lines.append(i18n_t("price_item_format", hw=hw, pr=pr, tips=tips))
    lines.extend(
        [
            _DIVIDER,
            i18n_t("price_footer"),
        ]
    )
    await message.reply("\n".join(lines), parse_mode="HTML")


_TONE_MAP: dict[str, str] = {
    "normal": "normal",
    "日常": "normal",
    "默认": "normal",
    "savage": "savage",
    "spicy": "savage",
    "毒舌": "savage",
    "凶": "savage",
    "mild": "mild",
    "soft": "mild",
    "温柔": "mild",
    "软萌": "mild",
}


class _DynamicToneDisplay(dict):
    """Dynamically route tone descriptions through i18n localization catalog."""

    def get(self, key: Any, default: Any = None) -> Any:
        desc_key = f"tone_desc_{key}"
        val = i18n_t(desc_key)
        if val and val != desc_key:
            return val
        return super().get(key, default)

    def __getitem__(self, key: Any) -> Any:
        return self.get(key)


_TONE_DISPLAY: dict[str, str] = _DynamicToneDisplay(
    {
        "normal": "normal",
        "savage": "savage",
        "mild": "mild",
    }
)


@router.message(Command("tone"))
async def on_tone(message: Message, ctx: AppContext) -> None:
    """查看或动态切换本群性格基调（仅主人可修改，所有人可查）。"""
    chat_id = message.chat.id
    parts = (message.text or "").split()
    current_tone = chat_settings.get_chat_effective_tone(
        ctx.store,
        chat_id,
        default_tone=ctx.settings.persona_tone,
    )

    if len(parts) <= 1:
        # Query mode: render graphical control panel for owners in group chat.
        is_owner = actor_id(message) in ctx.settings.owner_ids
        if is_owner and message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            chat_title = message.chat.title or message.chat.full_name or ""
            text, keyboard = build_panel_content(ctx, chat_id, chat_title, page="settings")
            await message.reply(text, reply_markup=keyboard, parse_mode="HTML")
            return
        desc = _TONE_DISPLAY.get(current_tone, current_tone)
        await message.reply(i18n_t("tone_query_info", desc=desc))
        return

    # Switch mode: verify owner permission.
    if actor_id(message) not in ctx.settings.owner_ids:
        await message.reply(canned_pick("not_owner"))
        return

    target = parts[1].strip().lower()
    if target in ("reset", "默认", "重置"):
        chat_settings.set_tone(ctx.store, chat_id, chat_settings.DEFAULT)
        default_desc = _TONE_DISPLAY.get(ctx.settings.persona_tone, ctx.settings.persona_tone)
        await message.reply(i18n_t("tone_reset_done", default_desc=default_desc))
        return

    normalized_tone = _TONE_MAP.get(target)
    if not normalized_tone:
        await message.reply(i18n_t("tone_invalid_choice"))
        return

    chat_settings.set_tone(ctx.store, chat_id, normalized_tone, tz_offset=local_zone(ctx.settings))
    new_desc = _TONE_DISPLAY.get(normalized_tone, normalized_tone)
    await message.reply(i18n_t("tone_switched_notice", desc=new_desc))


@router.message(Command("metrics"))
async def on_metrics(message: Message, ctx: AppContext) -> None:
    await _mod_on_metrics(message, ctx)


_PACING_PRESETS: dict[str, float] = {
    "active": 0.40,
    "high": 0.40,
    "活跃": 0.40,
    "话痨": 0.40,
    "normal": 0.25,
    "default": 0.25,
    "普通": 0.25,
    "标准": 0.25,
    "quiet": 0.10,
    "low": 0.10,
    "安静": 0.10,
    "少话": 0.10,
    "mute": 0.00,
    "off": 0.00,
    "闭嘴": 0.00,
    "关闭": 0.00,
}


@router.message(Command("pacing"))
async def on_pacing(message: Message, ctx: AppContext) -> None:
    """查看或动态调整本群插话节奏与活跃度（仅主人可修改，所有人可查）。"""
    chat_id = message.chat.id
    parts = (message.text or "").split()
    current_pacing, _ = chat_settings.pacing_of(ctx.store, chat_id, ctx.settings.interject_probability)

    if len(parts) <= 1:
        # Query mode: render graphical pacing control panel for owners in group chat.
        is_owner = actor_id(message) in ctx.settings.owner_ids
        if is_owner and message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            chat_title = message.chat.title or message.chat.full_name or ""
            text, keyboard = build_panel_content(ctx, chat_id, chat_title, page="settings")
            await message.reply(text, reply_markup=keyboard, parse_mode="HTML")
            return
        if current_pacing <= 0.0:
            level_name = i18n_t("pacing_level_mute")
        elif current_pacing >= 0.35:
            level_name = i18n_t("pacing_level_active")
        elif current_pacing <= 0.15:
            level_name = i18n_t("pacing_level_quiet")
        else:
            level_name = i18n_t("pacing_level_normal")
        await message.reply(
            i18n_t("pacing_query_info", prob=current_pacing * 100, level=level_name)
        )
        return

    # Switch mode: verify owner permission.
    if actor_id(message) not in ctx.settings.owner_ids:
        await message.reply(canned_pick("not_owner"))
        return

    target = parts[1].strip().lower()
    if target in ("reset", "默认", "重置"):
        chat_settings.set_pacing(ctx.store, chat_id, chat_settings.DEFAULT)
        await message.reply(
            i18n_t("pacing_reset_done", prob=ctx.settings.interject_probability * 100)
        )
        return

    target_prob: float | None = None
    if target in _PACING_PRESETS:
        target_prob = _PACING_PRESETS[target]
    else:
        try:
            val = float(target)
        except ValueError:
            val = math.nan
        target_prob = max(0.0, min(1.0, val)) if math.isfinite(val) else None

    if target_prob is None:
        await message.reply(i18n_t("pacing_invalid_choice"))
        return

    chat_settings.set_pacing(ctx.store, chat_id, target_prob)
    await message.reply(i18n_t("pacing_set_done", prob=target_prob * 100))


@router.message(Command("probe"))
async def on_probe(message: Message, ctx: AppContext) -> None:
    await _mod_on_probe(message, ctx)


_DIVIDER = "────────────────"


@router.message(Command("optimize"))
async def on_optimize(message: Message, ctx: AppContext) -> None:
    await _mod_on_optimize(message, ctx)


@router.inline_query()
async def on_inline_query(inline_query: InlineQuery, ctx: AppContext) -> None:
    """响应 Telegram 原生 Inline Query 模式 (@bot_handle <query>)。

    原生支持基于 offset / next_offset 的无限滚动流式分页，单页默认拉取 10 条。
    """
    user_id = getattr(getattr(inline_query, "from_user", None), "id", None)
    if user_id is None or user_id not in ctx.settings.owner_ids:
        await inline_query.answer([], cache_time=0, is_personal=True, next_offset="")
        return

    query_text = (getattr(inline_query, "query", "") or "").strip()
    iq_loc = normalize_locale(getattr(getattr(inline_query, "from_user", None), "language_code", None))
    offset_str = (getattr(inline_query, "offset", "") or "").strip()
    # Validate Telegram pagination offset as non-negative integer.
    current_offset = 0
    if len(offset_str) <= 19 and offset_str.isascii() and offset_str.isdecimal():
        parsed_offset = int(offset_str)
        if parsed_offset <= (1 << 63) - 1:
            current_offset = parsed_offset
    next_offset = ""
    page_size = 10
    results: list[InlineQueryResultArticle] = []

    # 1. Status and metrics card rendered on first page on empty or status query.
    if current_offset == 0 and (
        not query_text or query_text.lower() in ("status", "stats", "状态", "运行状态")
    ):
        uptime_sec = max(0.0, time.time() - _START_TIME)
        iq_bot = getattr(inline_query, "bot", None)
        bot_uname = (
            (getattr(iq_bot, "username", "") if iq_bot else "")
            or getattr(ctx.settings, "bot_username", "")
            or "Bot"
        )
        handle_tag = f" (@{html.escape(bot_uname)})" if bot_uname else ""
        b_name = getattr(ctx, "bot_name", "") or "Nami"
        status_text = i18n_t(
            "inline_status_card",
            locale=iq_loc,
            name=html.escape(b_name),
            handle=handle_tag,
            hours=f"{uptime_sec / 3600:.1f}",
            tone=html.escape(ctx.settings.persona_tone),
            models="\n".join(
                model_lines(
                    ctx.llm.provider_status() if hasattr(ctx.llm, "provider_status") else {},
                    "inline_status_model",
                    ctx.settings.llm_model,
                    iq_loc,
                )
            ),
            username=html.escape(bot_uname),
        )
        results.append(
            InlineQueryResultArticle(
                id="bot_status",
                title=i18n_t("inline_status_title", locale=iq_loc, name=b_name),
                description=i18n_t(
                    "inline_status_desc", locale=iq_loc, model=ctx.settings.llm_model, hours=f"{uptime_sec / 3600:.1f}"
                ),
                input_message_content=InputTextMessageContent(
                    message_text=status_text,
                    parse_mode="HTML",
                ),
            )
        )

    # 2. Keyword memory search supporting pagination offsets and limits.
    if query_text and query_text.lower() not in ("status", "stats", "状态", "运行状态"):
        hits = ctx.store.memories.search_global(
            query_text, limit=page_size, offset=current_offset, public_only=True
        )
        for row in hits:
            mid = row["id"]
            content = row["content"]
            dt_str = datetime.fromtimestamp(row["ts"], tz=UTC).strftime("%Y-%m-%d")
            card_text = i18n_t(
                "inline_memory_card",
                locale=iq_loc,
                name=html.escape(getattr(ctx, "bot_name", "") or "Nami"),
                mid=mid,
                content=html.escape(content),
                date=dt_str,
            )
            results.append(
                InlineQueryResultArticle(
                    id=f"mem_{mid}",
                    title=f"🧠 #{mid} {content[:24]}",
                    description=i18n_t("inline_memory_desc", locale=iq_loc, date=dt_str, content=content[:40]),
                    input_message_content=InputTextMessageContent(
                        message_text=card_text,
                        parse_mode="HTML",
                    ),
                )
            )

        if len(hits) >= page_size:
            next_offset = str(current_offset + len(hits))

        if not results and current_offset == 0:
            results.append(
                InlineQueryResultArticle(
                    id="no_match",
                    title=i18n_t("inline_no_match_title", locale=iq_loc),
                    description=i18n_t("inline_no_match_desc", locale=iq_loc, query=query_text),
                    input_message_content=InputTextMessageContent(
                        message_text=i18n_t(
                            "inline_no_match_text",
                            locale=iq_loc,
                            query=html.escape(query_text),
                            name=html.escape(getattr(ctx, "bot_name", "") or "Nami"),
                        ),
                    ),
                )
            )

    await inline_query.answer(results, cache_time=0, is_personal=True, next_offset=next_offset)


@fallback_router.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def on_group(message: Message, bot: Bot, ctx: AppContext) -> None:
    await _handle(ctx, bot, message)


@fallback_router.message(F.chat.type == ChatType.PRIVATE)
async def on_private(message: Message, bot: Bot, ctx: AppContext) -> None:
    await _handle(ctx, bot, message)


@fallback_router.message()
async def on_other(message: Message, bot: Bot, ctx: AppContext) -> None:
    """Channels and anything else still gets recorded if readable."""
    if message.chat.type in (ChatType.CHANNEL,):
        return
    await _handle(ctx, bot, message)


@fallback_router.edited_message()
async def on_edited(message: Message, ctx: AppContext) -> None:
    """改过的消息只更正窗口里的正文，不触发一次新的回复。"""
    await _handle_edit(ctx, message)

