"""User profile and chat leaderboard handlers (/whoami, /rank).

Extracted from handlers.py to modularize persona cards, deep remolding, and active ranking.
"""

from __future__ import annotations

import contextlib
import html
import logging
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING

try:
    from datetime import UTC
except ImportError:
    UTC = timezone.utc  # noqa: UP017 - Python 3.10 compatibility

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import CommandObject
from aiogram.types import (
    CallbackQuery,
    InaccessibleMessage,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from .. import chat_settings
from ..access import chat_allowed, is_group_chat
from ..i18n import set_context_locale
from ..i18n import t as i18n_t
from ..messages import display_name
from ..persona import (
    affinity_tier,
    count_bucket,
)
from .cards import card_html
from .commands import Command

_AFFINITY_TIER_KEYS: dict[str, str] = {
    "初见群友": "affinity_tier_new",
    "爱搭不理": "affinity_tier_aloof",
    "眼熟群友": "affinity_tier_familiar",
    "常聊搭子": "affinity_tier_buddy",
    "默契损友": "affinity_tier_banter",
    "铁杆死党": "affinity_tier_bestie",
}

_AFFINITY_TIER_KEYS_EN: dict[str, str] = {
    "New acquaintance": "affinity_tier_new",
    "Aloof acquaintance": "affinity_tier_aloof",
    "Familiar member": "affinity_tier_familiar",
    "Frequent chat buddy": "affinity_tier_buddy",
    "Bantering partner": "affinity_tier_banter",
    "Loyal bestie": "affinity_tier_bestie",
}

_COUNT_BUCKET_KEYS: dict[str, str] = {
    "还没怎么说过话": "count_bucket_zero",
    "说过几句": "count_bucket_few",
    "说过不少话": "count_bucket_quite_a_few",
    "话很多": "count_bucket_many",
    "话非常多": "count_bucket_very_many",
    "话超级多": "count_bucket_super_many",
}

if TYPE_CHECKING:
    from ..config import AppContext

log = logging.getLogger("tgbot")

router = Router(name="whoami")

_DIVIDER = "──────────────"
_REMOLD_COOLDOWN = 3600.0
_last_remold_user: dict[int, float] = {}

def build_whoami_content(
    ctx: AppContext, chat_id: int, user_id: int, display: str, *, private_chat_id: int = 0
) -> tuple[str, InlineKeyboardMarkup]:
    """Construct personalized profile card and interactive buttons (with cross-chat acquaintance support)."""
    # A group card shows only the profile of this group: no note, affinity, first_seen or count
    # of another group. The view of all chats shows only in a private chat.
    is_private = private_chat_id > 0
    prof = ctx.store.profiles.federated(chat_id, user_id) if is_private else ctx.store.profiles.get(chat_id, user_id)
    count = int(prof.get("msg_count") or 0) if prof else 0
    global_count = int(prof.get("global_msg_count") or count) if prof else count
    note = (prof.get("note") or "").strip() if prof else ""
    # The public profile can come from the main group. A secret belongs to the destination only.
    local = ctx.store.profiles.get(private_chat_id, user_id) if is_private else None
    hidden_note = (local.get("hidden_note") or "").strip() if local else ""
    aff_val = int(prof.get("affinity", 50)) if (prof and prof.get("affinity") is not None) else 50
    raw_tier, aff_bar = affinity_tier(aff_val, max(count, global_count))
    raw_bucket = count_bucket(count)

    tier_key = _AFFINITY_TIER_KEYS.get(raw_tier) or _AFFINITY_TIER_KEYS_EN.get(raw_tier)
    tier_label = i18n_t(tier_key) if tier_key else raw_tier
    bucket_key = _COUNT_BUCKET_KEYS.get(raw_bucket)
    bucket = i18n_t(bucket_key) if bucket_key else raw_bucket
    first_seen_ts = int(prof.get("first_seen") or 0) if prof else 0
    first_seen_str = (
        datetime.fromtimestamp(first_seen_ts, tz=UTC).strftime("%Y-%m-%d")
        if first_seen_ts > 0
        else i18n_t("profile_first_seen_today")
    )

    impression_desc = card_html(ctx, note) if note else i18n_t("profile_impression_empty")

    active_line = i18n_t("profile_active_count", count=count, bucket=bucket)
    if global_count > count:
        active_line += i18n_t("profile_active_global", global_count=global_count)

    lines = [
        i18n_t("profile_card_title", name=card_html(ctx, display or str(user_id))),
        _DIVIDER,
        active_line,
        # Render affinity tier progress bar (profile_affinity_tier: relationship tier guard).
        i18n_t("profile_affinity_tier", tier=tier_label, val=aff_val, bar=aff_bar),
        i18n_t("profile_first_seen", date=first_seen_str),
        _DIVIDER,
        i18n_t("profile_impression_header", desc=impression_desc),
    ]
    if hidden_note:
        lines.extend(
            [
                _DIVIDER,
                i18n_t("profile_secret_note", note=card_html(ctx, hidden_note)),
            ]
        )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=i18n_t("btn_remold_deep"),
                    callback_data=f"who:refresh:{chat_id}:{user_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text=i18n_t("btn_back_to_hub"),  # Return to hub guard
                    callback_data=f"hub:home:{chat_id}",
                ),
                InlineKeyboardButton(
                    text=i18n_t("btn_close_card"),
                    callback_data=f"pnl:close:{chat_id}",
                ),
            ],
        ]
    )
    return "\n".join(lines), kb


