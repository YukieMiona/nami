"""A group that becomes a supergroup gets a new chat ID: she goes on in the new chat.

Telegram turns a basic group into a supergroup when an admin changes some settings (a public link, the
history for new members). It tells the change with a service message in each of the two chats:
`migrate_to_chat_id` in the old one and `migrate_from_chat_id` in the new one. A member cannot write
these fields. A bot can get one or both, in any order. When it was off for too long, it gets none: then the
refusal of its next message to the old chat has the new ID.

- `Store.move_group` gives the rows of the group the new ID and keeps the pair of IDs (`Store.group_moves`),
  in one transaction. So the data and the permission move together, or nothing moves.
- `with_moves` puts the new ID in the place of the old one in each setting that lists groups, at the change and
  at each start. The settings themselves (`.env`, the override file) keep the old ID. The override file wins over
  `.env`, so with a copy of the list in it, a group that the owner removes from `.env` keeps its access.
- An allowed group can move. A service message within 60 seconds of the old membership ending can also carry its grant.
  Telegram documents the ID pair but gives no order for the membership events.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Any

from aiogram.exceptions import TelegramMigrateToChat

from .access import BaseMiddleware, TelegramObject, chat_allowed
from .config import Settings
from .db.store import OWNER_GROUP
from .events import log_event
from .settings_table import share_settings

log = logging.getLogger("tgbot")

# Telegram gives a basic group an ID from -999999999999 to -1, and a supergroup an ID below -1000000000000.
_SUPERGROUP_BELOW = -(10**12)
#: The settings that list groups.
_GROUP_LISTS = ("allowed_chat_ids", "proactive_chat_ids", "auto_unpin_chat_ids")


def with_moves(settings: Settings, moves: Mapping[int, int]) -> Settings:
    """`settings` with the new ID of each moved group in the place of its old ID (`moves`: old ID -> new ID)."""
    if not moves:
        return settings
    lists = {name: frozenset(moves.get(chat, chat) for chat in getattr(settings, name)) for name in _GROUP_LISTS}
    return replace(settings, **lists, moved_groups=tuple(sorted(moves.items())))


def with_added(settings: Settings, added: Mapping[int, int]) -> Settings:
    """`settings` with the groups that an owner added her to (`added`: chat ID -> owner, `Store.owner_groups`) next to the
    groups of ALLOWED_CHAT_IDS. A group that was there before and is not now goes, unless the setting names it. A user
    who is not in OWNER_IDS any more gives no permission. With ALLOWED_CHAT_IDS=* there is no list."""
    if settings.allow_any_chat:
        return settings
    named = settings.allowed_chat_ids - settings.added_groups
    more = frozenset(chat for chat, owner in added.items() if owner in settings.owner_ids) - named
    return replace(settings, allowed_chat_ids=named | more, added_groups=more)


def restore_groups(settings: Settings, store: Any) -> Settings:
    """Move the configured IDs first. The setting takes precedence over an earlier automatic grant."""
    named = with_moves(with_added(settings, {}), store.group_moves())
    return with_added(named, store.owner_groups(named=named.allowed_chat_ids, owners=named.owner_ids))


def moved_ids(message: Any) -> tuple[int, int] | None:
    """(old ID, new ID) of a service message that tells a change from a basic group to a supergroup, else None."""
    chat = getattr(getattr(message, "chat", None), "id", None)
    to, source = getattr(message, "migrate_to_chat_id", None), getattr(message, "migrate_from_chat_id", None)
    return _pair(chat, to) if to is not None else _pair(source, chat)


def _pair(old: Any, new: Any) -> tuple[int, int] | None:
    """(old, new) when they are the ID of a basic group and the ID of a supergroup, else None."""
    if not isinstance(old, int) or not isinstance(new, int):
        return None
    return (old, new) if new < _SUPERGROUP_BELOW < old < 0 else None


MIGRATION_WINDOW = 60  # Seconds between the service message and its membership changes.


def matches_move(row: dict, kind: str, at: int | None) -> bool:
    """Pair the first arrival and the migration in either order. A refused send gives IDs but no timestamp."""
    marker, _, stamp = row["content_hash"].partition(":")
    return marker == kind and (at is None or stamp == "unknown" or abs(at - int(stamp)) <= MIGRATION_WINDOW)


def _inherit(store: Any, new: int, source: str, at: int | None) -> None:
    """Only the old group can supply a grant. Preserve a later removal or a separate addition at the new ID."""
    row = store.plans.get(OWNER_GROUP, str(new))
    if row and not matches_move(row, "arrival", at):
        return
    if row and row["status"] == "in" and source == "0":
        log.info("Group permission ended chat=%s reason=migration", new)
    marker = "0" if row else f"move:{at if at is not None else 'unknown'}"
    store.plans.put(OWNER_GROUP, str(new), source=source, status="off" if source == "0" else "in",
                    content_hash=marker, payload=row["payload"] if row else "0", now=row["updated_at"] if row else 0)


def move(ctx: Any, old: int, new: int, *, at: int | None = None) -> bool:
    """Move data only for an allowed group. A closed group can still disprove a pending addition."""
    try:
        if ctx.store.group_moves().get(old) == new:
            return True
        with ctx.store.transaction():
            row = ctx.store.plans.get(OWNER_GROUP, str(old))
            left = bool(row and row["status"] == "left" and at is not None
                        and abs(at - row["updated_at"]) <= MIGRATION_WINDOW)
            source = row["source"] if row and (row["status"] == "in" or left) else "0"
            if not chat_allowed(ctx.settings, old, is_private=False) and source == "0":
                _inherit(ctx.store, new, "0", at)
                ctx.settings = with_added(ctx.settings, ctx.store.owner_groups())
                share_settings(ctx)
                return False
            rows = ctx.store.move_group(old, new)
            if rows is not None:
                _inherit(ctx.store, new, source, at)
                settings = restore_groups(ctx.settings, ctx.store)
    except sqlite3.Error as exc:
        log.error("Group not moved to its supergroup old=%s new=%s error=%s", old, new, type(exc).__name__)
        return False
    if rows is None:
        log.warning("Group not moved to its supergroup old=%s new=%s reason=new_chat_has_rows", old, new)
        return False
    ctx.settings = settings
    share_settings(ctx)
    log_event(log, "Group became a supergroup old=%s new=%s rows=%d", old, new, rows)
    return True


def move_on_refusal(ctx: Any) -> Callable[..., Awaitable[Any]]:
    """A middleware for the requests of the bot: Telegram refuses a message to the old chat and names the new one. The
    caller gets the error as before, and the next message goes to the new chat."""

    async def follow(make_request: Callable[..., Awaitable[Any]], bot: Any, method: Any) -> Any:
        try:
            return await make_request(bot, method)
        except TelegramMigrateToChat as exc:
            ids = _pair(getattr(method, "chat_id", None), exc.migrate_to_chat_id)
            if ids is not None:
                move(ctx, *ids)
            raise

    return follow


class GroupMoveMiddleware(BaseMiddleware):
    """Reads the two service messages before the access guard: the guard does not know the new chat yet.

    `move` runs on the event loop: a member line that comes just after the change must find the new ID allowed."""

    def __init__(self, ctx: Any) -> None:
        super().__init__()
        self._ctx = ctx

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        ids = moved_ids(event)
        if ids is not None and move(self._ctx, *ids, at=int(event.date.timestamp())):
            return None
        return await handler(event, data)
