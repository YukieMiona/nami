"""Interactive navigation hub, quick commands, and lexicon handlers.

Decomposed from app.handlers.core to decouple menu routing, language switching,
group slang/taboo lexicon views, and hub:* inline callback dispatching.
"""

from __future__ import annotations

import contextlib
import html
from datetime import datetime
from typing import TYPE_CHECKING

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .. import chat_settings
from ..access import is_group_chat
from ..config import local_zone
from ..game import get_wordplay_manager
from ..i18n import (
    LOCALE_LABELS,
    SUPPORTED_LOCALES,
    resolve_locale,
    set_context_locale,
)
from ..i18n import (
    t as i18n_t,
)
from ..messages import actor_id, chat_type_of
from ..summaries import build_group_digest
from .cards import card_html, card_names
from .commands import Command
from .games import build_fun_hub_content, get_daily_fortune, localize_fortune
from .panel import build_panel_content
from .topic import reset_topic
from .whoami import build_rank_content, build_whoami_content, leaderboard_callback_allowed

if TYPE_CHECKING:
    from ..handlers import AppContext

router = Router(name="hub")

_DIVIDER = "────────────────"


def _build_lexicon_content(
    ctx: AppContext, chat_id: int, chat_title: str = ""
) -> tuple[str, InlineKeyboardMarkup]:
    """Construct chat-specific slang lexicon and taboo topics card."""
    title_str = card_html(ctx, chat_title or i18n_t("label_group_id", chat_id=chat_id))
    slangs = ctx.store.plans.list_slangs(chat_id)
    taboos = ctx.store.plans.list_taboos(chat_id)

    lines = [
        i18n_t("lexicon_header", title=title_str),
        _DIVIDER,
        i18n_t("lexicon_slangs_title", count=len(slangs)),
    ]
    if slangs:
        for k, v in list(slangs.items())[:15]:
            lines.append(f"• <code>{card_html(ctx, k)}</code>：{card_html(ctx, v)}")
    else:
        lines.append(i18n_t("lexicon_slangs_empty"))

    lines.extend(
        [
            _DIVIDER,
            i18n_t("lexicon_taboos_title", count=len(taboos)),
        ]
    )
    if taboos:
        for k, v in list(taboos.items())[:10]:
            lines.append(f"• <code>{card_html(ctx, k)}</code>：{card_html(ctx, v)}")
    else:
        lines.append(i18n_t("lexicon_taboos_empty"))

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=i18n_t("btn_refresh_lexicon"), callback_data=f"hub:lexicon:{chat_id}"
                ),
                InlineKeyboardButton(
                    text=i18n_t("btn_back_to_hub"), callback_data=f"hub:home:{chat_id}"
                ),
                InlineKeyboardButton(
                    text=i18n_t("btn_close"), callback_data=f"pnl:close:{chat_id}"
                ),
            ]
        ]
    )
    return "\n".join(lines), kb


def _language_rows(chat_id: int) -> list[list[InlineKeyboardButton]]:
    """One picker for every supported locale, two buttons per row, native labels."""
    buttons = [
        InlineKeyboardButton(text=LOCALE_LABELS[loc], callback_data=f"hub:set_lang:{chat_id}:{loc}")
        for loc in SUPPORTED_LOCALES
    ]
    return [buttons[i : i + 2] for i in range(0, len(buttons), 2)]