@router.message(Command("whoami", "profile", "me"))
async def on_whoami(
    message: Message, ctx: AppContext, command: CommandObject | None = None
) -> None:
    """Query user profile card, activity level, and personality impressions."""
    caller = message.from_user
    if not caller:
        return
    chat_id = message.chat.id
    caller_id = caller.id
    is_owner = caller_id in ctx.settings.owner_ids

    # 1. Extract target identifier from reply or command argument.
    target_ident: str = ""
    target_user_from_reply = None

    reply = getattr(message, "reply_to_message", None)
    if reply and getattr(reply, "from_user", None):
        target_user_from_reply = reply.from_user
        target_ident = str(target_user_from_reply.id)
    elif command and command.args:
        target_ident = command.args.strip()
    elif getattr(message, "text", None):
        parts = message.text.strip().split(maxsplit=1)
        if len(parts) > 1:
            target_ident = parts[1].strip()

    # 2. Authorization: restrict target inspection to administrators.
    if target_ident and target_ident != str(caller_id) and not is_owner:
        # View self profile only (profile_self_only guard)
        await message.reply(i18n_t("profile_self_only"), parse_mode="HTML")
        return

    # 3. Resolve target user ID and display name.
    if target_ident and target_ident != str(caller_id):
        prof = ctx.store.profiles.find(chat_id, target_ident)
        if not prof and target_ident.isdigit():
            prof = ctx.store.profiles.get(chat_id, int(target_ident))

        if prof and (int(prof.get("msg_count", 0)) > 0 or prof.get("note")):
            target_uid = int(prof["user_id"])
            target_display = str(prof.get("name") or prof.get("username") or i18n_t("label_user_id", uid=target_uid))
        elif target_user_from_reply:
            target_uid = target_user_from_reply.id
            target_display = (
                target_user_from_reply.full_name
                or target_user_from_reply.username
                or str(target_uid)
            )
        else:
            # Target user not found in current group (profile_not_found_target guard)
            await message.reply(
                i18n_t("profile_not_found_target", target=html.escape(target_ident)),
                parse_mode="HTML",
            )
            return
        user_id = target_uid
        display = target_display
    else:
        user_id = caller_id
        display = display_name(message)
        if getattr(message.chat, "type", "") == "private":
            p_cid, _ = ctx.store.profiles.user_primary_chat(user_id)
            if p_cid != 0:
                chat_id = p_cid

    is_private = getattr(message.chat, "type", "") in (ChatType.PRIVATE, "private")
    text, kb = build_whoami_content(ctx, chat_id, user_id, display, private_chat_id=message.chat.id if is_private else 0)
    await message.reply(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data.startswith("who:"))
