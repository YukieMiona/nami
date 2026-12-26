"""Group chat admission whitelist and access control middleware.

Filters incoming messages and events before reaching application handlers,
preserving computational resources and model quota by rejecting unauthorized groups.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

from .trace import text as trace_text
from .trace import trace

try:  # Local development environment may omit aiogram dependency
    from aiogram import BaseMiddleware
    from aiogram.types import TelegramObject
except ImportError:  # pragma: no cover - reached only when aiogram is absent
    BaseMiddleware = object  # type: ignore[assignment,misc]
    TelegramObject = object  # type: ignore[assignment,misc]

log = logging.getLogger("tgbot")

# Minimum cooldown between repeated rejection log messages for a given chat
DENY_LOG_COOLDOWN = 600.0

# Maximum size of rejection tracking table to bound memory consumption
DENY_LOG_MAX = 512

_last_denied: OrderedDict[int, float] = OrderedDict()


def _remember_denied(chat_id: int, now: float) -> None:
    """Record rejection timestamp and enforce table capacity boundaries."""
    _last_denied[chat_id] = now
    _last_denied.move_to_end(chat_id)
    while len(_last_denied) > DENY_LOG_MAX:
        _last_denied.popitem(last=False)


def chat_allowed(settings: Any, chat_id: int, is_private: bool) -> bool:
    """Determine whether incoming chat event is permitted by configuration policy.

    Private chats require sender ID in OWNER_IDS.
    Group chats require chat ID in ALLOWED_CHAT_IDS or allow_any_chat wildcard.
    """
    cid = int(chat_id)
    if is_private:
        return cid in getattr(settings, "owner_ids", frozenset())
    if getattr(settings, "allow_any_chat", False):
        return True
    return cid in getattr(settings, "allowed_chat_ids", frozenset())


def is_private_chat(chat_id: int) -> bool:
    """Whether `chat_id` is a private chat: Telegram gives a private chat the user ID (above 0), and a
    group or a channel an ID below 0."""
    return int(chat_id) > 0


def is_group_chat(chat_id: int) -> bool:
    """Whether `chat_id` is a group (or a channel): Telegram gives it an ID below 0. 0 is not a chat:
    neither a group nor a private chat."""
    return int(chat_id) < 0


def her_groups(settings: Any) -> set[int]:
    """The groups in the allow list (an ID that is not below 0 is left out). None with
    ALLOWED_CHAT_IDS=*."""
    return {int(c) for c in getattr(settings, "allowed_chat_ids", ()) or () if is_group_chat(c)}


def her_chats(settings: Any) -> set[int]:
    """The groups in the allow list and the owners' private chats. No group with ALLOWED_CHAT_IDS=*."""
    owners = {int(o) for o in getattr(settings, "owner_ids", ()) or () if is_private_chat(int(o))}
    return her_groups(settings) | owners


def _cooldown_ok(chat_id: int, now: float) -> bool:
    last = _last_denied.get(chat_id)
    if last is not None and now - last < DENY_LOG_COOLDOWN:
        return False
    _remember_denied(chat_id, now)
    return True


class AccessGuard(BaseMiddleware):
    """Router middleware discarding incoming events from unauthorized chats.

    It reads `ctx.settings` for each event: the list changes when a group becomes a supergroup (app/group_moves.py)."""

    def __init__(self, ctx: Any) -> None:
        super().__init__()
        self._ctx = ctx

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        chat = getattr(event, "chat", None)
        if chat is None:
            # Callback queries carry no chat of their own; judge them by the
            # chat of the message whose button was pressed.
            chat = getattr(getattr(event, "message", None), "chat", None)
        chat_id = int(getattr(chat, "id", 0) or 0)
        is_private = str(getattr(chat, "type", "") or "") == "private"
        if not is_private and not chat_allowed(self._ctx.settings, chat_id, False):
            pending = getattr(self._ctx, "pending_joins", {}).get(chat_id)
            if pending is not None:
                await asyncio.wait([pending])  # A cancelled waiter must not cancel another task's decision.
        if chat_allowed(self._ctx.settings, chat_id, is_private):
            return await handler(event, data)
        self._note_denied(chat_id, is_private, str(getattr(chat, "title", "") or ""))
        return None

    def _note_denied(self, chat_id: int, is_private: bool, title: str) -> None:
        if not _cooldown_ok(chat_id, time.monotonic()):
            return
        if is_private:
            log.warning(
                "Ignoring private chat %s: not in OWNER_IDS (add this id to OWNER_IDS to allow it)",
                chat_id,
            )
            return
        # The title is a name that members chose: the debug log only (AGENTS.md, "Logs").
        log.warning(
            "Ignoring group %s: no owner grant or ALLOWED_CHAT_IDS entry; an owner can remove the bot and add it again",
            chat_id,
        )
        trace("reply", "group not allowed", chat=chat_id, title=trace_text(title))
