"""She says a line in another of her chats (2026-11-11).

An owner asked her in the private chat to say a thing in the group, and she
could not: a reply went only to the chat of the message. With SELF_ACROSS_CHATS
she has the action `say_in_chat`. It sends one line to another of her chats
(`access.her_chats`: the groups in ALLOWED_CHAT_IDS and the owners'
private chats).

- Only an owner starts it. The handler gives the tool a sender only when the
  one member of the batch is an owner who spoke to her, the tool is offered only with a sender,
  and the tool checks the owner again.
- The model names the target by the title of the group, or `private` for the
  private chat with the owner who asked. The code finds the chat ID; a prompt
  has no chat IDs. A title that two groups share is refused.
- One line of at most SAY_CHARS characters, and SAY_GAP_SECONDS between two
  lines to the same chat. A line with a muted name is refused, and a line for
  a group passes the same check as a thought that she says there.
- A refusal is a `Refusal` whose text starts with NOT_SENT, so her text of that
  round is not sent as the reply (`tools.answer_with_tools`).
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .access import her_chats, is_group_chat
from .across_chats import quoted
from .i18n import her_names
from .jev import is_sensitive_note
from .names import mask_muted
from .refusal import Refusal
from .reply_parse import mend_directives, parse_reply

log = logging.getLogger(__name__)

SAY_CHARS = 400
SAY_GAP_SECONDS = 30
NOT_SENT = "Not sent"
PRIVATE = "private"

SAY_IN_CHAT = {
    "type": "function",
    "function": {
        "name": "say_in_chat",
        "description": (
            "Say one line in another of your chats, when the owner asks you to say or pass on a thing there. "
            "The line is your own words, written for the people in that chat. "
            "It is not sent to the chat you are in now."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "chat": {
                    "type": "string",
                    "description": (
                        "The name of the group, as shown for your other chats; "
                        f"or `{PRIVATE}` for your private chat with the owner."
                    ),
                },
                "text": {"type": "string", "description": f"The line to say, at most {SAY_CHARS} characters."},
            },
            "required": ["chat", "text"],
        },
    },
}

SaySender = Callable[[int, str], Awaitable[bool | Refusal]]
TARGET_BUSY = Refusal(f"{NOT_SENT}: a reply is in progress in that chat. Your line did not go out. Try again later.")

# A pending check or send reserves the chat without changing the last delivery time.
_LAST: dict[int, float] = {}
_PENDING: set[int] = set()


def _key(name: Any) -> str:
    return " ".join(str(name or "").replace('"', "").replace("'", "").split()).casefold()


def find_chat(store: Any, settings: Any, here: int, owner: int, name: Any) -> tuple[int, str]:
    """The chat that `name` means, and "" — or 0 and the reason. Never the chat she is in.
    The titles of her groups come from `store.group_titles`."""
    chats = her_chats(settings) - {here}
    wanted = _key(name)
    if not wanted:
        return 0, "give the name of the chat."
    if wanted == PRIVATE:
        if owner in chats:
            return owner, ""
        return 0, "you are in that private chat now." if owner == here else "there is no such private chat."
    titles = store.group_titles.known(chat for chat in chats if is_group_chat(chat))
    # As her other chats show a title: a muted name masked, and cut (across_chats._label).
    muted = getattr(settings, "muted_names", ()) or ()
    shown = {chat: _key(quoted(mask_muted(title, muted))) for chat, title in titles.items()}
    hits = [chat for chat, title in titles.items() if wanted in (_key(title), shown[chat])]
    if len(hits) == 1:
        return hits[0], ""
    if hits:
        return 0, "two of your groups have that name."
    known = ", ".join(sorted(f'"{title}"' for title in shown.values())) or "none"
    return 0, f"you are in no other chat with that name. Your other groups: {known}."


async def say_in_chat(ctx: Any, args: dict[str, Any], *, now: float | None = None) -> str | Refusal:
    """Run the action for a `tools.ToolContext`. Never raises; the result is plain text, or a `Refusal`."""
    settings = ctx.settings
    owner = int(ctx.user_id or 0)
    if ctx.say is None or not owner or owner not in set(getattr(settings, "owner_ids", ()) or ()):
        return Refusal(f"{NOT_SENT}: only the owner can ask you to speak in another chat.")
    target, reason = find_chat(ctx.store, settings, int(ctx.chat_id), owner, args.get("chat"))
    if not target:
        return Refusal(f"{NOT_SENT}: {reason}")
    raw = args.get("text")
    # As a reply: no reasoning, no marks for a quote, a sticker or a reaction. A name that the model copied from a line of a chat
    # of hers does not go out (her prompt can have lines of each one), and another label stays (`提醒：`).
    try:
        speakers = set().union(*map(ctx.store.messages.speaker_names, her_chats(settings) | {int(ctx.chat_id)}))
    except sqlite3.Error as exc:
        # Without the names, the name of a member can go to the other chat: nothing is sent.
        log.warning("Line for another chat not sent chat=%s error=%s", ctx.chat_id, type(exc).__name__)
        return Refusal(f"{NOT_SENT}: the message could not be sent to that chat right now.")
    segments = parse_reply(mend_directives(raw), sticker_enabled=False, names=her_names("", settings) | speakers)[0] if isinstance(raw, str) else []
    text = " ".join(" ".join(segments).split())
    if not text:
        return Refusal(f"{NOT_SENT}: the line is empty.")
    # The text as she gave it: the cleaning can cut a long text.
    if len(" ".join(raw.split())) > SAY_CHARS or len(text) > SAY_CHARS:
        return Refusal(f"{NOT_SENT}: the line is longer than {SAY_CHARS} characters. Make it shorter.")
    low = text.casefold()
    if any(str(name).casefold() in low for name in getattr(settings, "muted_names", ()) or () if name):
        return Refusal(f"{NOT_SENT}: the line has a name that you do not say.")
    stamp = time.monotonic() if now is None else now
    last = _LAST.get(target)
    if target in _PENDING or (last is not None and stamp - last < SAY_GAP_SECONDS):
        return Refusal(f"{NOT_SENT}: you said a line there a moment ago. Do not send it again.")
    _PENDING.add(target)

    async def send() -> bool | Refusal:
        # The shield covers both delivery and booking, even when the tool times out.
        try:
            result = await ctx.say(target, text)
            if result is True:
                _LAST[target] = time.monotonic() if now is None else now
            return result
        finally:
            _PENDING.remove(target)

    private = True
    try:
        private = await is_sensitive_note(text, settings, target, store=ctx.store)
    finally:
        if private:
            _PENDING.remove(target)
    if private:
        return Refusal(f"{NOT_SENT}: the line is too private for that chat.")
    result = await asyncio.shield(send())
    if isinstance(result, Refusal):
        return result
    if not result:
        return Refusal(f"{NOT_SENT}: the message could not be sent to that chat right now.")
    return "Sent. The people in that chat can read it now."