async def on_whoami_callback(query: CallbackQuery, ctx: AppContext) -> None:
    """Handle /whoami profile deep refresh callback (who:refresh:<chat_id>:<user_id>)."""
    parts = (query.data or "").split(":")
    if len(parts) < 4 or parts[1] != "refresh":
        await query.answer()
        return
    try:
        chat_id = int(parts[2])
        target_uid = int(parts[3])
    except (ValueError, IndexError):
        await query.answer()
        return

    caller_uid = query.from_user.id if query.from_user else 0
    is_owner = caller_uid in ctx.settings.owner_ids
    if caller_uid != target_uid and not is_owner:
        await query.answer(i18n_t("profile_remold_self_only"), show_alert=True)
        return
    # Callback data is client supplied: only the chat the button lives in counts.
    msg_chat_id = getattr(getattr(query.message, "chat", None), "id", 0) if query.message else 0
    if chat_id != msg_chat_id and not is_owner:
        await query.answer(i18n_t("toast_group_only_room"), show_alert=True)
        return

    now = time.time()
    last = _last_remold_user.get(target_uid, 0.0)
    if not is_owner and (now - last < _REMOLD_COOLDOWN):
        rem_min = max(1, int((_REMOLD_COOLDOWN - (now - last)) / 60))
        await query.answer(i18n_t("profile_remold_cooldown", minutes=rem_min), show_alert=True)
        return

    prof = ctx.store.profiles.get(chat_id, target_uid) or {}
    name = str(prof.get("name") or (query.from_user.full_name if query.from_user else "") or i18n_t("quote_someone"))
    mem_worker = getattr(ctx, "memory", None)
    if mem_worker and hasattr(mem_worker, "synthesize_profile_deep"):
        if not is_owner:
            _last_remold_user[target_uid] = now
        success = False
        try:
            res = await mem_worker.synthesize_profile_deep(chat_id, target_uid, name)
            success = bool(res)
        except Exception:
            if not is_owner and _last_remold_user.get(target_uid) == now:
                _last_remold_user.pop(target_uid, None)
            raise

        if not success:
            if not is_owner and _last_remold_user.get(target_uid) == now:
                _last_remold_user.pop(target_uid, None)
            # A /forgetme member gets no remold (memory._refresh_from_rows).
            key = "profile_remold_opted_out_toast" if ctx.store.forgetme.opted_out(target_uid) else "profile_no_synthesizer_toast"
            await query.answer(i18n_t(key), show_alert=True)
            return

        target_msg = query.message
        msg_chat = getattr(target_msg, "chat", None) if target_msg is not None else None
        is_private = (
            getattr(msg_chat, "type", "") in (ChatType.PRIVATE, "private")
            if msg_chat is not None
            else False
        )
        text, kb = build_whoami_content(ctx, chat_id, target_uid, name, private_chat_id=msg_chat_id if is_private else 0)
        if target_msg and hasattr(target_msg, "edit_text"):
            with contextlib.suppress(Exception):
                await target_msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        await query.answer(i18n_t("profile_remolded_toast"))
    else:
        await query.answer(i18n_t("profile_no_synthesizer_toast"))


_RANK_MEDALS = ["🥇", "🥈", "🥉"]
_RANK_HORIZONS = ("week", "month", "all")


def leaderboard_callback_allowed(
    query: CallbackQuery, ctx: AppContext, target_chat_id: int
) -> bool:
    """Validate leaderboard callback permissions: authorized group chat, valid caller, and chat match."""
    if (
        isinstance(target_chat_id, bool)
        or not isinstance(target_chat_id, int)
        or not is_group_chat(target_chat_id)
    ):
        return False

    if query is None:
        return False

    caller = getattr(query, "from_user", None)
    if caller is None:
        return False
    raw_caller_id = getattr(caller, "id", None)
    if isinstance(raw_caller_id, bool) or not isinstance(raw_caller_id, int) or raw_caller_id <= 0:
        return False

    target_msg = getattr(query, "message", None)
    if target_msg is None:
        return False
    if not isinstance(target_msg, Message):
        return False
    if InaccessibleMessage is not None and isinstance(target_msg, InaccessibleMessage):
        return False

    if not callable(getattr(target_msg, "edit_text", None)):
        return False

    msg_date = getattr(target_msg, "date", None)
    if not isinstance(msg_date, datetime):
        return False
    try:
        ts = (
            msg_date.timestamp()
            if msg_date.tzinfo is not None
            else msg_date.replace(tzinfo=UTC).timestamp()
        )
        if ts <= 0:
            return False
    except (OSError, OverflowError, ValueError):
        return False

    msg_chat = getattr(target_msg, "chat", None)
    if msg_chat is None:
        return False
    raw_chat_id = getattr(msg_chat, "id", None)
    if isinstance(raw_chat_id, bool) or not isinstance(raw_chat_id, int) or not is_group_chat(raw_chat_id):
        return False
    if raw_chat_id != target_chat_id:
        return False

    chat_type = getattr(msg_chat, "type", None)
    if chat_type not in (ChatType.GROUP, ChatType.SUPERGROUP, "group", "supergroup"):
        return False

    settings = getattr(ctx, "settings", None)
    return chat_allowed(settings, target_chat_id, is_private=False)


