"""The `batch` stage of a reply: which waiting turns one reply answers, and their prompt lines.

`_flush` calls it at four points: `take_batch` (the turns that wait), `hold_for_links` (the
video links), `merge_after_pause` (the lines that came during the typing pause), and
`build_batch_lines` (the lines of the prompt). `incoming_for` gives the text of one turn.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .. import chat_settings
from ..db.messages import VISION_NOTE_MARK, page_source_text
from ..events import log_event
from ..i18n import set_context_locale
from ..i18n import t as i18n_t
from ..link_digest import GIVEN_ADDRESS_RE, digest_note, digest_urls_cached
from ..llm import reply_model_for_all
from ..llm_types import Picture
from ..media import (
    describe_cached,
    describe_quoted,
    describe_recent_photo,
    is_photo_inquiry,
    quoted_media,
    sticker_line,
    sticker_picture,
)
from ..messages import display_name, page_author
from ..names import mask_muted
from ..quotes import MAX_DEPTH, build_user_message, forward_label
from ..sticker_note import StickerNow
from ..trace import PROMPT_CHARS
from ..trace import text as trace_text
from ..watch import Watched, cached_watch, watch_task, watchable_link
from . import game_transport
from .bg import keep_task
from .reply_trace import Decision
from .reply_trace import note as note_decision

if TYPE_CHECKING:
    from aiogram import Bot

    from ..tools import PageSources
    from . import AppContext, PendingTurn
    from .core import ChatState

log = logging.getLogger(__name__)

#: Puts turns back in `pending` and starts a flush after the delay (`core._requeue`).
Requeue = Callable[["list[PendingTurn]", float], None]


# A batch with a poll: a bot cannot vote, so she says her choice. Model-only.
POLL_VOTE_FACT = "(A Telegram bot cannot vote in a poll. If you choose an option, say your choice in words.)"


# A message with one of these has, or is about, the words of a person whom the filter for /forgetme cannot find: a forwarded
# message, an answer to another chat or to a story, the text of an inline bot, a recording.
_OF_ANOTHER_PERSON = ("forward_origin", "forward_from", "external_reply", "reply_to_story", "via_bot", "audio")


def own_lines(turns: Sequence[PendingTurn]) -> list[dict[str, Any]]:
    """The texts that the members of the batch wrote, as rows for `Forgetme.drop_lines`. For a service outside the reply (Jev).

    Empty when one message is of `_OF_ANOTHER_PERSON`. A message with no text has no row: its line is a label that the
    code wrote."""
    rows: list[dict[str, Any]] = []
    for turn in turns:
        message = turn.message
        if any(getattr(message, field, None) is not None for field in _OF_ANOTHER_PERSON):
            return []
        answered = getattr(message, "reply_to_message", None)
        if turn.text:
            rows.append({
                "user_id": int(getattr(message.from_user, "id", 0) or 0),
                "text": turn.text,
                "reply_to_user_id": int(getattr(getattr(answered, "from_user", None), "id", 0) or 0),
            })
    return rows


def incoming_for(turn: PendingTurn, photo_note: str) -> str:
    """How one buffered message reads on the model's user line."""
    if turn.text and photo_note:
        return f"{turn.text} " + i18n_t("tag_image_note", note=photo_note)
    if turn.text:
        return turn.text
    if turn.media_kind == "photo":
        return photo_note or i18n_t("tag_image")
    if turn.media_kind == "animation":
        return photo_note or i18n_t("tag_animation")
    if turn.message.sticker:
        return turn.stored or sticker_line(turn.message.sticker)
    dice_note = game_transport.render_dice_turn_annotation(turn)
    if dice_note:
        return dice_note
    v_obj = getattr(turn.message, "voice", None) or getattr(turn.message, "video_note", None)
    if v_obj is not None:
        dur = int(getattr(v_obj, "duration", 0) or 0)
        base_stored = turn.stored or (i18n_t("quote_voice_dur", dur=dur) if dur > 0 else i18n_t("quote_voice"))
        if dur >= 15:
            return base_stored + i18n_t("prompt_voice_long")
        if dur > 0:
            return base_stored + i18n_t("prompt_voice_short")
        return base_stored
    return turn.stored or i18n_t("tag_message")


# She watches a video before she comments on it, up to this many seconds of it
# (2026-11-05: she said "看完" 19 s after a post).
WATCH_MAX_SECONDS = 300.0


