"""How Nami is treated changes how she feels about that person.

The reply model tags the latest message aimed at her with
``[[felt:warm|tease|rude|hurt]]`` when it was more than ordinary talk
(see ``reply_parse.parse_felt``). Each tag moves that member's affinity. Every
direct message already adds +1 (``handlers.core``), so hurt fades as the
member keeps talking to her kindly: she forgives, but slowly.

Members who used ``/forgetme`` are left out, the same as profile notes.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Iterable

from .events import log_event
from .i18n import normalize_locale
from .i18n import t as i18n_t
from .messages import is_anonymous_sender
from .names import mentions_muted
from .reply_parse import parse_felt, parse_quiet, quiet_minutes
from .trace import text as trace_text
from .trace import trace

log = logging.getLogger(__name__)

# Teasing is banter, not an offence: it doesn't move anything. A real
# insult costs about a week of ordinary chat to win back; being hurt costs
# more. Warmth helps, but less than hurt harms, so it can't be farmed.
FELT_AFFINITY: dict[str, int] = {"warm": 2, "tease": 0, "rude": -6, "hurt": -12}

STRONG_FEELINGS = frozenset({"hurt", "rude", "warm"})
MOOD_TINT_WINDOW_SECONDS = 1800.0  # 30 minutes


def apply_felt(store, chat_id: int, user_id: int, felt: str | None) -> int | None:
    """Move one member's affinity by how their message landed.

    Returns the new affinity, or None when nothing changed.
    """
    if not felt or felt not in FELT_AFFINITY or not user_id:
        return None
    if store.forgetme.opted_out(user_id):
        return None
    delta = FELT_AFFINITY[felt]
    value = None
    if delta != 0:
        value = store.profiles.bump_affinity(chat_id, user_id, delta)
        store.profiles.record_felt(chat_id, user_id, felt, delta, value)
    try:
        store.felt_events.add(chat_id, user_id, felt, delta)
    except sqlite3.Error as exc:
        log.error("Felt event not saved chat=%s user=%s: %s", chat_id, user_id, exc)

    if delta != 0:
        log_event(
            log,
            "Feeling chat=%s user=%s felt=%s delta=%+d affinity=%s",
            chat_id,
            user_id,
            felt,
            delta,
            value,
        )
    return value


def get_mood_tint_prompt(
    state,
    *,
    store=None,
    now: float | None = None,
    locale: str | None = None,
    muted_names: Iterable[str] = (),
) -> str:
    """Return decaying one-line mood tint prompt if within the 30-minute window."""
    if state is None or not getattr(state, "last_felt", None):
        return ""
    felt, ts, uid, name = state.last_felt
    # Privacy check: If member opted out via /forgetme, immediately clear cached feeling
    if store is not None and uid and store.forgetme.opted_out(uid):
        state.last_felt = None
        return ""
    # Muted names check: Never resurface muted people in the prompt
    if muted_names and mentions_muted(name, muted_names):
        return ""
    current_ts = now if now is not None else time.time()
    if current_ts - ts >= MOOD_TINT_WINDOW_SECONDS:
        state.last_felt = None
        return ""
    loc = normalize_locale(locale)
    return i18n_t(f"mood_tint_{felt}", locale=loc, name=name)


def feel_reply(store, message, raw: str, *, direct: bool, batched: bool, state=None) -> int | None:
    """Apply the reply's felt tag to the member who wrote ``message``.

    Only a direct reply with one author has a member to feel about: a single message,
    or a numbered batch whose lines are all from that member (the caller gives
    ``batched=False`` for it when each line is also to her). With ``batched`` True
    the tag could belong to another member, or to a line that was not to her.
    Strong feelings (hurt, rude, warm) set ChatState.last_felt for decaying mood tint.

    A tag that is not applied (not direct, an anonymous sender, more than one member or a
    line not to her) gives the INFO line ``Feeling not applied``, with the chat ID and no user ID.
    """
    felt = parse_felt(raw)
    if felt is None:
        return None
    user = getattr(message, "from_user", None)
    reason = ""
    if not direct:
        reason = "not_direct"
    elif user is None or is_anonymous_sender(message):
        reason = "anonymous"
    elif batched:
        reason = "many_members"
    if reason:
        # The model gave a feeling and it changes nothing: a line tells it (AGENTS.md, "Logs").
        log_event(log, "Feeling not applied chat=%s felt=%s reason=%s", message.chat.id, felt, reason)
        return None
    if state is not None and felt in STRONG_FEELINGS and not store.forgetme.opted_out(user.id):
        name = (user.first_name or "") + (" " + user.last_name if user.last_name else "")
        name = name.strip() or (user.username or str(user.id))
        state.last_felt = (felt, time.time(), user.id, name)
    return apply_felt(store, message.chat.id, user.id, felt)


def quiet_choice(message, raw: str, *, direct: bool, batched: bool, owner_ids=frozenset()) -> tuple[int, int, str] | None:
    """Read her ``[[quiet:N]]`` choice toward the member who wrote ``message``.

    It is her choice in the answer; no rule forces it. The same member rule as ``feel_reply``: a
    direct message with one author that is not anonymous. A member of ``owner_ids`` is never made
    quiet. A value that is not a whole number from 10 to 240 is ignored, with a ``reply`` trace.

    Returns (user ID, minutes, felt) or None. Nothing starts here: the caller starts it with
    ``start_quiet`` when the answer was delivered.
    """
    value = parse_quiet(raw)
    if value is None:
        return None
    chat_id = message.chat.id
    user = getattr(message, "from_user", None)
    minutes = quiet_minutes(value)
    reason = ""
    if minutes is None:
        reason = "bad_value"
    elif not direct:
        reason = "not_direct"
    elif user is None or is_anonymous_sender(message) or not getattr(user, "id", 0):
        reason = "anonymous"
    elif batched:
        reason = "many_members"
    elif user.id in owner_ids:
        reason = "owner"
    if reason:
        trace("reply", "Quiet tag ignored", chat=chat_id, reason=reason, value=trace_text(value))
        return None
    return int(user.id), int(minutes), parse_felt(raw) or "none"


def start_quiet(state, chat_id: int, user_id: int, minutes: int, felt: str, *, now: float | None = None) -> float:
    """Start her quiet time toward ``user_id``: ``ChatState.quiet_until``, by user ID only, in memory, no name.

    Times that ended are removed first, each with the INFO line ``Quiet ended`` (reason ``time``).
    A start gives the INFO line ``Quiet started``. Returns the end time, or 0 when ``state`` has no
    ``quiet_until``.
    """
    quiet = getattr(state, "quiet_until", None)
    if quiet is None or not user_id:
        return 0.0
    current = now if now is not None else time.time()
    for ended in [uid for uid, until in quiet.items() if current >= until]:
        quiet.pop(ended, None)
        log_event(log, "Quiet ended chat=%s user=%s reason=time", chat_id, ended)
    until = max(quiet.get(user_id, 0.0), current + minutes * 60.0)
    quiet[user_id] = until
    log_event(log, "Quiet started chat=%s user=%s minutes=%s felt=%s", chat_id, user_id, minutes, felt)
    return until


def quiet_left(state, chat_id: int, user_id: int, *, owner_ids=frozenset(), now: float | None = None) -> float:
    """Seconds of her quiet time toward ``user_id`` that are left, or 0.

    A member of ``owner_ids`` always gets 0. A time that ended is removed, with the INFO line
    ``Quiet ended`` (reason ``time``).
    """
    quiet = getattr(state, "quiet_until", None)
    if not quiet or not user_id or user_id in owner_ids:
        return 0.0
    until = quiet.get(user_id, 0.0)
    if not until:
        return 0.0
    current = now if now is not None else time.time()
    if current >= until:
        quiet.pop(user_id, None)
        log_event(log, "Quiet ended chat=%s user=%s reason=time", chat_id, user_id)
        return 0.0
    return until - current


def end_quiet(state, chat_id: int, user_id: int, *, reason: str) -> bool:
    """End her quiet time toward ``user_id`` early (she answered that member herself). True when it ended."""
    quiet = getattr(state, "quiet_until", None)
    if not quiet or not user_id or quiet.pop(user_id, None) is None:
        return False
    log_event(log, "Quiet ended chat=%s user=%s reason=%s", chat_id, user_id, reason)
    return True
