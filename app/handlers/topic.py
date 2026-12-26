"""Start a new topic in one chat (the command /new, the hub button and the panel button)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING

from .. import notes
from ..summaries import SUMMARY_MARK

if TYPE_CHECKING:
    from ..handlers import AppContext

log = logging.getLogger("tgbot")


def reset_topic(ctx: AppContext, chat_id: int) -> None:
    """Start a new topic: move the context mark and drop old-topic replies.

    Moving the mark alone left the batch waiting in `pending` and any reply
    being generated free to post an answer to the old topic after the reset.
    Bumping topic_gen stops a cancelled flush from putting its turns back.
    """
    max_msg_id = ctx.store.messages.mark_context_reset(chat_id, time.time())
    cur_mark = ctx.store.counters.get(chat_id, SUMMARY_MARK)
    if max_msg_id > cur_mark:
        ctx.store.counters.set(chat_id, SUMMARY_MARK, max_msg_id)
    notes.drop_chat(ctx.store, chat_id)
    if not (hasattr(ctx, "state") and callable(ctx.state)):
        return
    with contextlib.suppress(AttributeError, TypeError, RuntimeError):
        st = ctx.state(chat_id)
        st.pacing.reset_streak()
        st.topic_gen += 1
        st.shared_pages = {}
        dropped = len(st.pending)
        st.pending = []
        st.recent_photos = []
        st.recent_stickers = []
        st.stop_offer_until = 0.0
        st.last_felt = None
        current = asyncio.current_task()
        cancelled = 0
        for task in (st.flush_task, *st.active_flushes):
            if task is not None and task is not current and not task.done():
                task.cancel()
                cancelled += 1
        st.flush_task = None
        # A reset drops the turns that wait and the replies in progress: say so (AGENTS.md, "Logs").
        log.info("Topic reset chat=%s pending_dropped=%d replies_cancelled=%d", chat_id, dropped, cancelled)