def _video_watch_left(turns: list[PendingTurn], now: float) -> tuple[float, int, int]:
    """Seconds of video in the batch she has not had time to watch yet.

    Returns (seconds left, seconds watched, clip seconds) for the clip that
    needs the longest wait. A clip of unknown length needs no wait.
    """
    best = (0.0, 0, 0)
    for turn in turns:
        if turn.media_kind != "video":
            continue
        media = getattr(turn.message, "video", None) or getattr(turn.message, "video_note", None)
        length = min(float(getattr(media, "duration", 0) or 0), WATCH_MAX_SECONDS)
        if length <= 0:
            continue
        watched = max(0.0, now - float(turn.at or now))
        left = length - watched
        if left > best[0]:
            best = (left, int(min(watched, length)), int(length))
    return best


# How long a flush waits for a download before it tries again later.
WATCH_LINK_POLL_SECONDS = 8.0


async def _watch_links(
    ctx: AppContext,
    chat_id: int,
    turns: list[PendingTurn],
    watched: dict[int, Watched],
    partial: dict[int, tuple[int, int]],
    tried: set[int],
    running_out: dict[int, tuple[str, asyncio.Task]] | None = None,
) -> dict[int, float]:
    """Watch the video links in a batch. Returns, for an unprompted batch, how
    long each link turn still has to wait.

    All downloads start first and are awaited together, at most
    WATCH_LINK_POLL_SECONDS in total. Fills `watched` (turn id -> result) and
    `partial` (turn id -> seconds since the post, seconds downloaded) for a
    direct batch that asks before she is done. For a direct batch, a watch that
    still runs after the wait goes into `running_out` (turn id -> (link, task)):
    the prompt says that she is still watching, and `_think_after_reply` keeps
    the result for later. A link that fails stays "not opened" in the prompt.
    """
    loc = chat_settings.effective_locale(ctx.store, chat_id)
    unprompted = not any(turn.direct for turn in turns)
    found: dict[int, tuple[PendingTurn, Watched | None]] = {}
    running: dict[int, tuple[PendingTurn, str, asyncio.Task]] = {}
    for turn in turns:
        url = watchable_link(turn.text)
        if not url or id(turn) in watched or id(turn) in tried:
            continue
        if getattr(ctx, "bot_id", 0) and page_author(turn.message) == ctx.bot_id:
            note_decision(Decision("batch", "change", "own_watch_link", "Watch skipped"), chat_id=chat_id)
            continue
        if not unprompted:
            # A direct batch waits for a download once, not again after a merge.
            tried.add(id(turn))
        got = cached_watch(ctx.store, url, loc)
        if got is None:
            note_decision(Decision("batch", "change", "watch_cached_failure", "Watch skipped"), chat_id=chat_id)
        if got is False:
            running[id(turn)] = (
                turn, url, watch_task(url, store=ctx.store, llm=ctx.llm, settings=ctx.settings, locale=loc)
            )
        else:
            found[id(turn)] = (turn, got)
    waits: dict[int, float] = {}
    if running:
        tasks = {task for _turn, _url, task in running.values()}
        await asyncio.wait([asyncio.shield(t) for t in tasks], timeout=WATCH_LINK_POLL_SECONDS)
        for key, (turn, url, task) in running.items():
            if task.done() and not task.cancelled() and task.exception() is None:
                found[key] = (turn, task.result())
            elif unprompted:
                waits[key] = 20.0
            elif not task.done() and running_out is not None:
                # A direct batch is not held: she answers now and says that she is still watching.
                running_out[key] = (url, task)
            else:
                found[key] = (turn, None)
    if running or found:
        log_event(
            log,
            "Link watch chat=%s watched=%d failed=%d waiting=%d",
            chat_id,
            sum(1 for _turn, got in found.values() if got),
            sum(1 for _turn, got in found.values() if not got),
            sum(1 for key in running if key not in found),
        )
    now = time.time()
    for key, (turn, got) in found.items():
        if not got:
            continue
        seen = max(0.0, now - float(turn.at or now))
        left = got.seconds - seen
        if left > 1.0:
            if unprompted:
                waits[key] = left
                continue
            partial[key] = (int(seen), int(got.seconds))
        watched[key] = got
    return waits


def _video_waits(turns: list[PendingTurn], now: float) -> dict[int, float]:
    """Seconds left to watch, for each video turn that still needs time."""
    waits: dict[int, float] = {}
    for turn in turns:
        left, _seen, _length = _video_watch_left([turn], now)
        if left > 1.0:
            waits[id(turn)] = left
    return waits


