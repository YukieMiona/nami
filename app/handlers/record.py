"""The `record` stage of a reply: book the reply on the pacing of the chat, one time or not at all.

`record_reply` is the entry point; each exit of `_flush` after the model call is a `ReplyExit`.
`join_moved_on` decides if a join is stale because the chat moved on during the model call.
"""

from __future__ import annotations

import logging
import time
from enum import Enum
from typing import TYPE_CHECKING

from ..events import log_event
from .reply_trace import Decision
from .reply_trace import note as note_decision

if TYPE_CHECKING:
    from .core import ChatState

log = logging.getLogger(__name__)


# A join is not sent when the chat moved on while it was made: this many new lines from
# members after its batch was fixed, or one new line that is direct to her. A direct reply is
# always sent.
JOIN_MOVED_ON_LINES = 2


class ReplyExit(Enum):
    """How a reply ends: the exits of `_flush` that `record_reply` books (the `record` stage).

    Each member has the rule and the verdict of its debug decision, and `books`: whether
    `ChatState.note_reply` runs (one time) for it.
    """

    # Something is on screen at the end: a bubble, a reaction, or a streamed bubble.
    SENT = ("sent", "go", True)
    # The streamed first bubble was all of the reply.
    STREAMED_ONLY = ("streamed_only", "go", True)
    # A reaction that landed was all of the reply.
    REACTION_ONLY = ("reaction_only", "go", True)
    # The model call failed after the first bubble streamed: that bubble stays.
    LLM_ERROR_AFTER_STREAM = ("llm_error_after_stream", "change", True)
    # A cancel during the send, with no streamed bubble; some bubbles can be out.
    CANCELLED_DURING_SEND = ("cancelled_during_send", "change", True)
    # A cancel after the first bubble streamed (`_on_cancel_restore`).
    CANCELLED_AFTER_STREAM = ("cancelled_after_stream", "change", True)
    # A cancel before anything was sent: the turns go back to `pending` (`_on_cancel_restore`).
    CANCELLED_RESTORED = ("cancelled_restored", "wait", False)
    # A cancel before anything was sent, after /new (the topic changed): the turns are not put back.
    CANCELLED_DROPPED = ("cancelled_dropped", "drop", False)
    # The reply was made, and Telegram accepted no bubble and no reaction (ERROR line).
    NOTHING_DELIVERED = ("nothing_delivered", "drop", False)
    # A guard chose silence (`ChoseSilence`).
    SILENCE = ("silence", "drop", False)
    # The model call failed on a join that nobody asked for.
    MODEL_ERROR_JOIN = ("model_error_join", "drop", False)
    # The answer to a join that nobody asked for was empty.
    EMPTY_JOIN = ("empty_join", "drop", False)
    # A join that is not sent: the chat moved on while it was made (`join_moved_on`).
    MOVED_ON = ("moved_on", "drop", False)
    # A direct line from a member of the batch came before the answer was out: the turns went back to
    # `pending`, and the flush of that line answers them all (`_take_late_line`).
    LATE_LINE = ("late_line", "wait", False)
    # `guard_empty` gave a value that `_flush` does not know (ERROR line).
    GUARD_UNKNOWN = ("guard_unknown", "drop", False)

    def __init__(self, rule: str, verdict: str, books: bool) -> None:
        self.rule = rule
        self.verdict = verdict
        self.books = books


def join_moved_on(state: ChatState, chat_id: int, fixed: tuple[int, int, float]) -> bool:
    """The `gate` stage, after the model call of a join: True when the chat moved on, and then the join is not sent.

    `fixed` is (`lines_in`, `direct_in`, `time.monotonic()`) when the batch was fixed, at the merge after
    the typing pause, so the counts cover the model call. The chat moved on when `JOIN_MOVED_ON_LINES`
    messages from members came after that, or one message that is direct to her (it gets a direct reply
    of its own). One new message does not stop a join: a lively chat nearly always has one in the time
    of a model call (4 to 16 s), and it is often the same talk.

    The join is dropped, not made again with the new lines: its model call is spent, a second one costs
    the same time while the chat goes on, and the new messages have their own way to her (a direct one
    has its own flush, another one its own join decision). A direct reply never comes here.

    Exits, each with one debug `Decision` of the stage `gate`:
    - `drop`, rule `moved_on`: returns True. Also the INFO line `Join dropped ... reason=moved_on`.
    - `go`, rule `still_current`: returns False.
    """
    lines, to_her = state.lines_in - fixed[0], state.direct_in - fixed[1]
    waited = time.monotonic() - fixed[2]
    moved = to_her > 0 or lines >= JOIN_MOVED_ON_LINES
    if moved:
        log_event(
            log, "Join dropped chat=%s reason=moved_on lines=%d to_her=%d limit=%d waited=%.1fs",
            chat_id, lines, to_her, JOIN_MOVED_ON_LINES, waited,
        )
    note_decision(Decision("gate", "drop" if moved else "go", "moved_on" if moved else "still_current",
                           "gate: after the model", {
                               "lines": lines, "to_her": to_her, "limit": JOIN_MOVED_ON_LINES,
                               "waited": round(waited, 1),
                           }), chat_id=chat_id)
    return moved


def record_reply(
    state: ChatState,
    chat_id: int,
    end: ReplyExit,
    *,
    direct: bool,
    planned: int = 0,
    kept: int = 0,
    delivered: int = 0,
    streamed: bool = False,
    reacted: bool = False,
) -> None:
    """The `record` stage: book the reply for the exit `end` of `_flush`, one time or not at all.

    When `end.books` is True, `state.pacing.note_reply(direct=direct)` runs one time: it writes
    `last_reply`, `hour_count`, `since_reply`, and `direct_hour_count` (direct) or
    `interject_streak` and `last_interject` (not direct). `_flush_and_assess` spawns the closure
    check when `last_reply` changed. For `NOTHING_DELIVERED` it writes the ERROR line `Reply not
    delivered`. The INFO line `Reply sent` is written before the send, not here.

    It writes one debug `Decision` of the stage `record`, with the rule and the verdict of `end`.
    The values are counts and flags: `planned` (bubbles from the model), `kept` (after the limit),
    `delivered` (bubbles that Telegram accepted, with a streamed one), `streamed`, `reacted`.

    `note_reply` adds a direct reply to `hour_count`, the hourly count that
    limits the joins (`INTERJECT_HOURLY_CAP`).
    """
    if end.books:
        state.pacing.note_reply(direct=direct)
    if end is ReplyExit.NOTHING_DELIVERED:
        log.error("Reply not delivered chat=%s: it was generated, and no bubble went out", chat_id)
    note_decision(Decision("record", end.verdict, end.rule, "record: the reply", {
        "booked": end.books, "direct": direct, "planned": planned, "kept": kept, "delivered": delivered,
        "streamed": streamed, "reacted": reacted,
    }), chat_id=chat_id)
