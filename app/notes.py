"""Her open notes: the one owner of the `thoughts` table, apart from the /forgetme deletes in the Store.

A note is a thing that she can bring up later (memory, a world visit, a reminder, a watched
link). The modules that find or use a note report an event here:

- `add`: a new note. It returns 0 for a repeat or a full list. `source` names the module that found it.
- `topic_said` (async): before `add`, whether a note of a member is on a topic of that member that she said in
  the chat in the last 24 hours. Exact candidates match locally. Jev decides on other candidates. It only reads.
- `shown`: a reply prompt showed the note, and she did not name it. It counts one pass.
- `passed`: she thought of the note for her own message, and did not bring it up. It counts one pass.
- `said`: she brought the note up. It is closed.
- `close_same_topic` (async): after `said`, close the other open notes of the same member in the chat on the
  same topic (`topic_words` finds a candidate, Jev decides).
- `drop_chat`: a context reset ends the open notes of the chat, apart from the notes for a time (`due_at`).
- `purge`: the daily job deletes notes that ended or expired more than 7 days ago.

The SQL is in the Store (`Store.thoughts._add` and the others); only this module calls it, and
ruff SLF001 stops a call from another module. The reads (`Store.thoughts.open`) stay public.
Each sync function is blocking: from async code, call it through `Store.run` or a thread. The async
functions read and write through `Store.run`, and call Jev outside the store lock.

Each event writes a debug line of the topic `proactive`: `note created` (ID, source, text), `note
passed`, `note closed` with `how=tag|topic|same_topic|let_go|reset`. The text of a note can hold the words of a
member, so it goes through `trace.text`.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from . import near_text
from .events import log_event
from .jev import same_note_topic
from .trace import text as trace_text
from .trace import trace
from .watch import WATCH_THOUGHT_HEAD

log = logging.getLogger(__name__)

# A new note of a member on a topic of that member that she said in the chat in this many hours is refused.
SAID_TOPIC_HOURS = 24


# Topic words that name a time or ask a question and carry no topic of their own (a note on "今天" and
# another note on "今天" were one topic for `near_text.same_topic`). Kept here, not in `near_text`: the
# frame words there also decide `proactive._note_waits`.
_NOT_TOPIC = frozenset({
    "今天", "明天", "昨天", "今晚", "明晚", "昨晚", "周末", "早上", "晚上", "下午",
    "today", "tomorrow", "yesterday", "tonight", "weekend", "morning", "evening", "did",
})
_NAME_WORD_RE = re.compile(r"[a-z0-9]{3,}")
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")


def topic_words(text: str, names: frozenset[str] = frozenset()) -> set[str]:
    """The topic words of a note (`near_text.topic_words`) without time words (`_NOT_TOPIC`) and names.

    A word is a name when it is one of `names` or a word of one; a pair of CJK characters is a name when one of
    its CJK characters is in a CJK name ("阿杰今" gives "阿杰" and "杰今": both go).
    """
    name_words = {w for n in names for w in _NAME_WORD_RE.findall(n)}
    name_chars = {c for n in names for c in _CJK_RE.findall(n)}
    return {
        w for w in near_text.topic_words(text)
        if w not in _NOT_TOPIC and w not in name_words and not (set(_CJK_RE.findall(w)) & name_chars)
    }


def _one_topic(first: str, second: str, names: frozenset[str] = frozenset()) -> bool:
    """Whether two notes of one member can be on one topic: one shared topic word or more
    (`topic_words`), not counting time words and the names of the members of the chat. A shared word is
    only a candidate: Jev decides (`jev.same_note_topic`).

    A watch note is never: its fixed English frame ("You finished watching the video that ...") gives each
    two of them shared topic words. A note for a later time (a reminder) and a note with no member are left out by the Store.
    """
    if first.startswith(WATCH_THOUGHT_HEAD) or second.startswith(WATCH_THOUGHT_HEAD):
        return False
    return bool(topic_words(first, names) & topic_words(second, names))


def add(
    store: Any,
    chat_id: int,
    text: str,
    *,
    motivation: int,
    source_user_id: int = 0,
    hours: int = 24,
    due_at: int = 0,
    now: float | None = None,
    source: str = "",
) -> int:
    """Keep a note for `chat_id`. Returns its ID, or 0 for a repeat or a full list (`Store.thoughts._add`).

    `source` is the module that found the note (`memory`, `reminder`, `watch`, `world`), for the debug line."""
    note_id = store.thoughts._add(  # noqa: SLF001 - the owner of the notes
        chat_id, text, motivation=motivation, source_user_id=source_user_id, hours=hours, due_at=due_at, now=now,
    )
    trace(
        "proactive", "note created" if note_id else "note not created", id=note_id, chat=chat_id,
        source=source or "-", member=source_user_id, motivation=motivation, hours=hours, due_at=due_at,
        text=trace_text(text),
    )
    return note_id


async def _confirmed(
    store: Any, text: str, rows: list[dict], names: frozenset[str], settings: Any, chat_id: int,
) -> list[int]:
    """The IDs of `rows` that are on the topic of `text`: a shared topic word (`_one_topic`), then Jev
    (`jev.same_note_topic`), one call for each candidate, at the same time."""
    candidates = [r for r in rows if _one_topic(text, str(r["text"]), names)]
    if not candidates:
        return []
    answers = await asyncio.gather(
        *(same_note_topic(text, str(r["text"]), settings, chat_id, names, store=store) for r in candidates)
    )
    return [int(r["id"]) for r, same in zip(candidates, answers, strict=True) if same]


async def topic_said(
    store: Any,
    settings: Any,
    chat_id: int,
    text: str,
    source_user_id: int,
    *,
    due_at: int = 0,
    now: float | None = None,
) -> bool:
    """Whether a new note of a member is on a topic of that member that she said in the chat in the last
    SAID_TOPIC_HOURS hours. Exact copies need no shared topic word. Jev decides on paraphrases.

    It only reads. The caller checks a reset and /forgetme after it, and saves with `add` with no await between
    the check and the save: a /forgetme during the Jev call must not be followed by an insert."""
    ts = time.time() if now is None else now
    if int(source_user_id) <= 0 or int(due_at) > ts or text.startswith(WATCH_THOUGHT_HEAD):
        return False
    changes = store.forgetme.changes
    names, rows = await store.run(
        store.thoughts._said_of_member, chat_id, source_user_id, hours=SAID_TOPIC_HOURS, now=now,  # noqa: SLF001
    )
    if store.forgetme.changes != changes:
        # A /forgetme during the read: a note can be about that member.
        return False
    copies = [int(r["id"]) for r in rows if r["text"] == text]
    said_ids = copies or await _confirmed(store, text, rows, names, settings, chat_id)
    if said_ids:
        log_event(log, "Note refused chat=%s said=%s reason=topic_said", chat_id, said_ids[0])
    return bool(said_ids)


def _pass(store: Any, note_id: int, why: str) -> None:
    """One pass, and its debug line. The line reads (passes, status) only when the Store gives it: a debug line
    must not stop a turn (`trace` never raises)."""
    after = store.thoughts._passed(note_id)  # noqa: SLF001 - the owner of the notes
    if not (isinstance(after, tuple) and len(after) == 2):
        trace("proactive", "note passed", id=note_id, why=why, open=False)
        return
    passes, status = after
    if status == "open":
        trace("proactive", "note passed", id=note_id, why=why, passes=passes)
    else:
        trace("proactive", "note closed", id=note_id, how="let_go", why=why, passes=passes)


def shown(store: Any, note_id: int) -> None:
    """A reply prompt showed the note, and the delivered answer did not tell it: one pass. After
    `Store.thoughts.MAX_PASSES` passes it is dropped."""
    _pass(store, note_id, "shown")


def passed(store: Any, note_id: int) -> None:
    """She did not bring the note up in her own message: one pass, as for `shown`."""
    _pass(store, note_id, "own_message")


def said(store: Any, note_id: int, *, now: float | None = None, how: str = "") -> bool:
    """She brought the note up: it is closed. Its end is the time she said it (`topic_said` reads it). True when
    the note was open.

    `how` is for the debug line: `tag` (she named it with [[thought:ID]]), `topic` (her text tells its topic,
    `near_text.repeats_topic`) or `same_topic` (Jev, `close_same_topic`)."""
    closed = store.thoughts._said(note_id, now=now)  # noqa: SLF001 - the owner of the notes
    trace("proactive", "note closed" if closed else "note not closed", id=note_id, how=how or "-", open=closed)
    return closed


async def close_same_topic(store: Any, settings: Any, note_id: int, *, now: float | None = None) -> list[int]:
    """After `said`: close the other open notes of the same member in the chat on the topic of the said note,