def _hold_unwatched(
    chat_id: int,
    turns: list[PendingTurn],
    waits: dict[int, float],
    held_ids: set[int],
    requeue: Requeue,
) -> list[PendingTurn]:
    """Requeue only the turns she has not finished watching; return the rest.

    Holding the whole batch kept every other line in the chat waiting for up
    to 5 minutes, so only the media turns wait. `held_ids`
    records them, so the typing-pause merge in _flush leaves them pending.
    """
    held = [turn for turn in turns if waits.get(id(turn), 0.0) > 1.0]
    held_ids.update(id(turn) for turn in held)
    if held:
        log_event(
            log,
            "Turns held to watch chat=%s held=%d of=%d wait=%ds",
            chat_id,
            len(held),
            len(turns),
            int(max(waits[id(turn)] for turn in held)),
        )
        requeue(held, max(waits[id(turn)] for turn in held))
    return [turn for turn in turns if waits.get(id(turn), 0.0) <= 1.0]


# Links that a prompt carried as watched (`ChatState.watched_links`) are kept for this long.
WATCHED_LINK_MARK_SECONDS = 3600


def _mark_watched_link(state: ChatState, url: str, now: float) -> None:
    """Note that a prompt of this chat carried `url` as watched, so no later note repeats it."""
    marks = state.watched_links
    for old in [k for k, at in marks.items() if now - at > WATCHED_LINK_MARK_SECONDS]:
        del marks[old]
    marks[url] = now


@dataclass(frozen=True)
class Batch:
    """The turns that one flush answers together: the result of the `batch` stage.

    `turns` is in message order (`message_id`, then `at`), with each message ID one
    time. `seen_mids` has the message IDs of the batch, so that the merge after the
    typing pause does not add a message again. `held_ids` has the `id()` of each turn
    that this flush put back to be watched, so that the merge leaves it pending.
    A step of the stage gives a new `Batch`. It does not change the lists or the sets
    of the `Batch` that it got.
    """

    turns: list[PendingTurn]
    direct: bool
    seen_mids: frozenset[int] = frozenset()
    held_ids: frozenset[int] = frozenset()

    @property
    def primary(self) -> PendingTurn:
        """The turn that the reply goes to when no other anchor is found: the newest turn."""
        return self.turns[-1]

    @property
    def numbered(self) -> bool:
        """True when the batch has more than one turn. Then the prompt numbers the lines."""
        return len(self.turns) > 1

    @property
    def good_night(self) -> bool:
        """True when nobody called her and a turn is a good night to the group."""
        return not self.direct and any(turn.good_night for turn in self.turns)


@dataclass
class CancelRestore:
    """The turns that `_on_cancel_restore` in `_flush` puts back when the flush is cancelled before a send.

    The batch stage changes the turns at three points: the link hold, the merge after the
    typing pause, and the hold after that merge. At each point it calls `keep()` before
    the next await, as `_flush` set its `saved_turns` before. So a cancel at an await
    puts back the turns of the last point before it.
    """

    turns: list[PendingTurn] = field(default_factory=list)

    def keep(self, turns: list[PendingTurn]) -> None:
        self.turns = list(turns)


def _mid_of(turn: PendingTurn) -> int:
    return int(getattr(turn.message, "message_id", 0) or 0)


