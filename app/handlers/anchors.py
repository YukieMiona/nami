"""The `anchor` stage of a reply: the message that each bubble answers, and its quote.

`_flush` calls `default_anchor` before the model, `choose_anchor` at the first send,
`bubble_anchors` after the answer, and `limit_bubbles` with `anchor_after_limit` when
the bubble limit merges or cuts bubbles. `fit_before_stream` limits the streamed first
bubble. How a bubble shows its target (the newest message is not quoted) is in
`quoting.reply_target`.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..access import is_group_chat
from ..events import log_event
from ..i18n import calculate_text_relevance
from ..messages import topic_of
from ..reply_parse import Fitted, fit_bubbles
from .compose import best_anchor_turn, quote_snippet, resolve_segment_anchors
from .quoting import QUOTE_LIMIT, clean_quote_snippet, quote_history
from .reply_trace import Decision
from .reply_trace import note as note_decision

if TYPE_CHECKING:
    from aiogram.types import Message

    from ..db import Store
    from . import AppContext, PendingTurn

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Anchor:
    """The main anchor of a reply: a result of the `anchor` stage.

    `message_id` is the message that the reply answers (0: none, the bubbles are plain
    messages). `quote` is the text from it that the first bubble quotes ("": the whole
    message). `source` is the key of the rule that chose it, as the INFO line
    `Reply sent … source=` shows it: `this_turn`, `batch_tail`, `media_fallback`,
    `model_line_<n>`, `model_history`, `batch_match`, `first_bubble`, `history_match:<score>><score>`
    or `interjection_plain`. An unmarked answer keeps the source of the stream. If a later
    mark names a different target, `+streamed` on the mark's source means the sent target won.
    The send stage can still hide the quote for the newest message of the chat (`stream.py`).
    """

    message_id: int
    quote: str
    source: str
    history_block: int | None = 0  # None blocks all history guesses, a positive ID blocks that parent only.
    batch_match: int = 0  # Keep the turn even when the reaction goes to a stronger match outside the batch.
    history: Decision | None = None

    def report_history(self, chat_id: int, request_id: int) -> None:
        """Report the history match once, when the first bubble keeps it."""
        if self.history:
            log.info("Anchor moved to an older message anchor=%s default=%s", self.message_id, request_id)
            note_decision(self.history, chat_id=chat_id)


@dataclass(frozen=True)
class BubbleAnchors:
    """The message that each bubble answers: the result of `bubble_anchors`.

    `ids` goes with the bubbles that are left to send, index for index (0: no target, a
    plain bubble). `sources` tells for each bubble why: `model` (the quote mark of the
    model), `main` (the main anchor), `matched` (a prefix, a hand-over or the text match
    of `resolve_segment_anchors`), or `none`.
    """

    ids: tuple[int, ...]
    sources: tuple[str, ...]

    @property
    def quoting(self) -> int:
        """The number of bubbles that have a target."""
        return sum(1 for mid in self.ids if mid > 0)


def default_anchor(ctx: AppContext, chat_id: int, turns: list[PendingTurn], *, numbered: bool) -> Anchor:
    """The `anchor` stage, before the model: the anchor that the streamer starts with.

    The newest turn of the batch is the anchor. A single turn with no message ID and no
    text (a media turn) takes the newest text message of the chat that is not hers
    (`last_text_message`). This part runs before the model call, because a streamed
    first bubble is sent during the call.

    Exits, each with one debug `Decision` of the stage `anchor`:
    - `go`, rule `this_turn`: one turn; its message (`message_id=0` when the media
      fallback found no text message).
    - `go`, rule `batch_tail`: more than one turn; the newest one.
    - `change`, rule `media_fallback`: the newest text message of the chat.
    """
    primary = turns[-1]
    anchor = primary.message.message_id
    source = "batch_tail" if numbered else "this_turn"
    quote = quote_snippet(primary)
    # Media messages reference themselves; fallback to latest text turn if missing ID.
    if not numbered and not quote and not anchor:
        fallback_id, _ = ctx.store.messages.last_text(
            chat_id,
            exclude_ids=tuple(t.row_id for t in turns),
            exclude_user_id=ctx.bot_id, topic_id=topic_of(primary.message),
        )
        if fallback_id:
            note_decision(Decision("anchor", "change", "media_fallback", "anchor: before the model", {
                "message_id": fallback_id, "turns": len(turns),
            }), chat_id=chat_id)
            return Anchor(fallback_id, quote, "media_fallback")
    note_decision(Decision("anchor", "go", source, "anchor: before the model", {
        "message_id": int(anchor or 0), "turns": len(turns),
    }), chat_id=chat_id)
    return Anchor(anchor, quote, source)


def choose_anchor(
    store: Store,
    bot_id: int,
    message: Message,
    start: Anchor,
    *,
    turns: list[PendingTurn],
    segments: list[str],
    quote_ref: tuple[str, int, str] | None,
    direct: bool,
    streamed: bool,
) -> Anchor:
    """The main anchor, for a stream with no batch or for the complete answer.

    `start` is the result of `default_anchor`. The quote mark of the model (`quote_ref`)
    comes first. With no mark, the turn of the batch that bubble 1 answers best is the
    anchor; in a group, a message of the last 180 seconds that bubble 1 answers much
    better takes its place. `streamed` is True when the first bubble is already on screen:
    then its anchor stays.

    An unmarked answer after a stream returns the sent anchor without a second decision.
    The other rules give these debug decisions of the stage `anchor`:
    - `change`, rule `model_line`: the mark names line n of the batch.
    - `change`, rule `model_history`: the mark names an older message. Not direct and
      older than 180 seconds: also the INFO line `Join answers an older message`.
    - `go`, rule `out_of_range`: ignore a line outside the batch. Also the INFO
      line `Quote target out of range`.
    - `change`, rule `batch_match`: no mark, more than one turn, and another turn
      answers bubble 1 best.
    - `change`, rule `history_match`: no mark, a group, and a message of the last 180
      seconds scores 14 more than the anchor (or 18 when the anchor scores 4 or less).
      Only a final match gives the decision and the INFO line `Anchor moved to an older message`:
      at the first stream send, or after the limit for a complete reply.
    - `go`, rule `newest_kept`: as `history_match`, but the newest turn replies to that
      message or to her. Also the INFO line `Anchor kept on the newest message`.
    - `change`, rule `interjection_plain`: no mark, not direct, no better message, and
      the anchor is 4 characters or less with no match: no anchor.
    - `go`, rule `default`: no mark, and no rule above changed the anchor.
    - `change`, rule `streamed_first`: after one of the above, the first bubble streamed
      with another anchor: that anchor stays. Also the INFO line
      `Anchor kept on the streamed first bubble`.
    """
    chat_id = message.chat.id
    topic_id = topic_of(message)
    history_block = None
    history = None
    batch_match = 0
    anchor = start.message_id
    anchor_source = start.source
    # Align reference anchor targeting batch turn index or historical message ID.
    anchor_quote = start.quote
    if quote_ref and quote_ref[0] == "line" and not 1 <= quote_ref[1] <= len(turns):
        log.info(
            "Quote target out of range chat=%s ref_len=%d turns=%d; the mark is ignored",
            chat_id,
            len(str(quote_ref)),
            len(turns),
        )
        note_decision(Decision("anchor", "go", "out_of_range", "anchor: the quote mark", {
            "message_id": anchor, "kind": str(quote_ref[0]), "target": quote_ref[1], "turns": len(turns),
        }), chat_id=chat_id)
        quote_ref = None
    if streamed and start.message_id and not quote_ref:
        return start  # The stream already chose this target. Do not guess again from the full text.
    if quote_ref and quote_ref[0] == "line":
        anchor_turn = turns[quote_ref[1] - 1]
        anchor = anchor_turn.message.message_id
        anchor_quote = quote_snippet(anchor_turn)
        anchor_source = f"model_line_{quote_ref[1]}"
        note_decision(Decision("anchor", "change", "model_line", "anchor: the quote mark", {
            "message_id": anchor, "line": quote_ref[1], "default": start.message_id,
        }), chat_id=chat_id)
    elif quote_ref and quote_ref[0] == "history":
        # The model named an older message as the one it answers. She replies to it and
        # quotes it, also when she joined uninvited and it is older than 3 minutes
        # (2026-11-10; before, the text went out as a plain message after a new
        # line about another topic). Only an explicit target: the guessed re-anchoring
        # below keeps its 3-minute limit.
        hist_target_mid = quote_ref[1]
        # The age of the target in the decision: seconds, `unknown` when it is not in the
        # 15 newest rows, `not_read` for a direct batch (the rows are read only for a join).
        age: int | str = "not_read"
        if not direct:
            # For the event log only (the 2-day read counts these joins); it decides nothing.
            recent_check = quote_history(store, chat_id, 15, topic_id)
            ref_latest = int(recent_check[-1].get("ts") or 0) if recent_check else 0
            target_row = next(
                (r for r in recent_check if int(r.get("message_id") or 0) == hist_target_mid),
                None,
            )
            row_ts = int(target_row.get("ts") or 0) if target_row else 0
            age = ref_latest - row_ts if row_ts > 0 else "unknown"
            if row_ts > 0 and ref_latest - row_ts > 180:
                log_event(
                    log,
                    "Join answers an older message chat=%s target=%s age=%ds",
                    chat_id,
                    hist_target_mid,
                    ref_latest - row_ts,
                )
        anchor = hist_target_mid
        anchor_quote = quote_ref[2]
        anchor_source = "model_history"
        note_decision(Decision("anchor", "change", "model_history", "anchor: the quote mark", {
            "message_id": anchor, "default": start.message_id, "direct": direct, "age": age,
        }), chat_id=chat_id)
    else:
        changed = False
        # Align reference anchor using leading segment as baseline when directive is omitted,
        # preventing later segments from skewing leading turn alignment.
        reply_first = segments[0] if segments else ""
        origin = getattr(message, "reply_to_message", None)
        primary_origin_id = int(getattr(origin, "message_id", 0) or 0)
        primary_origin_uid = int(getattr(getattr(origin, "from_user", None), "id", 0) or 0)
        history_block = None if primary_origin_uid and primary_origin_uid == bot_id else primary_origin_id
        # Resolve marks against the original line numbers. Only guesses use the shorter batch.
        turns = [t for t in turns if topic_of(t.message) == topic_id]
        if len(turns) > 1:
            best_t = best_anchor_turn(turns, reply_first)
            if best_t != turns[-1]:
                anchor_turn = best_t
                anchor = anchor_turn.message.message_id
                anchor_quote = quote_snippet(anchor_turn)
                anchor_source = "batch_match"
                changed = True
                note_decision(Decision("anchor", "change", "batch_match", "anchor: bubble 1", {
                    "message_id": anchor, "default": start.message_id, "turns": len(turns),
                }), chat_id=chat_id)

        cur_labels = store.messages.anchor_labels(chat_id, anchor)
        cur_text = cur_labels[1] if cur_labels else ""
        cur_score = calculate_text_relevance(reply_first, cur_text)
        if len(turns) > 1 and (changed or cur_score > 0):
            batch_match = anchor

        # A private chat has one other person: the newest message is the
        # one she answers, so no re-anchoring to an older one (11-08).
        hist_msgs = quote_history(store, chat_id, 15, topic_id) if is_group_chat(chat_id) else []
        best_hist_mid = 0
        best_hist_score = cur_score
        now_cal_ts = int(time.time())
        for hm in reversed(hist_msgs):
            hts = int(hm.get("ts") or 0)
            if hts > 0 and now_cal_ts - hts > 180:
                continue
            hmid = int(hm.get("message_id") or 0)
            if hmid <= 0 or hmid == anchor or int(hm.get("user_id") or 0) == bot_id:
                continue
            htext = str(hm.get("text") or "").strip()
            if not htext:
                continue
            h_score = calculate_text_relevance(reply_first, htext)
            if h_score > best_hist_score and (
                h_score - cur_score >= 14.0 or (cur_score <= 4.0 and h_score >= 18.0)
            ):
                best_hist_score = h_score
                best_hist_mid = hmid

        if best_hist_mid:
            if history_block is None or history_block == best_hist_mid:
                log.info(
                    "Anchor kept on the newest message reply_to=%s reply_to_user=%s anchor=%s skipped=%s",
                    primary_origin_id,
                    primary_origin_uid,
                    anchor,
                    best_hist_mid,
                )
                note_decision(Decision("anchor", "go", "newest_kept", "anchor: bubble 1", {
                    "message_id": anchor, "skipped": best_hist_mid, "reply_to": primary_origin_id,
                    "reply_to_user": primary_origin_uid,
                }), chat_id=chat_id)
            else:
                replaced = anchor
                anchor = best_hist_mid
                _, h_raw_text = store.messages.anchor_labels(chat_id, anchor)
                anchor_quote = clean_quote_snippet(h_raw_text, QUOTE_LIMIT)
                anchor_source = f"history_match:{best_hist_score:.1f}>{cur_score:.1f}"
                history = Decision("anchor", "change", "history_match", "anchor: bubble 1", {
                    "message_id": anchor, "default": replaced,
                    "score": round(best_hist_score, 1), "current_score": round(cur_score, 1),
                })
            changed = True
        elif not direct and history_block is not None and cur_score == 0.0 and 0 < len(cur_text.strip()) <= 4:
            # Downgrade interjection to plain unquoted text when latest turn is short exclamation and uncorrelated.
            note_decision(Decision("anchor", "change", "interjection_plain", "anchor: bubble 1", {
                "message_id": 0, "default": anchor, "current_chars": len(cur_text.strip()),
            }), chat_id=chat_id)
            anchor = 0
            anchor_quote = ""
            anchor_source = "interjection_plain"
            changed = True
        if not changed:
            note_decision(Decision("anchor", "go", "default", "anchor: bubble 1", {
                "message_id": anchor, "source": anchor_source, "current_score": round(cur_score, 1),
            }), chat_id=chat_id)

    # Streamed anchor target is immutable once dispatched on Telegram,
    # preserving dispatched target in records while logging subsequent changes.
    # Maintains consistency between chat display and stored records.
    if streamed and start.message_id and anchor != start.message_id:
        log.info(
            "Anchor kept on the streamed first bubble anchor=%s wanted=%s chat=%s",
            start.message_id,
            anchor,
            chat_id,
        )
        note_decision(Decision("anchor", "change", "streamed_first", "anchor: streamed first bubble", {
            "message_id": start.message_id, "wanted": anchor,
        }), chat_id=chat_id)
        anchor = start.message_id
        anchor_quote = start.quote
        anchor_source += "+streamed"
    return Anchor(anchor, anchor_quote, anchor_source, history_block, batch_match, history)


def bubble_anchors(
    ctx: AppContext,
    chat_id: int,
    turns: list[PendingTurn],
    segments: list[str],
    main: Anchor,
    *,
    quote_ids: list[int],
    reply_prefixes: list[Any],
    direct: bool,
    first_done: bool,
) -> BubbleAnchors:
    """The `anchor` stage, after the streamed first bubble is finished: the target of each bubble.

    `segments` are the bubbles that are left to send. `quote_ids` and `reply_prefixes`
    are those of the parse, for all bubbles: with `first_done`, the first one is skipped.
    A quote ID -n is line n of the batch. `resolve_segment_anchors` applies the order of
    targets. Unprompted, she searches the last 180 seconds (else 1800 seconds).

    The bubble limit (the `limit` stage, `limit_bubbles`) merges or cuts after this, and
    `anchor_after_limit` runs after it.

    Exits, each with one debug `Decision` of the stage `anchor`:
    - `go`, rule `bubble_targets`: the ID and the source of each bubble.
    """
    anchor = main.message_id
    explicit_qids = [
        turns[(-q) - 1].message.message_id if (q < 0 and (-q) <= len(turns)) else (max(0, q))
        for q in quote_ids
    ]
    prefixes = list(reply_prefixes)
    if first_done:
        explicit_qids = explicit_qids[1:]
        prefixes = prefixes[1:]
    max_age = 1800 if direct else 180
    topic_id = topic_of(turns[-1].message)
    seg_anchors = resolve_segment_anchors(
        chat_id,
        ctx.store,
        segments,
        main.batch_match or anchor,
        bot_id=ctx.bot_id,
        explicit_ids=explicit_qids,
        prompt_marks=True,
        request_id=turns[-1].message.message_id if not first_done else anchor,
        history_block=0 if first_done else main.history_block,
        topic_id=topic_id,
        batch_ids={turn.message.message_id for turn in turns if topic_of(turn.message) == topic_id},
        reply_prefixes=prefixes,
        # Unprompted, she answers only the last 3 minutes, as the anchor guard does.
        max_age=max_age,
    )

    def source(index: int, mid: int) -> str:
        if mid <= 0:
            return "none"
        if index < len(explicit_qids) and explicit_qids[index] == mid:
            return "model"
        return "main" if mid == anchor else "matched"

    result = BubbleAnchors(tuple(seg_anchors), tuple(source(i, mid) for i, mid in enumerate(seg_anchors)))
    if any(q and q != mid for q, mid in zip(explicit_qids, seg_anchors, strict=False)):
        note_decision(Decision("anchor", "change", "quote_reassigned", "Bubble target changed", {
            "requested": explicit_qids, "selected": list(result.ids), "max_age": max_age,
        }), chat_id=chat_id)
    note_decision(Decision("anchor", "go", "bubble_targets", "anchor: each bubble", {
        "bubbles": len(segments), "ids": list(result.ids), "sources": list(result.sources),
        "quoting": result.quoting, "max_age": max_age, "first_done": first_done,
    }), chat_id=chat_id)
    return result


@dataclass(frozen=True)
class Limited:
    """The bubbles that go out: the result of the `limit` stage (`limit_bubbles`).

    `segments` and `anchors` go to the send, index for index (with a streamed first bubble,
    they are the bubbles after it). `anchor` is the main anchor (the limit does not change
    it). `cap` is the bubble limit that the send gets as
    `max_messages`. `planned` is the number of bubbles from the model (the count of the INFO
    line `Reply sent`), and `kept` is the number that goes out, with the streamed first bubble.
    `rule` is the rule of the exit.
    """

    segments: tuple[str, ...]
    anchors: tuple[int, ...]
    anchor: Anchor
    cap: int
    planned: int
    kept: int
    rule: str
    link_index: int = -1


def limit_bubbles(
    ctx: AppContext,
    chat_id: int,
    segments: list[str],
    seg_anchors: list[int],
    *,
    cap: int,
    anchor: Anchor,
    planned: int,
    first_done: bool,
    before: Fitted | None = None,
    link_index: int = -1,
) -> Limited:
    """The `limit` stage: the bubbles of the parsed reply that go out, after the bubble limit of the gate.

    `segments` and `seg_anchors` are the bubbles that are left to send and their targets
    (`bubble_anchors`). `cap` is the bubble limit of the gate (`Gate.reply_cap`). A streamed first
    bubble counts as one, so the other bubbles have `cap - 1` places. With more bubbles than places,
    the rule of the parse (`reply_parse.fit_bubbles`) makes them fit: it merges neighbouring bubbles (her
    words stay), and it leaves a bubble out only when no merge can be 200 characters or less (of two
    bubbles, the shorter one, also when it is the last). Bubbles to different members do not merge:
    when they need more places, the limit goes up to the number of them, `REPLY_SEGMENTS_HARD_MAX` or
    less. A merge does not give bubble 1 a target that it did not have. With a streamed first
    bubble and no place left, the other bubbles are left out. `before` is the fit before the streamed
    first bubble was finished (`fit_before_stream`): its counts go into the line of this stage.

    Exits, each with one debug `Decision` of the stage `limit`:
    - `go`, rule `within_limit`: all bubbles go out as they are.
    - `change`, rule `cap_raised`: no bubble was left out, and the limit went up for bubbles to
      different members. Also the INFO line `Reply limited`.
    - `change`, rule `merged`: bubbles were merged, and nothing was left out. Also the INFO line
      `Reply limited`.
    - `change`, rule `cut`: one or more bubbles were left out. Also the INFO line `Reply limited`.
    """
    gate_cap = cap
    ids_before = list(seg_anchors)
    rule = "within_limit"
    places = cap - 1 if first_done else cap
    merged = before.merged if before else 0
    left_out = 0
    raised = bool(before and before.limit > cap)
    if before and raised:
        cap = before.limit
        places = cap - 1 if first_done else cap
    if cap > 0 and len(segments) > max(places, 0):
        if places <= 0:
            left_out = len(segments)
            segments, seg_anchors = [], []
        else:
            most = ctx.settings.reply_segments_hard_max - (1 if first_done else 0)
            fitted = fit_bubbles(
                list(segments), list(seg_anchors), places, most=most,
                first_target=0 if first_done else anchor.message_id, link_index=link_index,
            )
            segments, seg_anchors = fitted.texts, fitted.quote_ids
            link_index = fitted.link_index
            merged += fitted.merged
            left_out = fitted.left_out
            if fitted.limit > places:
                raised = True
                cap = fitted.limit + (1 if first_done else 0)
    if left_out:
        rule = "cut"
    elif merged:
        rule = "merged"
    elif raised:
        rule = "cap_raised"
    kept = len(segments) + (1 if first_done else 0)
    if rule != "within_limit":
        # "Reply sent" has the count from the model; this line has what goes out, and how.
        log_event(
            log, "Reply limited chat=%s kept=%d of=%d cap=%d gate_cap=%d merged=%d left_out=%d",
            chat_id, kept, planned, cap, gate_cap, merged, left_out,
        )
    note_decision(Decision("limit", "go" if rule == "within_limit" else "change", rule, "limit: bubbles", {
        "kept": kept, "planned": planned, "cap": cap, "gate_cap": gate_cap, "merged": merged, "left_out": left_out,
        "first_done": first_done, "targets": len({mid for mid in ids_before if mid > 0}), "ids": list(seg_anchors),
        "ids_before": ids_before, "message_id": anchor.message_id,
    }), chat_id=chat_id)
    return Limited(tuple(segments), tuple(seg_anchors), anchor, cap, planned, kept, rule, link_index if segments else -1)


def fit_before_stream(
    ctx: AppContext,
    turns: list[PendingTurn],
    segments: list[str],
    quote_ids: list[int],
    prefixes: list[Any],
    *,
    cap: int,
    anchor: int,
    link_index: int = -1,
) -> Fitted | None:
    """The bubble limit before a streamed first bubble is finished, when no place is left after it.

    With a limit of 1, the other bubbles of a streamed reply have no place, and the `limit` stage left
    them out. Here they merge into the streamed bubble first (200 characters or less), so the finish
    of the stream sends them. Bubbles to different members do not merge: the limit goes up to the
    number of them, `REPLY_SEGMENTS_HARD_MAX` or less. No bubble is left out here: what does not fit
    goes to the `limit` stage, which leaves it out with the line `Reply limited`. Return None when
    nothing is to do. `quote_ids` are those of the parse (-n is line n of the batch); the result has
    message IDs.
    """
    if cap != 1 or len(segments) <= 1:
        return None
    ids = [
        turns[(-q) - 1].message.message_id if (q < 0 and (-q) <= len(turns)) else max(0, q)
        for q in quote_ids
    ]
    heads = [tuple(p) if isinstance(p, (tuple, list)) and len(p) == 2 else ("", "") for p in prefixes]
    fitted = fit_bubbles(
        list(segments), ids, cap, most=ctx.settings.reply_segments_hard_max, first_target=anchor,
        prefixes=heads, leave_out=False, link_index=link_index,
    )
    if not fitted.merged and fitted.limit == cap:
        return None
    return fitted


def anchor_after_limit(
    store: Store,
    chat_id: int,
    current: Anchor,
    seg_anchors: list[int],
    *,
    first_done: bool,
) -> Anchor:
    """The `anchor` stage, after the bubble limit: the main anchor follows the target of bubble 1.

    It runs after the `limit` stage (`limit_bubbles`), because a merge there can give bubble 1
    the target of another bubble. The main anchor is also the quote target of bubble 1 at the
    send. The stream can report this move before `Reply sent` is written.

    Exits, each with one debug `Decision` of the stage `anchor`:
    - `change`, rule `first_bubble`: not streamed, and bubble 1 has another target.
    - `go`, rule `main_kept`: else.
    """
    if seg_anchors and seg_anchors[0] > 0 and seg_anchors[0] != current.message_id and not first_done:
        anchor = seg_anchors[0]
        _, s0_raw_text = store.messages.anchor_labels(chat_id, anchor)
        note_decision(Decision("anchor", "change", "first_bubble", "anchor: after the limit", {
            "message_id": anchor, "before": current.message_id,
        }), chat_id=chat_id)
        return Anchor(anchor, clean_quote_snippet(s0_raw_text, QUOTE_LIMIT), "first_bubble")
    note_decision(Decision("anchor", "go", "main_kept", "anchor: after the limit", {
        "message_id": current.message_id, "first_done": first_done,
    }), chat_id=chat_id)
    return current