def _build_hub_content(
    ctx: AppContext,
    chat_id: int,
    is_private: bool,
    is_owner: bool,
    *,
    user_lang: str | None = None,
    locale: str | None = None,
) -> tuple[list[str], InlineKeyboardMarkup]:
    """Construct navigation hub text and interactive button grid."""
    loc = locale or chat_settings.effective_locale(ctx.store, chat_id, user_lang)
    b_name = getattr(ctx, "bot_name", "") or "小鲸"

    # A row with `default` (the control app) is no choice: the prompt to choose is shown again.
    # An error of the database goes to the handler, as before.
    has_explicit_locale = chat_settings.locale_of(ctx.store, chat_id) is not None

    lines: list[str] = []
    if not has_explicit_locale and is_private:
        lines.append(i18n_t("lang_choose_prompt", locale=loc))
        lines.append("")

    lines.extend([
        i18n_t("hub_title", locale=loc, name=html.escape(b_name)),
        i18n_t("hub_subtitle", locale=loc),
        "",
        i18n_t("hub_prompt", locale=loc),
        "",
        i18n_t("hub_privacy_commands", locale=loc),
    ])

    keyboard_rows: list[list[InlineKeyboardButton]] = []
    if not has_explicit_locale and is_private:
        keyboard_rows.extend(_language_rows(chat_id))

    if is_private:
        row1 = [
            InlineKeyboardButton(
                text=i18n_t("btn_my_profile", locale=loc), callback_data=f"hub:whoami:{chat_id}"
            ),
            InlineKeyboardButton(
                text=i18n_t("btn_schedule_status", locale=loc), callback_data=f"hub:status:{chat_id}"
            ),
        ]
        row2 = [
            InlineKeyboardButton(
                text=i18n_t("btn_entertainment", locale=loc), callback_data=f"hub:fun:{chat_id}"
            ),
            InlineKeyboardButton(text=i18n_t("btn_new_topic", locale=loc), callback_data=f"hub:new:{chat_id}"),
        ]
        keyboard_rows.extend([row1, row2])
    else:
        row1 = [
            InlineKeyboardButton(
                text=i18n_t("btn_my_profile", locale=loc), callback_data=f"hub:whoami:{chat_id}"
            ),
            InlineKeyboardButton(
                text=i18n_t("btn_active_rank", locale=loc), callback_data=f"hub:rank:{chat_id}"
            ),
            InlineKeyboardButton(
                text=i18n_t("btn_slang_taboo", locale=loc, default="📖 群梗与雷区"),
                callback_data=f"hub:lexicon:{chat_id}",
            ),
        ]
        row2 = [
            InlineKeyboardButton(
                text=i18n_t("btn_schedule_status", locale=loc), callback_data=f"hub:status:{chat_id}"
            ),
            InlineKeyboardButton(
                text=i18n_t("btn_recent_trace", locale=loc), callback_data=f"hub:digest:{chat_id}"
            ),
            InlineKeyboardButton(
                text=i18n_t("btn_entertainment", locale=loc), callback_data=f"hub:fun:{chat_id}"
            ),
        ]
        row_sub = [
            InlineKeyboardButton(text=i18n_t("btn_new_topic", locale=loc), callback_data=f"hub:new:{chat_id}"),
        ]
        keyboard_rows.extend([row1, row2, row_sub])

    if is_owner:
        row3 = [
            InlineKeyboardButton(
                text=i18n_t("btn_admin_console", locale=loc), callback_data=f"hub:panel:{chat_id}"
            ),
        ]
        if is_private:
            # The page has memories and the spend: not for the members of a group.
            row3.append(InlineKeyboardButton(text=i18n_t("btn_ops_data", locale=loc), callback_data=f"hub:stats:{chat_id}"))
        keyboard_rows.append(row3)
        lines.append(i18n_t("hub_admin_notice", locale=loc))

    if has_explicit_locale or not is_private:
        lang_label = LOCALE_LABELS.get(loc, loc)
        row_lang_switch = [
            InlineKeyboardButton(
                text=i18n_t("btn_language", label=lang_label),
                callback_data=f"hub:prompt_lang:{chat_id}",
            )
        ]
        keyboard_rows.append(row_lang_switch)

    return lines, InlineKeyboardMarkup(inline_keyboard=keyboard_rows)


@router.message(Command("help", "start"))
async def on_help(message: Message, ctx: AppContext) -> None:
    """Provide concise navigation guide and interactive hub menu."""
    chat_id = message.chat.id
    is_private = message.chat.type == ChatType.PRIVATE
    if not is_private:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) == 2 and parts[0].partition("@")[0].lower() == "/start":
            return  # Telegram sends the startgroup payload when the bot joins. No welcome menu.
    is_owner = actor_id(message) in ctx.settings.owner_ids
    user_lang = getattr(message.from_user, "language_code", None) if message.from_user else None
    set_context_locale(chat_settings.effective_locale(ctx.store, chat_id, user_lang))

    lines, kb = _build_hub_content(ctx, chat_id, is_private, is_owner, user_lang=user_lang)
    await message.reply("\n".join(lines), reply_markup=kb, parse_mode="HTML")