def take_batch(
    ctx: AppContext, requeue: Requeue, chat_id: int, state: ChatState, current: asyncio.Task | None
) -> Batch | None:
    """The `batch` stage, first step: take the pending turns of the chat for one flush.

    It takes all of `state.pending`, sets the chat locale for this task, removes a
    second turn with the same message ID, sorts the turns, and cancels a flush timer
    that is not `current`. With vision on and no direct turn, a video turn that she
    cannot have watched yet goes back to `pending` (`_hold_unwatched`).

    Exits, each with one debug `Decision` of the stage `batch`:
    - `drop`, rule `nothing_pending`: `pending` is empty. Returns None.
    - `wait`, rule `watch_video`: each turn waits for its video. Returns None.
    - `go`, rule `taken`: returns the `Batch`.
    """
    settings = ctx.settings
    turns = state.pending
    if not turns:
        note_decision(Decision("batch", "drop", "nothing_pending", "batch: nothing pending"), chat_id=chat_id)
        return None
    state.pending = []

    set_context_locale(chat_settings.effective_locale(ctx.store, chat_id))

    # Deduplicate and sort batch items strictly monotonically by message_id.
    taken = len(turns)
    seen_mids: set[int] = set()
    deduped_turns: list[PendingTurn] = []
    for t in turns:
        mid = _mid_of(t)
        if mid > 0:
            if mid in seen_mids:
                continue
            seen_mids.add(mid)
        deduped_turns.append(t)
    turns = deduped_turns
    turns.sort(key=lambda t: (_mid_of(t), t.at))
    dupes = taken - len(turns)

    if state.flush_task is not None and state.flush_task is not current:
        state.flush_task.cancel()
    state.flush_task = None

    # A video is watched before she comments on it. An unprompted turn waits
    # until the clip could have been watched; a direct question is answered
    # now, and the prompt says how much she has seen.
    held_ids: set[int] = set()
    if settings.vision_enabled and not any(turn.direct for turn in turns):
        turns = _hold_unwatched(chat_id, turns, _video_waits(turns, time.time()), held_ids, requeue)
        if not turns:
            note_decision(Decision("batch", "wait", "watch_video", "batch held to watch", {
                "taken": taken, "duplicates": dupes, "held": len(held_ids),
            }), chat_id=chat_id)
            return None
    direct = any(turn.direct for turn in turns)
    note_decision(Decision("batch", "go", "taken", "batch taken", {
        "turns": len(turns), "direct": direct, "duplicates": dupes, "held": len(held_ids),
        "ids": [_mid_of(t) for t in turns],
        # The member text of each message as `text_<message ID>`: the messages table keeps 400 rows of a
        # chat, so the input of a turn can be gone before the debug log ends. One value for each message, so that
        # DEBUG_TEXT=false gives the length of each.
        # A turn with no message ID is keyed by its place in the batch, so two of them do not overwrite each other.
        **{f"text_{_mid_of(t) or f'n{n}'}": trace_text(t.text, limit=PROMPT_CHARS) for n, t in enumerate(turns)},
    }), chat_id=chat_id)
    # One INFO line for each taken batch, with IDs only: the default log shows that a message arrived.
    # A batch that a gate puts back is taken again later and gives one more line.
    log_event(
        log, "Batch taken chat=%s turns=%d messages=%s direct=%s",
        chat_id, len(turns), ",".join(str(_mid_of(t)) for t in turns if _mid_of(t)) or "none", direct,
    )
    return Batch(turns, direct, frozenset(seen_mids), frozenset(held_ids))


async def hold_for_links(
    ctx: AppContext,
    requeue: Requeue,
    chat_id: int,
    batch: Batch,
    link_watch: dict[int, Watched],
    link_partial: dict[int, tuple[int, int]],
    link_tried: set[int],
    restore: CancelRestore,
    link_running: dict[int, tuple[str, asyncio.Task]] | None = None,
) -> Batch | None:
    """The `batch` stage, after the gates: watch the video links, and hold the link turns that need more time.

    `_watch_links` fills `link_watch`, `link_partial`, `link_tried` and `link_running`. For an
    unprompted batch, a link turn that she has not watched to the end goes back to
    `pending` (`_hold_unwatched`), and `restore` keeps the turns that are left.

    Exits, each with one debug `Decision` of the stage `batch`:
    - `wait`, rule `watch_link`: each turn waits for its link. Returns None.
    - `go`, rule `links_watched`: returns the `Batch` (a new one if turns were held).
    """
    link_waits = await _watch_links(ctx, chat_id, batch.turns, link_watch, link_partial, link_tried, link_running)
    if not link_waits:
        note_decision(Decision("batch", "go", "links_watched", "batch after the link watch", {
            "turns": len(batch.turns), "held": 0,
        }), chat_id=chat_id)
        return batch
    held_ids = set(batch.held_ids)
    turns = _hold_unwatched(chat_id, batch.turns, link_waits, held_ids, requeue)
    restore.keep(turns)
    if not turns:
        note_decision(Decision("batch", "wait", "watch_link", "batch held to watch", {
            "held": len(held_ids) - len(batch.held_ids),
        }), chat_id=chat_id)
        return None
    note_decision(Decision("batch", "go", "links_watched", "batch after the link watch", {
        "turns": len(turns), "held": len(held_ids) - len(batch.held_ids),
    }), chat_id=chat_id)
    return Batch(turns, batch.direct, batch.seen_mids, frozenset(held_ids))


