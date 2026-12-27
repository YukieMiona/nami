"""Operational status, memory inspection, and slang management command handlers.

Modularized component of app.handlers.
"""

from __future__ import annotations

import html
import logging
import time
from datetime import datetime, timezone, tzinfo

try:
    from datetime import UTC
except ImportError:
    UTC = timezone.utc  # noqa: UP017 - Python 3.10 compatibility
from typing import TYPE_CHECKING

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .. import chat_settings
from ..canned import pick as canned_pick
from ..config import local_zone
from ..i18n import t as i18n_t
from ..messages import actor_id, is_anonymous_sender
from ..planner import render_status
from ..tg_errors import TELEGRAM_ERRORS
from .cards import card_html
from .commands import Command

if TYPE_CHECKING:
    from ..handlers import AppContext

log = logging.getLogger("tgbot")
router = Router(name="status_memory")

_DIVIDER = "──────────────────────"

@router.message(Command("status"))
async def on_status(message: Message, ctx: AppContext) -> None:
    """Render status receipt in private owner chat: current activity, mood, and schedule readiness."""
    if actor_id(message) not in ctx.settings.owner_ids:
        await message.reply(canned_pick("not_owner"))
        return
    if message.chat.type != ChatType.PRIVATE:
        await message.reply(canned_pick("scope_group_only"))
        return
    await message.reply(
        render_status(
            ctx.store,
            now=datetime.now(UTC),
            tz=local_zone(ctx.settings),
            bot_name=ctx.bot_name or i18n_t("bot_name_fallback"),
            hour=ctx.settings.planner_hour,
            schedule_enabled=ctx.settings.planner_schedule,
            mood_enabled=ctx.settings.planner_mood,
        )
    )


def _page_of(text: str) -> int:
    """Page number from `/memories 2`; anything unparsable means page one."""
    parts = (text or "").split()
    if len(parts) >= 2:
        try:
            return max(1, int(parts[1]))
        except ValueError:
            return 1
    return 1


def _memory_line(row: dict, tz: tzinfo, loc: str) -> str:
    """One `#id date content` line for the owner listing."""
    observed = int(row.get("observed") or 0)
    day = datetime.fromtimestamp(observed, tz).strftime("%m-%d") if observed else "----"
    body = " ".join(str(row.get("content") or "").split())
    if len(body) > 40:
        body = body[:40] + "…"
    invalid_at = int(row.get("invalid_at") or 0)
    mark = i18n_t("memory_expired_mark", locale=loc) if invalid_at and invalid_at <= int(time.time()) else ""
    return f"#{int(row.get('id') or 0)} {day} {body}{mark}"


@router.message(Command("memories"))
async def on_memories(message: Message, bot: Bot, ctx: AppContext) -> None:
    """The memories of the group where an owner asks, sent to the private chat of that owner: no member reads them."""
    owner_id = actor_id(message)
    if owner_id not in ctx.settings.owner_ids:
        await message.reply(canned_pick("not_owner"))
        return
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await message.reply(canned_pick("scope_private_only"))
        return
    page = _page_of(message.text or "")
    size = 20
    rows = ctx.store.memories.list_admin(message.chat.id, limit=size, offset=(page - 1) * size)
    if not rows:
        await message.reply(
            canned_pick("memories_empty" if page <= 1 else "memories_empty_page", page=page)
        )
        return
    tz = local_zone(ctx.settings)
    loc = chat_settings.owner_locale(ctx.store, owner_id)
    lines = "\n".join(_memory_line(row, tz, loc) for row in rows)
    text = i18n_t("memories_private_page", locale=loc, title=message.chat.title or message.chat.id, page=page, count=len(rows),
                  lines=lines)
    try:
        await bot.send_message(owner_id, text)
    except TELEGRAM_ERRORS as exc:
        # Telegram refuses the first message to a person who never opened the private chat.
        closed = isinstance(exc, TelegramForbiddenError)
        log.warning("Memory page not sent chat=%s error=%s", message.chat.id, type(exc).__name__)
        await message.reply(i18n_t("memories_private_closed" if closed else "memories_private_failed"))
        return
    await message.reply(i18n_t("memories_private_sent"))


@router.message(Command("forget_id"))
async def on_forget_id(message: Message, ctx: AppContext) -> None:
    if actor_id(message) not in ctx.settings.owner_ids:
        await message.reply(canned_pick("not_owner"))
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].lstrip("#").isdigit():
        await message.reply(canned_pick("forget_usage", cmd="/forget_id 123"))
        return
    memory_id = int(parts[1].lstrip("#"))
    if ctx.store.memories.invalidate(message.chat.id, memory_id):
        await message.reply(canned_pick("forget_ok", mid=f"#{memory_id}"))
    else:
        await message.reply(canned_pick("forget_miss", mid=f"#{memory_id}"))


# A /forgetme confirmation button only works for this long after it was sent.
FORGETME_CONFIRM_SECONDS = 600


