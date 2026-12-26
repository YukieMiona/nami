"""Streaming message assembly, human interruption detection, and multi-segment delivery pipeline.

Modularized component of the handlers pipeline.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import sqlite3
import time
from enum import Enum
from typing import TYPE_CHECKING, Any

import aiohttp
from aiogram import Bot
from aiogram.enums import ChatAction
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import Message

from ..access import is_group_chat
from ..config import Settings
from ..decide import effective_sticker_chance
from ..i18n import calculate_text_relevance, current_locale
from ..llm import LLMClient
from ..media import choose_sticker, sticker_line
from ..messages import actor_id
from ..reply_parse import pick_auto_emotion, reply_units
from ..tg_errors import TELEGRAM_ERRORS
from ..tools import PageSources, preview_options
from ..trace import text as trace_text
from ..trace import trace
from ..voice import VoiceNote, send_voice_note
from .quoting import (
    QUOTE_LIMIT,
    clean_quote_snippet,
    is_synthetic_quote_label,
    quote_text,
    reply_kwargs,
    reply_target,
)
from .reply_trace import Decision, mood
from .reply_trace import note as note_decision

if TYPE_CHECKING:
    from ..db import Store

log = logging.getLogger("tgbot")

# Streaming threshold constants aligned with canonical handlers baseline
_STREAM_MIN_CHARS = 8
_STREAM_START_UNITS = 30

_STORE_READ_ERRORS = (sqlite3.Error, OSError)

# How long "choosing a sticker" shows before a sticker (seconds, from and to).
STICKER_PICK_SECONDS = (1.5, 2.5)
# After a pick that took longer than this, the status is sent again before the sticker.
STICKER_STATUS_REFRESH = 3.0

# The wait before the one second try of a bubble after a transient send error (seconds).
SEND_RETRY_WAIT = 0.6
# The last edit of a streamed first bubble gets a second try after flood control (`TelegramRetryAfter`)
# that asks for this many seconds or less.
STREAM_LAST_EDIT_MAX_WAIT = 5.0
# Removed from the start of the missing part of a cut first bubble before it is sent. Only
# white space and full-width marks: "." "," ":" can be in a number ("3.5", "1,000", "12:30").
_MISSING_LEAD = " \n，、；：。"
# Send errors that a second try can cure: the network to Telegram, or a Telegram server
# error. `asyncio.TimeoutError` is `TimeoutError` (Python 3.11 and later); aiogram 3.31
# raises `TelegramNetworkError` for a request timeout of its session (2026-11-11).
_TRANSIENT_SEND_ERRORS: tuple[type[Exception], ...] = (
    TelegramNetworkError,
    TelegramServerError,
    aiohttp.ClientError,
    TimeoutError,
)
# The texts that made a send error transient before the types did; kept, so an error that
# got a second try before still gets one.
_TRANSIENT_SEND_TEXTS = ("502", "504", "bad gateway", "gateway timeout", "connection reset", "connecttimeout")


def _is_transient_send_error(exc: BaseException) -> bool:
    """True for a send error that one more try, after `SEND_RETRY_WAIT`, can cure."""
    if isinstance(exc, _TRANSIENT_SEND_ERRORS):
        return True
    err_str = str(exc).lower()
    return any(k in err_str for k in _TRANSIENT_SEND_TEXTS)


class Streamer:
    """Turn progressive streaming model outputs into visual typing messages in Telegram.

    The first update sends a new message; subsequent updates edit that message. Telegram
    has implicit rate limits on message editing, so edits are throttled by at least interval
    seconds. Intermediate updates are skipped if the model writes faster; any failure simply
    stops editing while keeping sent text intact. message_id=0 indicates no message was sent,
    causing the caller to fall back to a single non-streaming send.
    """

    def __init__(
        self,
        bot: Bot,
        message: Message,
        *,
        store: Store,
        bot_name: str,
        anchor: int,
        quote: str = "",
        interval: float = 0.8,
        on_first_sent: object | None = None,
        sent_marker: dict | None = None,
        sources: PageSources | None = None,
    ) -> None:
        self._bot = bot
        self._message = message
        self._store = store
        self._bot_name = bot_name
        self._anchor = anchor
        self._quote = quote
        self._interval = max(0.2, interval)
        self._chat_id = message.chat.id
        self._thread_id = getattr(message, "message_thread_id", None)
        self._shown = ""
        self._sources = sources
        self._page = ""
        self._sent_at = 0.0
        self._stopped = False
        self.message_id = 0
        # What the members have of bubble 1 after `finish`: the text on screen, with the missing part when it went out.
        self.delivered = ""
        # True from the start of the send of the first bubble: it can be on screen before `message_id` is set.
        # False again when that send failed.
        self.started = False
        self._persisted = False
        self._sent_marker = sent_marker
        self._on_first_sent = on_first_sent

    @property
    def shown(self) -> str:
        """The text of the streamed bubble on the screen, or "" when no bubble was sent."""
        return self._shown if self.message_id else ""

    async def on_text(self, text: str) -> None:
        """Show `text`, the start of the first bubble that the reply sends (`reply_parse.stream_reader`, from
        `compose._stream_sink`): send it as a new message, or edit the message to it.

        A text that does not start with the text on screen stops the edits (for example the answer of a fallback
        model): the last edit (`finish`) gives the bubble its text.
        """
        if self._stopped:
            return
        text = (text or "").strip()
        if len(text) < _STREAM_MIN_CHARS:
            return
        # Only a long first bubble starts the stream.
        if not self.message_id and reply_units(text) < _STREAM_START_UNITS:
            return
        if text == self._shown:
            return
        if not text.startswith(self._shown):
            self._stopped = True
            return
        now = time.monotonic()
        if self.message_id and now - self._sent_at < self._interval:
            return
        if not self.message_id:
            self.started = True
        ok = await (self._edit(text) if self.message_id else self._create(text))
        if not ok:
            # A first bubble that failed is not on screen (a late line can then stop the answer).
            self.started = bool(self.message_id)
            self._stopped = True
            return
        self._shown = text
        self._sent_at = now

    async def _create(self, text: str) -> bool:
        # Pre-flight calibration: adjust self._anchor and self._quote if earlier turn matches closer.
        # Calibrate target reference dynamically to latest contextual state.
        if len(text) >= _STREAM_MIN_CHARS:
            reply_msg = getattr(self._message, "reply_to_message", None)
            reply_origin_id = int(getattr(reply_msg, "message_id", 0) or 0)
            reply_origin_uid = int(getattr(getattr(reply_msg, "from_user", None), "id", 0) or 0)
            bot_uid = int(getattr(self._bot, "id", 0) or 0)
            # Direct reply guard: lock triggering message if user directly replied to bot.
            if not (bot_uid > 0 and reply_origin_uid == bot_uid):
                # A private chat has one other person: no re-anchoring there.
                hist_msgs = self._store.messages.recent(self._chat_id, 10) if is_group_chat(self._chat_id) else []
                cur_labels = self._store.messages.anchor_labels(self._chat_id, self._anchor)
                cur_score = calculate_text_relevance(text, cur_labels[1]) if cur_labels else 0.0
                best_mid = 0
                best_score = cur_score
                now_stream_ts = int(time.time())
                for hm in reversed(hist_msgs):
                    hts = int(hm.get("ts") or 0)
                    if hts > 0 and (now_stream_ts - hts) > 180:
                        continue
                    hmid = int(hm.get("message_id") or 0)
                    if hmid <= 0 or hmid == self._anchor or int(hm.get("user_id") or 0) == bot_uid:
                        continue
                    htext = str(hm.get("text") or "").strip()
                    if not htext:
                        continue
                    h_score = calculate_text_relevance(text, htext)
                    if h_score > best_score and (
                        h_score - cur_score >= 14.0 or (cur_score <= 4.0 and h_score >= 18.0)
                    ):
                        best_score = h_score
                        best_mid = hmid
                if best_mid > 0 and best_mid != reply_origin_id:
                    log.info(
                        "Stream anchor moved anchor=%s to=%s score=%.1f>%.1f",
                        self._anchor,
                        best_mid,
                        best_score,
                        cur_score,
                    )
                    self._anchor = best_mid
                    _, raw_t = self._store.messages.anchor_labels(self._chat_id, self._anchor)
                    self._quote = clean_quote_snippet(raw_t, QUOTE_LIMIT)

        # finish() and record_partial() store self._anchor: a group row keeps whom
        # she answered also when the bubble shows no reply.
        target = reply_target(self._store, self._chat_id, self._anchor)
        if target.shown != self._anchor:
            self._quote = ""
        self._anchor = target.stored
        quote = None
        if self._quote and target.shown:
            quote = "" if is_synthetic_quote_label(self._quote) else self._quote
        payload = reply_kwargs(target.shown, quote, message_thread_id=self._thread_id)
        payload["link_preview_options"] = preview_options(text, self._sources)
        try:
            sent = await self._bot.send_message(self._chat_id, text, **payload)
        except TELEGRAM_ERRORS as exc:
            err_text = str(exc).lower()
            if "not found" in err_text and ("replied" in err_text or "reply" in err_text):
                try:
                    retry_kw = {
                        "message_thread_id": self._thread_id,
                        "allow_sending_without_reply": True,
                        "link_preview_options": payload["link_preview_options"],
                    }
                    sent = await self._bot.send_message(self._chat_id, text, **retry_kw)
                except TELEGRAM_ERRORS as inner_exc:
                    log.warning("Stream first bubble not sent chat=%s after=retry_without_quote: %s", self._chat_id, inner_exc)
                    return False
            elif "parse entities" in err_text or "can't parse" in err_text:
                log.warning("Stream first bubble entities refused chat=%s; plain text is tried", self._chat_id)
                plain_payload = dict(payload)
                plain_payload.pop("parse_mode", None)
                try:
                    sent = await self._bot.send_message(self._chat_id, text, **plain_payload)
                except TELEGRAM_ERRORS as inner_exc:
                    log.warning("Stream first bubble not sent chat=%s after=plain_text: %s", self._chat_id, inner_exc)
                    return False
            else:
                log.warning("Stream first bubble refused chat=%s: %s", self._chat_id, exc)
                return False
        self.message_id = int(sent.message_id)
        self._shown = text
        if self._sent_marker is not None:
            self._sent_marker["sent"] = True
        if callable(getattr(self, "_on_first_sent", None)):
            self._on_first_sent()
        log.info("Stream first bubble sent chat=%s chars=%d", self._chat_id, len(text))
        return True

    async def _edit(self, text: str) -> bool:
        try:
            await self._bot.edit_message_text(
                text=text, chat_id=self._chat_id, message_id=self.message_id, link_preview_options=preview_options(text, self._sources),
            )
        except TelegramBadRequest as exc:
            if "not modified" in str(exc).lower():
                return True
            if "parse entities" in str(exc).lower() or "can't parse" in str(exc).lower():
                log.warning("Stream edit entities refused chat=%s; plain text is tried", self._chat_id)
                try:
                    await self._bot.edit_message_text(
                        text=text, chat_id=self._chat_id, message_id=self.message_id, link_preview_options=preview_options(text, self._sources),
                    )
                    return True
                except TELEGRAM_ERRORS:
                    pass
            log.warning("Stream edit stopped chat=%s: %s", self._chat_id, exc)
            return False
        except TELEGRAM_ERRORS as exc:
            log.warning("Stream edit stopped chat=%s: %s", self._chat_id, exc)
            return False
        return True

    def record_partial(self) -> None:
        """Persist already-sent text fragment into database upon cancellation to prevent memory loss."""
        if not self.message_id or not self._shown or self._persisted:
            return
        self._persisted = True
        reply_name, reply_text = self._store.messages.anchor_labels(self._chat_id, self._anchor)
        self._store.messages.add_her(
            self._chat_id,
            self._bot.id,
            self._bot_name,
            self._shown,
            kind="text",
            reply_to_id=self._anchor,
            reply_to_name=(reply_name or ""),
            reply_to_text=reply_text,
            message_id=self.message_id,
        )

    async def _edit_error(self, text: str) -> Exception | None:
        """One edit of the streamed bubble to `text`, with no log line: None when the bubble shows `text`."""
        try:
            await self._bot.edit_message_text(
                text=text, chat_id=self._chat_id, message_id=self.message_id,
                link_preview_options=preview_options(text, self._sources, self._page),
            )
        except TELEGRAM_ERRORS as exc:
            if isinstance(exc, TelegramBadRequest) and "not modified" in str(exc).lower():
                return None
            return exc
        return None

    async def _last_edit(self, final: str) -> tuple[Exception | None, str, int, float]:
        """The last edit, to `final`: (the error of the last try, or None when the bubble shows `final`; the type
        of the error of the first try, or ""; the tries; the wait before the second try).

        A second try comes after a transient error (`_is_transient_send_error`, after `SEND_RETRY_WAIT`)
        or after flood control that asks for `STREAM_LAST_EDIT_MAX_WAIT` seconds or less.
        """
        exc = await self._edit_error(final)
        if exc is None:
            return None, "", 1, 0.0
        first = type(exc).__name__
        wait = _last_edit_wait(exc)
        if wait is None:
            return exc, first, 1, 0.0
        await asyncio.sleep(wait)
        return await self._edit_error(final), first, 2, wait

    async def _send_missing(self, missing: str) -> str:
        """The part of bubble 1 that the cut bubble does not show, as a new message just after it, stored as her
        row. Returns "" when it went out, else the type of the error that Telegram gave."""
        try:
            sent = await self._bot.send_message(
                self._chat_id, missing, message_thread_id=self._thread_id, disable_notification=True,
                link_preview_options=preview_options(missing, self._sources, self._page),
            )
        except TELEGRAM_ERRORS as exc:
            return type(exc).__name__
        self._store.messages.add_her(
            self._chat_id, self._bot.id, self._bot_name, missing, kind="text",
            message_id=int(getattr(sent, "message_id", 0) or 0),
        )
        return ""

    async def finish(self, text: str, *, page: str = "") -> bool:
        """Finalize the first segment into the edited message; returns whether bubble 1 is done.

        True: the streamed bubble is bubble 1, and the caller sends only the bubbles after it.
        False: no bubble shows any of it (nothing streamed, or Telegram does not find the bubble
        any more), and the caller sends the full first segment.

        The last edit gets one more try (`_last_edit`). When it still fails, the bubble keeps the
        text that it shows, and that text is the stored row: a second full copy of bubble 1 is not
        sent (it went out two times, one of them cut). When the bubble shows the start of
        `final`, the text that is missing goes out as a new message just after it, so the member
        sees bubble 1 one time and complete. Each failed first try gives one WARN line with the
        type of the error and what was done (`then=`).
        """
        if not self.message_id:
            return False
        self._page = page
        final = (text or "").strip()
        missing = cut_by = ""
        if final and final != self._shown:
            exc, first, tries, waited = await self._last_edit(final)
            if exc is None:
                if tries > 1:
                    log.warning("Stream last edit done on the second try chat=%s error=%s waited=%.1fs",
                                self._chat_id, first, waited)
                self._shown = final
            elif _bubble_gone(exc):
                log.warning("Stream last edit failed chat=%s error=%s tries=%d then=sent_again reason=not_found",
                            self._chat_id, first, tries)
                return False
            else:
                cut_by = f"error={first} tries={tries}"
                if final.startswith(self._shown):
                    missing = final[len(self._shown):].lstrip(_MISSING_LEAD)
        row_text = self.delivered = self._shown
        if row_text:
            if not self._persisted:
                self._persisted = True
                # Persist message only once at completion; intermediate edits carry no memory utility.
                reply_name, reply_text = self._store.messages.anchor_labels(self._chat_id, self._anchor)
                self._store.messages.add_her(
                    self._chat_id,
                    self._bot.id,
                    self._bot_name,
                    row_text,
                    kind="text",
                    reply_to_id=self._anchor,
                    reply_to_name=reply_name,
                    reply_to_text=reply_text,
                    message_id=self.message_id,
                )
            else:
                self._store.messages.update_by_message_id(self._chat_id, self.message_id, row_text)
        if cut_by:
            # After the row of the cut bubble, so that the history keeps the order of the screen.
            if not missing:
                then = "kept_cut"
            else:
                error = await self._send_missing(missing)
                then = f"missing_not_sent error={error}" if error else "sent_missing"
                if not error:
                    self.delivered = final
            log.warning("Stream last edit failed chat=%s %s shown=%d of=%d then=%s",
                        self._chat_id, cut_by, len(self._shown), len(final), then)
        return True


def _last_edit_wait(exc: BaseException) -> float | None:
    """Seconds before the second try of the last stream edit after `exc`; None: no second try."""
    if isinstance(exc, TelegramRetryAfter):
        wait = float(exc.retry_after)
        return wait if 0.0 <= wait <= STREAM_LAST_EDIT_MAX_WAIT else None
    return SEND_RETRY_WAIT if _is_transient_send_error(exc) else None


def _bubble_gone(exc: BaseException) -> bool:
    """True when Telegram does not find the streamed bubble (for example a member deleted it): nothing of it shows."""
    text = str(exc).lower()
    return isinstance(exc, TelegramBadRequest) and ("not found" in text or "message_id_invalid" in text)


def latest_human_mid(store: Store, chat_id: int, bot_id: int) -> int:
    """Get the message_id of the most recent human message in the chat to detect interjections."""
    with contextlib.suppress(_STORE_READ_ERRORS):
        rows = store.messages.recent(chat_id, 3)
        for r in reversed(rows or ()):
            uid = int(r.get("user_id") or 0)
            mid = int(r.get("message_id") or 0)
            if mid > 0 and uid != bot_id:
                return mid
    return 0


def was_interrupted_by_human(store: Store, chat_id: int, bot_id: int, baseline_mid: int) -> bool:
    """Check whether other members sent messages since baseline_mid (interjection detection)."""
    if baseline_mid <= 0:
        return False
    with contextlib.suppress(_STORE_READ_ERRORS):
        rows = store.messages.recent(chat_id, 1)
        if rows:
            last_r = rows[-1]
            uid = int(last_r.get("user_id") or 0)
            mid = int(last_r.get("message_id") or 0)
            if mid > baseline_mid and uid != bot_id:
                return True
    return False


def compute_segment_delay(text: str, base_min: float, base_max: float) -> float:
    """Compute dynamic typing pause based on segment length for natural conversation pacing."""
    low = min(base_min, base_max)
    high = max(base_min, base_max)
    if low >= high:
        return low
    base = random.uniform(low, high)
    char_len = len((text or "").strip())
    # Simulate human typing pacing: add approx 0.08s per 10 characters.
    type_bonus = (char_len // 10) * 0.08
    return min(high + 0.6, max(low, base + type_bonus))


def _bubble_target(
    store: Store,
    chat_id: int,
    *,
    index: int,
    seg_pos: int,
    anchor: int,
    anchors: list[int] | None,
    seen_reply_targets: set[int],
    bot_uid: int,
    entry_human_mid: int,
) -> tuple[int | None, int]:
    """The message that bubble `index` answers before the newest-message rule (`reply_target`).

    A target that an earlier bubble already answered is dropped, unless a member wrote in the
    pause; then the main anchor comes back. `seen_reply_targets` gets the new target. Returns the
    target and the newest member message ID to compare with at the next bubble.
    """
    # Match target reference per segment, deduping repeated references.
    cur_target_mid = None
    if anchors and seg_pos < len(anchors):
        if anchors[seg_pos] > 0:
            cur_target_mid = anchors[seg_pos]
    elif index == 0 and anchor > 0:
        cur_target_mid = anchor

    # Deduplicate repeated references: follow-up segments send as clean bubbles.
    # Restore anchor reference if interrupted by third-party chat during pause.
    if cur_target_mid:
        if cur_target_mid in seen_reply_targets:
            if not was_interrupted_by_human(store, chat_id, bot_uid, entry_human_mid):
                cur_target_mid = None
            else:
                entry_human_mid = latest_human_mid(store, chat_id, bot_uid)
        else:
            seen_reply_targets.add(cur_target_mid)
    elif (
        index > 0
        and anchor > 0
        and was_interrupted_by_human(store, chat_id, bot_uid, entry_human_mid)
    ):
        cur_target_mid = anchor
        entry_human_mid = latest_human_mid(store, chat_id, bot_uid)
    return cur_target_mid, entry_human_mid


class _BubbleStep(Enum):
    """What `send_segments` does after `_send_bubble`."""

    SENT = "sent"  # the bubble went out: book it and go on
    SKIP = "skip"  # the bubble did not go out: try the next one
    GIVE_UP = "give_up"  # 2 bubbles in a row did not go out: stop the reply
    STOP = "stop"  # the second try failed: stop the reply here (`stopped_at`)


async def _send_bubble(
    bot: Bot,
    chat_id: int,
    text: str,
    payload: dict,
    *,
    index: int,
    thread_id: int | None,
    cur_target_mid: int | None,
    anchor: int,
    failures: int,
    voice: VoiceNote | None = None,
    sources: PageSources | None = None,
    page: str = "",
) -> tuple[Message | None, _BubbleStep, int]:
    """Send one bubble with its fallbacks: a refused quote, one second try after a transient
    error, a lost reply target, refused entities. With `voice`, the bubble is the caption of that
    voice message (`send_voice_note`). Returns the sent message, the next step and the count of
    failures in a row."""
    sent_msg = None

    async def send(**kwargs: Any) -> Message:
        kwargs["link_preview_options"] = preview_options(text, sources, page)
        if voice is not None:
            return await send_voice_note(bot, chat_id, voice, text, **kwargs)
        return await bot.send_message(chat_id, text, **kwargs)

    try:
        try:
            sent_msg = await send(**payload)
        except TelegramBadRequest:
            # Only a bad request can be about the quote; a network error goes to the
            # transient path below with the quote kept.
            if "reply_parameters" not in payload:
                raise
            log.warning("Quote refused chat=%s; the reply goes to the full message", chat_id)
            payload.pop("reply_parameters")
            payload["reply_to_message_id"] = cur_target_mid or anchor
            payload["allow_sending_without_reply"] = True
            sent_msg = await send(**payload)
    except TELEGRAM_ERRORS as exc:
        err_str = str(exc).lower()
        if _is_transient_send_error(exc):
            # Exactly one second try, with the same payload. A duplicate is possible: when
            # Telegram accepted the first request and only its answer was lost (a timeout),
            # the bubble goes out twice. That risk is accepted; a lost line is worse.
            first_error = type(exc).__name__
            await asyncio.sleep(SEND_RETRY_WAIT)
            try:
                sent_msg = await send(**payload)
            except TELEGRAM_ERRORS as retry_exc:
                log.warning(
                    "Bubble not sent chat=%s index=%d error=%s tries=2",
                    chat_id, index + 1, type(retry_exc).__name__,
                )
                note_decision(Decision("send", "drop", "send_retry", "bubble not sent", {
                    "index": index + 1, "error": first_error, "retry_error": type(retry_exc).__name__,
                    "tries": 2,
                }), chat_id=chat_id)
                # A reply with a hole, or a second line without its first, is worse than
                # a shorter reply: the later bubbles and the sticker are not sent.
                return None, _BubbleStep.STOP, failures
            log.warning("Bubble sent on the second try chat=%s index=%d error=%s", chat_id, index + 1, first_error)
            note_decision(Decision("send", "change", "send_retry", "bubble sent on the second try", {
                "index": index + 1, "error": first_error, "tries": 2,
            }), chat_id=chat_id)

        if not sent_msg:
            if "not found" in err_str and ("replied" in err_str or "reply" in err_str):
                log.info("Reply anchor not found chat=%s; the bubble is sent without a quote", chat_id)
                safe_payload = {
                    "message_thread_id": thread_id,
                    "disable_notification": (index > 0),
                    "allow_sending_without_reply": True,
                }
                try:
                    sent_msg = await send(**safe_payload)
                except TELEGRAM_ERRORS as inner_exc:
                    failures += 1
                    note_decision(Decision("send", "drop", "send_failed_without_quote", "bubble not sent", {
                        "index": index + 1, "error": type(inner_exc).__name__, "failures": failures,
                        "after": "retry without quote",
                    }), chat_id=chat_id)
                    log.warning("Bubble not sent chat=%s bubble=%d after=retry_without_quote: %s", chat_id, index + 1, inner_exc)
                    if failures >= 2:
                        return None, _BubbleStep.GIVE_UP, failures
                    return None, _BubbleStep.SKIP, failures
            elif "parse entities" in err_str or "can't parse" in err_str:
                log.warning("Bubble entities refused chat=%s bubble=%d; plain text is tried: %s", chat_id, index + 1, exc)
                plain_payload = dict(payload)
                plain_payload.pop("parse_mode", None)
                try:
                    sent_msg = await send(**plain_payload)
                except TELEGRAM_ERRORS as inner_exc:
                    failures += 1
                    note_decision(Decision("send", "drop", "send_failed_plain_text", "bubble not sent", {
                        "index": index + 1, "error": type(inner_exc).__name__, "failures": failures,
                        "after": "plain text resend",
                    }), chat_id=chat_id)
                    log.warning("Bubble not sent chat=%s bubble=%d after=plain_text: %s", chat_id, index + 1, inner_exc)
                    if failures >= 2:
                        return None, _BubbleStep.GIVE_UP, failures
                    return None, _BubbleStep.SKIP, failures
            else:
                failures += 1
                note_decision(Decision("send", "drop", "send_failed", "bubble not sent", {
                    "index": index + 1, "error": type(exc).__name__, "failures": failures,
                }), chat_id=chat_id)
                log.warning("Bubble not sent chat=%s bubble=%d: %s", chat_id, index + 1, exc)
                if failures >= 2:
                    return None, _BubbleStep.GIVE_UP, failures
                return None, _BubbleStep.SKIP, failures
    return sent_msg, _BubbleStep.SENT, failures


async def _send_sticker(
    bot: Bot,
    message: Message,
    *,
    settings: Settings,
    store: Store,
    llm: LLMClient,
    bot_name: str,
    segments: list[str],
    emotion: str | None,
    anchor: int,
    cap: int,
    used: int,
    arousal: float,
    sent_any: bool,
    report: dict[str, Any] | None,
) -> bool:
    """The sticker or GIF after the bubbles: the emotion of the model, or a local pick. Returns
    `sent_any`, set when the sticker went out."""
    chat_id = message.chat.id
    thread_id = getattr(message, "message_thread_id", None)
    if not emotion:
        # Model omitted explicit emoji directive; fall back to local heuristics.
        # Fallback emotion selection modulated by active chat arousal and speaker affinity levels.
        target_aff = 50
        sticker_pref = 1.0
        uid = actor_id(message)
        is_media = bool(getattr(message, "sticker", None) or getattr(message, "animation", None))
        if is_media:
            sticker_pref = 1.25
        if uid:
            with contextlib.suppress(_STORE_READ_ERRORS):
                prof = store.profiles.get(chat_id, uid)
                if prof and prof.get("affinity") is not None:
                    target_aff = int(prof["affinity"])
        eff_chance = effective_sticker_chance(
            getattr(settings, "sticker_auto_chance", 0.0),
            arousal=arousal,
            affinity=target_aff,
            is_media_turn=is_media,
            user_sticker_pref=sticker_pref,
        )
        emotion = pick_auto_emotion(segments, chance=eff_chance, roll=random.random())

    if emotion and not (settings.sticker_enabled and (cap <= 0 or used < cap)):
        trace("sticker", "no sticker", chat=chat_id, emotion=emotion, enabled=settings.sticker_enabled, sent=used, bubble_cap=cap)
    if emotion and settings.sticker_enabled and (cap <= 0 or used < cap):
        # "Choosing a sticker" shows while she picks, not only in the moment before the send:
        # the status came after the pick and stayed for under a second, so nobody saw it
        # (2026-11-11).
        picking_from = time.monotonic()
        with contextlib.suppress(TELEGRAM_ERRORS):
            await bot.send_chat_action(chat_id, ChatAction.CHOOSE_STICKER, message_thread_id=thread_id)
        sticker = await choose_sticker(
            store,
            llm,
            emotion=emotion,
            context=" ｜ ".join(segments),
            animations=settings.sticker_animation_candidates,
            use_llm=settings.sticker_pick_llm,
            locale=current_locale(),
            sets=settings.sticker_sets,
            chat_id=chat_id,
            muted=settings.muted_names,
        )
        if sticker:
            if time.monotonic() - picking_from > STICKER_STATUS_REFRESH:
                # Telegram shows a status for about 5 seconds: a slow pick gets it again.
                with contextlib.suppress(TELEGRAM_ERRORS):
                    await bot.send_chat_action(chat_id, ChatAction.CHOOSE_STICKER, message_thread_id=thread_id)
            # The status stays for STICKER_PICK_SECONDS at least, also when the pick was fast.
            await asyncio.sleep(max(0.0, random.uniform(*STICKER_PICK_SECONDS) - (time.monotonic() - picking_from)))
            is_animation = (sticker.get("kind") or "sticker") == "animation"
            label = "GIF" if is_animation else "sticker"
            try:
                if is_animation:
                    # GIFs must not use send_sticker API which is rejected by Telegram.
                    sent_sticker = await bot.send_animation(
                        chat_id,
                        sticker["file_id"],
                        reply_to_message_id=anchor if not sent_any else None,
                        allow_sending_without_reply=True,
                        message_thread_id=thread_id,
                        disable_notification=True,
                    )
                else:
                    sent_sticker = await bot.send_sticker(
                        chat_id,
                        sticker["file_id"],
                        reply_to_message_id=anchor if not sent_any else None,
                        allow_sending_without_reply=True,
                        message_thread_id=thread_id,
                        disable_notification=True,
                    )
            except TELEGRAM_ERRORS as exc:
                err_lower = str(exc).lower()
                is_dead_file = any(
                    kw in err_lower
                    for kw in (
                        "wrong file identifier",
                        "invalid file_id",
                        "file reference",
                        "wrong remote file",
                        "sticker_invalid",
                    )
                )
                if is_dead_file:
                    store.stickers.retire(int(sticker.get("id") or 0))
                    log.info(
                        "Sticker retired kind=%s id=%s reason=dead_file: %s", label, sticker.get("id"), exc
                    )
                else:
                    log.warning("Sticker not sent kind=%s id=%s: %s", label, sticker.get("id"), exc)
            else:
                sent_mid = getattr(sent_sticker, "message_id", 0) if sent_sticker else 0
                # Quota, history trace, and reverse mapping persisted in a single transaction.
                # Eliminates partial failure state inconsistencies between accounting and state.
                with store.transaction():
                    store.stickers.bump(int(sticker["id"]))
                    store.messages.add_her(
                        chat_id,
                        bot.id,
                        bot_name,
                        sticker_line(
                            sticker,
                            # Read now, not at the choice: the member who told her can use /forgetme in between.
                            store.stickers.words(str(sticker.get("unique_id") or ""), chat_id=chat_id),
                            "animation" if is_animation else "sticker",
                        ),
                        kind="sticker",
                        message_id=sent_mid,
                    )
                    # Map Telegram message ID back to sticker record for subsequent reaction feedback.
                    # Messages table stores line descriptor; exact file mapping maintained in stickers.
                    store.stickers.record_send(chat_id, sent_mid, int(sticker["id"]))
                sent_any = True
                if report is not None:
                    report["sticker"] = 1

    return sent_any


async def send_segments(
    bot: Bot,
    message: Message,
    *,
    settings: Settings,
    store: Store,
    llm: LLMClient,
    bot_name: str,
    segments: list[str],
    emotion: str | None,
    anchor: int = 0,
    quote: str = "",
    first_done: bool = False,
    max_messages: int = 0,
    anchors: list[int] | None = None,
    arousal: float = 0.30,
    report: dict[str, Any] | None = None,
    voice: VoiceNote | None = None,
    sources: PageSources | None = None,
    page: str = "",
) -> bool:
    """Deliver a multi-part reply the way a human types it. `voice` is the sound for the first bubble.

    With a `report` dict, it gets `texts` (the text of each bubble that Telegram accepted here),
    `bubbles` (the text bubbles that Telegram accepted here)
    and `sticker` (1 when a sticker or a GIF went out).

    ``anchor`` is the Telegram message the reply quotes by default.
    ``anchors`` allows per-segment independent reply targeting for multi-topic answers.
    """
    chat_id = message.chat.id
    sent_any = first_done
    anchor = anchor or message.message_id
    reply_name, reply_text = store.messages.anchor_labels(chat_id, anchor)
    thread_id = getattr(message, "message_thread_id", None)

    cap = max_messages if max_messages > 0 else settings.reply_segments_hard_max
    used = 1 if first_done else 0
    wanted = segments
    if cap > 0:
        segments = segments[: max(0, cap - used)]
    if len(segments) < len(wanted):
        note_decision(Decision("limit", "change", "bubble_limit", "bubbles cut by the limit", {
            "wanted": len(wanted), "kept": len(segments), "bubble_cap": cap,
            "first_already_sent": first_done, "cut": trace_text(wanted[len(segments):]),
        }), chat_id=chat_id)

    failures = 0
    sent_bubbles = 0
    # The position in `segments` of a bubble whose second try failed: the reply stops there.
    stopped_at: int | None = None
    seen_reply_targets: set[int] = set()
    if first_done and anchor:
        seen_reply_targets.add(anchor)
    bot_uid = int(getattr(bot, "id", 0) or 0)
    entry_human_mid = latest_human_mid(store, chat_id, bot_uid)

    note_decision(Decision("send", "go", "send_bubbles", "sending", {
        "bubbles": len(segments), "first_already_sent": first_done, "bubble_cap": cap, "emotion": mood(emotion),
    }), chat_id=chat_id)
    for index, text in enumerate(segments, start=1 if first_done else 0):
        seg_pos = index - (1 if first_done else 0)
        if index == 0 and not first_done:
            delay = 0.0
        else:
            low = min(settings.segment_delay_min, settings.segment_delay_max)
            high = max(settings.segment_delay_min, settings.segment_delay_max)
            delay = compute_segment_delay(text, low, high)
        if delay > 0:
            try:
                await bot.send_chat_action(chat_id, ChatAction.TYPING, message_thread_id=thread_id)
                trace("reply", "typing shown", chat=chat_id, site="bubble", index=index, delay_ms=int(delay * 1000))
            except TELEGRAM_ERRORS as exc:
                trace("reply", "typing not shown", chat=chat_id, site="bubble", index=index, error=type(exc).__name__)
            await asyncio.sleep(delay)

        cur_target_mid, entry_human_mid = _bubble_target(
            store, chat_id, index=index, seg_pos=seg_pos, anchor=anchor, anchors=anchors,
            seen_reply_targets=seen_reply_targets, bot_uid=bot_uid, entry_human_mid=entry_human_mid,
        )
        # A group row keeps the target that is not shown (see reply_target).
        target = reply_target(store, chat_id, cur_target_mid)
        cur_target_mid = target.shown or None

        seg_quote = ""
        if cur_target_mid:
            if cur_target_mid == anchor and quote:
                seg_quote = clean_quote_snippet(quote_text(quote), QUOTE_LIMIT)
            else:
                _, raw_t = store.messages.anchor_labels(chat_id, cur_target_mid)
                seg_quote = clean_quote_snippet(raw_t, QUOTE_LIMIT)
        raw_quote_text = quote_text(quote) if (cur_target_mid == anchor and quote) else ""
        is_synth = bool(
            cur_target_mid
            and (is_synthetic_quote_label(raw_quote_text) or is_synthetic_quote_label(seg_quote))
        )
        has_text_quote = bool(cur_target_mid and seg_quote and len(seg_quote) >= 2 and not is_synth)
        quote_arg = None
        if is_synth or has_text_quote:
            quote_arg = seg_quote if has_text_quote else ""
        payload = reply_kwargs(
            cur_target_mid, quote_arg, message_thread_id=thread_id, disable_notification=(index > 0),
        )
        sent_msg, step, failures = await _send_bubble(
            bot, chat_id, text, payload, index=index, thread_id=thread_id, sources=sources, page=page,
            cur_target_mid=cur_target_mid, anchor=anchor, failures=failures, voice=voice if index == 0 else None,
        )
        if step is _BubbleStep.STOP:
            stopped_at = seg_pos
            break
        if step is _BubbleStep.GIVE_UP:
            break
        if step is _BubbleStep.SKIP:
            continue
        failures = 0
        sent_bubbles += 1
        note_decision(Decision("send", "go", "bubble_sent", "bubble sent", {
            "index": index + 1, "chars": len(text), "message_id": getattr(sent_msg, "message_id", 0),
            "quoted": cur_target_mid or 0, "text": trace_text(text),
        }), chat_id=chat_id)
        stored_target = target.stored
        if stored_target:
            reply_name, reply_text = store.messages.anchor_labels(chat_id, stored_target)
        else:
            reply_name, reply_text = ("", "")

        final_mid = getattr(sent_msg, "message_id", 0) if sent_msg else 0
        final_reply_id = stored_target or 0
        if final_mid and final_reply_id == final_mid:
            # Self-reference guard: reject circular self-referencing message pointers.
            final_reply_id = 0
            reply_name, reply_text = ("", "")

        store.messages.add_her(
            chat_id,
            bot.id,
            bot_name,
            text,
            kind="voice" if index == 0 and voice is not None and voice.sent else "text",
            reply_to_id=final_reply_id,
            reply_to_name=reply_name,
            reply_to_text=reply_text,
            message_id=final_mid,
        )
        if report is not None:
            report.setdefault("texts", []).append(text)
        sent_any = True
        used += 1

    if report is not None:
        report["bubbles"] = sent_bubbles
    if stopped_at is not None:
        left = len(segments) - stopped_at - 1
        log.warning(
            "Reply stopped chat=%s sent=%d left=%d reason=send_failed",
            chat_id, sent_bubbles + (1 if first_done else 0), left,
        )
        note_decision(Decision("send", "drop", "send_stopped", "reply stopped", {
            "wanted": len(segments), "sent": sent_bubbles, "left": left, "sticker": "no",
        }), chat_id=chat_id)
        return sent_any
    if sent_bubbles < len(segments):
        # The loop stops after 2 failures in a row: the bubbles after them are not tried.
        note_decision(Decision("send", "drop", "failures_in_a_row", "bubbles not sent", {
            "wanted": len(segments), "sent": sent_bubbles, "failures_in_a_row": failures,
        }), chat_id=chat_id)

    return await _send_sticker(
        bot, message, settings=settings, store=store, llm=llm, bot_name=bot_name, segments=segments,
        emotion=emotion, anchor=anchor, cap=cap, used=used, arousal=arousal, sent_any=sent_any, report=report,
    )