async def merge_after_pause(
    ctx: AppContext,
    requeue: Requeue,
    chat_id: int,
    state: ChatState,
    batch: Batch,
    *,
    watch_links_on: bool,
    link_watch: dict[int, Watched],
    link_partial: dict[int, tuple[int, int]],
    link_tried: set[int],
    restore: CancelRestore,
    link_running: dict[int, tuple[str, asyncio.Task]] | None = None,
) -> Batch | None:
    """The `batch` stage, after the typing pause: add the turns that arrived during the pause.

    A turn that this flush held to be watched stays pending, and a message ID that
    the batch has is not added again. The turns are sorted again and `direct` is
    found again, and `restore` keeps the merged turns. If the batch is still not
    direct, the video and link holds run again on the merged turns; else the links
    of the new turns are watched.

    Exits, each with one debug `Decision` of the stage `batch`:
    - `wait`, rule `watch_after_pause`: each turn waits for its video or link. Returns None.
    - `go`, rule `pause_merge`: returns the `Batch` (the same one if nothing arrived).
    """
    settings = ctx.settings
    if not state.pending:
        note_decision(Decision("batch", "go", "pause_merge", "batch after the pause", {
            "turns": len(batch.turns), "added": 0, "direct": batch.direct,
        }), chat_id=chat_id)
        return batch
    extra_turns = state.pending
    state.pending = []
    turns = list(batch.turns)
    seen_mids = set(batch.seen_mids)
    held_ids = set(batch.held_ids)
    for et in extra_turns:
        if id(et) in held_ids:
            # Held back by this flush to be watched: it stays pending.
            state.pending.append(et)
            continue
        mid = _mid_of(et)
        if mid > 0:
            if mid in seen_mids:
                continue
            seen_mids.add(mid)
        turns.append(et)
    added = len(turns) - len(batch.turns)
    turns.sort(key=lambda t: (_mid_of(t), t.at))
    direct = any(turn.direct for turn in turns)
    restore.keep(turns)
    # A video or a link can arrive during the pause: check the final batch again.
    if not direct:
        waits = _video_waits(turns, time.time()) if settings.vision_enabled else {}
        if watch_links_on:
            waits.update(await _watch_links(ctx, chat_id, turns, link_watch, link_partial, link_tried, link_running))
        if waits:
            turns = _hold_unwatched(chat_id, turns, waits, held_ids, requeue)
            restore.keep(turns)
            if not turns:
                note_decision(Decision("batch", "wait", "watch_after_pause", "batch held to watch", {
                    "added": added, "held": len(held_ids) - len(batch.held_ids),
                }), chat_id=chat_id)
                return None
    elif watch_links_on:
        await _watch_links(ctx, chat_id, turns, link_watch, link_partial, link_tried, link_running)
    note_decision(Decision("batch", "go", "pause_merge", "batch after the pause", {
        "turns": len(turns), "added": added, "direct": direct,
        "held": len(held_ids) - len(batch.held_ids), "ids": [_mid_of(t) for t in turns],
    }), chat_id=chat_id)
    return Batch(turns, direct, frozenset(seen_mids), frozenset(held_ids))


def _quote_sources(message: Any, sources: PageSources, ctx: AppContext, chat_id: int) -> None:
    """Use the author of each quoted message, never the label or the rendered chain."""
    selected = getattr(getattr(message, "quote", None), "text", "")
    origin = getattr(message, "reply_to_message", None)
    if origin is None:
        external = getattr(message, "external_reply", None)
        writer = getattr(getattr(external, "origin", None), "sender_user", None)
        author = int(getattr(writer, "id", 0) or 0)
        raw = selected or getattr(external, "text", "") or getattr(external, "caption", "")
        sources.member(author, page_source_text(raw, "text"))
        return
    for _ in range(MAX_DEPTH):
        raw = selected or getattr(origin, "text", "") or getattr(origin, "caption", "")
        author = page_author(origin)
        mid = int(getattr(origin, "message_id", 0) or 0)
        if author != sources.bot_id and GIVEN_ADDRESS_RE.search(raw or ""):
            try:
                if not mid or not ctx.store.messages.is_own_forward(chat_id, mid):
                    sources.member(author, page_source_text(raw, "text"))
            except sqlite3.Error as exc:
                log.warning("Quote source not read chat=%s mid=%s error=%s", chat_id, mid, type(exc).__name__)
        selected = ""
        origin = getattr(origin, "reply_to_message", None)
        if origin is None:
            break


