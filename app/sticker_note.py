"""What a member tells her about a sticker: the tool `remember_sticker`.

A picture alone does not always tell who is in a sticker, and the keywords of the vision model can be wrong. When someone
tells her, she keeps it for that sticker (`store.stickers.set_note`), and reads it in each later line with the sticker and
when she chooses one to send. What an owner says holds in each chat. What another member says holds in that chat only: it
can be about that chat, and another chat did not hear it. `/forgetme` hides and deletes the notes of a member,
and takes them out of the stored lines (`Stickers.take_out_of_lines`).

The reply path tells which sticker the talk is about (`talking_about`). With none, or with TOOLS_ENABLED off, the tool is
not offered: a reply with no tool then stays one model call.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, NamedTuple

from .db.stickers import STICKER_ALL_CHATS
from .events import log_event
from .media import sticker_line
from .refusal import Refusal
from .trace import text as trace_text
from .trace import trace
from .web_text import one_line

if TYPE_CHECKING:
    from .tools import ToolContext

log = logging.getLogger(__name__)

NOTE_CHARS = 80
NOT_KEPT = "Not kept"
# The marks of a sticker line, of a directive and of a bubble. A note stands inside a sticker line.
_MARKS_RE = re.compile(r"[\[\]|｜·`]+")

REMEMBER_STICKER = {
    "type": "function",
    "function": {
        "name": "remember_sticker",
        "description": (
            "Keep what the sticker that you talk about now shows, after someone told you: who is in it, what they do, or "
            "that you saw it wrong. You then know it each time you see this sticker. Only what someone told you, never your own guess."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                # Not kept: with no place for it, half of the descriptions ended with "not a cookie", and the search for a
                # sticker reads the words.
                "wrong": {"type": "string", "description": "What you had wrong about it, or empty."},
                "shows": {
                    "type": "string",
                    "description": (
                        f"The whole new description in the language of the chat, at most {NOTE_CHARS} characters: who, and what "
                        "they do. Only what it shows, with nothing from `wrong`, and no private details of a person."
                    ),
                },
            },
            "required": ["shows"],
        },
    },
}


class StickerNow(NamedTuple):
    """The sticker that the talk is about, and the message that has it."""

    sticker: Any
    message_id: int


_NOW: ContextVar[StickerNow | None] = ContextVar("sticker_now", default=None)


@contextmanager
def talking_about(sticker: StickerNow | None):
    """The replies of this block, and of the tasks that start in it, can keep a note about `sticker`."""
    token = _NOW.set(sticker)
    try:
        yield
    finally:
        _NOW.reset(token)


def can_remember(ctx: ToolContext) -> bool:
    return bool(getattr(ctx.settings, "tools_enabled", False)) and _NOW.get() is not None


def _keep(ctx: ToolContext, now: StickerNow, text: str) -> str | Refusal:
    """The part on the store."""
    stickers, uid = ctx.store.stickers, str(now.sticker.file_unique_id)
    owner = ctx.user_id in ctx.settings.owner_ids
    # One transaction: a /forgetme in another thread comes before all of it, or after all of it.
    with ctx.store.transaction():
        if ctx.store.forgetme.opted_out(ctx.user_id):
            return Refusal(f"{NOT_KEPT}: this member asked you to keep no notes.")
        if not owner and (known := stickers.notes(STICKER_ALL_CHATS).get(uid)):
            return Refusal(f"{NOT_KEPT}: you know this sticker already: {known}.")
        stickers.set_note(uid, text, user_id=ctx.user_id, chat_id=STICKER_ALL_CHATS if owner else ctx.chat_id)
        # The line of this sticker in the history has the old keywords, and she reads it again with the next message.
        ctx.store.messages.update_by_message_id(ctx.chat_id, now.message_id, sticker_line(now.sticker, text))
    log_event(log, "Sticker note kept chat=%s scope=%s chars=%d", ctx.chat_id, "all" if owner else "chat", len(text))
    trace("sticker", "note kept", chat=ctx.chat_id, unique_id=uid, text=trace_text(text))
    return f"Kept. You know now that this sticker shows: {text}."


async def remember_sticker(ctx: ToolContext, args: dict[str, Any]) -> str | Refusal:
    """The `run` of the tool. `args` is model output. Never raises."""
    now = _NOW.get()
    if now is None or ctx.store is None:
        return Refusal(f"{NOT_KEPT}: there is no sticker in this talk.")
    raw = args.get("shows")
    text = one_line(_MARKS_RE.sub(" ", raw), 1000) if isinstance(raw, str) else ""
    if not text:
        return Refusal(f"{NOT_KEPT}: write in `shows` what the picture shows.")
    if len(text) > NOTE_CHARS:
        return Refusal(f"{NOT_KEPT}: `shows` is longer than {NOTE_CHARS} characters.")
    if any(str(name).casefold() in text.casefold() for name in getattr(ctx.settings, "muted_names", ()) or () if name):
        return Refusal(f"{NOT_KEPT}: it has a name that you do not say.")
    if not ctx.user_id:
        # /forgetme could not find the note.
        return Refusal(f"{NOT_KEPT}: it is not clear which member told you.")
    try:
        runner = getattr(ctx.store, "run", None)
        return _keep(ctx, now, text) if runner is None else await runner(_keep, ctx, now, text)
    except (sqlite3.Error, RuntimeError) as exc:
        # RuntimeError from a store that is closing.
        log.warning("Sticker note not kept error=%s", type(exc).__name__)
        return Refusal(f"{NOT_KEPT}: it could not be saved right now.")
