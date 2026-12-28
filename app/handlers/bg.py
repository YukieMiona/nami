"""Background task workers and auto-unpin maintenance."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import Message

from ..closure import assess, should_offer_stop
from ..events import log_event
from ..media import tag_sticker
from ..messages import (
    is_auto_channel_pin,
    is_channel_pin,
)
from ..summaries import SUMMARY_MARK, maybe_summarize
from ..tg_errors import TELEGRAM_ERRORS
from .reply_trace import Decision
from .reply_trace import note as note_decision

if TYPE_CHECKING:
    from ..handlers import AppContext

log = logging.getLogger(__name__)

_bg_tasks: set[asyncio.Task] = set()


def keep_task(task: asyncio.Task) -> None:
    """Hold a reference to a background task until it ends; `drain_background` waits for it."""
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)

# Model-only note on a turn that she was not called for. She keeps the decision.
STOP_OFFER_NOTE = (
    "(This exchange seems finished. You do not have to add anything. "
    "If you have nothing new, output only [[pass]].)"
)

# Model-only note on each turn that she was not called for.
JOIN_OFFER_NOTE = "(Nobody called you. Join only if you have something to add. If not, output only [[pass]].)"

# Model-only note on a good night to the group: her answer to it is expected, so it does not offer a pass first.
GOOD_NIGHT_NOTE = (
    "(A member says good night to the group. Say good night back in your own way, in one short line. "
    "Only if this is not a good night to the group, output only [[pass]].)"
)

# At most one summary task per chat, so the same rows are not summarized twice.
_summary_busy: set[int] = set()

# At most one closure check per chat. A reply during a check asks for one more.
_closure_busy: set[int] = set()
_closure_again: set[int] = set()

_SWEEP_CHAT_ERRORS = (*TELEGRAM_ERRORS, ValueError, TypeError)


def spawn_memory(ctx, chat_id: int, user_id: int, name: str, title: str) -> None:
    """Record impressions and long-term memories without blocking the reply.

    This has to run for every stored message: the old version sat behind the
    "should I speak?" early-returns, so it almost never got a chance to fire.
    """

    async def run() -> None:
        try:
            await ctx.memory.maybe_refresh_profile(chat_id, user_id, name)
            await ctx.memory.maybe_extract_memories(chat_id, title)
        except Exception as exc:  # a background task must never die silently
            log.error("Memory worker task failed chat=%s error=%s", chat_id, type(exc).__name__)

    task = asyncio.create_task(run())
    keep_task(task)


async def _refresh_closure(ctx, chat_id: int) -> None:
    """Read the end of the talk and keep or clear the hint for her next unprompted turn."""
    settings = ctx.settings
    state = ctx.state(chat_id)
    seen = (state.topic_gen, state.closure_gen)
    hint = await assess(ctx.store, settings, chat_id, ctx.bot_id)
    # A reset, a pass or a recheck during the call makes this result old.
    if (state.topic_gen, state.closure_gen) != seen:
        note_decision(Decision("gate", "change", "closure_stale", "Closure hint ignored"), chat_id=chat_id)
        return
    offer = should_offer_stop(hint, settings.closure_min_confidence)
    state.stop_offer_until = time.time() + settings.closure_cooldown if offer else 0.0
    if hint is None:
        note_decision(Decision("gate", "change", "closure_missing", "No closure hint"), chat_id=chat_id)
    else:
        log_event(
            log,
            "Closure chat=%s label=%s confidence=%.2f open_question=%s offer=%s",
            chat_id,
            hint.label,
            hint.confidence,
            hint.open_question,
            offer,
        )


def spawn_closure(ctx, chat_id: int) -> None:
    """Run the closure check off the reply path, so a slow check cannot delay her."""
    if chat_id in _closure_busy:
        _closure_again.add(chat_id)
        return
    _closure_busy.add(chat_id)

    async def run() -> None:
        try:
            await asyncio.wait_for(_refresh_closure(ctx, chat_id), timeout=ctx.settings.closure_timeout * 2)
        except TimeoutError:
            log.warning("Closure check timed out chat=%s limit=%.0fs", chat_id, ctx.settings.closure_timeout * 2)
        except Exception as exc:  # a background task must never die silently
            log.warning("Closure task failed chat=%s error=%s", chat_id, type(exc).__name__)
        finally:
            _closure_busy.discard(chat_id)
        if chat_id in _closure_again:
            _closure_again.discard(chat_id)
            spawn_closure(ctx, chat_id)

    task = asyncio.create_task(run())
    keep_task(task)


async def drain_background(timeout: float = 5.0) -> None:
    """Let in-flight memory work finish before the process goes away.

    Without this a `docker stop` can cut a memory extraction in half and the
    watermark still moves, so the batch is lost for good.
    """
    pending = [task for task in _bg_tasks if not task.done()]
    if not pending:
        return
    _, still_running = await asyncio.wait(pending, timeout=timeout)
    for task in still_running:
        task.cancel()
    if still_running:
        await asyncio.gather(*still_running, return_exceptions=True)


async def _unpin_once(bot: Bot, chat_id: int, message_id: int) -> None:
    """Unpin message in chat. Unpins newest pinned message if message_id is 0."""
    await bot.unpin_chat_message(chat_id=chat_id, message_id=message_id or None)


async def maybe_unpin_channel_post(
    ctx: AppContext,
    bot: Bot,
    chat_id: int,
    pinned: Message,
    service: Message | None = None,
) -> None:
    """Automatically unpin synchronized channel posts while preserving manual pins.

    When lacking permissions (missing admin rights or can_pin_messages), marks the chat
    in disabled cache to prevent repeated API calls; logs and retries other errors.
    Backs off with specified delay on TelegramRetryAfter rate limits.

    chat_id is provided by caller: realtime updates use message.chat.id, startup sweep
    uses getChat result.

    service is the pin service message object. Detection logic combines pin event heuristics;
    falls back to checking whether origin is a channel forward if no service message exists.
    """
    settings = ctx.settings
    if not settings.auto_unpin_enabled:
        return
    chat_id = int(chat_id)
    if chat_id in ctx.unpin_disabled:
        return
    if settings.auto_unpin_chat_ids and chat_id not in settings.auto_unpin_chat_ids:
        return
    if service is None:
        if not is_channel_pin(pinned):
            return
    elif not is_auto_channel_pin(service, pinned):
        return
    sender = getattr(pinned, "sender_chat", None)
    origin = int(getattr(sender, "id", 0) or 0)
    if settings.auto_unpin_channel_ids and origin not in settings.auto_unpin_channel_ids:
        return
    pinned_id = int(getattr(pinned, "message_id", 0) or 0)
    try:
        await _unpin_once(bot, chat_id, pinned_id)
    except TelegramRetryAfter as exc:
        delay = float(getattr(exc, "retry_after", 3) or 3)
        log.warning("Auto-unpin rate limited chat=%s retry_in=%.0fs", chat_id, delay)
        await asyncio.sleep(delay + 0.5)
        try:
            await _unpin_once(bot, chat_id, pinned_id)
        except TelegramBadRequest as retry_exc:
            log.warning("Auto-unpin retry failed chat=%s: %s", chat_id, retry_exc)
            return
        except TelegramRetryAfter as retry_exc:
            log.warning("Auto-unpin retry still rate limited chat=%s: %s", chat_id, retry_exc)
            return
        except Exception as retry_exc:  # best-effort: the outer boundary cannot see errors raised in this handler
            log.warning("Auto-unpin retry failed chat=%s error=%s: %s", chat_id, type(retry_exc).__name__, retry_exc)
            return
        log.info("Auto-unpinned channel post chat=%s message=%s channel=%s after_retry=yes", chat_id, pinned_id, origin)
        return
    except TelegramBadRequest as exc:
        detail = str(exc)
        log.warning("Auto-unpin failed chat=%s: %s", chat_id, detail)
        low = detail.lower()
        if "not enough rights" in low or "chat_admin_required" in low or "administrator" in low:
            ctx.unpin_disabled.add(chat_id)
            log.info("Auto-unpin turned off chat=%s reason=no_pin_rights", chat_id)
        return
    except Exception as exc:  # Catch network errors to avoid interrupting handler flow
        log.warning("Auto-unpin failed chat=%s error=%s: %s", chat_id, type(exc).__name__, exc)
        return
    log.info(
        "Auto-unpinned channel post chat=%s message=%s channel=%s", chat_id, pinned_id, origin
    )


async def sweep_channel_pins(ctx: AppContext, bot: Bot, chat_ids: list[int]) -> None:
    """服务启动时扫描并撤销群组内既有的频道同步置顶。

    处理离线期间产生的自动置顶事件。需配置 AUTO_UNPIN_SWEEP_ON_START=1 启用，
    默认关闭以避免误撤销历史置顶。
    """
    if not ctx.settings.auto_unpin_sweep_on_start:
        return
    await asyncio.sleep(3)  # 延迟启动清扫以等待 polling 初始化完成
    for raw in chat_ids:
        try:
            chat = await bot.get_chat(int(raw))
        except _SWEEP_CHAT_ERRORS as exc:
            log.warning("Startup pin sweep failed chat=%s: %s", raw, exc)
            continue
        pinned = getattr(chat, "pinned_message", None)
        if pinned is None:
            continue
        await maybe_unpin_channel_post(ctx, bot, int(raw), pinned)


def spawn_sticker_tag(ctx, bot: Bot, message: Message) -> None:
    """Tag a freshly harvested sticker or GIF once, off the reply path.

    The tag call costs one vision request per item and is cached in the DB
    forever, so something the group has already used is never described twice.
    """

    sticker = message.sticker
    kind = "sticker"
    if sticker is None:
        sticker = getattr(message, "animation", None)
        kind = "animation"
    if sticker is None or not ctx.settings.vision_enabled:
        return

    async def run() -> None:
        try:
            await tag_sticker(bot, ctx.llm, ctx.store, sticker, kind, settings=ctx.settings)
        except Exception as exc:
            log.warning("Sticker tagging task failed error=%s", type(exc).__name__)

    task = asyncio.create_task(run())
    keep_task(task)


def spawn_summary(ctx, chat_id: int, trimmed: list[dict]) -> None:
    """Fold history that has scrolled out of the prompt into a summary, off the reply path.

    The rows are read here, synchronously: the main path calls ``store.messages.prune()``
    soon after and deletes rows past ``MESSAGE_RETENTION``, so a background
    task that queried them later would find nothing.
    """
    settings = ctx.settings
    if not settings.summary_enabled or not chat_id or not trimmed:
        return
    if chat_id in _summary_busy:
        return
    store = ctx.store
    older_than = int(trimmed[0].get("id") or 0) - 1
    mark = store.counters.get(chat_id, SUMMARY_MARK)
    if older_than <= mark:
        return
    rows = store.messages.upto(chat_id, mark, older_than, settings.summary_max_rows)
    if len(rows) < settings.summary_min_rows:
        return
    _summary_busy.add(chat_id)

    async def run() -> None:
        try:
            await maybe_summarize(ctx.store, ctx.llm, ctx.settings, chat_id, rows)
        except Exception as exc:  # a background task must never die silently
            log.error("Summary task failed chat=%s error=%s", chat_id, type(exc).__name__)
        finally:
            _summary_busy.discard(chat_id)

    task = asyncio.create_task(run())
    keep_task(task)