async def build_batch_lines(
    ctx: AppContext,
    bot: Bot,
    chat_id: int,
    state: ChatState,
    turns: list[PendingTurn],
    *,
    direct: bool,
    watch_links_on: bool,
    link_watch: dict[int, Watched],
    link_partial: dict[int, tuple[int, int]],
    link_running: dict[int, tuple[str, asyncio.Task]] | None = None,
    sources: PageSources | None = None,
) -> list[str]:
    """The lines of the user turn for a batch, in the order of the prompt (part of the `prompt` stage).

    For each turn: the media description (`describe_cached`, which also writes the
    description into the stored row), `build_user_message`, the video progress,
    the quoted or recent image, and the link notes. A batch of more than one turn
    gets numbered lines (`#<message_id>)`). The first line is the batch guidance,
    and a line about the images follows when the batch has 2 or more media turns.
    The offer notes and the title notice are added by `_flush`.

    It decides nothing and has one exit: it returns the lines.
    """
    settings = ctx.settings
    lines: list[str] = []
    # A batched turn mixes several messages, so number them. The model can
    # then point at the one it is actually answering, and the Telegram reply
    # quotes that message instead of whichever arrived last.
    numbered = len(turns) > 1
    batch_photos = frozenset(mid for t in turns if t.media_kind == "photo" and (mid := _mid_of(t)) > 0)
    for pos, turn in enumerate(turns, start=1):
        message = turn.message
        author = page_author(message)
        if sources is not None:
            sources.member(author, page_source_text(turn.text, "text"))
            if turn.quote:
                _quote_sources(message, sources, ctx, chat_id)
        note = ""
        if turn.media_kind and settings.vision_enabled:
            # Vision is the expensive step, so it only runs once we have
            # decided to answer. Most images are never described at all.
            chat_loc = chat_settings.effective_locale(ctx.store, chat_id)
            note = await describe_cached(
                bot, ctx.llm, ctx.store, message, kind=turn.media_kind, locale=chat_loc, settings=settings
            )
            if note:
                # With no caption the saved tag ("[图]") stays in front. The closure
                # check reads only the part before the mark: a description that
                # stood alone went to Jev as the member's words.
                merged = VISION_NOTE_MARK.join(p for p in (turn.text or turn.stored, note) if p)
                ctx.store.messages.update_text(turn.row_id, merged or turn.stored)
        line = build_user_message(
            speaker=display_name(message),
            # The photo description has its own line below. Keep the sender's caption on this one.
            text=incoming_for(turn, "" if turn.media_kind == "photo" else note),
            chat_title=mask_muted(
                message.chat.title or display_name(message),
                settings.muted_names,
            ),
            is_direct=turn.direct,
            reply=turn.quote,
            has_photo=bool(note),
            forwarded_from=forward_label(message),
        )
        # Index lines with real Telegram message_id for unambiguous targeting.
        # Fallback to relative index for synthetic messages lacking message_id.
        mid = int(getattr(message, "message_id", 0) or 0)
        lines.append(f"#{mid or pos}) {line}" if numbered else line)
        if note:
            if turn.media_kind == "video":
                lines.append(note)
                # Progress of this clip, not of the slowest clip in the batch.
                left_t, seen_t, clip_t = _video_watch_left([turn], time.time())
                if left_t > 1.0:
                    lines.append(
                        f"(You have watched only {seen_t} of {clip_t} seconds of this video so far."
                        " Say you are still watching; do not judge the parts you have not seen.)"
                    )
            else:
                lines.append(i18n_t("prompt_image_note", note=note))
        if settings.vision_enabled and not turn.media_kind:
            quoted = quoted_media(message)
            if quoted and getattr(quoted[0], "message_id", 0) not in batch_photos:
                quoted_note = await describe_quoted(
                    bot,
                    ctx.llm,
                    ctx.store,
                    message,
                    locale=chat_settings.effective_locale(ctx.store, chat_id),
                    settings=settings,
                )
                if quoted_note:
                    lines.append(i18n_t("prompt_quoted_image_note", note=quoted_note))
            elif not quoted and getattr(state, "recent_photos", None) and (
                (own := _own_photos_just_before(state.recent_photos, message, turns)) or is_photo_inquiry(turn.text)
            ):
                # Keep an earlier photo for comparisons. Omit it only for a clear question about this picture.
                photos = own or state.recent_photos
                if any(p < mid for p in batch_photos) and re.fullmatch(
                    r"(?:这张|這張)(?:图|圖|照片|相片)?(?:是什么|是什麼|好看吗|好看嗎|怎么样|怎麼樣)[?？。]*", turn.text.strip(),
                ):
                    photos = []
                recent_note = await describe_recent_photo(
                    bot,
                    ctx.llm,
                    ctx.store,
                    photos,
                    current_mid=mid,
                    in_batch=batch_photos,
                    locale=chat_settings.effective_locale(ctx.store, chat_id),
                )
                recent_line = f"(Recent image in chat: {recent_note})"
                if recent_note and recent_line not in lines:
                    lines.append(recent_line)
        if turn.text and "http" in turn.text.lower() and author != getattr(ctx, "bot_id", None):
            url_note = await digest_urls_cached(
                ctx.store, turn.text, bilibili_titles=watch_links_on, tweet_text=settings.tweet_text_enabled,
                tweet_fallback=settings.tweet_text_fallback_enabled,
            )
            if sources is not None and url_note:
                sources.member(author, url_note)
            seen_link = link_watch.get(id(turn))
            running_now = (link_running or {}).get(id(turn))
            if seen_link is None and running_now is not None and running_now[1].done():
                # The watch ended after the wait and before this prompt: she has the result now,
                # so the line says what she saw, and no note is kept for later.
                ended = running_now[1]
                del link_running[id(turn)]
                got = None if ended.cancelled() or ended.exception() is not None else ended.result()
                if isinstance(got, Watched):
                    seen_for = max(0.0, time.time() - float(turn.at or time.time()))
                    if got.seconds - seen_for > 1.0:
                        link_partial[id(turn)] = (int(seen_for), int(got.seconds))
                    link_watch[id(turn)] = seen_link = got
            if seen_link is None and id(turn) in (link_running or {}):
                # The watch runs: she answers now, and she is not done (not "not opened", which
                # reads as a failure). When it ends, `_think_after_reply` keeps what she saw.
                so_far = int(max(0.0, time.time() - float(turn.at or time.time())))
                lines.append(
                    f"（{url_note or watchable_link(turn.text)}）(You started watching this video {so_far} seconds ago"
                    " and are still watching it: you have not seen or heard any of it yet. Say you are still"
                    " watching; do not guess what it shows. You can talk about it when you are done.)"
                )
            elif seen_link is not None and id(turn) in link_partial:
                so_far, length = link_partial[id(turn)]
                lines.append(
                    f"（{url_note or watchable_link(turn.text)}）(You started watching this video {so_far} seconds ago"
                    f" and have not finished the first {length} seconds. Say you are still watching; do not judge it yet.)"
                )
            elif seen_link is not None:
                lines.append(
                    f"（{url_note or watchable_link(turn.text)}）(You watched this video: the first {int(seen_link.seconds)} of"
                    f" {int(seen_link.total)} seconds. {seen_link.note} You did not see the rest.)"
                )
                _mark_watched_link(state, watchable_link(turn.text), time.time())
            elif url_note:
                # She sees only this preview. Without the note she says she "watched" a
                # video 19 s after it was posted (2026-11-05).
                # Nobody spoke to her: she may also say nothing. A direct turn
                # ignores [[pass]], so it is not offered there.
                quiet = "" if direct else " Since nobody asked you, you may also stay quiet with [[pass]]."
                lines.append(digest_note(url_note, tail=quiet))
    # Explicit reply guidance (提供显式回复指引): focus model on a single conversational anchor.
    if numbered:
        lines.insert(
            0,
            i18n_t("prompt_batch_numbered", count=len(turns)),
        )
    else:
        lines.insert(
            0,
            i18n_t("prompt_batch_single"),
        )

    if any(t.text and getattr(t.message, "poll", None) is not None for t in turns):
        lines.append(POLL_VOTE_FACT)

    img_count = sum(1 for t in turns if t.media_kind)
    if img_count >= 2:
        lines.insert(
            1,
            i18n_t("prompt_batch_images", count=img_count),
        )
    return lines


