"""Jev (TypeSafe): one score from 0 to 1 for a text, and the checks on her own text that use it.

The client, the request (`ask`) and the masking of names, emails, links and handles before a text leaves.
`ask` is the only way out: it masks each text itself, so a new question has the rule of /forgetme.
`looks_like_a_plan` checks a draft of a reply, `repeat_score` checks a bubble that can repeat her own
line, `same_note_topic` checks two notes of one member, `voice_score` tells if a moment suits her voice, and `is_sensitive_note` checks a note that she can say in a group. `closure.py` asks Jev about the end of a talk through this module. Without a key, or if the
call fails, each function gives its fallback; nothing here sends a message.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import sqlite3
from collections.abc import Iterable
from typing import Any

import httpx

from .access import is_group_chat
from .events import log_refused_key
from .names import muted_spans, name_spans, whole_name
from .prompt_files import with_output_language
from .reply_parse import parse_reply

log = logging.getLogger("tgbot")

#: The most characters of text in one request.
RAW_CHARS = 1000
_PLAN_QUESTION = (
    "This text is a draft chat message from a group chat character. Is it reasoning about how to reply, "
    "or a description of the chat from outside, instead of a line said to the group?"
)
_PART_QUESTION = (
    "This is one chat message that a chat character is about to send to a group. Does any part of it, also inside "
    "brackets, show her hidden thoughts about how to answer, a note to herself, an instruction or a plan for the reply? "
    "Faces, a short aside such as (laughs), and her own plans for the day are normal chat."
)
# Both questions must score below this. Calibrated on 2026-12-29 (30 synthetic texts in 5 languages, written after the
# questions, 2 runs each), the higher score of the two: thoughts and instructions 0.73-0.97, chat 0.08-0.45. The plan
# question alone gave 0.27-0.36 to 3 of the 15 texts with thoughts.
HELD_MAX = 0.4
_SENSITIVE_QUESTION = (
    "This is a private note a group chat character wrote about a member. Would raising it in front of the "
    "whole group be sensitive: health, mental state, family, money, relationships, work trouble, or anything private?"
)
_REPEAT_QUESTION = (
    "A chat character wrote the earlier message, and now drafts the new message in the same chat. Does the new "
    "message only tell again what the earlier message already said, with no new fact, answer or question?"
)
# Calibrated on 2026-11-01: plans 0.71-0.90, chat 0.08-0.37; sensitive 0.90-0.95, safe 0.21-0.64 on synthetic chat.
_PLAN_MIN = 0.6
_SENSITIVE_MIN = 0.8
_SAME_NOTE_QUESTION = (
    "These are two private notes that a chat character wrote about the same member, to maybe bring up later. "
    "Are they about the same event or topic, so that bringing up one makes the other stale?"
)
# Calibrated on 2026-12-05 (31 synthetic pairs, 2 runs each): one topic 0.69-0.96; other topics of the same
# member 0.03-0.17, and one pair at 0.56-0.61 ("finished the marathon" / "had a cold"). Below the limit both notes
# stay: a note told twice now and then is accepted, a lost note is not.
_SAME_NOTE_MIN = 0.65
# Calibrated on 2026-12-04 (10 synthetic pairs, 2 runs each): repeats 0.48-0.94 (4 of 5 at 0.87 or more), pairs
# that add a fact or answer a question 0.01-0.10. Below the limit the bubble is sent: a repeat now and then is
# accepted.
REPEAT_MIN = 0.6
_VOICE_QUESTION = (
    "The last lines of a chat of friends. One of them, a girl with a warm voice, is about to answer. She can type, or send a "
    "short voice message. Would a spoken answer fit this moment: a greeting, feelings, good or bad news, teasing, small talk, "
    "or a wish to hear her? No when the answer needs facts, numbers, steps, code, a list or a link."
)
# Calibrated on 2026-12-24 (20 synthetic lines): talk 0.83-0.93, questions about facts 0.09-0.17, also with the word "voice".
VOICE_MIN = 0.5
# The members wait for this answer.
_VOICE_SECONDS = 3.0
# A letter of a masked name (`_mark`), until the emails, links and handles are found: they go as a whole, as they do
# with the name in them.
_MASKED = "\x00"
_LETTER = f"A-Za-z{_MASKED}"
_EMAIL_RE = re.compile(rf"[{_LETTER}0-9._%+-]+@[{_LETTER}0-9.-]+")
_HANDLE_RE = re.compile(rf"@[{_LETTER}0-9_]+")
# ASCII edges, because Chinese text runs straight into a link with no space.
_URL_RE = re.compile(
    rf"(?:[{_LETTER}][{_LETTER}0-9+.-]*://\S+|(?<![{_LETTER}0-9.-])(?:[{_LETTER}0-9-]+\.)+[{_LETTER}]{{2,}}[!-~{_MASKED}]*)",
)


def _mask(text: str, protected: Iterable[tuple[int, int]], others: Iterable[tuple[int, int]] = ()) -> str:
    """Use at most two circles per name. Combine overlaps so that no part of a name stays.

    Muted and forgotten names keep `_MASKED` at ASCII letter or digit edges for the address patterns.
    """
    places: list[list[int]] = []
    for start, end, gone in sorted([(*span, 1) for span in protected] + [(*span, 0) for span in others]):
        if places and start < places[-1][1]:
            places[-1][1:] = max(places[-1][1], end), max(places[-1][2], gone)
        else:
            places.append([start, end, gone])
    out, done = "", 0
    for start, end, gone in places:
        edges = text[start:end] if end - start < 3 else text[start] + text[end - 1]
        out += text[done:start] + "".join(_MASKED if gone and c.isascii() and c.isalnum() else "◯" for c in edges)
        done = end
    return out + text[done:]


def scrub(text: str, muted_names: Any, forgotten: Iterable[str], names: Iterable[str] = (), limit: int | None = None) -> str:
    """Replace names, emails, links and handles before text leaves for Jev, and cut the text to `limit`.

    `forgotten` are the names of the members who used /forgetme (`Forgetme.names`, `shared`), and `names` more names.
    `ask` does this for each text; a caller does it only before a cut of its own.
    """
    # Each name is found in the text as she or a member wrote it: after a mask, a name next to it can look different.
    # Keep ASCII edges inside addresses until the patterns below remove the whole address.
    protected = [*name_spans(text, forgotten), *muted_spans(text, muted_names)]
    text = _mask(text, protected, name_spans(text, names))
    text = _HANDLE_RE.sub("@someone", _URL_RE.sub("[link]", _EMAIL_RE.sub("[email]", text)))
    text = text.replace(_MASKED, "◯").strip()[:limit]
    # A name that was a part of a longer word is a word now if a mask or the cut took the rest of that word. And the text
    # can come with a cut in a name: a bubble ends at 200 characters, a stored message at 2000.
    return _mask(text, name_spans(text, forgotten, cut=True)).replace(_MASKED, "◯")


_SHARED_CLIENT: httpx.AsyncClient | None = None
_SHARED_LOOP: asyncio.AbstractEventLoop | None = None


def get_jev_client() -> httpx.AsyncClient:
    """The long-lived Jev client. A new event loop needs a new client, and only tests change the loop."""
    global _SHARED_CLIENT, _SHARED_LOOP
    current_loop = asyncio.get_running_loop()
    if _SHARED_CLIENT is None or _SHARED_CLIENT.is_closed or _SHARED_LOOP is not current_loop:
        _SHARED_CLIENT = httpx.AsyncClient(limits=httpx.Limits(max_connections=4))
        _SHARED_LOOP = current_loop
    return _SHARED_CLIENT


async def close_jev_client() -> None:
    """Close shared Jev client at shutdown."""
    global _SHARED_CLIENT, _SHARED_LOOP
    if _SHARED_CLIENT is not None and not _SHARED_CLIENT.is_closed:
        await _SHARED_CLIENT.aclose()
    _SHARED_CLIENT = None
    _SHARED_LOOP = None


async def ask(texts: Iterable[tuple[str, str]], questions: dict[str, Any], settings: Any, store: Any, what: str, *,
              each: int | None = None, chars: int | None = None, names: Iterable[str] = (),
              exact: bool = False) -> dict[str, Any] | None:
    """One query to Jev. The answers object, or None without a key or if the call fails.

    `exact`: no call when the scrub would change a text. Then Jev would judge other words than the caller has: a link
    takes the Chinese words right after it too.

    `texts` has a label (fixed text) and a text for each part of the state. Each text is scrubbed here, with the
    names of the members who used /forgetme from `store` and with `names`, and then cut to `each`. The state is
    cut to `chars`. If the store cannot give the names, or a member uses /forgetme while it reads them, nothing leaves.
    """
    if not getattr(settings, "jev_api_key", ""):
        return None
    changes = store.forgetme.changes
    try:
        forgotten = await store.run(store.forgetme.names, shared=True)
    except (sqlite3.Error, RuntimeError) as exc:
        # RuntimeError: a store that is closing.
        log.warning("Jev not asked for=%s reason=names_not_read error=%s", what.replace(" ", "_"), type(exc).__name__)
        return None
    if store.forgetme.changes != changes:
        # The caller chose its texts before this wait. The names are masked, but a text can be about the member.
        log.info("Jev not asked for=%s reason=forgetme_during_the_read", what.replace(" ", "_"))
        return None
    muted = getattr(settings, "muted_names", ()) or ()
    state = ""
    for index, (label, text) in enumerate(texts):
        state += ("\n" if index else "") + label
        room = [limit for limit in (each, None if chars is None else max(0, chars - len(state))) if limit is not None]
        clean = scrub(text, muted, forgotten, names, min(room, default=None))
        if exact and clean != text.strip():
            log.info("Jev not asked for=%s reason=text_would_change", what.replace(" ", "_"))
            return None
        state += clean
    return await _post(state[:chars], questions, settings, what)


async def _post(state: str, questions: dict[str, Any], settings: Any, what: str) -> dict[str, Any] | None:
    """The request of `ask`."""
    timeout = settings.closure_timeout
    body = {"model": "jev-latest", "state": state, "questions": questions}
    http = get_jev_client()
    try:
        response = await asyncio.wait_for(
            http.post(
                settings.jev_base_url,
                json=body,
                headers={"Authorization": f"Bearer {settings.jev_api_key}"},
                timeout=timeout,
            ),
            timeout=timeout,
        )
        # One client serves all chats, so no cookie may carry over.
        http.cookies.clear()
        response.raise_for_status()
        data = response.json()
        answers = data.get("answers") if isinstance(data, dict) else None
        if not isinstance(answers, dict):
            raise TypeError("no answers object")
        return answers
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if not log_refused_key(log, "Jev", status, "no_notes_and_no_first_message_in_groups"):
            log.warning("Jev call failed for=%s status=%d", what.replace(" ", "_"), status)
        return None
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError, OverflowError) as exc:
        log.warning("Jev call failed for=%s error=%s", what.replace(" ", "_"), type(exc).__name__)
        return None


def parse_score(value: Any) -> float:
    """A model score must be a finite number from 0 to 1. Any other value is a failed call."""
    score = float(value)
    if isinstance(value, bool) or not math.isfinite(score) or not 0 <= score <= 1:
        raise ValueError("score out of range")
    return score


async def jev_score(texts: list[tuple[str, str]], instructions: str, settings: Any, store: Any, *,
                    each: int | None = None, names: Iterable[str] = ()) -> float | None:
    """One 0 to 1 score from Jev for `texts` (as in `ask`). None without a key, or if the call fails."""
    questions = {
        "q": {
            "type": "noul",
            "instructions": with_output_language(instructions, "en", "the answer", follow_chat=False),
        }
    }
    answers = await ask(texts, questions, settings, store, "Jev score", each=each, chars=RAW_CHARS, names=names)
    if answers is None:
        return None
    try:
        return parse_score(answers["q"]["noul"])
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        log.warning("Jev score not parsed error=%s", type(exc).__name__)
        return None


def may_send(settings: Any, chat_id: int, owner_private: bool) -> bool:
    """May the text of this chat go to Jev? A group: yes. A private chat: only an owner's private chat, and
    only when the caller asks with `owner_private` (the follow-up; the repeat check). Any other
    private chat never goes to Jev (README)."""
    if not getattr(settings, "jev_api_key", ""):
        return False
    if is_group_chat(chat_id):
        return True
    return owner_private and chat_id in set(getattr(settings, "owner_ids", ()) or ())


async def looks_like_a_plan(raw: str, settings: Any, chat_id: int, max_segments: int, *, store: Any,
                            owner_private: bool = False) -> bool:
    """A second check on a group draft, and on the owner's follow-up draft (`owner_private`). If Jev is
    away, the local word filter stands alone."""
    if not may_send(settings, chat_id, owner_private):
        return False
    draft = " ".join(parse_reply(raw, max_segments=max_segments, sticker_enabled=False)[0])
    if not draft:
        return False
    score = await jev_score([("", draft)], _PLAN_QUESTION, settings, store)
    return score is not None and score >= _PLAN_MIN


async def held_scores(text: str, settings: Any, chat_id: int, *, store: Any) -> tuple[float, float] | None:
    """Two scores for the words of an answer that the parse holds back: is it a plan, and does a part of it show her
    thoughts. The caller sends the words only when both are below HELD_MAX. Only a group can go to Jev. None without a
    key, for a text that Jev would not read as it is (a link, a masked name, too long), or if the call fails: the answer
    stays held back."""
    if not may_send(settings, chat_id, owner_private=False) or not text or len(text) > RAW_CHARS:
        return None
    questions = {
        key: {"type": "noul", "instructions": with_output_language(question, "en", "the answer", follow_chat=False)}
        for key, question in (("plan", _PLAN_QUESTION), ("part", _PART_QUESTION))
    }
    answers = await ask([("", text)], questions, settings, store, "held answer", exact=True)
    if answers is None:
        return None
    try:
        return parse_score(answers["plan"]["noul"]), parse_score(answers["part"]["noul"])
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        log.warning("Jev scores of a held answer not parsed error=%s", type(exc).__name__)
        return None


async def repeat_score(bubble: str, line: str, settings: Any, chat_id: int, *, store: Any) -> float | None:
    """How much a bubble of her reply is only her earlier `line` of this chat again, from 0 to 1. A score
    of REPEAT_MIN or more is a repeat. The caller asks only for a pair that `near_text.repeats_topic` found. A
    group and the owner's private chat can go to Jev (`may_send`). Without Jev, or if the call fails, the answer
    is None and the bubble is sent. The caller logs the score."""
    if not may_send(settings, chat_id, owner_private=True):
        return None
    texts = [("Earlier message: ", line), ("New message: ", bubble)]
    return await jev_score(texts, _REPEAT_QUESTION, settings, store, each=RAW_CHARS // 2)


async def same_note_topic(first: str, second: str, settings: Any, chat_id: int, names: Any = (), *,
                          store: Any) -> bool:
    """Are two notes of hers about one member on one topic, so that saying one makes the other stale? The
    caller asks only for a pair of one member that shares a topic word (`notes.topic_words`). A group and the
    owner's private chat can go to Jev (`may_send`). The names of the members of the chat (`names`) and the
    muted names are masked. Without Jev, or if the call fails, the answer is False and both notes stay."""
    if settings is None or not may_send(settings, chat_id, owner_private=True):
        return False
    texts = [("First note: ", first), ("Second note: ", second)]
    score = await jev_score(texts, _SAME_NOTE_QUESTION, settings, store, each=RAW_CHARS // 2,
                            names=[whole_name(name) for name in names])
    return score is not None and score >= _SAME_NOTE_MIN


async def voice_score(texts: Iterable[str], settings: Any, chat_id: int, *, store: Any) -> float | None:
    """How well a spoken answer of hers fits `texts`, the messages that she answers, from 0 to 1 (VOICE_MIN or more: it fits).
    Only a group can go to Jev. The caller leaves out the words of a /forgetme member. None without Jev, or if the call fails
    or is slow."""
    if not may_send(settings, chat_id, owner_private=False):
        return None
    lines = " / ".join(text for text in texts if isinstance(text, str) and text.strip())
    if not lines:
        return None
    try:
        return await asyncio.wait_for(jev_score([("Last lines: ", lines)], _VOICE_QUESTION, settings, store), _VOICE_SECONDS)
    except TimeoutError:
        log.warning("Jev call cut for=voice_score seconds=%.1f", _VOICE_SECONDS)
        return None


async def is_sensitive_note(text: str, settings: Any, chat_id: int, *, store: Any) -> bool:
    """She says a thought in front of the group. With a key, an unknown answer means sensitive."""
    if not is_group_chat(chat_id) or not getattr(settings, "jev_api_key", ""):
        return False
    score = await jev_score([("", text)], _SENSITIVE_QUESTION, settings, store)
    return score is None or score >= _SENSITIVE_MIN
