"""The gates of a reply: the `gate` stage of `_flush`, and the join gates of a line that is not to her.

`gate_batch` and `gate_recheck` are the `gate` stage of a batch (cooldown, hourly limits, windows,
daily cost, silence, the bubble limit). A batch that must wait goes back through the `requeue`
callable of `_flush`, so this module does not import core.py.

`evaluate_interjection_gates` is the entry point for one member line (a `GroupLine`); `she_joins`
is the last gate, with the Jev check. `window_counts` and `window_over` are the reply window that
the `gate` stage of `_flush` also uses.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .. import chat_settings
from ..access import is_group_chat
from ..closure import JOIN_MIN, assess, join_score, should_offer_stop
from ..config import Settings, local_zone
from ..cost import cost_alert_owner_text, cost_alert_plan, day_spend, day_start
from ..decide import (
    circadian_base_probability,
    is_incomplete_utterance_opener,
    is_shutup_directive,
    pass_probability,
    reply_necessity,
)
from ..events import log_event
from ..i18n import t as i18n_t
from ..local_time import day_at, start_on
from ..messages import is_statement
from ..pacing import window_since
from ..tg_errors import TELEGRAM_ERRORS
from ..tools import owner_preview
from .batching import Requeue
from .bg import GOOD_NIGHT_NOTE, JOIN_OFFER_NOTE, STOP_OFFER_NOTE
from .reply_trace import Decision
from .reply_trace import note as note_decision

if TYPE_CHECKING:
    from aiogram import Bot

    from . import AppContext, PendingTurn
    from .core import ChatState

log = logging.getLogger(__name__)

# At most one Jev join check per chat in this time.
JOIN_CHECK_SECONDS = 30.0
# Local odds at or above this are a clear reason to speak, so Jev is not asked.
JOIN_SURE_ODDS = 0.8
# An open chat raises the local odds by this much. The hour and /panel pacing stay in them.
JOIN_OPEN_BOOST = 1.5
# The `plans` kind of the last night in which she answered a good night of a group. The key is the chat ID.
_GOOD_NIGHT_KIND = "good_night"


def _night(settings: Settings, now: float) -> str:
    """The night of `now`, from noon to noon on her clock: a good night at 23:50 and one at 02:00 are in one night."""
    zone = local_zone(settings)
    day, _ = day_at(now, zone, 12)
    return str(int(start_on(day, zone)))


def good_night_free(ctx: AppContext, chat_id: int, now: float) -> bool:
    """She answered no good night of this group in this night. An answer to a member who called her does not count."""
    row = ctx.store.plans.get(_GOOD_NIGHT_KIND, str(chat_id))
    return row is None or row.get("payload") != _night(ctx.settings, now)


def note_good_night(ctx: AppContext, chat_id: int, said_at: float) -> None:
    """Her answer to a good night of the group went out: the next one of this night is a line as each other one.

    `said_at` is the time of the good night, not of the answer: the two can be on two sides of noon."""
    ctx.store.plans.put(_GOOD_NIGHT_KIND, str(chat_id), payload=_night(ctx.settings, said_at))
    log_event(log, "Good night answered chat=%s", chat_id)


def window_counts(
    ctx: AppContext, chat_id: int, settings: Settings, now: float
) -> tuple[int, int]:
    """她在一个短窗和一个长窗里各发了几条。

    从库里数（``messages`` 表里她自己的行），未记录在进程内：重启后账不该清零，
    而且一次回复里的每一段、贴纸都各算一条。
    """
    short = long = 0
    if not ctx.bot_id:
        return 0, 0
    if settings.reply_window_short > 0:
        since = window_since(now, settings.reply_window_short)
        short = len(ctx.store.messages.bot_message_times(chat_id, ctx.bot_id, since))
    if settings.reply_window_long > 0:
        since = window_since(now, settings.reply_window_long)
        long = len(ctx.store.messages.bot_message_times(chat_id, ctx.bot_id, since))
    return short, long


def window_over(settings: Settings, short: int, long: int) -> bool:
    """短窗或长窗任一超限即为真。上限为 0 的那一档等于没开。"""
    if settings.reply_window_short_cap and short >= settings.reply_window_short_cap:
        return True
    return bool(settings.reply_window_long_cap and long >= settings.reply_window_long_cap)


def _admit(chat_id: int, rule: str, joined: bool = False, **values: Any) -> bool:
    """Admission runs before the flush opens a reply turn."""
    note_decision(Decision("admit", "go" if joined else "drop", rule, "Join decision", values), chat_id=chat_id)
    return joined


def stop_requested(state: ChatState, message: Any, text: str, now: float, *, reply: bool) -> bool:
    """Check once, before direct replies, games and joins diverge."""
    if not (reply or (state.last_reply and now - state.last_reply <= 180.0)):
        return False
    if not is_statement(message) or not is_shutup_directive(text):
        return False
    state.silence_until = state.told_quiet_until = now + 600.0
    log.info("Silence started chat=%s reason=member_stop seconds=600 is_reply=%s", message.chat.id, reply)
    return True


def check_early_dismiss(
    state: ChatState,
    *,
    chat_id: int,
    text: str,
    is_group: bool,
    direct: bool,
    addressed_elsewhere: bool,
    now: float,
    good_night: bool = False,
) -> bool:
    """第一段：前置阻断卫语句。若消息应被直接忽略丢弃则返回 True。

    `good_night`: only a silence that a member asked for holds the line (`held_by_silence`).
    """
    # 1. Ignore interactions addressed to competing bots.
    if addressed_elsewhere:
        _admit(chat_id, "other_addressee")
        return True

    if is_group and held_by_silence(state, direct, now, good_night=good_night):
        _admit(chat_id, "silence")
        return True

    # 3. Punctuation-only input suppression.
    if is_group and not direct:
        cleaned_punct = (text or "").strip()
        if len(cleaned_punct) <= 2 and all(ch in "？?！!。.~～…" for ch in cleaned_punct):
            _admit(chat_id, "punctuation")
            return True

    return False


@dataclass(frozen=True)
class GroupLine:
    """One member line that does not address her: the input of the interjection gates."""

    text: str
    user: Any
    is_group: bool
    direct: bool
    addressed_elsewhere: bool
    has_at: bool
    has_mention: bool
    now: float
    # A good night to the group that she can answer in this night (`good_night_free`).
    good_night: bool = False


def _necessity_score(ctx: AppContext, chat_id: int, state: ChatState, line: GroupLine) -> int:
    """The scored reason to speak (`reply_necessity`), 0 when the score is off. Reads only."""
    settings = ctx.settings
    store = ctx.store
    now = line.now
    if not settings.reply_necessity_enabled:
        return 0
    focus_active = bool(state.last_reply) and (now - state.last_reply) < settings.focus_window
    speaker_aff = 50
    user = line.user
    if user and getattr(user, "id", 0):
        with contextlib.suppress(Exception):
            prof = store.profiles.get(chat_id, user.id)
            if prof and prof.get("affinity") is not None:
                speaker_aff = int(prof["affinity"])
    chat_silence = max(0.0, now - state.last_human_msg) if state.last_human_msg else 0.0
    slang_matched = bool(
        line.text and store.plans.match_slangs(chat_id, line.text, limit=1)
    )
    return reply_necessity(
        text=line.text,
        has_at=line.has_at,
        has_mention=line.has_mention,
        is_group=line.is_group,
        focus_active=focus_active,
        pending=state.since_reply,
        pressure_pending=settings.reply_pressure_pending,
        silence_seconds=max(0.0, now - state.last_reply) if state.last_reply else 0.0,
        self_ratio=state.pacing.self_ratio(),
        affinity=speaker_aff,
        chat_silence_seconds=chat_silence,
        has_slang_hit=slang_matched,
    )


def _join_odds(settings: Any, base_prob: float, *, score: int, now: float) -> float | None:
    """The odds that she joins a line, from the score, the /pacing of the chat (`base_prob`,
    `chat_settings.pacing_of`) and the hour.

    None: the pacing of the chat is 0, so she does not join. A pure function.
    """
    if base_prob <= 0.0:
        return None

    # Circadian pacing modulation adjusting interjection chances by hour and weekend.
    local_dt = datetime.fromtimestamp(now, local_zone(settings))
    eff_base_prob = (
        base_prob
        if base_prob >= 1.0
        else circadian_base_probability(base_prob, hour=local_dt.hour, weekday=local_dt.weekday())
    )

    return pass_probability(
        score,
        threshold=settings.reply_necessity_score,
        soft_hi=settings.reply_necessity_soft_hi,
        base=settings.interject_probability
        if eff_base_prob == settings.interject_probability
        else eff_base_prob,
    )


def _join_gates_open(ctx: AppContext, chat_id: int, state: ChatState, now: float) -> bool:
    """The roll and the pacing gates after the odds: burst, cooldown, hourly cap, window."""
    settings = ctx.settings
    # With Jev, she_joins replaces this roll after the cheaper gates below.
    if not jev_decides(settings, chat_id) and (roll := random.random()) >= state.join_odds:
        return _admit(chat_id, "join_draw", roll=roll, odds=state.join_odds)
    # Burst silence guard: hold back interjections during rapid human dialogue.
    if state.is_chat_burst(settings.chat_velocity_burst):
        return _admit(chat_id, "burst", limit=settings.chat_velocity_burst)
    # Dynamic cooldown decay increasing delay on successive interjections.
    eff_cooldown = state.pacing.interject_cooldown(
        settings.interject_cooldown, settings.interject_decay_step
    )
    if now - state.last_reply < eff_cooldown:
        return _admit(chat_id, "cooldown", elapsed=now - state.last_reply, limit=eff_cooldown)
    if not state.pacing.allow_hourly(settings.interject_hourly_cap):
        return _admit(chat_id, "hourly_limit", cap=settings.interject_hourly_cap)
    # Window capacity gate suppressing unprompted interjections.
    counts = window_counts(ctx, chat_id, settings, now)
    if window_over(settings, *counts):
        return _admit(chat_id, "rate_window", short=counts[0], long=counts[1])
    return True


def evaluate_interjection_gates(ctx: AppContext, chat_id: int, state: ChatState, line: GroupLine) -> bool:
    """Evaluate whether an unaddressed group message warrants an interjection.

    Returns True if the bot should speak, or False if silenced by any gate.
    The writes to `state` are the line count, the time of the last member line, and the
    join odds. `_necessity_score`, `_join_odds` and `_join_gates_open` decide.

    A good night needs no reason to speak: the roll, the burst, the cooldown, the hourly cap and the
    window do not apply to it. A pace of 0 does.
    """
    state.pacing.note_member_line()

    # Stage 1: Pre-execution guard clauses.
    if check_early_dismiss(
        state,
        chat_id=chat_id,
        text=line.text,
        is_group=line.is_group,
        direct=line.direct,
        addressed_elsewhere=line.addressed_elsewhere,
        now=line.now,
        good_night=line.good_night,
    ):
        return False

    # A scored reason to speak beats the coin flip. The tuned probability stays
    # as the baseline path, so this only ever adds replies the old gate missed.
    score = _necessity_score(ctx, chat_id, state, line)
    state.last_human_msg = line.now
    if line.is_group and is_incomplete_utterance_opener(line.text):
        return _admit(chat_id, "unfinished_line")
    pacing, _ = chat_settings.pacing_of(ctx.store, chat_id, ctx.settings.interject_probability)
    odds = _join_odds(ctx.settings, pacing, score=score, now=line.now)
    if odds is None:
        return _admit(chat_id, "pace_zero")
    state.join_odds = odds
    return line.good_night or _join_gates_open(ctx, chat_id, state, line.now)


def jev_decides(settings: Any, chat_id: int) -> bool:
    return is_group_chat(chat_id) and bool(settings.jev_api_key)


async def she_joins(ctx: AppContext, chat_id: int, state: ChatState, now: float) -> bool:
    """The last gate on an unprompted turn. She can still answer [[pass]] after this."""
    if not jev_decides(ctx.settings, chat_id) or state.pending:
        return True
    odds = state.join_odds
    roll = random.random()
    if odds >= JOIN_SURE_ODDS:
        return _admit(chat_id, "join_sure_draw", roll < odds, roll=roll, odds=odds)
    # Rolled first, so a turn that cannot join sends nothing to Jev.
    if roll >= min(1.0, odds * JOIN_OPEN_BOOST):
        return _admit(chat_id, "join_precheck", roll=roll, odds=odds, boost=JOIN_OPEN_BOOST)
    if now - state.last_join_check < JOIN_CHECK_SECONDS:
        # A refusal holds for the whole wait.
        return _admit(chat_id, "join_cached", state.join_open and roll < odds, open=state.join_open, roll=roll, odds=odds)
    state.last_join_check = now
    state.join_open = True
    topic, last_reply = state.topic_gen, state.last_reply
    score = await join_score(ctx.store, ctx.settings, chat_id, ctx.bot_id)
    # A reset or a reply can land during the call.
    if state.topic_gen != topic or state.last_reply != last_reply:
        return _admit(chat_id, "join_stale", reset=state.topic_gen != topic)
    if score is None:
        return _admit(chat_id, "join_fallback", roll < odds, roll=roll, odds=odds)
    joined = score >= JOIN_MIN
    state.join_open = joined
    log_event(log, "Join check chat=%s score=%.2f odds=%.2f joined=%s", chat_id, score, odds, joined)
    return _admit(chat_id, "join_score", joined, score=score, threshold=JOIN_MIN, odds=odds)


# Bounds on pacing retry wait timers avoiding busy spin cycles.
# Lower bound avoids immediate retry; upper bound caps delay at 60 seconds.
# Periodic 60s checks ensure timely resumption when gates reopen.
REQUEUE_MIN_DELAY = 0.5
REQUEUE_MAX_DELAY = 60.0


def held_by_silence(state: ChatState, direct: bool, now: float, *, good_night: bool = False) -> bool:
    """A turn buffered before she chose silence must not speak right after it.

    A pass of hers on another line does not hold a good night. A member who asked for quiet does, and her pass on
    a good night holds the next one."""
    return not direct and now < (max(state.told_quiet_until, state.good_night_hold_until) if good_night else state.silence_until)


def requeue_delay(state: ChatState, settings: Settings, *, cooldown: bool) -> float:
    """How long a batch a pacing gate turned away should wait before retrying."""
    now = time.time()
    if cooldown:
        wait = settings.direct_cooldown - (now - state.last_reply)
    else:
        # The hourly window rolls on `hour_start`, so retry on that clock.
        wait = state.hour_start + 3600.0 - now
    return max(REQUEUE_MIN_DELAY, min(REQUEUE_MAX_DELAY, wait))


async def cost_alert(
    ctx: AppContext,
    bot: Bot,
    chat_id: int,
    state: ChatState,
    *,
    spent: float,
    budget: float,
    blocked: bool,
    tell_chat: bool = True,
) -> None:
    """超预算提醒：给每个 owner 私聊一条；真拦下时在群里留一句。

    同一个 chat 用 state.cost_alert_at 限频，超预算后每条消息都提醒一遍会把
    owner 私聊刷屏。所有发送都吞掉异常——Telegram 不允许 bot 主动私聊没跟它
    说过话的人（403），提醒失败不能把回复流程带崩。
    """
    settings = ctx.settings
    now = time.time()
    notify_owner, notify_group = cost_alert_plan(
        settings.cost_gate,
        last_at=state.cost_alert_at,
        now=now,
        window=settings.cost_alert_window_seconds,
        enabled=settings.cost_alert_enabled,
    )
    if not (notify_owner or notify_group):
        return
    state.cost_alert_at = now
    if notify_owner:
        for owner_id in sorted(settings.owner_ids):
            text = cost_alert_owner_text(spent, budget, blocked, locale=chat_settings.owner_locale(ctx.store, owner_id))
            try:
                await bot.send_message(owner_id, text)
            except TELEGRAM_ERRORS as exc:  # Notification failure does not interrupt reply workflow.
                log.info("Cost alert to owner not sent owner=%s: %s", owner_id, exc)
    if notify_group and tell_chat:
        text = settings.cost_alert_group_text or i18n_t("cost_alert_group", locale=chat_settings.effective_locale(ctx.store, chat_id))
        try:
            await bot.send_message(chat_id, text, link_preview_options=owner_preview(settings.cost_alert_group_text or ""))
        except TELEGRAM_ERRORS as exc:  # Group notification failure does not interrupt reply workflow.
            log.warning("Cost note to group not sent chat=%s: %s", chat_id, exc)


@dataclass(frozen=True)
class Gate:
    """The result of the `gate` stage (`gate_batch`): may she answer the batch now, and with how many bubbles.

    `allowed` is False when the flush must stop: the batch was dropped, or `gate_batch` put it
    back (`_requeue`) to be tried again later. `reply_cap` is the bubble limit of the reply
    when `allowed` is True, else 0. `rule` is the rule of the exit (the `rule` of its `Decision`).
    """

    allowed: bool
    reply_cap: int
    rule: str

    @property
    def skipped_for(self) -> str:
        """The `reason` of the INFO line `Flush skipped`: `silence` for the silence hold, else `gate`."""
        return "silence" if self.rule == "silence" else "gate"


async def gate_batch(
    ctx: AppContext,
    bot: Bot,
    chat_id: int,
    state: ChatState,
    turns: list[PendingTurn],
    *,
    direct: bool,
    requeue: Requeue,
    good_night: bool = False,
    tell_chat: bool = True,
) -> Gate:
    """The `gate` stage: cooldown, hourly limits, rate windows, daily cost and silence; the bubble limit.

    It runs under `state.busy`, after the batch is taken. The rules run in this order, and
    the first one that stops the batch is its exit. A direct batch that must wait goes
    back to `pending` (`requeue`, from `_flush`) on the clock of its rule. The caller writes the INFO
    line `Flush skipped` for each exit that is not `go`.

    Exits, each with one debug `Decision` of the stage `gate`:
    - `wait` (direct) or `drop` (not direct), rule `cooldown`: her last reply is less than
      `DIRECT_COOLDOWN` or the current join cooldown (base and streak) seconds old.
    - `wait`, rule `hourly_limit`: direct, and `DIRECT_HOURLY_CAP` direct replies in this hour.
    - `drop`, rule `hourly_limit`: not direct, and `INTERJECT_HOURLY_CAP` replies in this hour.
    - `drop`, rule `rate_window`: not direct, and her messages in the short or the long
      window reached their limit. Also the INFO line `Interjection skipped`.
    - `drop`, rule `daily_cost`: the model spend of today reached `COST_BUDGET_DAILY`, with
      `COST_GATE=on`. The background spend counts only up to the budget less `COST_REPLY_RESERVE`
      (`cost.DaySpend.for_replies`). In shadow mode the spend gives a WARN line and the batch goes on.
    - `drop`, rule `silence`: not direct, and she chose silence (`silence_until`).
    - `go`: rule `rate_window`, invited in a group with a full window: 1 bubble, or a join with fewer
      places left than `INTERJECT_SEGMENTS_MAX`: the places left;
      rule `interject_bubble_limit`, not direct: `INTERJECT_SEGMENTS_MAX` bubbles;
      rule `bubble_limit`, else: `REPLY_SEGMENTS_HARD_MAX` bubbles.

    `good_night`: a batch that is not direct and has a good night to the group. It has the cooldown of a
    direct batch and waits for it, the hourly limit does not stop it, and a full window leaves it 1 bubble.
    `tell_chat` False: the cost alert goes to the owners only, and the chat gets no line about it.
    """
    settings = ctx.settings
    invited = direct or good_night

    # Pacing is re-checked here because the window lasts seconds and another
    # flush may already have spoken in the meantime.
    cooldown = settings.direct_cooldown if invited else state.pacing.interject_cooldown(
        settings.interject_cooldown, settings.interject_decay_step
    )
    if time.time() - state.last_reply < cooldown:
        note_decision(Decision("gate", "wait" if invited else "drop", "cooldown", "gate: cooldown", {
            "direct": direct, "good_night": good_night, "cooldown": cooldown,
            "since_last_reply": round(time.time() - state.last_reply, 1), "action": "wait" if invited else "no reply",
        }), chat_id=chat_id)
        if invited:
            requeue(turns, requeue_delay(state, settings, cooldown=True))
        return Gate(False, 0, "cooldown")

    if direct:
        if not state.pacing.allow_hourly(settings.direct_hourly_cap, direct=True):
            note_decision(Decision("gate", "wait", "hourly_limit", "gate: hourly limit", {
                "direct": True, "limit": settings.direct_hourly_cap, "action": "wait",
            }), chat_id=chat_id)
            requeue(turns, requeue_delay(state, settings, cooldown=False))
            return Gate(False, 0, "hourly_limit")
    elif not good_night and not state.pacing.allow_hourly(settings.interject_hourly_cap):
        note_decision(Decision("gate", "drop", "hourly_limit", "gate: hourly limit", {
            "direct": False, "limit": settings.interject_hourly_cap, "action": "no reply",
        }), chat_id=chat_id)
        return Gate(False, 0, "hourly_limit")

    # Rate windows: voluntary interjections silenced when limits are exhausted.
    # Directly addressed turns are answered but condensed into a single message.
    window_short, window_long = window_counts(ctx, chat_id, settings, time.time())
    over_window = window_over(settings, window_short, window_long)
    if over_window and not invited:
        note_decision(Decision("gate", "drop", "rate_window", "gate: rate window", {
            "direct": False, "action": "no reply",
            "in_short_window": f"{window_short}/{settings.reply_window_short_cap}",
            "in_long_window": f"{window_long}/{settings.reply_window_long_cap}",
        }), chat_id=chat_id)
        log.info("Interjection skipped chat=%s reason=rate_window short=%d long=%d", chat_id, window_short, window_long)
        return Gate(False, 0, "rate_window")
    # The windows keep her from flooding a group. A private chat is a talk of two: there a reply
    # that is cut to one bubble loses its answer (2026-11-11: 3 of 4 bubbles to the owner).
    reply_cap = 1 if over_window and is_group_chat(chat_id) else settings.reply_segments_hard_max
    cap_rule = "rate_window" if over_window and is_group_chat(chat_id) else "bubble_limit"
    if not over_window and not direct:
        reply_cap = settings.interject_segments_max
        cap_rule = "interject_bubble_limit"
        # A join can use only the places left in both windows. A good night is invited.
        if not invited:
            if settings.reply_window_short and settings.reply_window_short_cap:
                reply_cap = min(reply_cap, settings.reply_window_short_cap - window_short)
            if settings.reply_window_long and settings.reply_window_long_cap:
                reply_cap = min(reply_cap, settings.reply_window_long_cap - window_long)
            if reply_cap < settings.interject_segments_max:
                cap_rule = "rate_window"

    # Cost gate accounting; logs warning without blocking in shadow mode. The background spend counts only
    # up to the budget less COST_REPLY_RESERVE, so background jobs cannot use the part of replies.
    if settings.cost_budget_daily > 0:
        day = day_spend(ctx.store, day_start(time.time(), local_zone(settings)), overrides=settings.cost_prices)
        spent = day.for_replies(settings.cost_budget_daily, settings.cost_reply_reserve)
        if spent >= settings.cost_budget_daily:
            if settings.cost_gate == "on":
                log.warning(
                    "Daily model spend %.2f reached budget limit %.2f; skipping reply chat=%s"
                    " reply=%.2f background=%.2f counted=%.2f reserve=%.2f",
                    day.total,
                    settings.cost_budget_daily,
                    chat_id,
                    day.reply,
                    day.background,
                    spent,
                    settings.cost_reply_reserve,
                )
            else:
                log.warning(
                    "Shadow mode: daily model spend %.2f is over the %.2f budget; replying anyway chat=%s"
                    " reply=%.2f background=%.2f counted=%.2f reserve=%.2f",
                    day.total,
                    settings.cost_budget_daily,
                    chat_id,
                    day.reply,
                    day.background,
                    spent,
                    settings.cost_reply_reserve,
                )
            blocked = settings.cost_gate == "on"
            await cost_alert(
                ctx,
                bot,
                chat_id,
                state,
                # The owner reads the real spend of the day, not the count of the gate.
                spent=day.total,
                budget=settings.cost_budget_daily,
                blocked=blocked,
                tell_chat=tell_chat,
            )
            if blocked:
                note_decision(Decision("gate", "drop", "daily_cost", "gate: daily cost", {
                    "spent": round(day.total, 2), "reply": round(day.reply, 2), "background": round(day.background, 2),
                    "counted": round(spent, 2), "budget": settings.cost_budget_daily, "action": "no reply",
                }), chat_id=chat_id)
                return Gate(False, 0, "daily_cost")

    # She chose silence (a pass, or a member asked for quiet) after these turns were buffered.
    now = time.time()
    if held_by_silence(state, direct, now, good_night=good_night):
        note_decision(Decision("gate", "drop", "silence", "gate: silence", {
            "direct": False, "silence_left": round(state.silence_until - now, 1), "action": "no reply",
        }), chat_id=chat_id)
        return Gate(False, 0, "silence")

    # `rule`: the rule that set the bubble limit.
    note_decision(Decision("gate", "go", cap_rule, "gates passed", {
        "direct": direct, "good_night": good_night, "turns": len(turns),
        "in_short_window": f"{window_short}/{settings.reply_window_short_cap}",
        "in_long_window": f"{window_long}/{settings.reply_window_long_cap}",
        "over_window": over_window, "bubble_cap": reply_cap,
    }), chat_id=chat_id)
    return Gate(True, reply_cap, cap_rule)


@dataclass(frozen=True)
class GateRecheck:
    """The result of `gate_recheck`: may the reply still go to the model, and the offer note of the prompt.

    `note` is `GOOD_NIGHT_NOTE`, `STOP_OFFER_NOTE` or `JOIN_OFFER_NOTE` for a batch that is not direct, else "".
    `rule` is the rule of the exit (the `rule` of its `Decision`).
    """

    allowed: bool
    note: str
    rule: str


async def stop_offer_holds(ctx: AppContext, chat_id: int) -> bool:
    """Read the talk again, with any new messages. A new question clears the hint.

    This runs on the reply path under the chat lock, so it has a hard time limit,
    and any failure only means that she gets no note.
    """
    settings = ctx.settings
    try:
        # Longer than the HTTP limit, so that a slow Jev still falls back to local rules.
        hint = await asyncio.wait_for(
            assess(ctx.store, settings, chat_id, ctx.bot_id), timeout=settings.closure_timeout * 2
        )
    except TimeoutError:
        note_decision(Decision("gate", "change", "closure_timeout", "Closure recheck timed out"), chat_id=chat_id)
        hint = None
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError) as exc:
        log.warning("Closure recheck failed chat=%s error=%s", chat_id, type(exc).__name__)
        hint = None
    holds = should_offer_stop(hint, settings.closure_min_confidence)
    state = ctx.state(chat_id)
    state.closure_gen += 1
    if not holds:
        rule = "closure_unavailable" if hint is None else "closure_rejected"
        note_decision(Decision("gate", "change", rule, "Stop offer removed"), chat_id=chat_id)
        state.stop_offer_until = 0.0
    return holds


async def gate_recheck(
    ctx: AppContext, chat_id: int, state: ChatState, *, direct: bool, good_night: bool = False,
) -> GateRecheck:
    """The `gate` stage, second part: the offer note, and the silence check again, before the model call.

    These two rules are not in `gate_batch`: they run after the link watch, the typing pause
    and the user lines, as before. `stop_offer_holds` reads the newest messages, and a
    member can ask for silence during the pause. The caller adds `note` to the lines of
    the prompt.

    Exits, each with one debug `Decision` of the stage `gate`:
    - `drop`, rule `silence_recheck`: not direct, and she chose silence after `gate_batch`.
      Also the INFO line `She stays quiet on a buffered turn`.
    - `go`, rule `good_night`: not direct, and a member says good night to the group: the note `GOOD_NIGHT_NOTE`.
    - `go`, rule `stop_offer`: not direct, and the stop hint holds: the note `STOP_OFFER_NOTE`.
    - `go`, rule `join_offer`: not direct, else: the note `JOIN_OFFER_NOTE`.
    - `go`, rule `invited`: direct: no note.
    """
    if good_night:
        # A goodbye ends a talk, so the stop hint holds for each good night and is not asked for.
        offer, rule = GOOD_NIGHT_NOTE, "good_night"
    elif not direct and time.time() < state.stop_offer_until and await stop_offer_holds(ctx, chat_id):
        offer, rule = STOP_OFFER_NOTE, "stop_offer"
    elif not direct:
        offer, rule = JOIN_OFFER_NOTE, "join_offer"
    else:
        offer, rule = "", "invited"
    # Also here: a member can ask for silence during the recheck.
    now = time.time()
    if held_by_silence(state, direct, now, good_night=good_night):
        note_decision(Decision("gate", "drop", "silence_recheck", "gate: silence before the model", {
            "direct": False, "silence_left": round(state.silence_until - now, 1), "action": "no reply",
        }), chat_id=chat_id)
        log_event(log, "She stays quiet on a buffered turn chat=%s", chat_id)
        return GateRecheck(False, offer, "silence_recheck")
    note_decision(Decision("gate", "go", rule, "gate: before the model", {"direct": direct}), chat_id=chat_id)
    return GateRecheck(True, offer, rule)
