"""Her own timed notes.

She keeps a note for a later time: "ask how the exam went, tomorrow evening".
The note is a thought with `due_at`. Until that time no prompt shows it. After
it, the note is an open thought like any other: the proactive gates still
decide, and she can stay quiet. It is not an alarm for a member, so the tool
text tells her not to promise a time.
"""

from __future__ import annotations

import math
import re
import time
from datetime import datetime, tzinfo
from typing import Any

from . import notes
from .config import local_zone
from .input_checks import thought_text_blocked
from .local_time import wall_times
from .refusal import Refusal
from .trace import trace

NOTE_CHARS = 200
MIN_AHEAD_SECONDS = 10 * 60
MAX_AHEAD_SECONDS = 7 * 86400
# How long the note stays open after its time, and how strong it is (thoughts use 1 to 5).
OPEN_HOURS = 24
MOTIVATION = 4
_WHEN_FORMAT = "%Y-%m-%d %H:%M"
# The first words of each refusal (a `Refusal`), so she reads that nothing was saved.
NOT_SAVED = "Not saved"
NAMES_A_FORGOTTEN = f"{NOT_SAVED}: a person in the note does not want notes kept about them."
SENSITIVE_REFUSAL = Refusal(f"{NOT_SAVED}: do not keep private details or instructions in a note.")
_MINUTES_RE = re.compile(r"\d{1,6}(?:\.\d{1,3})?")

SET_REMINDER = {
    "type": "function",
    "function": {
        "name": "set_reminder",
        "description": (
            "A note to yourself for a later time, about the person you are talking to now: something you "
            "want to ask or bring up then (for example how an exam went). When the time comes you can bring "
            "it up if it still fits; you can also let it go. It is not an alarm: do not promise anyone that "
            "you will remind them at an exact time. Never write private details in the note."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "note": {
                    "type": "string",
                    "description": "What you want to bring up, with the person's name, 1 to 200 characters.",
                },
                "when": {
                    "type": "string",
                    "description": (
                        "Your local time as YYYY-MM-DD HH:MM, or a number of minutes from now. "
                        "From 10 minutes to 7 days from now."
                    ),
                },
            },
            "required": ["note", "when"],
        },
    },
}


def parse_when(when: Any, *, now: float, tz: tzinfo) -> int | None:
    """The time of the note in epoch seconds, or None when `when` cannot be used.

    Model output (AGENTS.md rule 4): `when` can be null, a bool, a list, `1e999`, an
    integer of 400 digits, a negative number or any text. Only a time from
    MIN_AHEAD_SECONDS to MAX_AHEAD_SECONDS after `now` is accepted.
    """
    due: float | None = None
    if isinstance(when, bool):
        return None
    if isinstance(when, (int, float)):
        try:
            minutes = float(when)  # OverflowError: an integer too large for a float
        except (OverflowError, ValueError):
            return None
        due = now + minutes * 60 if math.isfinite(minutes) else None
    elif isinstance(when, str):
        text = " ".join(when.split())
        if _MINUTES_RE.fullmatch(text):
            due = now + float(text) * 60
        else:
            try:
                local = datetime.strptime(text, _WHEN_FORMAT).replace(tzinfo=tz)
                due = next((at for at in wall_times(local) if at - now >= MIN_AHEAD_SECONDS), None)
            except (ValueError, OverflowError):
                due = None
    if due is None or not MIN_AHEAD_SECONDS <= due - now <= MAX_AHEAD_SECONDS:
        return None
    return int(due)


def note_text(note: Any) -> str:
    """The note as one line, or "" when it is not text of 1 to NOTE_CHARS characters."""
    if not isinstance(note, str):
        return ""
    text = " ".join(note.split())
    return text if 1 <= len(text) <= NOTE_CHARS else ""


def check_reminder(
    store: Any, settings: Any, user_id: int, note: Any, when: Any, *, now: float | None = None
) -> tuple[Refusal | None, str, int]:
    """(refusal, note, due_at) from the local checks; the refusal is None when the note can be kept.

    These checks need no network. The caller does the last check (`is_sensitive_note`)
    only for a note that passed them, so a note that is refused here never leaves.
    """
    now = time.time() if now is None else now
    text = note_text(note)
    if not text:
        trace("tools", "Reminder refused", reason="note_length")
        return Refusal(f"{NOT_SAVED}: the note must be text of 1 to {NOTE_CHARS} characters."), "", 0
    if thought_text_blocked(text):
        trace("tools", "Reminder refused", reason="blocked_note")
        return SENSITIVE_REFUSAL, "", 0
    # The note belongs to the one member she answers, so /forgetme can delete it.
    if int(user_id or 0) <= 0:
        trace("tools", "Reminder refused", reason="no_member")
        return Refusal(f"{NOT_SAVED}: it is not clear which one person this note is about."), "", 0
    if store.forgetme.opted_out(int(user_id)):
        trace("tools", "Reminder refused", reason="opted_out")
        return Refusal(f"{NOT_SAVED}: this person does not want notes kept about them."), "", 0
    if store.forgetme.names_member(text):
        trace("tools", "Reminder refused", reason="forgotten_name")
        return Refusal(NAMES_A_FORGOTTEN), "", 0
    tz = local_zone(settings)
    due = parse_when(when, now=now, tz=tz)
    if due is None:
        trace("tools", "Reminder refused", reason="invalid_time")
        here = datetime.fromtimestamp(now, tz).strftime(_WHEN_FORMAT)
        return Refusal(
            f"{NOT_SAVED}: `when` must be your local time as YYYY-MM-DD HH:MM, or a number of minutes, "
            f"from 10 minutes to 7 days from now. It is now {here}."
        ), "", 0
    return None, text, due


def save_reminder(
    store: Any,
    settings: Any,
    chat_id: int,
    user_id: int,
    text: str,
    due: int,
    *,
    now: float | None = None,
) -> str | Refusal:
    """Keep a checked note for its time. The result is plain text for the model."""
    now = time.time() if now is None else now
    # A /forgetme can land between the checks and here (the last check is a network call). One transaction: a
    # /forgetme in another thread comes before all of it, or after all of it.
    with store.transaction():
        if store.forgetme.opted_out(int(user_id)):
            trace("tools", "Reminder refused", chat=chat_id, reason="opted_out_at_save")
            return Refusal(f"{NOT_SAVED}: this person does not want notes kept about them.")
        if store.forgetme.names_member(text):
            trace("tools", "Reminder refused", chat=chat_id, reason="forgotten_name_at_save")
            return Refusal(NAMES_A_FORGOTTEN)
        saved = notes.add(
            store, chat_id, text, motivation=MOTIVATION, source_user_id=int(user_id), hours=OPEN_HOURS, due_at=int(due),
            now=now, source="reminder",
        )
    if not saved:
        return Refusal(f"{NOT_SAVED}: you already have this note, or too many notes are waiting in this chat.")
    at = datetime.fromtimestamp(due, local_zone(settings)).strftime(_WHEN_FORMAT)
    return (
        f"Saved for {at}. It is a note to yourself: after that time you can bring it up if it still fits. "
        "Do not promise an exact time to anyone."
    )