@router.message(Command("lang", "language"))
async def on_lang_command(message: Message, ctx: AppContext, bot: Bot | None = None) -> None:
    """Query or switch the language of the chat. In a group, an administrator or an owner can switch it, as with the button."""
    chat_id = message.chat.id
    user_lang = getattr(message.from_user, "language_code", None) if message.from_user else None
    args = (message.text or "").split(maxsplit=1)
    if len(args) > 1:
        target = resolve_locale(args[1])
        if target in SUPPORTED_LOCALES:
            # An anonymous administrator writes as the group itself.
            as_group = getattr(getattr(message, "sender_chat", None), "id", None) == chat_id
            user_id = getattr(message.from_user, "id", 0) if message.from_user else 0
            if not (chat_type_of(message.chat) == ChatType.PRIVATE or as_group
                    or await _can_change_chat_settings(message, ctx, bot, chat_id, user_id)):
                await message.reply(i18n_t("toast_lang_admin_only"))
                return
            chat_settings.set_chat_locale(ctx.store, chat_id, target)
            set_context_locale(target)
            await message.reply(i18n_t("lang_changed_toast", locale=target))
            return

    curr = chat_settings.effective_locale(ctx.store, chat_id, user_lang)
    text = i18n_t("lang_current", locale=curr)
    kb = InlineKeyboardMarkup(inline_keyboard=_language_rows(chat_id))
    await message.reply(text, reply_markup=kb, parse_mode="HTML")


@router.message(Command("menu"))
async def on_menu(message: Message, ctx: AppContext) -> None:
    """Navigation menu shortcut matching /help."""
    await on_help(message, ctx)


async def _can_change_chat_settings(
    event: CallbackQuery | Message, ctx: AppContext, bot: Bot | None, chat_id: int, user_id: int
) -> bool:
    """Owners and the group's own administrators may change group-wide settings."""
    if user_id in ctx.settings.owner_ids:
        return True
    api = bot or getattr(event, "bot", None)
    if api is None or not user_id:
        return False
    try:
        member = await api.get_chat_member(chat_id, user_id)
    except Exception:
        return False
    status = getattr(member, "status", "")
    return str(getattr(status, "value", status)) in ("administrator", "creator")


