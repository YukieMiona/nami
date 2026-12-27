
"""Has this exchange reached a natural end?

Jev (TypeSafe, through `jev.py`) reads the last lines after she speaks and gives a hint. She keeps
the decision: the hint only tells her that she can stop. Without a key, or if the
call fails, local rules give the hint. Nothing here sends a message.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass, replace
from typing import Any

from . import jev
from .access import is_group_chat
from .db.messages import before_description, statement_kind
from .prompt_files import with_output_language

log = logging.getLogger("tgbot")

CONTINUE = "continue"
LINGER = "linger"
CLOSE = "close"
_LINES = 8
_LINE_CHARS = 200
# Low, so that an unsure case counts as an open question.
_OPEN_QUESTION_MIN = 0.4
_INSTRUCTIONS = (
    "Look only at the end of this group chat. Her is the bot character. "
    "Decide what state the exchange between Her and the others is in."
)
_CRITERIA = {
    CONTINUE: "Someone asked Her something, wants a reply, or the topic is still open for Her.",
    LINGER: "The other person seems mid-thought or may add more soon. Her should wait without replying.",
    CLOSE: "The exchange reached a natural end. One more line from Her would feel forced.",
}
_JOIN_QUESTION = (
    "This is the end of a group chat. Her is a friendly member who was not called. Would a real friend "
    "naturally add something right now, because the last lines are open to anyone, touch something she can "
    "react to, or invite the group? Answer low for a private exchange between two others, a closed topic, "
    "or nothing to add."
)
# Calibrated on 2026-11-01: join 0.50-0.77, skip 0.17-0.28 on synthetic chat (plans and sensitive notes: jev.py).
# Real chat scored 0.52-0.70 on 2026-11-02, so 0.45 refused nothing.
JOIN_MIN = 0.6
# PROACTIVE_JEV_GATE: asked before the model call of her own message in a quiet group.
# "2 hours" is the default of PROACTIVE_IDLE_SECONDS; the threshold below was measured with this text.
_GATE_QUESTION = (
    "This is the end of a group chat. The group has been quiet for at least 2 hours since these lines. "
    "Her is a friendly member who was not called. Would one new line from Her now fit naturally: the last lines "
    "leave a topic open to anyone, share news or a mood that friends react to, or invite the group? Answer low for "
    "a private exchange between two others, a goodbye, a closed or settled topic, a quarrel, sad private news, "
    "short acknowledgements, or when Her spoke last and nobody answered."
)
# Measured on 2026-11-22, 30 synthetic group endings, 2 runs: "speak" cases 0.48-0.91,
# "quiet" cases 0.15-0.60. At 0.4 no "speak" case is below, and 22 of 30 "quiet" cases are.
PROACTIVE_GATE_MIN = 0.4
_OPEN_QUESTION = "Is there a question or request aimed at Her that Her has not answered?"
_GOODBYE_RE = re.compile(
    r"(?:^|[\s，,。!！~～]|我|那|先)(?:晚安|拜拜|再见|再見|下了|睡了|去睡了|good ?night|good ?bye|bye|おやすみ(?:なさい)?)"
    r"了?[^\w]*[哦啦呀啊]?[^\w]*$",
    re.IGNORECASE,
)
_WITHHELD = "[message withheld]"
# The label of a line of `lines_for_hint`. A line without one matches too, and is only text.
_LABEL_RE = re.compile(r"(?:(?:Her|Member\d+):\s*)?")


@dataclass(frozen=True)
class ClosureHint:
    label: str
    confidence: float
    open_question: bool



def lines_for_hint(
    store: Any, chat_id: int, bot_id: int, limit: int = _LINES, muted_names: Any = ()
) -> list[str]:
    """The last lines, with names replaced and the lines of, about or to an opted-out member withheld.

    Member text is sent as written, apart from @handles and links.
    """
    letters: dict[int, str] = {}
    lines: list[str] = []
    boundary = store.messages.context_reset_boundary(chat_id)
    rows = [r for r in store.messages.recent(chat_id, limit) if not boundary.hides(r)]
    # The lines of, about or to a /forgetme member (Store.forgetme.drop_lines): jev.scrub
    # masks only the name, and the rest of the line tells about the member.
    kept = {id(r) for r in store.forgetme.drop_lines(rows, read="closure_hint", chat_id=chat_id)}
    # drop_lines keeps a line with a name that an active member has too.
    forgotten = store.forgetme.names(shared=True)
    for row in rows:
        user_id = int(row.get("user_id") or 0)
        # One line per message, so a message cannot forge another speaker.
        # Saved text can end with a description of a photo, which is not chat text.
        full = before_description(row.get("text"), row.get("kind"))
        # The whole text (the store keeps 2000 characters): a cut before jev.scrub can take
        # the scheme off a long link or a part off a name, and the rest of it then goes to Jev.
        raw = " ".join(full.split())
        if not raw:
            continue
        who = "Her" if user_id == bot_id else letters.setdefault(user_id, f"Member{len(letters) + 1}")
        text = jev.scrub(raw, muted_names, forgotten)[-_LINE_CHARS:]
        # She can repeat what a member said, so her own words stay out as well. A forwarded goodbye is not from its sender:
        # `local_hint` reads the scrubbed text, so the test is on that text too.
        goodbye = _GOODBYE_RE.search(raw) or _GOODBYE_RE.search(text)
        if user_id == bot_id or id(row) not in kept or (goodbye and not statement_kind(row.get("kind"))):
            # The words stay out, but an open question still must stop a false close.
            lines.append(f"{who}: {_WITHHELD}{'?' if _has_question(full) else ''}")
            continue
        # Replacing or cutting text can remove the question mark.
        lines.append(f"{who}: {text}{' ?' if _has_question(full) and not _has_question(text) else ''}")
    return lines



def _has_question(text: str) -> bool:
    return "?" in text or "？" in text


def local_hint(lines: list[str]) -> ClosureHint:
    """Fallback: only a goodbye counts as an end, so an unsure case never closes."""
    since_her: list[str] = []
    for line in reversed(lines):
        if line.startswith("Her:"):
            break
        since_her.append(line)
    if any(_has_question(line) for line in since_her):
        return ClosureHint(CONTINUE, 1.0, True)
    if lines and lines[-1].startswith("Her:") and _has_question(lines[-1]):
        return ClosureHint(CONTINUE, 1.0, False)
    last_member = next((line for line in reversed(lines) if not line.startswith("Her:")), "")
    if _GOODBYE_RE.search(last_member.partition(": ")[2]):
        return ClosureHint(CLOSE, 0.7, False)
    return ClosureHint(CONTINUE, 0.0, False)


def _by_speaker(lines: list[str]) -> list[tuple[str, str]]:
    """Each line of `lines_for_hint` as its label and its text, for `jev.ask`."""
    return [(line[:label.end()], line[label.end():]) for line in lines if (label := _LABEL_RE.match(line))]


async def jev_hint(lines: list[str], settings: Any, store: Any) -> ClosureHint | None:
    """Ask Jev. None if the call or its answer fails."""
    questions = {
        "closure": {
            "type": "choice",
            "instructions": with_output_language(_INSTRUCTIONS, "en", "the choice label", follow_chat=False),
            "criteria": _CRITERIA,
        },
        "open_question": {
            "type": "noul",
            "instructions": with_output_language(_OPEN_QUESTION, "en", "the answer", follow_chat=False),
        },
    }
    answers = await jev.ask(_by_speaker(lines), questions, settings, store, "Closure hint")
    if answers is None:
        return None
    try:
        choice = answers["closure"]
        label = str(choice["choice"])
        if label not in _CRITERIA:
            return None
        return ClosureHint(
            label,
            jev.parse_score(choice["confidence"]),
            jev.parse_score(answers["open_question"]["noul"]) >= _OPEN_QUESTION_MIN,
        )
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        log.warning("Closure hint not parsed error=%s", type(exc).__name__)
        return None


async def join_score(store: Any, settings: Any, chat_id: int, bot_id: int) -> float | None:
    """How open the last lines are to her. The lines are the ones a closure check reads."""
    return await _lines_score(store, settings, chat_id, bot_id, _JOIN_QUESTION, "Join")


async def proactive_gate_score(store: Any, settings: Any, chat_id: int, bot_id: int) -> float | None:
    """How well one new line from her fits the end of a quiet group.

    None for a private chat (its text does not go to Jev), without a key, or if the call fails.
    """
    if not is_group_chat(chat_id) or not getattr(settings, "jev_api_key", ""):
        return None
    return await _lines_score(store, settings, chat_id, bot_id, _GATE_QUESTION, "Proactive gate")


async def _lines_score(store: Any, settings: Any, chat_id: int, bot_id: int, question: str, what: str) -> float | None:
    """One Jev score on the lines of lines_for_hint (names, links and handles masked)."""
    try:
        lines = lines_for_hint(store, chat_id, bot_id, muted_names=settings.muted_names)
    except (sqlite3.Error, OSError) as exc:
        log.info("%s read unavailable chat=%s error=%s", what, chat_id, type(exc).__name__)
        return None
    # Whole lines, newest kept, so no line starts without its speaker.
    kept: list[str] = []
    for line in reversed(lines):
        if sum(map(len, kept)) + len(kept) + len(line) > jev.RAW_CHARS:
            break
        kept.insert(0, line)
    return await jev.jev_score(_by_speaker(kept), question, settings, store) if kept else None


async def assess(store: Any, settings: Any, chat_id: int, bot_id: int, *,
                 owner_private: bool = False) -> ClosureHint | None:
    """The hint for this chat now, or None if there is nothing to read. Jev reads a group, and the owner's
    private chat with `owner_private` (`jev.may_send`); other chats get the local rules."""
    try:
        lines = lines_for_hint(store, chat_id, bot_id, muted_names=settings.muted_names)
    except (sqlite3.Error, OSError) as exc:
        log.info("Closure read unavailable chat=%s: %s", chat_id, exc)
        return None
    if not lines:
        return None
    hint = None
    if jev.may_send(settings, chat_id, owner_private):
        hint = await jev_hint(lines, settings, store)
    local = local_hint(lines)
    if hint is None:
        return local
    # A model can miss a question that is plain to see.
    return replace(hint, open_question=True) if local.open_question else hint


def should_offer_stop(hint: ClosureHint | None, min_confidence: float) -> bool:
    """A hard rule, not a hint: she is never told to stop on an open question."""
    return (
        hint is not None
        and hint.label == CLOSE
        and hint.confidence >= min_confidence
        and not hint.open_question
    )