# The most stickers of one reply that she looks at: the last ones.
STICKER_PICTURES_MAX = 3


def batch_stickers(turns: list[PendingTurn], recent: list) -> list[tuple[Any, str]]:
    """The stickers that a batch is about, each with the place where the member put it, in the order of the chat:
    one that a message has or answers, and one that the same member sent just before a message."""
    found: dict[str, tuple[Any, str]] = {}
    for turn in turns:
        message = turn.message
        mid = _mid_of(turn)
        before = _own_photos_just_before(recent, message, turns)
        for sticker, where in (
            *((getattr(origin, "sticker", None), f"the sticker that the same member sent just before message #{mid}") for origin, _, _ in before[-1:]),
            (getattr(getattr(message, "reply_to_message", None), "sticker", None), f"the sticker that message #{mid} answers"),
            (getattr(message, "sticker", None), f"the sticker of message #{mid}"),
        ):
            key = str(getattr(sticker, "file_unique_id", "") or "") if sticker is not None else ""
            if key:
                found.pop(key, None)
                found[key] = (sticker, where)
    return list(found.values())[-STICKER_PICTURES_MAX:]


# A talk about a sticker that nobody answers in Telegram ends after this many seconds.
STICKER_TALK_SECONDS = 180.0


def sticker_in_talk(turns: list[PendingTurn], recent: list, now: float) -> StickerNow | None:
    """The sticker that the words of a batch can be about: the one that a message answers, else the last one in the batch
    before the last words, else the first one in it after them, else the last one of the chat before them. A sticker that
    came later in the chat is not it: another member can send one while the batch waits. None for a batch with no words."""
    said = [turn.message.message_id for turn in turns if turn.text]
    if not said:
        return None
    answered = [getattr(turn.message, "reply_to_message", None) for turn in turns]
    own = [turn.message for turn in turns if getattr(turn.message, "sticker", None) is not None]
    before = [message for message in own if message.message_id < said[-1]]
    seen = [origin for origin, _, ts in recent if origin.message_id < said[-1] and now - ts <= STICKER_TALK_SECONDS]
    for origin in (*reversed(answered), *reversed(before), *own, *reversed(seen)):
        sticker = getattr(origin, "sticker", None)
        if sticker is not None and getattr(sticker, "file_unique_id", ""):
            return StickerNow(sticker, int(getattr(origin, "message_id", 0) or 0))
    return None