@router.callback_query(F.data.startswith("hub:"))
async def on_hub_callback(query: CallbackQuery, ctx: AppContext, bot: Bot | None = None) -> None:
    """Respond to /help and /menu interactive hub callbacks."""
    raw_data = query.data or ""
    parts = raw_data.split(":")
    if len(parts) < 2:
        with contextlib.suppress(Exception):
            await query.answer()
        return

    action = parts[1]
    try:
        cand_id = int(parts[2]) if len(parts) >= 3 else (query.message.chat.id if query.message else 0)
        set_context_locale(chat_settings.effective_locale(ctx.store, cand_id, getattr(query.from_user, "language_code", None)))
    except Exception:
        pass

    if action == "rank":
        if len(parts) != 3:
            with contextlib.suppress(Exception):
                await query.answer(i18n_t("rank_denied_alert"), show_alert=True)
            return
        try:
            rank_chat_id = int(parts[2])
        except (TypeError, ValueError):
            with contextlib.suppress(Exception):
                await query.answer(i18n_t("rank_denied_alert"), show_alert=True)
            return
        if not is_group_chat(rank_chat_id) or not leaderboard_callback_allowed(query, ctx, rank_chat_id):
            with contextlib.suppress(Exception):
                await query.answer(i18n_t("rank_denied_alert"), show_alert=True)
            return

        target_msg = getattr(query, "message", None)
        chat_title = ""
        if target_msg and hasattr(target_msg, "chat") and target_msg.chat:
            chat_title = getattr(target_msg.chat, "title", "") or ""
        chat_title = chat_title or i18n_t("label_this_group")

        text, kb = build_rank_content(ctx, rank_chat_id, chat_title, horizon="week")
        if target_msg and hasattr(target_msg, "edit_text"):
            with contextlib.suppress(Exception):
                await target_msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        await query.answer(i18n_t("toast_rank_opened"))
        return

    if len(parts) < 3:
        with contextlib.suppress(Exception):
            await query.answer()
        return
    try:
        chat_id = int(parts[2])
    except ValueError:
        chat_id = query.message.chat.id if query.message else 0

    target_msg = query.message
    chat_title = ""
    if target_msg and hasattr(target_msg, "chat") and target_msg.chat:
        chat_title = getattr(target_msg.chat, "title", "") or ""
    chat_title = chat_title or i18n_t("label_this_group")
    caller = query.from_user
    caller_id = caller.id if caller else 0
    chat_loc = chat_settings.effective_locale(ctx.store, chat_id, getattr(caller, "language_code", None))
    set_context_locale(chat_loc)
    caller_name = (caller.full_name or caller.username or i18n_t("quote_someone")) if caller else i18n_t("quote_someone")

    # Boundary authentication restricting group-specific features from cross-chat leaks.
    msg_chat = target_msg.chat if (target_msg and hasattr(target_msg, "chat")) else None
    msg_chat_id = getattr(msg_chat, "id", 0) if msg_chat else 0
    is_private_msg = getattr(msg_chat, "type", "") == ChatType.PRIVATE if msg_chat else False

    is_owner_caller = caller_id in ctx.settings.owner_ids
    # Buttons act on the chat they were pressed in. Callback data is client
    # supplied, so a foreign chat id is refused unless the caller is an owner.
    cross_chat = msg_chat_id != chat_id and not is_owner_caller
    if cross_chat or (action in ("digest", "rank", "lexicon") and (is_private_msg or msg_chat_id != chat_id)):
        await query.answer(
            i18n_t(
                "toast_group_only_room", default="⚠️ 此功能仅限在对应群聊内部查看，禁止跨聊天室查阅"
            ),
            show_alert=True,
        )
        return

    if action == "set_lang" and len(parts) >= 4:
        if not is_private_msg and not await _can_change_chat_settings(query, ctx, bot, chat_id, caller_id):
            await query.answer(i18n_t("toast_lang_admin_only"), show_alert=True)
            return
        target_lang = resolve_locale(parts[3])
        if target_lang not in SUPPORTED_LOCALES:
            with contextlib.suppress(Exception):
                await query.answer()
            return
        chat_settings.set_chat_locale(ctx.store, chat_id, target_lang)
        set_context_locale(target_lang)
        toast = i18n_t("lang_changed_toast", locale=target_lang)
        await query.answer(toast)
        if target_msg and hasattr(target_msg, "edit_text"):
            is_priv = target_msg.chat.type == ChatType.PRIVATE if target_msg.chat else True
            is_own = caller_id in ctx.settings.owner_ids
            lines, kb = _build_hub_content(ctx, chat_id, is_priv, is_own, locale=target_lang)
            with contextlib.suppress(Exception):
                await target_msg.edit_text("\n".join(lines), reply_markup=kb, parse_mode="HTML")
        return

    if action == "prompt_lang":
        curr_loc = chat_settings.effective_locale(ctx.store, chat_id)
        if target_msg and hasattr(target_msg, "edit_reply_markup"):
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    *_language_rows(chat_id),
                    [
                        InlineKeyboardButton(
                            text=i18n_t("btn_back_to_hub", locale=curr_loc),
                            callback_data=f"hub:home:{chat_id}",
                        ),
                    ],
                ]
            )
            with contextlib.suppress(Exception):
                await target_msg.edit_reply_markup(reply_markup=kb)
        await query.answer()
        return

    if action == "whoami":
        msg_chat = getattr(target_msg, "chat", None) if target_msg is not None else None
        is_private = (
            getattr(msg_chat, "type", "") in (ChatType.PRIVATE, "private")
            if msg_chat is not None
            else False
        )
        text, kb = build_whoami_content(ctx, chat_id, caller_id, caller_name, is_private=is_private)
        if target_msg and hasattr(target_msg, "edit_text"):
            with contextlib.suppress(Exception):
                await target_msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        await query.answer(i18n_t("toast_profile_opened"))
        return
    elif action == "status":
        text, kb = build_panel_content(ctx, chat_id, chat_title, page="status", counts=is_owner_caller and msg_chat_id > 0)
        if target_msg and hasattr(target_msg, "edit_text"):
            with contextlib.suppress(Exception):
                await target_msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        await query.answer(i18n_t("toast_schedule_switched"))
        return
    elif action == "stats":
        is_owner = caller_id in ctx.settings.owner_ids
        if not is_owner:
            await query.answer(i18n_t("toast_stats_admin_only"), show_alert=True)
            return
        if not is_private_msg:
            await query.answer(i18n_t("toast_private_only"), show_alert=True)
            return
        text, kb = build_panel_content(ctx, chat_id, chat_title, show_stats=True, page="ops")
        if target_msg and hasattr(target_msg, "edit_text"):
            with contextlib.suppress(Exception):
                await target_msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        await query.answer(i18n_t("toast_stats_expanded"))
        return
    elif action == "digest":
        text = build_group_digest(ctx.store, chat_id, chat_title, muted=ctx.settings.muted_names)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=i18n_t("btn_refresh_trace"), callback_data=f"hub:digest:{chat_id}"
                    ),
                    InlineKeyboardButton(
                        text=i18n_t("btn_back_to_hub"), callback_data=f"hub:home:{chat_id}"
                    ),
                    InlineKeyboardButton(
                        text=i18n_t("btn_close"), callback_data=f"pnl:close:{chat_id}"
                    ),
                ]
            ]
        )
        if target_msg and hasattr(target_msg, "edit_text"):
            with contextlib.suppress(Exception):
                await target_msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        await query.answer(i18n_t("toast_trace_loaded"))
        return
    elif action == "lexicon":
        text, kb = _build_lexicon_content(ctx, chat_id, chat_title)
        if target_msg and hasattr(target_msg, "edit_text"):
            with contextlib.suppress(Exception):
                await target_msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        await query.answer(i18n_t("toast_lexicon_expanded"))
        return
    elif action == "fun":
        text, kb = build_fun_hub_content(ctx, chat_id, caller_id)
        if target_msg and hasattr(target_msg, "edit_text"):
            with contextlib.suppress(Exception):
                await target_msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        await query.answer(i18n_t("toast_entertainment_opened"))
        return
    elif action == "fortune":
        local_now = datetime.now(local_zone(ctx.settings))
        date_str = local_now.strftime("%Y-%m-%d")
        raw_fortune = get_daily_fortune(
            caller_id, date_str, getattr(ctx.settings, "fortune_seed_version", "")
        )
        fortune = localize_fortune(raw_fortune)
        await query.answer(
            i18n_t(
                "toast_daily_fortune",
                tier=fortune["tier"],
                score=fortune["score"],
                good=fortune["good"],
                bad=fortune["bad"],
            ),
            show_alert=True,
        )
        return
    elif action == "idiom":
        mgr = get_wordplay_manager()
        sess = mgr.get_session(chat_id)
        if sess:
            await query.answer(
                i18n_t(
                    "toast_idiom_running_status", current_word=sess.current_word, streak=sess.streak
                ),
                show_alert=True,
            )
        else:
            await query.answer(i18n_t("toast_idiom_not_running"), show_alert=True)
        return
    elif action == "game_rank":
        mgr = get_wordplay_manager()
        leaders = mgr.get_leaderboard(chat_id, muted=card_names(ctx))
        if not leaders:
            await query.answer(i18n_t("toast_idiom_no_scores"), show_alert=True)
            return
        medals = ("🥇", "🥈", "🥉", "4️⃣", "5️⃣")
        rank_lines = [
            f"{medals[i] if i < len(medals) else '•'} " + i18n_t("rank_points_line", name=item["name"], score=item["score"])
            for i, item in enumerate(leaders)
        ]
        await query.answer(
            i18n_t("toast_idiom_rank_title") + "\n".join(rank_lines), show_alert=True
        )
        return
    elif action == "home":
        # Return to hub: reuse _build_hub_content with persisted chat locale.
        is_owner = caller_id in ctx.settings.owner_ids
        lines, kb = _build_hub_content(ctx, chat_id, is_private_msg, is_owner)
        if target_msg and hasattr(target_msg, "edit_text"):
            with contextlib.suppress(Exception):
                await target_msg.edit_text("\n".join(lines), reply_markup=kb, parse_mode="HTML")
        await query.answer(i18n_t("toast_returned_to_hub"))
        return
    elif action == "new":
        reset_topic(ctx, chat_id)
        await query.answer(i18n_t("toast_topic_reset"), show_alert=True)
        return
    elif action == "panel":
        is_owner = caller_id in ctx.settings.owner_ids
        if not is_owner:
            await query.answer(i18n_t("toast_panel_admin_only"), show_alert=True)
            return
        text, kb = build_panel_content(ctx, chat_id, chat_title, page="settings")
        if target_msg and hasattr(target_msg, "edit_text"):
            with contextlib.suppress(Exception):
                await target_msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        await query.answer(i18n_t("toast_entered_panel"))
        return

    await query.answer()