@router.message(Command("forgetme"))
async def on_forgetme(message: Message, ctx: AppContext) -> None:
    """Ask a member to confirm before the bot stops keeping notes about them.

    Opt-out is global because profile notes are shared across chats: a note
    cleared in one group would otherwise be copied back from another.
    """
    user_id = actor_id(message)
    # Anonymous admins all share one bot identity; acting on it would opt
    # out (or back in) everyone who posts that way.
    if not user_id or is_anonymous_sender(message):
        await message.reply(i18n_t("optout_anonymous"))
        return
    if ctx.store.forgetme.opted_out(user_id):
        await message.reply(i18n_t("forgetme_already"))
        return
    stamp = int(time.time())
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=i18n_t("forgetme_btn_yes"), callback_data=f"fgm:yes:{user_id}:{stamp}"),
        InlineKeyboardButton(text=i18n_t("forgetme_btn_no"), callback_data=f"fgm:no:{user_id}:{stamp}"),
    ]])
    await message.reply(
        i18n_t("forgetme_confirm", minutes=FORGETME_CONFIRM_SECONDS // 60),
        reply_markup=keyboard,
    )


@router.callback_query(F.data.startswith("fgm:"))
async def on_forgetme_callback(query: CallbackQuery, ctx: AppContext) -> None:
    """Handle the /forgetme confirmation buttons (fgm:<yes|no>:<user_id>:<sent_at>)."""
    parts = (query.data or "").split(":")
    try:
        action, user_id, sent_at = parts[1], int(parts[2]), int(parts[3])
    except (IndexError, ValueError):
        await query.answer()
        return
    caller = query.from_user.id if query.from_user else 0
    if caller != user_id:
        await query.answer(i18n_t("forgetme_not_yours"), show_alert=True)
        return
    if action == "yes" and time.time() - sent_at > FORGETME_CONFIRM_SECONDS:
        action = "expired"
    if action == "yes":
        if ctx.store.forgetme.opted_out(user_id):
            text = i18n_t("forgetme_already")
        else:
            cleared = ctx.store.forgetme.set(user_id, True)
            chat_id = getattr(getattr(query.message, "chat", None), "id", None)
            try:
                st = ctx.state(chat_id) if chat_id is not None else None
                if getattr(st, "last_felt", None) and st.last_felt[2] == user_id:
                    st.last_felt = None
            except Exception as exc:
                log.warning("Mood tint not cleared on opt-out user=%s error=%s", user_id, type(exc).__name__)
            log.info("Profile opt-out user=%s cleared=%s", user_id, cleared)
            text = i18n_t(
                "forgetme_done",
                count=cleared,
                minutes=ctx.store.forgetme.OPTOUT_UNDO_SECONDS // 60,
            )
    elif action == "expired":
        text = i18n_t("forgetme_expired")
    else:
        text = i18n_t("forgetme_cancelled")
    await query.answer()
    if query.message is not None:
        try:
            await query.message.edit_text(text, reply_markup=None)
        except TelegramAPIError as exc:
            log.info("/forgetme confirmation edit unavailable: %s; a new message is sent", exc)
            await query.message.answer(text)


@router.message(Command("rememberme"))
async def on_rememberme(message: Message, ctx: AppContext) -> None:
    """Undo /forgetme. Within the undo window the removed notes come back."""
    user_id = actor_id(message)
    # Anonymous admins all share one bot identity; acting on it would opt
    # out (or back in) everyone who posts that way.
    if not user_id or is_anonymous_sender(message):
        await message.reply(i18n_t("optout_anonymous"))
        return
    if not ctx.store.forgetme.opted_out(user_id):
        await message.reply(i18n_t("rememberme_already"))
        return
    restored = ctx.store.forgetme.set(user_id, False)
    log.info("Profile opt-out lifted user=%s restored=%s", user_id, restored)
    if restored:
        await message.reply(i18n_t("rememberme_restored", count=restored))
    else:
        await message.reply(i18n_t("rememberme_done"))


@router.message(Command("slang", "jargon"))
async def on_slang(message: Message, ctx: AppContext) -> None:
    """Query or maintain group slang lexicon (readable by all, manageable by admins)."""
    chat_id = message.chat.id
    text = (getattr(message, "text", None) or "").strip()
    parts = text.split(maxsplit=1)
    arg_str = parts[1].strip() if len(parts) > 1 else ""

    if not arg_str:
        slangs = ctx.store.plans.list_slangs(chat_id)
        if not slangs:
            await message.reply(i18n_t("slang_empty_card"), parse_mode="HTML")
            return
        lines = [
            i18n_t("slang_list_header", count=len(slangs)),
            _DIVIDER,
        ]
        for k, v in slangs.items():
            lines.append(f"• <b>{card_html(ctx, k)}</b>：{card_html(ctx, v)}")
        await message.reply("\n".join(lines), parse_mode="HTML")
        return

    is_owner = actor_id(message) in ctx.settings.owner_ids
    if not is_owner:
        await message.reply(canned_pick("not_owner"))
        return

    if arg_str.lower().startswith(("del ", "rm ", "删除 ")):
        term = arg_str.split(maxsplit=1)[1].strip()
        if ctx.store.plans.delete_slang(chat_id, term):
            await message.reply(i18n_t("slang_deleted", term=html.escape(term)), parse_mode="HTML")
        else:
            await message.reply(
                i18n_t("slang_not_found", term=html.escape(term)), parse_mode="HTML"
            )
        return

    for sep in ("=", "：", ":"):
        if sep in arg_str:
            term, meaning = arg_str.split(sep, 1)
            term = term.strip()
            meaning = meaning.strip()
            if term and meaning:
                ctx.store.plans.set_slang(chat_id, term, meaning)
                await message.reply(
                    i18n_t("slang_saved", term=html.escape(term), meaning=html.escape(meaning)),
                    parse_mode="HTML",
                )
                return

    await message.reply(i18n_t("slang_usage"), parse_mode="HTML")


