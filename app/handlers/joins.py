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
from aiogram.types import ChatMemberUpdated

from ..access import chat_allowed
from ..chat_settings import owner_locale
from ..events import log_event
from ..group_moves import with_added
from ..i18n import t
from ..settings_table import share_settings
from ..tg_errors import TELEGRAM_ERRORS
from .core import AppContext, router

log = logging.getLogger("tgbot")


def _is_in(member: Any) -> bool:
    """Whether a member status of Telegram says that she is in the chat."""
    status = str(getattr(member, "status", ""))
    return status in ("member", "administrator", "creator") or (status == "restricted" and bool(member.is_member))


@router.my_chat_member()
async def on_her_place(event: ChatMemberUpdated, ctx: AppContext, bot: Bot) -> None:
    if event.chat.type not in ("group", "supergroup"):
        return
    chat_id, was_in, is_in = event.chat.id, _is_in(event.old_chat_member), _is_in(event.new_chat_member)
    if was_in == is_in:
        return
    store, user = ctx.store, event.from_user.id
    known = chat_allowed(ctx.settings, chat_id, is_private=False)
    if not is_in:
        changed = store.she_left_group(chat_id)
    elif user not in ctx.settings.owner_ids:
        changed = store.another_user_added_her(chat_id)
        if changed:
            log.warning("Group not allowed any more chat=%s reason=another_user_added_her_again", chat_id)
    else:
        # A group that the setting names needs no record: without its ID there, it must be out.
        changed = not known or ctx.settings.allow_any_chat or chat_id in ctx.settings.added_groups
        if changed:
            store.owner_added_her(chat_id, user)
            store.group_titles.remember(chat_id, event.chat.title or "")
    if changed:
        ctx.settings = with_added(ctx.settings, store.owner_groups())
        share_settings(ctx)
    if known or not chat_allowed(ctx.settings, chat_id, is_private=False):
        return
    log_event(log, "Group allowed chat=%s reason=an_owner_added_her", chat_id)
    try:
        await bot.send_message(user, t("owner_added_her", locale=owner_locale(store, user), group=event.chat.title or ""))
    except TELEGRAM_ERRORS as exc:  # A bot cannot write first to a user who never opened the chat with it.
        log.info("Note about a new group not sent owner=%s error=%s", user, type(exc).__name__)
