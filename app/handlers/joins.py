"""A personal addition by an owner grants group access. A migration only transfers access.

The first arrival at a supergroup can precede its migration message. Keep the candidate
owner in memory during that wait. A cancellation or restart then leaves no grant on disk.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import ChatMemberUpdated, LinkPreviewOptions, Update

from ..chat_settings import owner_locale
from ..db.store import OWNER_GROUP
from ..events import log_event
from ..group_moves import matches_move, with_added
from ..i18n import t
from ..messages import is_anonymous_sender
from ..names import mask_muted
from ..settings_table import share_settings
from ..tg_errors import TELEGRAM_ERRORS
from .core import AppContext, router
from .reply_trace import Decision
from .reply_trace import note as note_decision

log = logging.getLogger("tgbot")
ARRIVAL_WAIT = 2.0  # Seconds to let the migration message identify the old group.


def _is_in(member: Any) -> bool:
    status = member.status
    return status in ("member", "administrator", "creator") or (status == "restricted" and bool(member.is_member))


def _refresh(ctx: AppContext) -> None:
    ctx.settings = with_added(ctx.settings, ctx.store.owner_groups())
    share_settings(ctx)


async def _notify(ctx: AppContext, bot: Bot, event: ChatMemberUpdated) -> None:
    chat, owner = event.chat.id, event.from_user.id
    ctx.store.group_titles.remember(chat, event.chat.title or "")
    log_event(log, "Group allowed chat=%s reason=an_owner_added_her", chat)
    title = mask_muted(ctx.store.group_titles.known([chat]).get(chat, ""), ctx.settings.muted_names)
    locale = owner_locale(ctx.store, owner)
    note = t("owner_added_her", locale=locale, group=title)
    if not ctx.can_read_all_group_messages and event.new_chat_member.status != "administrator":
        note += " " + t("owner_added_privacy", locale=locale)
    try:
        await bot.send_message(owner, note, link_preview_options=LinkPreviewOptions(is_disabled=True))
    except TELEGRAM_ERRORS as exc:
        log.info("Note about a new group not sent owner=%s error=%s", owner, type(exc).__name__)


async def _finish_arrival(ctx: AppContext, bot: Bot, event: ChatMemberUpdated) -> None:
    chat, owner = event.chat.id, event.from_user.id
    try:
        await asyncio.sleep(ARRIVAL_WAIT)
        with ctx.store.transaction():
            row = ctx.store.plans.get(OWNER_GROUP, str(chat))
            if not row or row["status"] != "arrival" or owner not in ctx.settings.owner_ids:
                note_decision(Decision("admit", "drop", "arrival_stale", "Group arrival ignored"), chat_id=chat)
                return
            ctx.store.plans.put(OWNER_GROUP, str(chat), status="in", source=str(owner), now=row["updated_at"])
        _refresh(ctx)
        await _notify(ctx, bot, event)
    except sqlite3.Error as exc:
        log.error("Group addition failed chat=%s error=%s", chat, type(exc).__name__)
    finally:
        ctx.pending_joins.pop(chat, None)


@router.my_chat_member()
async def on_her_place(event: ChatMemberUpdated, event_update: Update, ctx: AppContext, bot: Bot) -> None:
    chat, store, user = event.chat.id, ctx.store, event.from_user
    if event.chat.type not in ("group", "supergroup") or chat >= 0 or chat in dict(ctx.settings.moved_groups):
        return
    if not all(m.user.id == ctx.bot_id and m.user.is_bot for m in (event.old_chat_member, event.new_chat_member)):
        return
    was_in, is_in = _is_in(event.old_chat_member), _is_in(event.new_chat_member)
    stamp, number = int(event.date.timestamp()), event_update.update_id
    named = chat in ctx.settings.allowed_chat_ids and chat not in ctx.settings.added_groups
    pending = notify = False
    with store.transaction():
        row = store.plans.get(OWNER_GROUP, str(chat))
        if row and (stamp, number) <= (row["updated_at"], int(row["payload"])):
            note_decision(Decision("admit", "drop", "membership_stale", "Membership update ignored"), chat_id=chat)
            return
        active = bool(row and row["status"] == "in")
        status, source, marker = "off", "0", "0"
        if is_in and was_in:
            if row is None:
                # A role change alone cannot establish or block an inherited grant.
                return
            status, source, marker = row["status"], row["source"], row["content_hash"]
        elif not is_in and was_in and active:
            status, source = "left", row["source"]
        elif is_in and not was_in and not named:
            anonymous = user.is_bot or is_anonymous_sender(event)
            if anonymous:
                log.info("Group addition ignored chat=%s reason=anonymous", chat)
            owner = user.id in ctx.settings.owner_ids and not anonymous and not ctx.settings.allow_any_chat
            if row and matches_move(row, "move", stamp):
                note_decision(Decision("admit", "go", "move_kept", "Existing membership kept"), chat_id=chat)
                status, source = row["status"], row["source"]
            elif row is None and event.chat.type == "supergroup":
                status, marker, pending = "arrival", f"arrival:{stamp}", owner
            elif owner:
                status, source, notify = "in", str(user.id), not active
            if not owner and not anonymous and status != "in" and not ctx.settings.allow_any_chat:
                note_decision(Decision("admit", "drop", "no_owner_grant", "No new group permission"), chat_id=chat)
        store.plans.put(OWNER_GROUP, str(chat), status=status, source=source, payload=str(number),
                        content_hash=marker, now=stamp)
    if active and status != "in":
        log.info("Group permission ended chat=%s reason=membership", chat)
    _refresh(ctx)
    if pending:
        task = asyncio.create_task(_finish_arrival(ctx, bot, event))
        ctx.pending_joins[chat] = task
        ctx.keep_task(task)
    elif notify:
        await _notify(ctx, bot, event)


async def check_memberships(ctx: AppContext, bot: Bot, grants: dict[int, dict]) -> None:
    """Check grants from startup once. A newer Telegram update wins over an in-flight lookup."""
    for chat, before in grants.items():
        try:
            member = await bot.get_chat_member(chat, ctx.bot_id)
            if member.status not in ("left", "kicked"):
                continue
        except TelegramForbiddenError:
            pass
        except TELEGRAM_ERRORS as exc:
            log.warning("Group membership unavailable chat=%s error=%s", chat, type(exc).__name__)
            continue
        with ctx.store.transaction():
            if before != ctx.store.plans.get(OWNER_GROUP, str(chat)):
                continue
            ctx.store.plans.put(OWNER_GROUP, str(chat), status="off", source="0", content_hash="0", now=before["updated_at"])
        _refresh(ctx)
        log.info("Group permission ended chat=%s reason=startup_check", chat)