def build_rank_content(
    ctx: AppContext, chat_id: int, chat_title: str, horizon: str = "week"
) -> tuple[str, InlineKeyboardMarkup]:
    """Construct group activity leaderboard markup and period toggle buttons (weekly / monthly / all-time)."""
    now = int(time.time())
    if horizon == "week":
        since = now - 7 * 86400
        title_suffix = i18n_t("rank_title_suffix_week")
    elif horizon == "month":
        since = now - 30 * 86400
        title_suffix = i18n_t("rank_title_suffix_month")
    else:
        since = 0
        title_suffix = i18n_t("rank_title_suffix_all")

    roster = ctx.store.profiles.active_messages_window(chat_id, since, 10)

    lines = [
        i18n_t("rank_title_header", title=card_html(ctx, chat_title), suffix=title_suffix),
        _DIVIDER,
    ]
    if not roster:
        lines.append(i18n_t("rank_empty_roster"))
    else:
        for idx, person in enumerate(roster, start=1):
            medal = _RANK_MEDALS[idx - 1] if idx <= 3 else f"{idx}."
            name = card_html(ctx, person.get("name") or i18n_t("quote_someone"))
            cnt = int(person.get("msg_count") or 0)
            raw_b = count_bucket(cnt)
            b_key = _COUNT_BUCKET_KEYS.get(raw_b)
            bucket = i18n_t(b_key) if b_key else raw_b
            lines.append(
                i18n_t("rank_item_format", medal=medal, name=name, count=f"{cnt:,}", bucket=bucket)
            )

    lines.extend(
        [
            _DIVIDER,
            i18n_t("rank_whoami_hint"),
        ]
    )

    def _btn(h: str, label: str) -> InlineKeyboardButton:
        prefix = "✅ " if horizon == h else ""
        return InlineKeyboardButton(text=f"{prefix}{label}", callback_data=f"rnk:{chat_id}:{h}")

    row = [
        _btn("week", i18n_t("btn_rank_week")),
        _btn("month", i18n_t("btn_rank_month")),
        _btn("all", i18n_t("btn_rank_all")),
    ]
    row_nav = [
        InlineKeyboardButton(text=i18n_t("btn_back_to_hub"), callback_data=f"hub:home:{chat_id}"),
        InlineKeyboardButton(text=i18n_t("btn_close"), callback_data=f"pnl:close:{chat_id}"),
    ]
    kb = InlineKeyboardMarkup(inline_keyboard=[row, row_nav])
    return "\n".join(lines), kb


@router.message(Command("rank", "top", "leaderboard"))
async def on_rank(message: Message, ctx: AppContext) -> None:
    """Query member chat activity leaderboard (weekly by default; pure local query with zero LLM cost)."""
    if message.chat.type == ChatType.PRIVATE:
        await message.reply(i18n_t("rank_group_only_hint"))
        return
    chat_id = message.chat.id
    chat_title = message.chat.title or i18n_t("label_this_group")
    user_lang = getattr(message.from_user, "language_code", None) if message.from_user else None
    set_context_locale(chat_settings.effective_locale(ctx.store, chat_id, user_lang))
    text, kb = build_rank_content(ctx, chat_id, chat_title, horizon="week")
    await message.reply(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data.startswith("rnk:"))
async def on_rank_callback(query: CallbackQuery, ctx: AppContext) -> None:
    """Handle leaderboard period toggle button callback (rnk:<chat_id>:<week|month|all>)."""
    parts = (query.data or "").split(":")
    if len(parts) != 3:
        with contextlib.suppress(Exception):
            await query.answer(i18n_t("rank_denied_alert"), show_alert=True)
        return
    try:
        chat_id = int(parts[1])
        user_lang = getattr(query.from_user, "language_code", None) if query.from_user else None
        set_context_locale(chat_settings.effective_locale(ctx.store, chat_id, user_lang))
    except (ValueError, TypeError):
        with contextlib.suppress(Exception):
            await query.answer(i18n_t("rank_denied_alert"), show_alert=True)
        return

    horizon = parts[2]
    if horizon not in _RANK_HORIZONS:
        with contextlib.suppress(Exception):
            await query.answer(i18n_t("rank_denied_alert"), show_alert=True)
        return

    if not is_group_chat(chat_id) or not leaderboard_callback_allowed(query, ctx, chat_id):
        with contextlib.suppress(Exception):
            await query.answer(i18n_t("rank_denied_alert"), show_alert=True)
        return

    chat_title = i18n_t("label_this_group")
    target_msg = getattr(query, "message", None)
    if target_msg and hasattr(target_msg, "chat") and target_msg.chat:
        chat_title = getattr(target_msg.chat, "title", "") or i18n_t("label_this_group")

    text, kb = build_rank_content(ctx, chat_id, chat_title, horizon=horizon)
    if target_msg and hasattr(target_msg, "edit_text"):
        with contextlib.suppress(Exception):
            await target_msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
    h_label = {
        "week": i18n_t("rank_title_suffix_week"),
        "month": i18n_t("rank_title_suffix_month"),
        "all": i18n_t("rank_title_suffix_all"),
    }.get(horizon, i18n_t("rank_label_default"))
    await query.answer(i18n_t("toast_switched_horizon", label=h_label))