def look_at_stickers(
    ctx: AppContext, bot: Bot, chat_id: int, turns: list[PendingTurn], recent: list, *, direct: bool,
) -> Callable[[], Any] | None:
    """Start to read the pictures of the stickers of a batch, for `llm.reply_pictures`; None when there is none, or
    no model that writes this reply reads images (a join has the primary, unless REPLY_MODEL_FOR is `all`). The read
    runs next to the other steps, so the reply does not wait for it in line. It never raises."""
    wanted = ctx.settings.vision_enabled and (direct or reply_model_for_all(ctx.settings))
    stickers = batch_stickers(turns, recent) if wanted else []
    # Read on the class: a test double that makes any attribute does not count.
    reads = getattr(type(ctx.llm), "reply_model_reads_images", None)
    if not stickers or not callable(reads) or reads(ctx.llm) is not True:
        return None

    async def read() -> tuple[Picture, ...]:
        try:
            told = ctx.store.stickers.notes(chat_id)
            pictures = await asyncio.gather(*(
                sticker_picture(bot, sticker, where, told.get(sticker.file_unique_id, "")) for sticker, where in stickers))
        except Exception as exc:
            log.warning("Sticker pictures not read error=%s", type(exc).__name__)
            return ()
        return tuple(picture for picture in pictures if picture is not None)

    task = asyncio.create_task(read())
    keep_task(task)
    return lambda: asyncio.shield(task)


def _own_photos_just_before(recent_photos: list, message: Any, turns: Any = (), within: float = 90.0) -> list:
    """The same member's photos just before this line. A question right after a photo is about it.

    Time counts from when the line arrived, not from when the reply is built. Anonymous
    admins share one id, so they never match. A photo already in this batch is described there.
    """
    user = getattr(message, "from_user", None)
    date = getattr(message, "date", None)
    if user is None or getattr(message, "sender_chat", None) is not None or date is None:
        return []
    mid = int(getattr(message, "message_id", 0) or 0)
    in_batch = {int(getattr(t.message, "message_id", 0) or 0) for t in turns if getattr(t, "media_kind", "")}
    said_at = date.timestamp()
    return [
        (origin, kind, ts)
        for origin, kind, ts in recent_photos
        if getattr(getattr(origin, "from_user", None), "id", None) == user.id
        and getattr(origin, "sender_chat", None) is None
        and 0 < int(getattr(origin, "message_id", 0) or 0) < mid
        and int(getattr(origin, "message_id", 0) or 0) not in in_batch
        # Telegram gives the time of a line in whole seconds. The order is already sure by the message ID.
        and -1.0 < said_at - ts <= within
    ]
