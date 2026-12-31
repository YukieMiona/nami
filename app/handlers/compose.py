"""Response composition, quote resolution, and segment anchoring engine.

Modularized sub-component of app.handlers decoupling dialogue generation,
semantic quote resolution, and multi-turn message alignment.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Any, NamedTuple

try:
    from datetime import UTC
except ImportError:
    UTC = timezone.utc  # noqa: UP017 - Python 3.10 compatibility

from aiogram.types import Message

from .. import chat_settings
from ..access import is_group_chat, is_private_chat
from ..across_chats import other_chats_note
from ..config import local_zone
from ..db.messages import page_source_text
from ..dm_groups import GroupLine, dm_group_note
from ..events import log_event
from ..feelings import feel_reply, get_mood_tint_prompt, quiet_choice
from ..her_state import absence as absence_of
from ..her_state import build as build_state
from ..her_state import chosen_link, drive_notes, has_page
from ..i18n import (
    bare_media_tags,
    calculate_text_relevance,
    current_locale,
    get_chat_locale,
    her_names,
    template_variants,
)
from ..i18n import t as i18n_t
from ..jev import HELD_MAX, REPEAT_MIN, held_scores, looks_like_a_plan, repeat_score
from ..link_digest import digest_note, digest_urls_cached, digest_without_request
from ..llm import answer_route, chat_scope, direct_reply, reply_model_for_all
from ..llm_types import OnText
from ..messages import (
    display_name,
    is_anonymous_sender,
    is_statement,
    page_author,
    topic_of,
)
from ..names import mask_muted, mentions_muted
from ..near_text import alike, repeats_topic
from ..persona import find_upcoming_celebrations
from ..price_hook import (
    format_price_context,
    is_asking_price,
    match_hardware_benchmarks,
)
from ..prompt_builder import (
    Built,
    ReplyParts,
    ReplyState,
)
from ..prompt_builder import build as build_messages
from ..quotes import Quote
from ..recall import recall_dated
from ..reply_parse import (
    drop_reasoning_lines,
    is_pass,
    is_reasoning_leak,
    mend_directives,
    own_brackets_only,
    parse_quote_ref,
    parse_reaction,
    parse_reaction_big,
    parse_reply_bubbles,
    stream_bubble_reader,
)
from ..say_across import SaySender
from ..textutil import (
    dated_memory,
    trim_lines,
    trim_roster,
    trim_rows,
)
from ..tools import PageSources, answer_with_tools, tool_specs, turn_texts
from ..trace import text as trace_text
from ..trace import trace, tracing
from ..voice import VoiceBox, VoiceNote, for_first_bubble, voice_box
from .bg import spawn_summary
from .quoting import QUOTE_LIMIT, clean_quote_snippet, quote_history, quote_text
from .reply_trace import Decision, mood
from .reply_trace import note as note_decision

if TYPE_CHECKING:
    from ..db.store import Store
    from ..handlers import AppContext, PendingTurn
    from ..reply_parse import _Bubble

log = logging.getLogger("tgbot")

OWNER_CLOSENESS_NOTE = (
    "(This is your private chat with your owner: the person who made a home for you, and the one you "
    "are closest to. Here you are at ease. You are softer, more playful and more affectionate than in "
    "a group: you can be a little clingy, tease them fondly, use a pet name that is yours, and show "
    "that you are glad when they come. Keep it natural: not in every line, in your own voice, and "
    "never as an assistant. Your feelings are still yours: when something hurts you or you do not "
    "agree, you say so.)"
)
# She does not explain how she works inside to a member who is not an owner.
# Every chat other than an owner's private chat gets it, so a group too: its members read the answer.
# She can still say that she is an AI.
INNER_WORKING_NOTE = (
    "(If someone asks how you work inside, answer as a person would: you can say that you are an AI, "
    "that you did not hear the sound or that you missed a part. Do not name models, frames, transcripts, "
    "prompts, tools or logs, and do not describe how a message, a picture or a video reaches you.)"
)

def quote_snippet(turn: PendingTurn, limit: int = QUOTE_LIMIT) -> str:
    """Extract a snippet of the anchored original text for Telegram partial quotes.

    Media messages without text return empty strings, causing the sender to fall back
    to a full-message reply.
    """
    raw = (getattr(turn.message, "text", None) or "").strip()
    return clean_quote_snippet(raw, limit)


def _quote_from_row(row: dict, limit: int = QUOTE_LIMIT) -> str:
    """Extract a snippet of original text from a history row (without Message object)."""
    raw = str(row.get("text") or "").strip()
    return clean_quote_snippet(raw, limit)


def enrich_quote_from_store(
    store: Store, chat_id: int, quote: Quote | None, origin_mid: int, *, no_words: bool = False,
) -> Quote | None:
    """Backfill stored full text or vision description from local store when quoted message is a placeholder.

    `no_words`: the quoted message is a voice message of hers with no caption, and the row `origin_mid` has its words."""
    if quote is None or origin_mid <= 0:
        return quote
    q_txt = (quote.text or "").strip()
    sticker_heads = tuple(
        tpl.split("{", 1)[0] for tpl in template_variants("quote_sticker_emoji") if "{" in tpl
    )
    is_bare_placeholder = (
        no_words
        or q_txt == ""
        or q_txt in bare_media_tags()
        or (q_txt.startswith(sticker_heads) and "·" not in q_txt and "," not in q_txt)
    )
    if not is_bare_placeholder:
        return quote
    try:
        db_author, db_text = store.messages.anchor_labels(chat_id, origin_mid)
    except sqlite3.Error as exc:
        # The quote keeps its placeholder; the reply goes on (no silent catch-all).
        log.warning("Quote label read unavailable chat=%s mid=%s error=%s", chat_id, origin_mid, type(exc).__name__)
        return quote
    db_text = (db_text or "").strip()
    if (
        db_text
        and db_text not in ("[读不到内容的消息]", "[Unreadable message]")
        and db_text != q_txt
    ):
        quote.text = db_text
    if not quote.author and db_author:
        quote.author = db_author
    return quote


def _is_own_row(row: dict, bot_id: int) -> bool:
    own = bool(bot_id) and int(row.get("user_id") or 0) == bot_id
    if own:
        log.info("Quote of her own message mid=%s dropped; the default anchor is used", row.get("message_id"))
    return own


def _resolve_quote(
    raw: str,
    line_count: int,
    by_mid: dict[int, dict],
    by_index: dict[int, dict],
    batch_mids: dict[int, int] | None = None,
    bot_id: int = 0,
    *, chat_id: int = 0,
) -> tuple[str, int, str] | None:
    """Parse model [[reply:...]] tag into an actionable quote anchor.

    A history line that she sent herself is not a quote target: a person
    answering someone does not reply to her own earlier line (2026-11-07,
    twice in one hour). None then, so the default anchor is used.

    Returns ("line", index, "") for items in the current arrival batch, or
    ("history", message_id, snippet) for items in the history window.

    Message numbers prioritize real message_id (e.g. #158548 in transcripts) to avoid
    relative index translation errors; legacy positions and unknown history lines continue
    matching by line index. Returns None if invalid or pointing to a non-existent message.
    """
    ref = parse_quote_ref(raw)
    if ref is None:
        return None
    index, kind = ref
    if kind == "history":
        # Resolve explicit #ID against current batch before checking deeper history.
        if batch_mids and index in batch_mids:
            return ("line", batch_mids[index], "")
        row = by_mid.get(index) or by_index.get(index)
        if not row or _is_own_row(row, bot_id):
            rule = "quote_missing" if not row else "quote_self"
            note_decision(Decision("anchor", "change", rule, "Quote ignored"), chat_id=chat_id)
            return None
        mid = int(row.get("message_id") or 0)
        if mid <= 0:
            note_decision(Decision("anchor", "change", "quote_no_id", "Quote ignored"), chat_id=chat_id)
            return None
        return ("history", mid, _quote_from_row(row))
    # Bare numbers resolved sequentially: batch message ID, historical ID, then index.
    if batch_mids and index in batch_mids:
        return ("line", batch_mids[index], "")
    row = by_mid.get(index)
    if row is not None:
        if _is_own_row(row, bot_id):
            note_decision(Decision("anchor", "change", "quote_self", "Quote ignored"), chat_id=chat_id)
            return None
        mid = int(row.get("message_id") or 0)
        if mid > 0:
            return ("history", mid, _quote_from_row(row))
    if line_count and index > line_count:
        note_decision(Decision("anchor", "change", "quote_outside_batch", "Quote ignored"), chat_id=chat_id)
        return None
    return ("line", index, "")


_TOPIC_SHIFT_MARKERS = (
    "顺嘴说",
    "顺便说",
    "顺带说",
    "顺口说",
    "另外",
    "还有就是",
    "对了，",
    "对了 ",
)


def best_anchor_turn(turns: list[PendingTurn], reply_text: str) -> PendingTurn:
    """Pick the most semantically relevant turn as anchor when the model omits an explicit quote.

    Prevents aggregated chat batch responses from accidentally anchoring to an unrelated
    trailing message at the end of the batch.
    """
    if len(turns) <= 1:
        return turns[-1]

    best_turn = turns[-1]
    best_score = -1.0

    for turn in reversed(turns):
        t_text = (
            getattr(turn.message, "text", None)
            or getattr(turn.message, "caption", None)
            or turn.stored
            or ""
        ).strip()
        if not t_text:
            continue
        score = calculate_text_relevance(reply_text, t_text)
        if score > best_score:
            best_score = score
            best_turn = turn

    return best_turn


def _later_claim(segments: list[str], seg0_text: str, text: str) -> int:
    """The index of a later segment that answers `text` much better than segment 0, or -1.

    Segment 0 must be weak on `text` (6 or less); the later one must score 15 or more and
    10 more than segment 0.
    """
    s0_score = calculate_text_relevance(seg0_text, text)
    if s0_score > 6.0:
        return -1
    for k in range(1, len(segments)):
        sk_score = calculate_text_relevance(segments[k], text)
        if sk_score >= 15.0 and sk_score > s0_score + 10.0:
            return k
    return -1


def _first_match(
    messages: list[dict], text: str, default_anchor: int, default_text: str,
    batch: set[int], history_block: int | None,
) -> int:
    """A later answer never widens the search of bubble 1. A batch stays within its turns."""
    if len(batch) > 1:
        candidates = [m for m in messages if m["message_id"] in batch]
    elif history_block is None:
        return 0
    else:
        candidates = messages[-10:]
    if default_text and calculate_text_relevance(text, default_text) > 4.0:
        return 0
    best_mid = 0
    best_score = 0.0
    for row in reversed(candidates):
        mid = row["message_id"]
        if mid == default_anchor:
            continue
        score = calculate_text_relevance(text, str(row.get("text") or ""))
        if score >= 18.0 and score > best_score:
            best_score, best_mid = score, mid
    return 0 if best_mid == history_block and best_mid not in batch else best_mid


def _prefix_match(cand_msgs: list[dict], seg: str, p_author: str, p_snippet: str, *, private: bool) -> int:
    """Prefer the copied words. A name alone cannot identify a line in a private chat."""
    matched_mid = 0
    best_p_score = -1.0
    for m in reversed(cand_msgs):
        mid = int(m.get("message_id") or 0)
        author = str(m.get("name") or "").strip()
        mtext = str(m.get("text") or "").strip()
        if p_snippet and p_snippet in mtext and p_author == author:
            return mid
        if private:
            continue
        p_score = 0.0
        if p_author and author and (p_author in author or author in p_author):
            p_score += 50.0
            # Multi-message semantic arbitration comparing segment text against candidate messages.
            p_score += calculate_text_relevance(seg, mtext) * 0.8
        if p_snippet and mtext:
            if p_snippet in mtext or mtext in p_snippet:
                p_score += 60.0
            else:
                p_score += calculate_text_relevance(p_snippet, mtext)
        if p_score > best_p_score and p_score >= 30.0:
            best_p_score = p_score
            matched_mid = mid
    return matched_mid


def _later_segment_anchor(cand_msgs: list[dict], seg: str, active_uid: int, default_anchor: int) -> int:
    """A later segment with no mark: the message of another member that it answers, or 0 (a plain bubble).

    Same-speaker continuity keeps a plain bubble; a topic shift needs a score of 18, else 28.
    """
    seg_clean = seg.strip()
    has_shift = any(m in seg_clean for m in _TOPIC_SHIFT_MARKERS)

    best_cand_id = 0
    best_score = -1.0

    for m in reversed(cand_msgs):
        mid = int(m.get("message_id") or 0)
        muid = int(m.get("user_id") or 0)
        # Same-speaker continuity: keep plain bubble without repeating quote references.
        if active_uid and muid == active_uid:
            continue

        author = str(m.get("name") or "").strip()
        mtext = str(m.get("text") or "").strip()
        if not mtext:
            continue

        score = calculate_text_relevance(seg_clean, mtext)
        # Speaker mention boost when segment refers directly to member name.
        if author and len(author) >= 2 and author in seg_clean:
            score += 35.0

        if score > best_score:
            best_score = score
            best_cand_id = mid

    if (
        best_cand_id
        and best_cand_id != default_anchor
        and ((has_shift and best_score >= 18.0) or best_score >= 28.0)
    ):
        return best_cand_id
    return 0


def resolve_segment_anchors(
    chat_id: int,
    store: Store,
    segments: list[str],
    default_anchor: int,
    bot_id: int = 0,
    explicit_ids: list[int] | None = None,
    reply_prefixes: list[tuple[str, str]] | None = None,
    max_age: int = 1800,
    history_block: int | None = 0,
    batch_ids: set[int] | None = None,
    prompt_marks: bool = False,
    request_id: int = 0,
    topic_id: int = 0,
) -> list[int]:
    """Choose each bubble's target in this order for a stream, a complete answer and a batch:

    1. A model mark that names an existing line.
    2. A copied reply prefix.
    3. The best turn of the batch (`default_anchor` from `choose_anchor`).
    4. A reply to her excludes outside history. A follow-up excludes its parent there.
    5. A text match in the history of a group.
    """
    if not segments:
        return []

    recent_msgs = quote_history(store, chat_id, 25, topic_id)
    private = is_private_chat(chat_id)
    batch = batch_ids or set()
    ref_ts = int(recent_msgs[-1].get("ts") or 0) if recent_msgs else 0
    cand_msgs = [
        m
        for m in recent_msgs
        if int(m.get("user_id") or 0) != bot_id
        and int(m.get("message_id") or 0) > 0
        and (m.get("message_id") in batch or ref_ts <= 0 or int(m.get("ts") or 0) <= 0 or (ref_ts - int(m.get("ts") or 0)) <= max_age)
    ]
    mid_to_uid: dict[int, int] = {
        int(m.get("message_id") or 0): int(m.get("user_id") or 0) for m in cand_msgs
    }
    active_uid = mid_to_uid.get(default_anchor, 0)

    # The prompt already checked the age of a mark against its own last history row.
    # The newer request must not shorten that window. Guesses still use max_age.
    def directed(idx: int, seg: str) -> int | None:
        eid = explicit_ids[idx] if explicit_ids and idx < len(explicit_ids) else 0
        if eid > 0 and (prompt_marks or eid in batch or eid in mid_to_uid):
            return eid
        if reply_prefixes and idx < len(reply_prefixes):
            author, snippet = reply_prefixes[idx]
            if author or snippet:
                mid = _prefix_match(cand_msgs, seg, author, snippet, private=private)
                if mid:
                    return mid
                note_decision(Decision("anchor", "change", "prefix_unmatched", "Quote prefix ignored", {
                    "index": idx, "candidates": len(cand_msgs),
                }), chat_id=chat_id)
        return None

    fixed = [directed(i, seg) for i, seg in enumerate(segments)]
    # A history guess can be the reaction target. It is not a turn of the batch.
    request = request_id or default_anchor
    matched_other_turn = default_anchor in batch and default_anchor != request
    claim = -1
    if len(segments) > 1 and not private and fixed[0] is None and not matched_other_turn:
        request_text = next((str(m["text"]) for m in cand_msgs if m["message_id"] == request), "")
        if request_text:
            claim = _later_claim(segments, segments[0], request_text)
        if claim > 0 and fixed[claim] in (None, request):
            fixed[0] = _first_match(cand_msgs, segments[0], request, request_text, batch, history_block)
            if request not in fixed:
                fixed[claim] = request

    anchors: list[int] = []
    for idx, seg in enumerate(segments):
        if (target := fixed[idx]) is not None:
            anchors.append(target)
            active_uid = mid_to_uid.get(target, 0)
            continue
        if private or (idx == 0 and (len(batch) > 1 or history_block is None)):
            anchors.append(default_anchor if idx == 0 else 0)
            continue

        if idx == 0:
            text = next((str(m["text"]) for m in cand_msgs if m["message_id"] == default_anchor), "")
            target = _first_match(cand_msgs, seg, default_anchor, text, batch, history_block) or default_anchor
            anchors.append(target)
            active_uid = mid_to_uid.get(target, active_uid)
            continue

        later = _later_segment_anchor(cand_msgs, seg, active_uid, default_anchor)
        if later in fixed[idx + 1:]:
            later = 0  # A guess cannot consume the target of a later mark or prefix.
        anchors.append(later)
        if later:
            active_uid = mid_to_uid.get(later, active_uid)

    return anchors


# Streaming delivery: emit early generated text and edit iteratively with rate pacing.
# Split thresholds: _STREAM_MIN_CHARS governs minimum visible characters before dispatch,
# preventing partial text leaks; _STREAM_START_UNITS decides whether whole turn justifies streaming.
# Short turns wait for full completion to avoid unnecessary intermediate edits.
_STREAM_MIN_CHARS = 8
_STREAM_START_UNITS = 30


class ChoseSilence(Exception):
    """She chose not to speak on a turn that nobody called her for.

    `rule` is the guard that chose it (`pass`, `asleep_pass`, `reasoning_leak`, `plan`, `echo_only`,
    `repeat_only`).
    The `guards` stage writes it in its decision.
    """

    def __init__(self, rule: str = "") -> None:
        super().__init__(rule)
        self.rule = rule


@dataclass(frozen=True)
class ReplyPage:
    """One checked activity page, separate from the words until the last fit."""

    link_id: str
    url: str
    index: int


@dataclass
class Composed:
    """What `compose_reply` gives back for one reply.

    `quote_ids` and `reply_prefixes` go with `segments`, index for index: the message that
    each bubble quotes (0: none; a negative number -n: line n of the batch) and the
    `(回复 name: text)` prefix that the model wrote. They are part of the result, so that
    two replies in the same chat cannot read or clear the values of each other.
    """

    segments: list[str]
    emotion: str | None
    quote_ref: tuple[str, int, str] | None
    reaction: str
    react_big: bool
    quote_ids: list[int] = field(default_factory=list)
    reply_prefixes: list[Any] = field(default_factory=list)
    # The provider that gave the answer (`ModelAnswer`): for the line `Reply sent`.
    model: str = ""
    fallback: bool = False
    # `_flush` applies the quiet choice and the kept quotes after delivery.
    quiet: tuple[int, int, str] | None = None
    answered: frozenset[int] = frozenset()
    # The IDs of her notes that the prompt showed (`ReplyContext.passed`): `_flush` closes the ones that
    # the delivered answer tells.
    notes_shown: tuple[int, ...] = ()
    # The sound for the first bubble, when she chose a voice message (app/voice.py).
    voice: VoiceNote | None = None
    page: ReplyPage | None = None


async def _raise_if_plan(raw: str, direct: bool, settings: Any, chat_id: int, store: Any) -> None:
    """Jev reads an unprompted draft. A direct call always gets its answer."""
    if not direct and await looks_like_a_plan(raw, settings, chat_id, settings.reply_segments_max, store=store):
        log.warning("Reply dropped: Jev read it as a plan (%d chars)", len(raw or ""))
        raise ChoseSilence("plan")


# An echo: at least this many letters, and this similar to the member's text.
_ECHO_MIN_CHARS = 8
_ECHO_RATIO = 0.85


def _is_echo(segment: str, incoming: str) -> bool:
    """True when a bubble only repeats the member's message.

    On 11-08 a weak model sent a member's sentence back to them word for
    word, with only "……" added. Punctuation, spaces and case do not count.
    """
    return alike(segment, incoming, ratio=_ECHO_RATIO, min_chars=_ECHO_MIN_CHARS)


def _echo_indexes(segments: Sequence[str], said: Sequence[str]) -> frozenset[int]:
    """The index of each bubble that only repeats one of the member messages in `said`."""
    return frozenset(index for index, seg in enumerate(segments) if any(_is_echo(seg, text) for text in said))


# A bubble that tells again one of her own messages of this chat of the last OWN_REPEAT_SECONDS is dropped
#. `near_text.repeats_topic` finds a candidate, and Jev decides (`jev.repeat_score`): shared
# topic words alone cannot tell a repeat from an answer that adds a fact. Her newest OWN_REPEAT_ROWS rows are read.
OWN_REPEAT_SECONDS = 600
OWN_REPEAT_ROWS = 20


def her_recent_lines(store: Any, chat_id: int, bot_id: int, now: float) -> list[tuple[int, str, int]]:
    """(age in seconds, text, message ID) of each of her own rows in this chat of the last OWN_REPEAT_SECONDS,
    oldest first. A store error raises. Blocking: call it through `Store.run`."""
    if not bot_id:
        return []
    rows = store.messages.recent_of_user(chat_id, bot_id, OWN_REPEAT_ROWS)
    lines = [(int(now - int(r.get("ts") or 0)), str(r.get("text") or ""), int(r.get("message_id") or 0)) for r in rows]
    return [line for line in lines if line[0] <= OWN_REPEAT_SECONDS and line[1].strip()]


def repeat_candidates(segments: Sequence[str], own: Sequence[tuple[int, str, int]]) -> dict[int, tuple[int, str, int]]:
    """For each bubble that shares its topic with one of her lines in `own` (`repeats_topic`): its index, and
    (age in seconds, text, message ID) of the newest such line."""
    found: dict[int, tuple[int, str, int]] = {}
    for index, seg in enumerate(segments):
        lines = [line for line in own if repeats_topic(seg, line[1])]
        if lines:
            found[index] = min(lines)
    return found


async def repeat_ages(segments: Sequence[str], own: Sequence[tuple[int, str, int]], settings: Any,
                      chat_id: int, store: Any) -> tuple[dict[int, int], list[int]]:
    """The bubbles that Jev finds to repeat her line: index and age in seconds of the line. Also the indexes of
    all candidates. One Jev call for each candidate, at the same time.

    Each candidate writes one debug line: the index, the Jev score (`none`: no Jev, or the call failed),
    the message ID and the age of her line, and the verdict."""
    found = repeat_candidates(segments, own)
    if not found:
        return {}, []
    indexes = sorted(found)
    scores = await asyncio.gather(*(repeat_score(segments[i], found[i][1], settings, chat_id, store=store) for i in indexes))
    repeats: dict[int, int] = {}
    for index, score in zip(indexes, scores, strict=True):
        age, line, matched = found[index]
        is_repeat = score is not None and score >= REPEAT_MIN
        if is_repeat:
            repeats[index] = age
        trace(
            "reply", "repeat candidate", chat=chat_id, index=index, score="none" if score is None else round(score, 3),
            min=REPEAT_MIN, matched=matched, age_seconds=age,
            verdict="repeat" if is_repeat else ("unchecked" if score is None else "new"),
            bubble=trace_text(segments[index]), line=trace_text(line),
        )
    return repeats, indexes


def _at(items: Sequence[Any], indexes: Sequence[int]) -> list[Any]:
    """The items at `indexes` that `items` has (the quote and prefix lists can be shorter than the bubbles)."""
    return [items[index] for index in indexes if index < len(items)]


def _drop_echoes(
    segments: list[str],
    quote_ids: list[int],
    prefixes: list[Any],
    said: list[str],
    *,
    direct: bool,
    chat_id: int,
    echoes: frozenset[int] | None = None,
) -> tuple[list[str], list[int], list[Any]]:
    """The bubbles without the ones that only repeat a member's message.

    `said` holds each member message of the batch: the model sees all of them.
    `echoes` is `_echo_indexes(segments, said)` when the caller has it already.

    The quote and prefix lists go with the bubbles, index for index. If every
    bubble is an echo, she stays quiet (ChoseSilence), except on a direct
    call: that always gets an answer (see _raise_if_silent).
    """
    if echoes is None:
        echoes = _echo_indexes(segments, said)
    if not echoes:
        return segments, quote_ids, prefixes
    if len(echoes) == len(segments):
        if not direct:
            log_event(log, "Echo reply dropped chat=%s", chat_id)
            raise ChoseSilence("echo_only")
        log_event(log, "Echo reply kept, direct call chat=%s", chat_id)
        return segments, quote_ids, prefixes
    log_event(log, "Echo bubble dropped chat=%s bubbles=%d", chat_id, len(echoes))

    def keep(items: list[Any]) -> list[Any]:
        return [item for index, item in enumerate(items) if index not in echoes]

    return keep(segments), keep(quote_ids), keep(prefixes)


def _raise_if_silent(raw: str, direct: bool, bot_name: str = "", *, asleep: bool = False) -> None:
    """Without this, the empty reply would become a sticker or a fallback line.

    A direct call always gets an answer, except in her own sleep time: then
    she may choose [[pass]] and stay asleep (2026-11-05).
    """
    if direct and not (asleep and is_pass(raw)):
        return
    if is_reasoning_leak(raw, bot_name):
        log.warning("Reply dropped: model wrote its plan as text (%d chars)", len(raw or ""))
        raise ChoseSilence("reasoning_leak")
    if is_pass(raw):
        raise ChoseSilence("asleep_pass" if direct else "pass")


# ---------------------------------------------------------------- the stages of `compose_reply`
# `compose_reply` calls the stages `context`, `prompt`, `model`, `guards` (the answer), `parse` and
# `guards` (the bubbles), in this order. Each stage does its store reads, writes and awaits in
# the order that `compose_reply` did them before the split.


@dataclass(frozen=True)
class ReplyContext:
    """What she knows for one reply: the result of the `context` stage (`read_context`, then `_finish_context`).

    `roster` is the profiles of the active members, `memories` the recalled lines (with the slang
    and price lines first), `state` her state for the reply (`prompt_builder.ReplyState`: schedule,
    mood, notes, activities, the absence note, the closeness note, the inner-working rule), `asleep`
    is True in her own sleep time.
    `rows` is the history after the trim (the batch rows and the rows before `/new` are not in
    it), `summaries` the rows of `store.summaries.latest`. `rules` are the system notes about her
    other chats, and `around` the text of her other chats that goes in front of the user turn.
    `passed` has the IDs of her notes in `state`; `_finish_context` adds them to the `shown` set of the
    reply, and the reply counts a pass for each that it did not tell (`core._count_note_passes`).
    `took_ms` has the milliseconds of the reads (`read`: all of them; `embed`, `state`, `recall`,
    `other`: parts that can be slow; the embedding runs at the same time as the other reads).
    `memory_ids` and `recall` are for the debug line of the stage.
    """

    chat_title: str
    roster: tuple[dict, ...]
    memories: tuple[str, ...]
    state: ReplyState
    asleep: bool
    tone: str
    taboos: Any
    celebrations: tuple[str, ...]
    mood_tint: str
    rows: tuple[dict, ...]
    summaries: tuple[dict, ...]
    rules: tuple[str, ...]
    around: tuple[str, ...]
    group_lines: tuple[GroupLine, ...] = field(default=(), repr=False)
    passed: tuple[int, ...] = ()
    took_ms: dict[str, int] = field(default_factory=dict)
    # The IDs of the recalled memories in `memories`, and how the recall searched: `vector` (with the query
    # embedding), `keyword` (the text search only) or `none` (no text to search). For the debug line.
    memory_ids: tuple[int, ...] = ()
    recall: str = "none"


# The query embedding of a reply waits at most this many seconds. EMBEDDING_TIMEOUT_SECONDS
# can make the limit shorter, not longer: the member waits for the reply while the request
# runs, and the same setting is also the limit of the backfill job, where a long wait costs
# nobody. After the limit the recall uses the text search only (FTS and bigrams), as with
# no embedding service. The request runs while the other reads of the context run.
RECALL_EMBED_MAX_SECONDS = 2.0


async def _query_vector(ctx: AppContext, *, incoming: str, quote: Quote | None) -> list[float] | None:
    """The query embedding of the recall, or None (no text, vectors off, or no answer in the limit).

    The limit is `EMBEDDING_TIMEOUT_SECONDS`, at most `RECALL_EMBED_MAX_SECONDS`. At the limit
    a WARN line gives the time. A failed request has the WARN line of `get_embedding`.
    """
    settings = ctx.settings
    if not incoming or not (
        getattr(settings, "memory_vector_enabled", False) and getattr(settings, "embedding_base_url", "")
    ):
        return None
    from ..embedding import fit_dims, get_embedding

    # Widen short follow-up messages (e.g. "+1", "嗯", "?") with quoted context for semantic retrieval
    q_text = quote_text(quote)
    embed_input = incoming
    if q_text and (len(incoming.strip()) <= 4 or incoming.strip() in ("+1", "嗯", "对", "啊", "?", "？？")):
        embed_input = f"{q_text} {incoming}".strip()
    limit = min(float(getattr(settings, "embedding_timeout_seconds", 2.0)), RECALL_EMBED_MAX_SECONDS)
    started = time.monotonic()
    query_vec = None
    try:
        # get_embedding catches its own errors and gives None; this limit also covers a slow connect.
        async with asyncio.timeout(limit):
            query_vec = await get_embedding(
                getattr(settings, "embedding_query_prefix", "") + embed_input,
                base_url=settings.embedding_base_url,
                api_key=getattr(settings, "embedding_api_key", ""),
                model=getattr(settings, "embedding_model", "bge-small-zh-v1.5"),
                timeout=limit,
                session=getattr(ctx, "embedding_session", None),
                dimensions=getattr(settings, "embedding_dims", 0),
            )
    except TimeoutError:
        log.warning(
            "Query embedding for recall unavailable took=%d ms limit=%d ms; the recall uses the text search only",
            int((time.monotonic() - started) * 1000), int(limit * 1000),
        )
        query_vec = None
    return fit_dims(query_vec, getattr(settings, "embedding_dims", 0))


async def _recall(
    ctx: AppContext, chat_id: int, *, incoming: str, quote: Quote | None, muted: Any,
    query_vec: list[float] | None = None,
) -> tuple[list[str], tuple[int, ...], str]:
    """The memory lines of the `context` stage: the slang hits, then the recalled memories. Also the IDs of the
    recalled memories in the lines, and the mode of the recall (`vector`, `keyword` or `none`; `ReplyContext`).

    With no `incoming` text, no lines. `query_vec` is the result of `_query_vector` (None: the
    recall uses the text search only). The price hint is added by `_finish_context`.
    """
    settings = ctx.settings
    store = ctx.store
    recalled: list[str] = []
    ids: tuple[int, ...] = ()
    mode = "none"
    if incoming:
        mode = "vector" if query_vec else "keyword"
        emb_model = getattr(settings, "embedding_model", "bge-small-zh-v1.5")

        # Recall is the heaviest read on the reply path (FTS, bigrams and a
        # vector scan), so it runs on the store's worker
        # thread instead of the event loop. It only reads.
        hits = await store.run(
            recall_dated,
            store,
            chat_id,
            incoming,
            settings.memory_recall,
            exclude=muted,
            # Short affirmations like +1 inherit quoted message text for memory retrieval.
            expand_with=quote_text(quote),
            query_vec=query_vec,
            embedding_model=emb_model,
        )
        shown = [row for row in hits if not mentions_muted(str(row.get("content") or ""), muted)]
        tz = local_zone(settings)
        dated = [dated_memory(row, tz) for row in shown]
        recalled = trim_lines(dated, settings.memory_chars)
        if len(shown) != len(hits):
            note_decision(Decision("context", "change", "memory_muted", "Memory filtered", {
                "removed": len(hits) - len(shown),
            }), chat_id=chat_id)
        if recalled != dated:
            note_decision(Decision("context", "change", "memory_limit", "Memory trimmed", {
                "before": len(dated), "kept": len(recalled), "limit": settings.memory_chars,
            }), chat_id=chat_id)
        # `trim_lines` keeps the first lines: the IDs of the lines that it kept.
        ids = tuple(int(row.get("id") or 0) for row in shown[:len(recalled)])
        slang_hits = store.plans.match_slangs(chat_id, incoming + " " + quote_text(quote), limit=5)
        for sh in reversed(slang_hits):
            recalled.insert(0, i18n_t("prompt_slang_hit", slang=mask_muted(sh, muted)))
    return recalled, ids, mode


def _price_hint(incoming: str, quote: Quote | None, user_line: str) -> str:
    """The hardware price hint for a question about a price, or "". It goes in front of the memory lines."""
    if not incoming:
        return ""
    full_query_text = (incoming + " " + quote_text(quote) + " " + user_line).strip()
    if not is_asking_price(full_query_text):
        return ""
    hw_matches = match_hardware_benchmarks(full_query_text, locale=current_locale())
    return format_price_context(hw_matches) if hw_matches else ""


async def _returns_in_batch(store: Store, chat_id: int, turns: Sequence[PendingTurn], muted: Sequence[str]) -> str:
    """Give priority to the latest speakers. Measure each gap at that member's first stored row."""
    speakers: dict[int, tuple[str, int]] = {}
    for turn in reversed(turns):
        sender = getattr(turn.message, "from_user", None)
        if sender is None or not turn.row_id or is_anonymous_sender(turn.message):
            continue
        uid = int(sender.id)
        if uid in speakers:
            name, first = speakers[uid]
            speakers[uid] = name, min(first, turn.row_id)
        else:
            speakers[uid] = display_name(turn.message), turn.row_id

    notes = []
    changes = store.forgetme.changes
    for uid, (raw, first) in speakers.items():
        name = " ".join(raw.split())
        if mentions_muted(raw, muted) or (raw != name and mentions_muted(name, muted)):
            continue
        note = await absence_of(store, chat_id=chat_id, member=uid, name=name, first_id=first)
        # A member already read can opt out while the next member's history is read.
        if store.forgetme.changes != changes:
            return ""
        if note:
            notes.append(note)
            if len(notes) == 3:
                break
    return "\n".join(notes)


async def _her_state(
    ctx: AppContext, message: Message, *, bot_name: str, turns: Sequence[PendingTurn], muted: Any
) -> tuple[ReplyState, bool, tuple[int, ...]]:
    """Her state for the reply (the `context` stage), whether she is asleep now, and the IDs of the notes shown.

    A failed read of her notes, her activities or her cup (in `her_state.build`) or of the absence of the
    member (in `her_state.absence`) gives a WARN line, and the state goes on without that part. It writes nothing:
    the reply counts a pass for each note that is shown and not told, after the delivery. The order of
    the state lines in the prompt is in `ReplyState.text`.
    """
    settings = ctx.settings
    store = ctx.store
    chat_id = message.chat.id
    # Read pre-computed schedule rows; generation is decoupled to background worker.
    # Avoid triggering generation models on interactive chat latency paths.
    # The facts about her day are read in one place (`her_state.build`); the vibe, the drive notes,
    # the absence and the closeness note are read below.
    sender = getattr(message, "from_user", None)
    sender_id = int(getattr(sender, "id", 0) or 0)
    # The owner in a private chat: only this chat has what she wants in her
    # world; each chat has the one line of where she is.
    owner_private = getattr(message.chat, "type", "") == "private" and sender_id in settings.owner_ids
    her = await build_state(
        store, settings, chat_id=chat_id, bot_name=bot_name, muted=muted,
        asker=sender_id, owner_private=owner_private,
    )
    # How lively the chat is now (`ArousalTracker.describe_vibe`): arithmetic in memory, with no error to catch
    # (rule 3).
    vibe = ""
    if hasattr(ctx, "state") and callable(ctx.state):
        st = ctx.state(chat_id)
        if hasattr(st, "arousal_tracker"):
            _, vibe_hint = st.arousal_tracker.describe_vibe(time.time())
            vibe = vibe_hint or ""
    # Group feelings, with the planner switches. They shape her tone, not what she says.
    drive: tuple[str, ...] | None = None
    if is_group_chat(chat_id) and settings.planner_enabled and settings.planner_mood and hasattr(ctx, "state"):
        st = ctx.state(chat_id)
        gap = time.time() - st.last_reply if st.last_reply else 0.0
        drive = tuple(drive_notes(seconds_since_she_spoke=gap, lines_since_she_spoke=int(st.since_reply)))
    # Her own open notes for this chat (see `her_state.build`). Each note shown and not told
    # counts a pass after the reply, so after Thoughts.MAX_PASSES replies it ends and is not repeated.
    passed = her.note_ids if her.notes else ()
    absence = ""
    if is_group_chat(chat_id) and settings.planner_enabled:
        absence = await _returns_in_batch(store, chat_id, turns, muted)
    # 2026-11-10: she is closer, softer and more playful. Only in an owner's
    # private chat, and only the sender who is an owner. She stays a real someone, so
    # the note keeps her feelings and her voice.
    closeness = OWNER_CLOSENESS_NOTE if settings.owner_closeness and owner_private else ""
    # The same owner check. Only an owner in her private chat hears how she works inside.
    inner = "" if owner_private else INNER_WORKING_NOTE
    state = ReplyState(her=her, vibe=vibe, drive=drive, absence=absence, closeness=closeness, inner=inner)
    return state, her.asleep, passed


async def _other_chats(ctx: AppContext, message: Message) -> tuple[list[str], list[str], list[GroupLine]]:
    """The `rules` and the `around` texts of the `context` stage: her other chats, and in a private chat her groups.

    A failed read gives an INFO line, and the reply goes on without that note.
    """
    settings = ctx.settings
    store = ctx.store
    chat_id = message.chat.id
    # Untrusted text from her other chats goes into the user turn, never into
    # a system message. Only the rules are system notes.
    around: list[str] = []
    rules: list[str] = []
    other_note, other_text = "", ""
    group_lines: list[GroupLine] = []
    owner_dm = is_private_chat(chat_id) and chat_id in settings.owner_ids
    if settings.self_across_chats:
        # One Nami across her chats (2026-11-10): what she saw and said
        # in her other allowed chats. On the store thread: one read for each chat.
        try:
            other_note, other_text = await store.run(
                other_chats_note,
                store,
                settings,
                chat_id=chat_id,
                bot_id=int(getattr(ctx, "bot_id", 0) or 0),
                now=time.time(), group_lines=group_lines if owner_dm else None,
            )
        except (sqlite3.Error, RuntimeError) as exc:
            # sqlite3 from the store; RuntimeError from a store that is closing.
            log.info("Note about her other chats unavailable chat=%s: %s", chat_id, type(exc).__name__)
            group_lines.clear()
            other_note, other_text = "", ""
        if other_note and other_text:
            rules.append(other_note)
            around.append(other_text)
    if getattr(message.chat, "type", "") == "private":
        # A private chat: which groups she is in, and for an owner what was
        # said there lately (2026-11-08). When the note about her other
        # chats has the group text, this note keeps only the group names.
        sender = getattr(message, "from_user", None)
        try:
            dm_note, dm_text = dm_group_note(
                store,
                settings,
                user_id=int(getattr(sender, "id", 0) or 0),
                user_name=display_name(message),
                now=time.time(),
                with_rows=not other_text, group_lines=group_lines if owner_dm else None,
            )
        except sqlite3.Error as exc:
            log.info("Group note for a private chat unavailable chat=%s: %s", chat_id, type(exc).__name__)
            if not other_text:
                group_lines.clear()
            dm_note, dm_text = "", ""
        if dm_note:
            rules.append(dm_note)
        if dm_text:
            # The group names first, then her other chats.
            around.insert(0, dm_text)
    return rules, around, group_lines


# A link in a context line of the last CONTEXT_LINK_SECONDS gets its digest, as a link of her turn
# does: a member posts a post link, and the next message asks her about it. At most
# CONTEXT_LINK_FETCHES URLs that need a request are fetched, at the same time, each with
# the timeouts of `link_digest`: 4 s for X, 2 s for t.co and 4 s for the fallback, so 10 s at most.
CONTEXT_LINK_SECONDS = 600
CONTEXT_LINK_FETCHES = 2


async def _context_link_notes(ctx: AppContext, chat_id: int, rows: list[dict], *, now: float) -> None:
    """Put `link_note` (`link_digest.digest_note`) on each member row of `rows` of the last
    CONTEXT_LINK_SECONDS with a link that has a digest. A digest that needs no request comes first
    (the cache, a label). Then the newest CONTEXT_LINK_FETCHES URLs that need a request are fetched,
    one request for each URL. A URL over that limit keeps no note, and an INFO line counts it. A store
    error leaves the rows without notes, with a WARN line."""
    settings = ctx.settings
    linked = [
        (row, text) for row in rows
        if int(row.get("user_id") or 0) != ctx.bot_id
        and now - float(row.get("ts") or 0) <= CONTEXT_LINK_SECONDS
        and "http" in (text := page_source_text(row.get("text"), row.get("kind"))).lower()
    ]
    if not linked:
        return
    bilibili = settings.watch_links_enabled and settings.vision_enabled
    found: dict[int, str] = {}
    # The URL that each row waits for, in the order of the rows; a URL once only.
    waits: dict[str, list[dict]] = {}
    try:
        for row, text in linked:
            got, url = await digest_without_request(
                ctx.store, text, bilibili_titles=bilibili, tweet_text=settings.tweet_text_enabled,
                tweet_fallback=settings.tweet_text_fallback_enabled,
            )
            found[id(row)] = got
            if url:
                waits.setdefault(url, []).append(row)
        urls = list(waits)
        fetch, skipped = urls[-CONTEXT_LINK_FETCHES:], urls[:-CONTEXT_LINK_FETCHES]
        fetched = await asyncio.gather(*(
            digest_urls_cached(
                ctx.store, url, bilibili_titles=bilibili,
                tweet_text=settings.tweet_text_enabled, tweet_fallback=settings.tweet_text_fallback_enabled,
            )
            for url in fetch
        ))
    except sqlite3.Error as exc:
        log.warning("Context links not read chat=%s error=%s; the lines keep the bare links", chat_id, type(exc).__name__)
        return
    for url, got in zip(fetch, fetched, strict=True):
        for row in waits[url]:
            found[id(row)] = got
    for row, _ in linked:
        if found[id(row)]:
            row["link_note"] = digest_note(found[id(row)])
            row["link_digest"] = found[id(row)]
    if skipped:
        log.info("Context links not fetched chat=%s count=%s limit=%s", chat_id, len(skipped), CONTEXT_LINK_FETCHES)
    if tracing("reply"):
        trace("reply", "context links", chat=chat_id, links=len(linked), fetched=len(fetch), skipped=len(skipped),
              no_digest=sum(1 for row, _ in linked if not found[id(row)]))


async def read_context(
    ctx: AppContext,
    message: Message,
    *,
    bot_name: str,
    quote: Quote | None,
    incoming: str,
    turns: Sequence[PendingTurn],
    groups: bool = True,
) -> ReplyContext:
    """The reads of the `context` stage. It writes only the link cache, so `_flush` can start it during the typing pause.

    The roster (without muted names), her state (`_her_state`), the tone, the taboos, the chat
    style, the mood tint, the history (without the rows of the batch and the rows before `/new`,
    with the reaction counts, trimmed to `history_chars`), the summaries, her other chats
    (`_other_chats`) and the memories (`_recall`). The query embedding (`_query_vector`) is
    requested first and runs while the other reads run; the recall waits for it.

    The result has no price hint and no celebrations (`celebrations` is empty): `_finish_context`
    adds them. A part that is not available (the embedding, her notes, her activities, her cup,
    the absence, the mood tint, her other chats) gives its own WARN or INFO line, and the context
    goes on without it. With `groups` False nothing of her other chats is read, also
    no impression of a member.
    """
    settings = ctx.settings
    store = ctx.store
    chat_id = message.chat.id
    started = time.monotonic()
    took: dict[str, int] = {}

    def lap(key: str, since: float) -> None:
        took[key] = int((time.monotonic() - since) * 1000)

    async def embed() -> list[float] | None:
        since = time.monotonic()
        try:
            return await _query_vector(ctx, incoming=incoming, quote=quote)
        finally:
            lap("embed", since)

    query = asyncio.create_task(embed())
    try:
        # People the bot must not bring up: keep them out of the roster and out of
        # the recalled memories, so the only way the model learns the name is the
        # scene line, and the system prompt tells it to stay quiet about it.
        muted = settings.muted_names
        chat_title = mask_muted(message.chat.title or display_name(message), muted)
        roster = [
            person
            for person in store.profiles.active(chat_id, 12, other_chats=groups)
            if not mentions_muted((person.get("name") or "") + "\n" + (person.get("note") or ""), muted)
        ]
        roster = trim_roster(roster, settings.roster_chars)
        since = time.monotonic()
        state, asleep_now, passed = await _her_state(
            ctx, message, bot_name=bot_name, turns=turns, muted=muted,
        )
        lap("state", since)
        # Dynamic persona tone: chat-specific override takes precedence with 4am pin TTL eviction.
        active_tone = chat_settings.get_chat_effective_tone(
            store,
            chat_id,
            default_tone=settings.persona_tone,
        )

        # Taboo topics: inject negative constraints on declared sensitive topics.
        taboos = store.plans.list_taboos(chat_id)

        mood_tint = ""
        try:
            mood_tint = get_mood_tint_prompt(
                ctx.state(chat_id),
                store=store,
                locale=current_locale(),
                muted_names=muted,
            )
        except Exception as exc:
            log.warning("Mood tint read failed chat=%s error=%s; the prompt has no tint", chat_id, type(exc).__name__)

        # Drop every row that belongs to this batch. Dropping only the newest one
        # left the rest of the batch in history, so the model read the same
        # sentence twice: once as a numbered line and once as an older turn.
        skip = {int(turn.row_id) for turn in turns if turn.row_id}
        rows = store.messages.recent(chat_id, settings.history_window)
        if skip:
            rows = [r for r in rows if int(r.get("id") or 0) not in skip]

        # Context reset filter: retain only messages after reset boundary in prompts.
        boundary = store.messages.context_reset_boundary(chat_id)
        rows = [r for r in rows if not boundary.hides(r)]

        # Attach aggregated reactions to recent messages if message_id is available
        mids = [int(r.get("message_id") or 0) for r in rows if int(r.get("message_id") or 0) > 0]
        if mids:
            react_map = store.reactions.counts_for_messages(chat_id, mids)
            for r in rows:
                mid = int(r.get("message_id") or 0)
                if mid in react_map:
                    r["reactions"] = react_map[mid]

        # Dialogue history bounded by character budget including structural overheads.
        # Truncate leading message with ellipsis if budget is exceeded.
        # Keep the historical character budget for fixed offsets. A named zone follows the transcript clock.
        budget_zone = local_zone(settings) if getattr(settings, "tz_name", "") else 8.0
        trimmed = trim_rows(rows, settings.history_chars, tz=budget_zone)
        since = time.monotonic()
        await _context_link_notes(ctx, chat_id, trimmed, now=time.time())
        lap("links", since)
        summaries = store.summaries.latest(
            chat_id, settings.summary_keep, since_ts=boundary.ts, after_message_id=boundary.max_id, muted=muted,
        )
        since = time.monotonic()
        rules, around, group_lines = await _other_chats(ctx, message) if groups else ([], [], [])
        lap("other", since)
        query_vec = await query
    finally:
        if not query.done():
            # The read stops (a cancel or an error): the request stops too, and writes no line.
            query.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await query
    since = time.monotonic()
    recalled, memory_ids, recall_mode = await _recall(
        ctx, chat_id, incoming=incoming, quote=quote, muted=muted, query_vec=query_vec,
    )
    lap("recall", since)
    lap("read", started)
    return ReplyContext(
        chat_title=chat_title,
        roster=tuple(roster),
        memories=tuple(recalled),
        state=state,
        asleep=asleep_now,
        tone=active_tone,
        taboos=taboos,
        celebrations=(),
        mood_tint=mood_tint,
        rows=tuple(trimmed),
        summaries=tuple(summaries),
        rules=tuple(rules),
        around=tuple(around), group_lines=tuple(group_lines),
        passed=passed,
        took_ms=took,
        memory_ids=memory_ids,
        recall=recall_mode,
    )


def _finish_context(
    ctx: AppContext,
    message: Message,
    read: ReplyContext,
    *,
    quote: Quote | None,
    incoming: str,
    user_line: str,
    shown: set[int],
) -> ReplyContext:
    """The end of the `context` stage, after `read_context`, when the user turn is known.

    It puts the price hint in front of the memories, finds the celebrations in the memories,
    adds the IDs of her notes in the prompt to `shown`, starts the
    summary job for the rows that the trim removed (`spawn_summary`), and writes the decision.

    Exits, each with one debug `Decision` of the stage `context`:
    - `go`, rule `context_read`: the context is complete. The values have the counts and the
      milliseconds of the reads (`took_ms`).
    """
    settings = ctx.settings
    chat_id = message.chat.id
    recalled = list(read.memories)
    price_hint = _price_hint(incoming, quote, user_line)
    if price_hint:
        recalled.insert(0, price_hint)
    # Celebration awareness: detect anniversaries and birthdays from memory records.
    local_now_dt = datetime.now(local_zone(settings))
    celebrations = find_upcoming_celebrations(recalled, local_now_dt)
    # The pass of each note is counted after the reply (`core._count_note_passes`): a note that the
    # reply of its last pass tells closes as said, not as dropped.
    shown.update(read.passed)
    # Condense trimmed old rows into summaries before pruning.
    spawn_summary(ctx, chat_id, list(read.rows))
    known = dataclasses.replace(read, memories=tuple(recalled), celebrations=tuple(celebrations))
    note_decision(Decision("context", "go", "context_read", "context: read", {
        "roster": len(known.roster), "memories": len(known.memories), "state_chars": len(known.state.text()),
        "asleep": known.asleep, "rows": len(known.rows), "summaries": len(known.summaries),
        "rules": len(known.rules), "around": len(known.around),
        # What the prompt holds, by ID: a wrong memory, note or page in her answer can be traced to its row.
        "recall": known.recall, "memory_ids": list(known.memory_ids), "note_ids": list(known.passed),
        "activity_ids": list(known.state.her.activity_ids), "link_ids": [link for link, _ in known.state.her.links],
        **{f"{key}_ms": value for key, value in known.took_ms.items()},
    }), chat_id=chat_id)
    return known


def _offered_tools(
    settings: Any, chat_id: int, known: ReplyContext, *, say: SaySender | None,
    voice: VoiceBox | None,
    members: Sequence[str], quote: Quote | None,
) -> tuple[dict[str, Any], ...]:
    """The tool specs of this reply (`tool_specs`), with the topic of the turn: the text of each
    member message of the batch (`members`), the quoted text and the last history rows (`turn_texts`).
    Not the user line: it also has the chat title, the speaker, image descriptions, link digests and
    notes of the code. The tool rounds use the same specs. With the `DEBUG` topic `tools`, a line
    tells the tools that the topic left out."""
    turn = turn_texts((*members, quote.text if quote else ""), known.rows, now=time.time())
    specs = tuple(tool_specs(settings, say=say, chat_id=chat_id, turn=turn, voice=voice))
    if tracing("tools"):
        offered = {spec["function"]["name"] for spec in specs}
        left_out = [spec["function"]["name"] for spec in tool_specs(settings, say=say, chat_id=chat_id, voice=voice)
                    if spec["function"]["name"] not in offered]
        if left_out:
            trace("tools", "tools left out: turn not about their topic", chat=chat_id, left_out=",".join(left_out),
                  texts=len(turn))
    return specs


def _build_prompt(
    ctx: AppContext,
    message: Message,
    known: ReplyContext,
    *,
    bot_name: str,
    direct: bool,
    quote: Quote | None,
    incoming: str,
    user_line: str,
    self_title: str,
    say: SaySender | None,
    voice: VoiceBox | None = None,
    members: Sequence[str] = (),
    own_tools: bool = True,
) -> Built:
    """The `prompt` stage: the messages to the model, from `known`. It reads no store.

    `members` is the text of each member message of the batch (`topic_texts` of `compose_reply`); empty:
    `incoming` only. The topic of the tools reads it.

    `prompt_builder.build` makes the messages and has their order. This stage
    gives it her state and the blocks of `known`, the user turn (`user_line`, or the parts of a
    line when it is empty) and the tool specs that the model is offered (`tool_specs`).

    Before the split into stages, `build_system_prompt` ran before the history was read; now it
    runs after the history and her other chats are read, so the clock that the scene line reads
    is read some milliseconds later.

    Exits, each with one debug `Decision` of the stage `prompt`:
    - `go`, rule `prompt_built`: the messages are ready.
    """
    settings = ctx.settings
    chat_id = message.chat.id
    parts = ReplyParts(
        chat_id=chat_id,
        bot_id=int(getattr(ctx, "bot_id", 0) or 0),
        bot_name=bot_name,
        chat_title=known.chat_title,
        speaker=display_name(message),
        direct=direct,
        incoming=incoming,
        user_line=user_line,
        quote=quote,
        self_title=self_title,
        tone=known.tone,
        taboos=known.taboos,
        mood_tint=known.mood_tint,
        roster=known.roster,
        memories=known.memories,
        celebrations=known.celebrations,
        rules=known.rules,
        summaries=known.summaries,
        rows=known.rows,
        around=known.around,
        tools=_offered_tools(settings, chat_id, known, say=say, voice=voice, members=members or (incoming,),
                             quote=quote) if own_tools else (),
    )
    built = build_messages(known.state, parts, settings=settings)
    note_decision(Decision("prompt", "go", "prompt_built", "prompt: built", {
        "messages": len(built.messages), "system": sum(1 for m in built.messages if m.get("role") == "system"),
        "tools": len(built.tools), "direct": direct,
    }), chat_id=chat_id)
    return built


@dataclass(frozen=True)
class ModelAnswer:
    """The answer of the model: the result of the `model` stage (`_ask_model`).

    `raw` is the text of the answer, before the guards and the parse. The debug decision of the
    stage tells the call that gave it (`via`). `model` and `fallback` tell the provider that gave
    the last answer of this call (empty and False if no call recorded it).
    """

    raw: str
    model: str = ""
    fallback: bool = False


async def _ask_model(
    ctx: AppContext,
    prompt: Built,
    *,
    chat_id: int,
    on_text: OnText | None,
    note_owner: int,
    say: SaySender | None,
    voice: VoiceBox | None = None,
    direct: bool = False,
    sources: PageSources,
) -> ModelAnswer:
    """The `model` stage: one call of the model, in the scope of the chat.

    With tools, `answer_with_tools` (the tool rounds, and their fallback to an answer without
    tools, are in `app/tools.py`). Else with `on_text`, `llm.stream`, which gives the text to the
    streamer as it comes. Else `llm.chat`.

    Exits, each with one debug `Decision` of the stage `model`:
    - `go`, rule `model_answer`: the model answered; `via` tells the call.
    - An `LLMError` goes to the caller: `_flush` writes the decision `change`, rule
      `model_error`, and sends a fallback line.

    With `direct` (a member called her), the calls run in `direct_reply()`: with
    REPLY_PROVIDER set, the answer comes from the reply model first (`app/reply_model.py`).
    A join (`direct` False) keeps the primary, unless REPLY_MODEL_FOR is `all`: then a
    join runs in the same scope.
    """
    settings = ctx.settings
    messages = list(prompt.messages)
    in_scope = direct or reply_model_for_all(settings)
    reply_scope = direct_reply() if in_scope else contextlib.nullcontext()
    # `route` records the provider that answers the calls of this task only.
    if prompt.tools:
        via = "tools"
        with chat_scope(chat_id), reply_scope, answer_route() as route:
            raw = await answer_with_tools(
                ctx.llm, messages, list(prompt.tools), settings, chat_id,
                on_text=on_text, store=ctx.store, user_id=note_owner, say=say, voice=voice, sources=sources,
            )
    elif on_text is not None:
        # Streaming entry point yielding progressive generation chunks to caller.
        via = "stream"
        with chat_scope(chat_id), reply_scope, answer_route() as route:
            raw = await ctx.llm.stream(messages, on_text=on_text)
    else:
        via = "chat"
        with chat_scope(chat_id), reply_scope, answer_route() as route:
            raw = await ctx.llm.chat(messages)
    note_decision(Decision("model", "go", "model_answer", "model answered", {
        "chars": len(raw or ""), "answer": trace_text(raw or ""), "via": via, "model": route.model or "",
    }), chat_id=chat_id)
    return ModelAnswer(raw, route.model, route.fallback)


async def _guard_answer(
    raw: str, *, direct: bool, bot_name: str, asleep: bool, settings: Any, chat_id: int, store: Any,
    streamed: bool = False,
) -> str:
    """The `guards` stage, part 1: the guards on the answer, before the parse. It returns the answer for the parse.

    In order: `_raise_if_silent` (a `[[pass]]`, or plan lines from the model when she was not
    called; a direct call in her sleep time can pass), `_raise_if_plan` (Jev reads an answer to a
    turn that did not call her), and, on a direct call, the plan lines are removed from the answer
    (WARN `Plan lines removed from a reply`). `streamed` is True when the first bubble is already on
    screen: the guards run on the full answer all the same.

    Exits, each with one debug `Decision` of the stage `guards`, `what` = `guards: the answer`:
    - `go`, rule `kept`: the answer goes to the parse as it is.
    - `change`, rule `plan_lines_removed`: a direct call; the plan lines are removed.
    - `drop`, rule `pass`, `asleep_pass`, `reasoning_leak` or `plan`: `ChoseSilence` goes to the caller.
    """
    what = "guards: the answer"
    try:
        _raise_if_silent(raw, direct, bot_name, asleep=asleep)
        await _raise_if_plan(raw, direct, settings, chat_id, store)
    except ChoseSilence as silence:
        note_decision(Decision("guards", "drop", silence.rule, what, {
            "direct": direct, "asleep": asleep, "streamed": streamed, "chars": len(raw or ""),
        }), chat_id=chat_id)
        raise
    # A direct reply loses its plan lines; any reply loses a note on her persona at the start of a
    # line, and keeps the rest of that line. A join with a full plan line is silence above.
    if (mended := mend_directives(raw)) != raw:
        log.warning("Directive in another form mended chat=%s chars=%d", chat_id, len(raw or ""))
        raw = mended
    kept = drop_reasoning_lines(raw, bot_name)
    if kept != raw:
        log.warning("Plan lines removed from a reply chars=%d kept_chars=%d", len(raw or ""), len(kept))
        note_decision(Decision("guards", "change", "plan_lines_removed", what, {
            "direct": direct, "asleep": asleep, "streamed": streamed, "chars": len(raw or ""),
            "kept_chars": len(kept),
        }), chat_id=chat_id)
        return kept
    note_decision(Decision("guards", "go", "kept", what, {
        "direct": direct, "asleep": asleep, "streamed": streamed, "chars": len(raw or ""),
    }), chat_id=chat_id)
    return raw


async def _second_look(raw: str, options: dict[str, Any], settings: Any, chat_id: int, store: Any) -> _ParseResult | None:
    """The parse of an answer that the bracket rule held back as a whole, or None: it stays held back. It goes out only
    when its words stand between asides (`open_blocks` of the parse), no other bracket is left in them, and Jev reads the
    exact bubbles as chat (`held_scores`). The INFO line has the two scores."""
    changes: list[str] = []
    bubbles, emotion = parse_reply_bubbles(raw, changes=changes, open_blocks=True, **options)
    if not bubbles or not all(own_brackets_only(bubble.text) for bubble in bubbles):
        return None
    scores = await held_scores("\n".join(bubble.text for bubble in bubbles), settings, chat_id, store=store)
    sent = scores is not None and max(scores) < HELD_MAX
    log_event(log, "Held answer looked at again chat=%s bubbles=%d plan=%s part=%s sent=%s", chat_id, len(bubbles),
              *(("none", "none") if scores is None else (f"{score:.2f}" for score in scores)), "yes" if sent else "no")
    return _ParseResult(bubbles, emotion, changes) if sent else None


def _guard_bubbles(
    segments: Sequence[str],
    quote_ids: Sequence[int],
    reply_prefixes: Sequence[Any],
    said: Callable[[], Sequence[str]],
    *,
    direct: bool,
    chat_id: int,
    streamed: bool,
    repeats: dict[int, int] | None = None,
    candidates: Sequence[int] = (),
) -> tuple[list[str], list[int], list[Any], list[int]]:
    """The `guards` stage, part 2: the repeat guard and the echo guard on the bubbles, after the parse.

    It returns the bubbles, their quote IDs, their prefixes and their original positions, index for index.
    `said()` gives the text of each member message of the batch; it is called only after the
    `streamed` exit. When `streamed` is True (the first bubble is already on screen), no bubble is
    checked. Else `_drop_echoes` drops each bubble that only repeats a member
    message (the INFO lines `Echo bubble dropped`, `Echo reply dropped`, `Echo reply kept, direct call`).
    Before the echo guard, each bubble in `repeats` (index: age in seconds of her line, `repeat_ages`) is
    dropped (the INFO lines `Repeat bubble dropped`, `Repeat reply dropped`, `Repeat reply kept, direct
    call`). `candidates` are the bubbles that went to Jev.

    Each guard that removes a bubble gets its own decision (`guards: the bubbles`):
    - `go`, rule `kept`: no bubble is an echo.
    - `go`, rule `streamed`: the first bubble is on screen; the echo guard does not run.
    - `go`, rule `echo_kept_direct`: each bubble is an echo, and the call is direct.
    - `change`, rule `echo_dropped`: the echo bubbles are dropped, the others go on.
    - `drop`, rule `echo_only`: each bubble is an echo, and nobody called her: `ChoseSilence`.
    - `change`, rule `repeat_dropped`: the bubbles that repeat her own lines are dropped, the others go on.
    - `drop`, rule `repeat_only`: each bubble repeats her own line or is an echo, one bubble or more repeats her
      own line, and nobody called her: `ChoseSilence`.
    - `go`, rule `repeat_kept_direct`: as `repeat_only`, but the call is direct: each bubble is sent. A member who
      calls her gets an answer, also when a member before asked the same.

    The values `echoes` and `repeats` are the indexes of the bubbles before a drop.
    """
    what = "guards: the bubbles"
    if streamed:
        note_decision(Decision("guards", "go", "streamed", what, {
            "direct": direct, "streamed": streamed, "bubbles": len(segments),
        }), chat_id=chat_id)
        return list(segments), list(quote_ids), list(reply_prefixes), list(range(len(segments)))
    members = list(said())
    echoes = _echo_indexes(segments, members)
    repeats = dict(repeats or {})
    values = {
        "direct": direct, "streamed": streamed, "bubbles": len(segments), "echoes": sorted(echoes),
        "repeats": sorted(repeats), "candidates": sorted(candidates),
    }
    if repeats:
        values["age_seconds"] = min(repeats.values())
        values["window_seconds"] = OWN_REPEAT_SECONDS
    kept_at = [index for index in range(len(segments)) if index not in repeats]
    if repeats and all(index in echoes for index in kept_at):
        if direct:
            log_event(log, "Repeat reply kept, direct call chat=%s bubbles=%d age_seconds=%d",
                      chat_id, len(repeats), values["age_seconds"])
            note_decision(Decision("guards", "go", "repeat_kept_direct", what, values), chat_id=chat_id)
            return list(segments), list(quote_ids), list(reply_prefixes), list(range(len(segments)))
        log_event(log, "Repeat reply dropped chat=%s bubbles=%d age_seconds=%d",
                  chat_id, len(repeats), values["age_seconds"])
        note_decision(Decision("guards", "drop", "repeat_only", what, values), chat_id=chat_id)
        raise ChoseSilence("repeat_only")
    if repeats:
        log_event(log, "Repeat bubble dropped chat=%s bubbles=%d age_seconds=%d", chat_id, len(repeats), values["age_seconds"])
    try:
        kept, kept_ids, kept_prefixes = _drop_echoes(
            _at(segments, kept_at), _at(quote_ids, kept_at), _at(reply_prefixes, kept_at),
            members, direct=direct, chat_id=chat_id,
            echoes=frozenset(pos for pos, index in enumerate(kept_at) if index in echoes),
        )
    except ChoseSilence as silence:
        note_decision(Decision("guards", "drop", silence.rule, what, values), chat_id=chat_id)
        raise
    if repeats:
        if len(kept) < len(kept_at):
            note_decision(Decision("guards", "change", "echo_dropped", what, values), chat_id=chat_id)
        rule, verdict = "repeat_dropped", "change"
    elif not echoes:
        rule, verdict = "kept", "go"
    elif len(kept) == len(segments):
        rule, verdict = "echo_kept_direct", "go"
    else:
        rule, verdict = "echo_dropped", "change"
    note_decision(Decision("guards", verdict, rule, what, values), chat_id=chat_id)
    positions = kept_at if len(kept) == len(kept_at) else [i for i in kept_at if i not in echoes]
    return kept, kept_ids, kept_prefixes, positions


class EmptyAnswer(Enum):
    """The result of `guard_empty` (the `guards` stage, part 3). The value is the rule of the decision.

    `_flush` acts on each member, and on a value that is not a member it logs an ERROR and sends nothing.
    """

    KEPT = "kept"
    REACTION_ONLY = "reaction_only"
    EMPTY_JOIN = "empty_join"
    EMPTY_FALLBACK = "empty_fallback"


def guard_empty(
    segments: Sequence[str], emotion: str | None, *, reacted: bool, direct: bool, chat_id: int
) -> EmptyAnswer:
    """The `guards` stage, part 3: an answer with no bubble and no emotion.

    `_flush` calls it after the anchor and the reaction, because a reaction that landed is the
    answer. `_flush` does what the result says (the INFO line `Join dropped` and the fallback line
    are in `_flush`).

    Exits; each exit except the first writes one debug `Decision` of the stage `guards`, `what` =
    `guards: empty answer`:
    - `KEPT`: the answer has a bubble or an emotion; no decision.
    - `go`, rule `reaction_only`: the reaction is the answer; no bubble is sent.
    - `drop`, rule `empty_join`: nobody called her, so she says nothing.
    - `change`, rule `empty_fallback`: a direct call gets one fallback line.
    """
    if segments or emotion:
        return EmptyAnswer.KEPT
    if reacted:
        verdict, result = "go", EmptyAnswer.REACTION_ONLY
    elif not direct:
        verdict, result = "drop", EmptyAnswer.EMPTY_JOIN
    else:
        verdict, result = "change", EmptyAnswer.EMPTY_FALLBACK
    note_decision(Decision("guards", verdict, result.value, "guards: empty answer", {"direct": direct}),
                  chat_id=chat_id)
    return result


class _ParseResult(NamedTuple):
    """One parse of an answer, with its list of changes."""

    bubbles: list[_Bubble]
    emotion: str | None
    changes: list[str]


@dataclass(frozen=True)
class Parsed:
    """The answer as bubbles: the result of the `parse` stage (`_parse_answer`).

    `segments`, `quote_ids` and `reply_prefixes` go index for index (see `Composed`). `quote_ref`
    is the quote mark of the whole answer (`_resolve_quote`), `reaction` and `react_big` the
    reaction that she asked for.
    """

    segments: tuple[str, ...]
    emotion: str | None
    quote_ref: tuple[str, int, str] | None
    reaction: str
    react_big: bool
    quote_ids: tuple[int, ...]
    reply_prefixes: tuple[Any, ...]
    # Her [[quiet:N]] choice: (user ID, minutes, felt), or None (`feelings.quiet_choice`).
    quiet: tuple[int, int, str] | None = None
    link_index: int = -1


def _parse_options(ctx: AppContext, prompt: Built, hour: int) -> dict[str, Any]:
    """The options of the parse of her answer, for the parse of the full answer and for the stream (`stream_reader`):
    the same options, so the stream shows the start of the first bubble that the reply sends.

    `hour` is the hour of her clock when the model call started. `names` are her names (her Telegram name, her
    persona name in each locale, BOT_NAMES and SELF_ALIASES) and the names that the prompt shows (`Built.names`):
    the model can copy the form of a history line, `Name：text`, and such a start does not go out. With
    names, the parse removes only a name, not any short label.
    """
    settings = ctx.settings
    return {
        "max_segments": settings.reply_segments_max,
        "max_sentences": settings.reply_max_sentences,
        "hour": hour,
        "names": her_names(ctx.bot_name, settings) | set(prompt.names),
    }


def _off_topic_marks(prompt: Built, turns: Sequence[PendingTurn], topic_id: int) -> frozenset[int]:
    """Check the topic after resolving each mark. An ID can also be a history index or a batch line.

    A positive number is a Telegram ID and -n is the original batch line n. Keep both maps and
    the entire transcript intact so an excluded mark cannot fall through to a different row.
    """
    excluded = {mid for mid, row in prompt.by_mid.items() if row.get("topic_id", 0) != topic_id}
    for index, turn in enumerate(turns, 1):
        if topic_of(turn.message) != topic_id:
            excluded.update((-index, turn.message.message_id))
    return frozenset(excluded)


def _bubble_id(
    qid: int, line_mark: bool, prompt: Built, batch_mids: dict[int, int] | None, line_count: int, bot_id: int,
    excluded: frozenset[int],
) -> int:
    """A member message in the prompt, a batch line (-n), or 0. A bare number cannot name a history index."""
    if not qid:
        return 0
    if batch_mids and qid in batch_mids:
        mid = qid
    else:
        row = prompt.by_mid.get(qid)
        if not row and not line_mark:
            row = prompt.by_index.get(qid)
        if row:
            mid = 0 if _is_own_row(row, bot_id) else int(row.get("message_id") or 0)
        else:
            mid = -qid if 1 <= qid <= (line_count or len(batch_mids or {})) else 0
    return 0 if mid in excluded else mid


def _stream_sink(
    on_text: Callable[[str, int, tuple[str, str]], Awaitable[None]], *, on_screen: Callable[[], bool],
    bot_name: str, options: dict[str, Any], prompt: Built, batch_mids: dict[int, int] | None,
    asleep: bool, bot_id: int, links: tuple[tuple[str, str], ...] = (),
    excluded: frozenset[int] = frozenset(),
) -> OnText:
    """The `on_text` of the model call: the streamer gets the text of `stream_reader` for the answer so far, the
    start of the first bubble that the reply sends. In her sleep time the streamer gets nothing: a `[[pass]]` anywhere in the answer
    makes it silence (`_raise_if_silent`), and a shown bubble cannot be taken back. `on_screen` tells if a bubble is
    on the screen, and the model call gets that answer after each text.
    """
    read = stream_bubble_reader(bot_name=bot_name, **options)

    async def sink(raw: str) -> bool:
        bubble = None if asleep else read(raw)
        # The selection can follow a written activity URL. Leave that bubble for the final send or edit.
        if bubble and not any(url in bubble.text and has_page(bubble.text, url) for _, url in links):
            mid = _bubble_id(bubble.quote_id, bubble.line_mark, prompt, batch_mids, 1, bot_id, excluded)
            await on_text(bubble.text, mid, bubble.prefix)
        return on_screen()

    return sink


def _parse_answer(
    ctx: AppContext,
    message: Message,
    raw: str,
    prompt: Built,
    result: _ParseResult,
    *,
    direct: bool,
    line_count: int,
    batch_mids: dict[int, int] | None,
    one_member: bool = False,
    excluded: frozenset[int] = frozenset(),
) -> Parsed:
    """The `parse` stage: the bubbles of the answer, with their quote IDs and prefixes, and the emotion.

    `result` is the one parse of the answer (`parse_reply_bubbles`, with the result of `_parse_options`), or the parse
    that `_second_look` let out: the bubbles with their quote IDs and prefixes.
    A quote ID becomes a message ID: an ID of the batch stays, a history number goes to its row (`prompt.by_mid`,
    then `prompt.by_index`), a line number of a numbered batch becomes `-n`, any other is 0. Between the parse and the IDs, `feel_reply` applies `[[felt:...]]` (a store
    write), as before the split. A numbered batch counts as one message for the feeling when
    `one_member` is True: each line is from that member (for example the two lines of the private
    short-line hold).

    Exits, each with one debug `Decision` of the stage `parse`:
    - `go`, rule `parse_reply`: the parse changed no text that she wrote.
    - `change`, rule `parse_changed`: the parse cut, dropped, merged or left out a bubble. Also
      the INFO line `Reply changed by the parse`.
    """
    settings = ctx.settings
    chat_id = message.chat.id
    by_mid, by_index = prompt.by_mid, prompt.by_index
    bubbles, emotion, parse_changes = result
    segments = [bubble.text for bubble in bubbles]
    if parse_changes:
        # Text that she wrote does not go out: a line tells it (AGENTS.md, "Logs").
        log_event(log, "Reply changed by the parse chat=%s changes=%s", chat_id, ",".join(parse_changes))
    rule = "parse_changed" if parse_changes else "parse_reply"
    values: dict[str, Any] = {
        "bubbles": len(segments), "sizes": [len(s) for s in segments],
        "emotion": mood(emotion), "text": trace_text(segments),
    }
    if parse_changes:
        values["changes"] = ",".join(parse_changes)
    note_decision(Decision("parse", "change" if parse_changes else "go", rule, "parsed", values), chat_id=chat_id)
    # The last line can be a forward that belongs with the same member's request.
    batched = not one_member if line_count else not is_statement(message)
    feel_reply(ctx.store, message, raw, direct=direct, batched=batched, state=ctx.state(chat_id))
    # Her [[quiet:N]] choice: `_flush` starts it when the answer was delivered.
    quiet = quiet_choice(message, raw, direct=direct, batched=batched,
                         owner_ids=getattr(settings, "owner_ids", frozenset()))
    bot_id = int(getattr(ctx, "bot_id", 0) or 0)
    resolved_seg_qids: list[int] = []
    for bubble in bubbles:
        mid = _bubble_id(bubble.quote_id, bubble.line_mark, prompt, batch_mids, line_count, bot_id, excluded)
        if bubble.quote_id and not mid:
            note_decision(Decision("anchor", "change", "bubble_quote_missing", "Bubble quote ignored"), chat_id=chat_id)
        resolved_seg_qids.append(mid)
    quote_ref = _resolve_quote(raw, line_count, by_mid, by_index, batch_mids,
                               bot_id=bot_id, chat_id=chat_id)
    if quote_ref:
        kind, number, _ = quote_ref
        if (-number if kind == "line" else number) in excluded:
            quote_ref = None
    return Parsed(
        tuple(segments),
        emotion,
        quote_ref,
        parse_reaction(raw),
        parse_reaction_big(raw),
        tuple(resolved_seg_qids),
        tuple(bubble.prefix for bubble in bubbles),
        quiet,
        next((i for i, bubble in enumerate(bubbles) if bubble.linked), -1),
    )


def _kept_quote(
    parsed: Parsed, ids: list[int], prompt: Built, batch: dict[int, int], bot_id: int,
) -> tuple[str, int, str] | None:
    """If the guards removed a quote, use the first surviving target, never the removed tag."""
    if len(ids) == len(parsed.quote_ids) or not parsed.quote_ref:
        return parsed.quote_ref
    target = next((mid for mid in ids if mid), 0)
    if target < 0 or target in batch:
        return ("line", -target if target < 0 else batch[target], "")
    row = prompt.by_mid.get(target)
    if row and not _is_own_row(row, bot_id):
        return ("history", target, _quote_from_row(row))
    return None


async def compose_reply(
    ctx: AppContext,
    message: Message,
    *,
    bot_name: str,
    direct: bool,
    quote: Quote | None = None,
    incoming: str,
    turns: Sequence[PendingTurn] = (),
    user_line: str = "",
    line_count: int = 0,
    batch_mids: dict[int, int] | None = None,
    self_title: str = "",
    on_text: Callable[[str, int, tuple[str, str]], Awaitable[None]] | None = None,
    note_owner: int = 0,
    one_member: bool = False,
    say: SaySender | None = None,
    said: Callable[[], Sequence[str]] | None = None,
    streamed: Callable[[], bool] | None = None,
    read: ReplyContext | None = None,
    took: dict[str, float] | None = None,
    topic_texts: Sequence[str] = (),
    own_lines: Sequence[dict[str, Any]] = (),
    shown: set[int],
    sources: PageSources | None = None,
    own_tools: bool = True,
) -> Composed:
    """One reply from the model: the stages `context`, `prompt`, `model`, `guards` (the answer),
    `parse` and `guards` (the bubbles).

    `read` is a result of `read_context` for the same message, quote, text and batch rows,
    which the caller read before (during the typing pause); None: the reads run here.
    `took` (if given) gets the seconds of the context stage (`context`) and of the model call (`model`).
    `note_owner` is the one member of the batch (`core._note_owner`), 0 when the batch has more
    than one member. `one_member` True: each line of a numbered batch is from one member and is
    to her, so the batch gets its `[[felt]]` applied.

    `topic_texts` is the text of each member message of the batch, as the members wrote it: the topic of
    the tools reads it. Empty: `incoming`.
    `own_lines` is `batching.own_lines` of the batch: what a service outside the reply (Jev) can read of it.
    `shown` gets the ID of each note of hers in the prompt. The caller counts their passes after the reply.
    `said()` gives the text of each member message of the batch, for the echo guard. The guard
    calls it after the model call, and only when no bubble is on screen; None is no message.
    `streamed` tells whether the first bubble is on screen (the streamer of `on_text` sent it);
    None is never. With `own_tools` False she gets no tool. `ChoseSilence` (a guard) and `LLMError` (the model) go to the caller.
    """
    on_screen = streamed or (lambda: False)
    chat_id = message.chat.id
    if read is None:
        read = await read_context(
            ctx, message, bot_name=bot_name, quote=quote, incoming=incoming, turns=turns,
        )
    known = _finish_context(ctx, message, read, quote=quote, incoming=incoming, user_line=user_line, shown=shown)
    if took is not None:
        took["context"] = read.took_ms.get("read", 0) / 1000.0
    voice = voice_box(
        ctx.settings, chat_id, topic_texts, llm=ctx.llm, locale=get_chat_locale(ctx.store, chat_id), bot_name=bot_name,
    )
    if voice is not None:
        await voice.read_moment(own_lines, ctx.store)
    prompt = _build_prompt(
        ctx, message, known, bot_name=bot_name, direct=direct, quote=quote, incoming=incoming,
        user_line=user_line, self_title=self_title, say=say, voice=voice, members=tuple(topic_texts), own_tools=own_tools,
    )
    if sources is None:
        sources = PageSources.for_chat(ctx, chat_id)
        raw = getattr(message, "text", "") or getattr(message, "caption", "")
        sources.member(page_author(message), page_source_text(raw, "text"))
    for line in known.group_lines:
        sources.member(line.author, line.words)
    for row in known.rows:
        sources.member(int(row.get("user_id") or 0), page_source_text(row.get("text"), row.get("kind")), str(row.get("link_note") or ""))
    began = time.monotonic()
    if took is not None:
        took["model_start"] = time.time()
    hour = datetime.now(local_zone(ctx.settings)).hour
    options = _parse_options(ctx, prompt, hour)
    excluded = _off_topic_marks(prompt, turns, topic_of(message))
    if on_text is not None:
        on_text = _stream_sink(on_text, on_screen=on_screen, bot_name=bot_name, options=options, excluded=excluded,
                               asleep=known.asleep, links=known.state.her.links, prompt=prompt, batch_mids=batch_mids,
                               bot_id=int(getattr(ctx, "bot_id", 0) or 0))
    try:
        answer = await _ask_model(
            ctx, prompt, chat_id=chat_id, on_text=on_text, note_owner=note_owner, say=say, voice=voice,
            direct=direct, sources=sources,
        )
    finally:
        if took is not None:
            took["model"] = time.monotonic() - began
    raw = await _guard_answer(
        answer.raw, direct=direct, bot_name=bot_name, asleep=known.asleep, settings=ctx.settings, chat_id=chat_id,
        store=ctx.store, streamed=bool(on_screen()),
    )
    if voice is not None and voice.note is not None:
        # The sound says each sentence, so the text under it has each one too; `voice.SPOKEN_CHARS` is its limit.
        options["whole_first"] = True
    links = known.state.her.links
    link_id = chosen_link(raw, links, topic="reply", chat_id=chat_id) if links else ""
    parse = {"sticker_enabled": ctx.settings.sticker_enabled, "link_id": link_id, **options}
    bubbles, emotion = parse_reply_bubbles(raw, changes=(changes := []), **parse)
    result = _ParseResult(bubbles, emotion, changes)
    if not bubbles and "dropped:bracket" in changes and not on_screen() and (voice is None or voice.note is None):
        result = await _second_look(raw, parse, ctx.settings, chat_id, ctx.store) or result
    parsed = _parse_answer(
        ctx, message, raw, prompt, result, direct=direct, line_count=line_count, batch_mids=batch_mids,
        one_member=one_member, excluded=excluded,
    )
    note = voice.note_for(parsed.segments, **options) if voice is not None else None
    own: list[tuple[int, str]] = []
    repeats: dict[int, int] = {}
    candidates: list[int] = []
    if parsed.segments and not on_screen():
        # Read after the model call: a reply of hers that went out while the model wrote this one counts too.
        try:
            own = await ctx.store.run(
                her_recent_lines, ctx.store, chat_id, int(getattr(ctx, "bot_id", 0) or 0), time.time(),
            )
        except (sqlite3.Error, OSError) as exc:
            log.warning("Own lines not read for the repeat guard chat=%s error=%s", chat_id, type(exc).__name__)
        repeats, candidates = await repeat_ages(parsed.segments, own, ctx.settings, chat_id, ctx.store)
    try:
        segments, quote_ids, reply_prefixes, positions = _guard_bubbles(
            parsed.segments, parsed.quote_ids, parsed.reply_prefixes, said or (lambda: ()), direct=direct,
            chat_id=chat_id, streamed=bool(on_screen()), repeats=repeats, candidates=candidates,
        )
    except ChoseSilence as silence:
        if link_id:
            trace("reply", "link lost", chat=chat_id, link=link_id, reason=silence.rule, bubbles=0)
        raise
    page = None
    if parsed.link_index >= 0 and segments:
        # The guards only remove bubbles. Keep the original target, or move the page to the nearest kept bubble.
        index = min(range(len(positions)), key=lambda i: abs(positions[i] - parsed.link_index))
        page = ReplyPage(link_id, dict(links)[link_id], index)
    elif link_id:
        trace("reply", "link lost", chat=chat_id, link=link_id, reason="empty_after_parse", bubbles=0)
    quote_ref = _kept_quote(parsed, quote_ids, prompt, batch_mids or {}, int(getattr(ctx, "bot_id", 0) or 0))
    if quote_ref != parsed.quote_ref:
        note_decision(Decision("anchor", "change", "quote_after_filter", "Quote changed after bubble filter"), chat_id=chat_id)
    quoted = [quote_ref[1]] if quote_ref is not None and quote_ref[0] == "history" else []
    quoted += [mid for mid in quote_ids if mid > 0 and not (batch_mids and mid in batch_mids)]
    answered = frozenset(
        uid for uid in (int(prompt.by_mid.get(mid, {}).get("user_id") or 0) for mid in quoted) if uid
    )
    return Composed(
        segments,
        parsed.emotion,
        quote_ref,
        parsed.reaction,
        parsed.react_big,
        quote_ids=quote_ids,
        reply_prefixes=reply_prefixes,
        model=answer.model,
        fallback=answer.fallback,
        quiet=parsed.quiet,
        answered=answered,
        page=page,
        notes_shown=tuple(known.passed),
        voice=for_first_bubble(note, segments, chat_id),
    )
