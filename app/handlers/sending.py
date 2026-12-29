"""The `send` stage of a reply: the bubbles go out, and the reply is booked.

`send_reply` is the entry point. `_flush` calls it with a `Reply` after the guards: the answer,
its main anchor and the reaction that landed. From here a cancel does not put the turns back.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..access import chat_allowed, is_private_chat
from ..events import log_event
from ..her_state import attach_link, has_page
from ..messages import actor_id, topic_of
from ..reply_parse import Fitted
from ..trace import trace
from ..voice import VoiceNote, for_first_bubble, late_voice
from . import record
from .anchors import (
    Anchor,
    anchor_after_limit,
    bubble_anchors,
    fit_before_stream,
    limit_bubbles,
)
from .bg import keep_task
from .stream import Streamer, send_segments

if TYPE_CHECKING:
    from aiogram import Bot

    from ..tools import PageSources
    from . import AppContext, PendingTurn
    from .compose import ReplyPage
    from .core import ChatState

log = logging.getLogger(__name__)


@dataclass
class Reply:
    """The answer that `send_reply` sends: the bubbles after the guards, and the facts of the batch.

    `segments`, `quote_ids` and `reply_prefixes` are index for index. `anchor` is the main anchor
    from `choose_anchor`. `reacted`: her reaction landed. `answered_by` and `by_fallback` are the
    provider of the answer ("" when no model answer recorded it). `taken_at`, `took` and
    `early_read` are the times of the `Reply sent` line. `voice`: the sound for the first bubble.
    """

    turns: list[PendingTurn]
    primary: PendingTurn
    direct: bool
    segments: list[str]
    quote_ids: list[int]
    reply_prefixes: list[Any]
    emotion: str | None
    anchor: Anchor
    reacted: bool
    reply_cap: int
    answered_by: str
    by_fallback: bool
    taken_at: float
    took: dict[str, float]
    early_read: bool
    voice: VoiceNote | None = None
    page: ReplyPage | None = None
    sources: PageSources | None = field(default=None, repr=False)


def _log_reply(ctx: AppContext, chat_id: int, reply: Reply, pick: Anchor, *, streamed: bool) -> None:
    """Report the final target with the bubble count before the limit."""
    turns, direct, segments = reply.turns, reply.direct, reply.segments
    if not streamed:
        pick.report_history(chat_id, reply.primary.message.message_id)
    answered_by, by_fallback = reply.answered_by, reply.by_fallback
    taken_at, took = reply.taken_at, reply.took
    if not answered_by:
        # No model answer recorded the provider (for example the fallback line after a
        # model error): the route of the client, as before.
        route = ctx.llm.provider_status() if hasattr(ctx.llm, "provider_status") else {}
        if not isinstance(route, dict):
            route = {}
        answered_by, by_fallback = route.get("active_model", ""), bool(route.get("primary_in_cooldown"))
    log_event(
        log,
        "Reply sent chat=%s %s turns=%d anchor=%s source=%s streamed=%s bubbles=%d chars=%d"
        " model=%s fallback=%s after=%ds queued=%.1fs ready=%.1fs context=%.1fs early=%s model_took=%.1fs",
        chat_id,
        "direct" if direct else "joined",
        len(turns),
        pick.message_id,
        pick.source,
        streamed,
        len(segments),
        len(" ／ ".join(segments)),
        answered_by,
        by_fallback,
        int(time.time() - min(float(t.at or time.time()) for t in turns)),
        # queued: the oldest turn waited this long before the batch was taken; ready: from the
        # take to the model call; context: the reads (in the pause when early=yes); model_took: the call.
        max(0.0, taken_at - min(float(t.at or taken_at) for t in turns)),
        max(0.0, took.get("model_start", taken_at) - taken_at),
        took.get("context", 0.0),
        "yes" if reply.early_read else "no",
        took.get("model", 0.0),
    )


async def send_reply(
    ctx: AppContext,
    bot: Bot,
    chat_id: int,
    state: ChatState,
    streamer: Streamer,
    reply: Reply,
    *,
    sent_marker: dict[str, bool],
    after_delivery: Callable[..., None],
) -> None:
    """Send the bubbles and the sticker of `reply`, then book it (`record.record_reply`)."""
    settings = ctx.settings
    turns, primary, direct = reply.turns, reply.primary, reply.direct
    segments, seg_quote_ids, seg_reply_prefixes = reply.segments, reply.quote_ids, reply.reply_prefixes
    emotion, reacted, reply_cap = reply.emotion, reply.reacted, reply.reply_cap
    # Past this point a cancel must not requeue the turns: some of the reply
    # may already be on screen. Pacing state is booked only once Telegram
    # has accepted something, so a failed send does not cost a reply slot.
    sent_marker["sent"] = True
    page = reply.page
    link_index = page.index if page else -1
    added = ""

    def book(texts: list[str], *, delivered: bool = True) -> None:
        if page:
            index = next((i for i, text in enumerate(texts) if has_page(text, page.url)), None)
            if index is None:
                trace("reply", "link lost", chat=chat_id, link=page.link_id, reason="not_delivered", bubbles=len(texts))
            else:
                if added and added in texts:
                    log_event(log, "Reply link added chat=%s link=%s", chat_id, page.link_id)
                trace("reply", "link kept", chat=chat_id, link=page.link_id, bubble=index + 1, of=len(texts))
        if delivered:
            if reply.sources is not None:
                reply.sources.delivered(texts, page.url if page else "")
            after_delivery(texts)

    planned_bubbles = len(segments)
    # Finalize first streamed segment on completion and dispatch remaining segments.
    first_done = False
    fit_before: Fitted | None = None
    if streamer.message_id:
        _log_reply(ctx, chat_id, reply, reply.anchor, streamed=True)
        fit_before = fit_before_stream(
            ctx, turns, segments, seg_quote_ids, seg_reply_prefixes, cap=reply_cap, anchor=reply.anchor.message_id, link_index=link_index,
        )
        if fit_before is not None:
            segments, seg_quote_ids = list(fit_before.texts), list(fit_before.quote_ids)
            seg_reply_prefixes = list(fit_before.prefixes)
            link_index = fit_before.link_index
        first = segments[0] if segments else ""
        only_first = (fit_before.limit if fit_before else reply_cap) == 1
        if page and first and (only_first or link_index == 0):
            first = attach_link(segments[:1] if only_first else segments, page.url, 0)[0]
            if first != segments[0]:
                added = first
        try:
            first_done = await streamer.finish(first, page=page.url if page else "")
        except asyncio.CancelledError:
            # The bubble stays on the screen, so what it told applies. `_on_cancel_restore` books it.
            if streamer.shown:
                book([streamer.shown])
            raise
        if first_done:
            segments = segments[1:]
            if page:
                link_index = -1 if has_page(streamer.delivered, page.url) else max(0, link_index - 1)
            if not segments and not emotion:
                if fit_before is not None:
                    # All bubbles merged into the streamed one: the line of the limit stage.
                    limit_bubbles(
                        ctx, chat_id, [], [], cap=reply_cap, anchor=reply.anchor,
                        planned=planned_bubbles, first_done=True, before=fit_before,
                    )
                record.record_reply(state, chat_id, record.ReplyExit.STREAMED_ONLY, direct=direct, planned=planned_bubbles,
                              delivered=1, streamed=True, reacted=reacted)
                book([streamer.delivered])
                return

    seg_anchors = list(bubble_anchors(
        ctx, chat_id, turns, segments, reply.anchor, quote_ids=seg_quote_ids,
        reply_prefixes=seg_reply_prefixes, direct=direct, first_done=first_done,
    ).ids)
    main = reply.anchor
    if not first_done and seg_anchors and not seg_anchors[0] and main.history:
        # A plain first bubble rejected the history guess. An interruption still refers to the request.
        main = Anchor(primary.message.message_id, "", "batch_tail" if len(turns) > 1 else "this_turn")
    limited = limit_bubbles(
        ctx, chat_id, segments, seg_anchors, cap=reply_cap, anchor=main,
        planned=planned_bubbles, first_done=first_done, before=fit_before, link_index=link_index,
    )
    segments, seg_anchors, reply_cap, kept = list(limited.segments), list(limited.anchors), limited.cap, limited.kept
    voice = for_first_bubble(reply.voice, segments, chat_id)
    if page and (linked := attach_link(segments, page.url, limited.link_index)) != segments:
        segments = linked
        added = segments[limited.link_index]
        if voice is not None:
            voice.line = segments[0]
    pick = anchor_after_limit(ctx.store, chat_id, limited.anchor, seg_anchors, first_done=first_done)
    if not streamer.message_id:
        _log_reply(ctx, chat_id, reply, pick, streamed=False)
    anchor, anchor_quote = pick.message_id, pick.quote
    cur_arousal = (
        state.arousal_tracker.current(time.time())
        if hasattr(state, "arousal_tracker")
        else 0.30
    )
    delivered, quiet_until = False, state.told_quiet_until
    try:
        delivered = await send_segments(
            bot,
            primary.message,
            settings=settings,
            store=ctx.store,
            llm=ctx.llm,
            bot_name=ctx.bot_name,
            segments=segments,
            emotion=emotion,
            anchor=anchor,
            anchors=seg_anchors,
            quote=anchor_quote,
            first_done=first_done,
            max_messages=reply_cap,
            arousal=cur_arousal,
            report=(sent_report := {}),
            voice=voice, sources=reply.sources, page=page.url if page else "",
        )
    except asyncio.CancelledError:
        # Cancelled mid-delivery: some segments may be out. Count it, so a
        # half-sent reply is not followed at once by another one. With a
        # streamed bubble, _on_cancel_restore books it.
        if not streamer.message_id:
            record.record_reply(state, chat_id, record.ReplyExit.CANCELLED_DURING_SEND, direct=direct, planned=planned_bubbles,
                          kept=kept, reacted=reacted)
        # The members got the accepted bubbles, so what those bubbles told applies as after a full delivery.
        accepted = ([streamer.delivered] if first_done else []) + list(sent_report.get("texts", ()))
        book(accepted, delivered=bool(accepted))
        raise
    if voice is not None and voice.waking is not None:
        keep_task(asyncio.create_task(late_voice(
            bot, ctx.store, settings, state, chat_id, voice, topic=topic_of(primary.message), quiet_until=quiet_until,
            allowed=lambda: chat_allowed(ctx.settings, chat_id, is_private_chat(chat_id)),
            members=[actor_id(turn.message) for turn in turns], thread_id=getattr(primary.message, "message_thread_id", None),
        )))
    # A bubble streamed earlier stays visible even if finishing it failed,
    # and a reaction that landed is a visible answer too.
    # "Reply sent" has the count from the model, before the send. This line has what went out.
    went_out = int(sent_report.get("bubbles", 0)) + (1 if first_done else 0)
    log_event(
        log, "Reply delivered chat=%s bubbles=%d of=%d sticker=%s%s",
        chat_id, went_out, kept, "yes" if sent_report.get("sticker") else "no",
        # Only for an answer with a voice message: "no" when Telegram did not take it, "later" when the engine wakes up.
        "" if reply.voice is None else f" voice={'yes' if reply.voice.sent else 'later' if reply.voice.waking and reply.voice.waking.text_id else 'no'}",
    )
    if went_out < kept:
        log.warning("Reply delivered in part chat=%s bubbles=%d of=%d", chat_id, went_out, kept)
    record.record_reply(
        state, chat_id, record.ReplyExit.SENT if delivered or reacted or streamer.message_id else record.ReplyExit.NOTHING_DELIVERED,
        direct=direct, planned=planned_bubbles, kept=kept, delivered=went_out, streamed=bool(streamer.message_id),
        reacted=reacted,
    )
    accepted = ([streamer.delivered] if first_done else []) + list(sent_report.get("texts", ()))
    book(accepted, delivered=bool(delivered or reacted or streamer.message_id))
