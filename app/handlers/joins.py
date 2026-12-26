"""An owner adds her to a group: she talks there at once, with no setting and no restart.

Telegram tells each change of her own place in a chat (`my_chat_member`) with the user who made it. Another member
cannot write that user. An owner (OWNER_IDS) who adds her to a group gives the permission for this group:

- `Store.owner_groups` keeps the group, and `group_moves.with_added` puts it next to ALLOWED_CHAT_IDS, now and at
  each start, while that owner is in OWNER_IDS.
- Any other user who adds her to a new group changes nothing: the access guard ignores the group, as before.
- A group that she left is not one of her groups. An owner who adds her again gives the permission again; when another
  user adds her again, the permission of the owner ends.
- A group of ALLOWED_CHAT_IDS has its permission from the setting, and nothing here changes it.
"""

from __future__ import annotations

import logging
from typing import Any

from aiogram import Bot
from aiogram.types import ChatMemberUpdated, Update

from ..access import chat_allowed
from ..chat_settings import owner_locale
from ..db.store import OWNER_GROUP, near_move
from ..events import log_event
from ..group_moves import with_added
from ..i18n import t
from ..messages import is_anonymous_sender
from ..settings_table import share_settings
from ..tg_errors import TELEGRAM_ERRORS
from .core import AppContext, router

log = logging.getLogger("tgbot")


def _is_in(member: Any) -> bool:
    """Whether a member status of Telegram says that she is in the chat."""
    status = member.status
    return status in ("member", "administrator", "creator") or (status == "restricted" and bool(member.is_member))


@router.my_chat_member()
async def on_her_place(event: ChatMemberUpdated, event_update: Update, ctx: AppContext, bot: Bot) -> None:
    chat_id, store, user = event.chat.id, ctx.store, event.from_user.id
    if event.chat.type not in ("group", "supergroup") or chat_id >= 0 or chat_id in dict(ctx.settings.moved_groups):
        return
    if not all(m.user.id == ctx.bot_id and m.user.is_bot for m in (event.old_chat_member, event.new_chat_member)):
        return
    was_in, is_in = _is_in(event.old_chat_member), _is_in(event.new_chat_member)
    known = chat_allowed(ctx.settings, chat_id, is_private=False)
    stamp, number = int(event.date.timestamp()), event_update.update_id
    with store.transaction():
        row = store.plans.get(OWNER_GROUP, str(chat_id))
        if row and (stamp, number) <= (row["updated_at"], int(row["payload"])):
            return
        status, source = "off", "0"
        if not known or chat_id in ctx.settings.added_groups:
            if is_in and not was_in:
                if user in ctx.settings.owner_ids and not event.from_user.is_bot and not is_anonymous_sender(event):
                    status, source = "in", str(user)
                elif row is None:
                    status = "arrival"  # A migration service message can arrive after this update.
                elif row["status"] == "in" and near_move(int(row["content_hash"]), stamp):
                    status, source = "in", row["source"]
            elif was_in and row and row["status"] == "in":
                status, source = ("in" if is_in else "left"), row["source"]
        store.plans.put(OWNER_GROUP, str(chat_id), status=status, source=source, payload=str(number),
                        content_hash="0", now=stamp)
        settings = with_added(ctx.settings, store.owner_groups())
    ctx.settings = settings
    share_settings(ctx)
    if known or chat_id not in settings.added_groups or source != str(user):
        return
    store.group_titles.remember(chat_id, event.chat.title or "")
    log_event(log, "Group allowed chat=%s reason=an_owner_added_her", chat_id)
    try:
        title = store.group_titles.known([chat_id]).get(chat_id, "")
        await bot.send_message(user, t("owner_added_her", locale=owner_locale(store, user), group=title))
    except TELEGRAM_ERRORS as exc:  # A bot cannot write first to a user who never opened the chat with it.
        log.info("Note about a new group not sent owner=%s error=%s", user, type(exc).__name__)
