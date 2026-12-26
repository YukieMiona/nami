"""The `context` stage of a reply, started early: the reads of the context during the typing pause.

`EarlyRead.start` starts the reads for the batch at the pause; `settle` keeps them only when the
batch and the history rows are the same after the merge; `result` gives the context or None.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import batching
from .compose import ReplyContext, read_context

if TYPE_CHECKING:
    from . import AppContext

log = logging.getLogger(__name__)


def _rows_mark(ctx: AppContext, chat_id: int) -> tuple[tuple[int, str], ...]:
    """The ID and the text of the history rows that the context reads: a change shows a new, a removed or an edited row."""
    return tuple(
        (int(r.get("id") or 0), str(r.get("text") or ""))
        for r in ctx.store.messages.recent(chat_id, ctx.settings.history_window)
    )


@dataclass
class EarlyRead:
    """The reads of the `context` stage (`read_context`), started at the typing pause for the batch of then.

    The read and the pause run at the same time. `_flush` uses the result only for the same
    batch (no turn was added at the merge) and the same history rows (`rows`: no row of the
    chat was added, removed or changed between the start of the read and the merge, where
    `main` read the context). Else the reads run again in `compose_reply`, after the merge, as
    before. The rows of the batch are not history, so a description that `_build_batch_lines`
    writes into them later does not change the context. An error of the read gives a WARN line.
    """

    task: asyncio.Task
    turns: tuple[int, ...]
    rows: tuple[tuple[int, str], ...]
    consent: int
    stale: bool = False

    @classmethod
    def start(cls, ctx: AppContext, chat_id: int, batch: batching.Batch) -> EarlyRead:
        primary = batch.primary
        consent = ctx.store.forgetme.changes
        rows = _rows_mark(ctx, chat_id)
        task = asyncio.create_task(read_context(
            ctx, primary.message, bot_name=ctx.bot_name, quote=primary.quote,
            incoming=batching.incoming_for(primary, ""), turns=tuple(batch.turns),
        ))

        def note_error(done: asyncio.Task) -> None:
            # Read on each exit, so that asyncio does not write "Task exception was never retrieved".
            if not done.cancelled() and done.exception() is not None:
                log.warning("Early context read failed chat=%s error=%s; the context is read again",
                            chat_id, type(done.exception()).__name__)

        task.add_done_callback(note_error)
        return cls(task, tuple(id(t) for t in batch.turns), rows, consent)

    async def settle(self, ctx: AppContext, chat_id: int, batch: batching.Batch) -> None:
        """Just after the merge (no await before the check): wait for the read if it is for this batch and the
        history rows are the same; else stop it, because it is not used. A turn that arrives later does not
        stop it: that turn is not in this batch (as on `main`)."""
        self.stale = tuple(id(t) for t in batch.turns) != self.turns or _rows_mark(ctx, chat_id) != self.rows
        if self.stale:
            self.task.cancel()
        await asyncio.wait({self.task})

    def result(self, ctx: AppContext) -> ReplyContext | None:
        """Check consent at reuse: a member can opt out during the pause or the media reads after it."""
        if self.consent != ctx.store.forgetme.changes:
            return None
        if self.stale or not self.task.done() or self.task.cancelled() or self.task.exception() is not None:
            return None
        return self.task.result()

    def cancel(self) -> None:
        if not self.task.done():
            self.task.cancel()