and return their IDs. Without Jev nothing closes: a note told twice is better than a lost note."""
    changes = store.forgetme.changes
    topic = await store.run(store.thoughts._topic_of, note_id, now=now)  # noqa: SLF001 - the owner of the notes
    if topic is None or not topic["others"] or store.forgetme.changes != changes:
        reason = "no_topic" if topic is None else "no_candidates" if not topic["others"] else "privacy_changed"
        trace("proactive", "Related notes skipped", id=note_id, reason=reason)
        return []
    closed = await _confirmed(store, topic["text"], topic["others"], topic["names"], settings, topic["chat_id"])
    done: list[int] = []
    for other in closed:
        # A note that was dropped or said during the Jev call changes nothing and gets no line.
        if await store.run(said, store, other, now=now, how="same_topic"):
            done.append(other)
            log_event(log, "Note closed thought=%s said=%s reason=same_topic", other, note_id)
    return done


def drop_chat(store: Any, chat_id: int) -> None:
    """A context reset ends her open notes of the chat. A note for a time stays."""
    count = store.thoughts._drop_chat(chat_id)  # noqa: SLF001 - the owner of the notes
    trace("proactive", "notes closed", chat=chat_id, how="reset", count=count)


def purge(store: Any) -> int:
    """Delete the notes that ended or expired more than 7 days ago. Returns the count."""
    return store.thoughts._purge_old()  # noqa: SLF001 - the owner of the notes
