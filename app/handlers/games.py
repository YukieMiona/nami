"""Pure game command handlers and game UI builders.

Transport module for casual game commands (wordplay idiom, guess number,
daily fortune, choose helper) and entertainment drawer card.
Domain logic remains in app.game.
"""

from __future__ import annotations

import html
import random
from datetime import datetime
from typing import TYPE_CHECKING

from aiogram.filters import CommandObject
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from .. import i18n
from ..config import local_zone
from ..game import (
    get_daily_fortune,
    get_guess_manager,
    get_wordplay_manager,
)
from ..messages import actor_id
from ..names import mentions_muted
from ..quotes import user_name
from .cards import card_html, card_names

if TYPE_CHECKING:
    from ..handlers import AppContext

_DIVIDER = "────────────────"


def build_fun_hub_content(
    ctx: AppContext, chat_id: int, user_id: int
) -> tuple[str, InlineKeyboardMarkup]:
    """Build entertainment drawer card content (wordplay, daily fortune, quick play)."""
    settings = getattr(ctx, "settings", None)
    local_now = datetime.now(local_zone(settings))
    date_str = local_now.strftime("%Y-%m-%d")
    seed_ver = getattr(settings, "fortune_seed_version", "") if settings else ""
    raw_fortune = get_daily_fortune(user_id, date_str, seed_ver) if user_id else None
    fortune = _localize_fortune(raw_fortune) if raw_fortune else None

    lines = [
        i18n.t("game_hub_title"),
        _DIVIDER,
    ]
    if fortune:
        lines.extend(
            [
                i18n.t("game_hub_fortune_title", date=date_str),
                i18n.t("game_hub_fortune_tier", tier=html.escape(str(fortune["tier"])), score=fortune["score"]),
                i18n.t("game_hub_fortune_good_bad", good=html.escape(str(fortune["good"])), bad=html.escape(str(fortune["bad"]))),
                _DIVIDER,
            ]
        )
    lines.extend(
        [
            i18n.t("game_hub_rules_title"),
            i18n.t("game_hub_rule_idiom"),
            i18n.t("game_hub_rule_guess"),
            i18n.t("game_hub_rule_fortune"),
            i18n.t("game_hub_rule_choose"),
            i18n.t("game_hub_rule_dice"),
        ]
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=i18n.t("game_btn_fortune"), callback_data=f"hub:fortune:{chat_id}"
                ),
                InlineKeyboardButton(text=i18n.t("game_btn_idiom"), callback_data=f"hub:idiom:{chat_id}"),
                InlineKeyboardButton(
                    text=i18n.t("game_btn_rank"), callback_data=f"hub:game_rank:{chat_id}"
                ),
            ],
            [
                InlineKeyboardButton(text=i18n.t("btn_back_to_hub"), callback_data=f"hub:home:{chat_id}"),
                InlineKeyboardButton(text=i18n.t("btn_close"), callback_data=f"pnl:close:{chat_id}"),
            ],
        ]
    )
    return "\n".join(lines), kb


async def on_game_command(
    message: Message, ctx: AppContext, command: CommandObject | None = None
) -> None:
    """Manage idiom solitaire game lifecycle (/game or /game stop)."""
    chat_id = message.chat.id
    mgr = get_wordplay_manager()
    args = (command.args or "").strip().lower() if command else ""

    if args in ("stop", "end", "quit", "结束", "退出"):
        sess = mgr.get_session(chat_id)
        if sess:
            summary = sess.finalize_summary(muted=card_names(ctx))
            mgr.stop_game(chat_id)
            await message.reply(summary, parse_mode="HTML")
        else:
            await message.reply(i18n.t("game_idiom_not_running"))
        return

    if args in ("rank", "top", "board", "排行", "排行榜", "积分"):
        leaders = mgr.get_leaderboard(chat_id, muted=card_names(ctx))
        if not leaders:
            await message.reply(i18n.t("game_idiom_no_scores"))
            return
        medals = ("🥇", "🥈", "🥉", "4️⃣", "5️⃣")
        lines = [i18n.t("game_idiom_rank_title"), _DIVIDER]
        for idx, item in enumerate(leaders):
            medal = medals[idx] if idx < len(medals) else "•"
            lines.append(
                i18n.t(
                    "game_idiom_rank_item",
                    medal=medal,
                    name=html.escape(str(item["name"])),
                    score=item["score"],
                )
            )
        await message.reply("\n".join(lines), parse_mode="HTML")
        return

    sess = mgr.get_session(chat_id)
    if sess:
        await message.reply(
            i18n.t(
                "game_idiom_running_hint",
                word=sess.current_word,
                streak=sess.streak,
                last_char=sess.current_word[-1],
            ),
            parse_mode="HTML",
        )
        return

    muted = card_names(ctx)
    # With no word from the member, the game takes the first of its own words that has no muted name.
    start_word = args if len(args) == 4 else next((w for w in ("心旷神怡", "一马当先") if not mentions_muted(w, muted)), "")
    if not start_word or mentions_muted(start_word, muted):
        await message.reply(i18n.t("game_idiom_invalid_length"))
        return
    sess = mgr.start_game(chat_id, start_word, muted=muted)
    await message.reply(
        i18n.t(
            "game_idiom_started_hint",
            word=sess.current_word,
            last_char=sess.current_word[-1],
        ),
        parse_mode="HTML",
    )


async def on_guess_command(
    message: Message, ctx: AppContext, command: CommandObject | None = None
) -> None:
    """Manage guess number game lifecycle (/guess or /guess stop or /guess 200)."""
    chat_id = message.chat.id
    gm = get_guess_manager()
    args = (command.args or "").strip().lower() if command else ""

    if args in ("stop", "end", "quit", "结束", "退出"):
        if gm.stop_game(chat_id):
            await message.reply(i18n.t("game_guess_stopped"))
        else:
            await message.reply(i18n.t("game_guess_not_running"))
        return

    sess = gm.get_session(chat_id)
    if sess:
        await message.reply(
            i18n.t(
                "game_guess_running_hint",
                low=sess.low,
                high=sess.high,
            ),
            parse_mode="HTML",
        )
        return

    max_val = 100
    if args.isdecimal():
        value = 0
        for digit in args:
            value = value * 10 + int(digit)
            if value >= 1000:
                break
        if value >= 10:
            max_val = min(1000, value)

    sess = gm.start_game(chat_id, max_val)
    await message.reply(
        i18n.t(
            "game_guess_started_hint",
            max_val=sess.max_val,
        ),
        parse_mode="HTML",
    )



_FORTUNE_TIER_EN: dict[str, str] = {
    "🌟 大吉": "🌟 Great Blessing",
    "✨ 中吉": "✨ Middle Blessing",
    "🌤️ 小吉": "🌤️ Small Blessing",
    "🌤️ 吉": "🌤️ Blessing",
    "☁️ 平签": "☁️ Neutral",
    "🌧️ 末吉": "🌧️ Future Blessing",
    "⚡ 避坑": "⚡ Misfortune Warning",
    "大吉": "Great Blessing",
    "中吉": "Middle Blessing",
    "小吉": "Small Blessing",
    "吉": "Blessing",
    "平签": "Neutral",
    "平": "Neutral",
    "末吉": "Future Blessing",
    "避坑": "Misfortune Warning",
    "凶": "Misfortune",
}

_FORTUNE_LUCK_EN: dict[str, str] = {
    # _DO_LIST from app.game
    "整理桌面": "Tidying desk",
    "喝杯热茶": "Drinking hot tea",
    "听首老歌": "Listening to old songs",
    "摸鱼看番": "Slacking off and watching anime",
    "提前打卡": "Clocking out early",
    "写写代码": "Writing code",
    "散步放空": "Walking and daydreaming",
    "吃顿好的": "Eating good food",
    "早点休息": "Resting early",
    "给好友发表情包": "Sending stickers to friends",
    "研究新数码": "Checking new gadgets",
    # _DONT_LIST from app.game
    "周五部署": "Deploying on Friday",
    "熬夜冲浪": "Late-night browsing",
    "生闷气": "Bottling up anger",
    "冲动下单": "Impulse buying",
    "立未经验证的flag": "Making unverified bets",
    "无意义内耗": "Pointless overthinking",
    "空腹喝冰饮": "Iced drinks on empty stomach",
    "跟杠精争辩": "Arguing with trolls",
    "喝咖啡过量": "Excessive caffeine",
    "拖延关键事务": "Procrastinating on priorities",
    # common fallbacks
    "摸鱼": "Slacking off",
    "加班": "Overtime work",
}

_FORTUNE_DESC_EN: dict[str, str] = {
    "气运如虹，诸事顺遂，今天适合尝试一直想做的事！": "Radiant fortune, everything goes smoothly. Perfect day for long-desired attempts!",
    "心情明媚，贵人相助，会有意想不到的微小惊喜。": "Bright mood with helpful companions, expect delightful small surprises.",
    "平淡安稳，日常闲适，泡一杯热茶享受当下吧。": "Peaceful and steady routine, brew a cup of hot tea and enjoy the moment.",
    "波澜不惊，宜守不宜燥，按部就班即可稳步推进。": "Quiet waters, keep calm and steady. Proceed step by step for solid progress.",
    "略有波折，多喝温水，出门前检查随身物品哦。": "Minor ripples, stay hydrated and double check belongings before leaving.",
    "宜静心修养，凡事三思，远离杠精保平安。": "Rest your mind, think twice on everything, and steer clear of arguments.",
}

def _localize_fortune(fortune: dict[str, str | int], locale: str | None = None) -> dict[str, str | int]:
    """Localize fortune payload fields if active locale is English."""
    from ..i18n import normalize_locale
    loc = normalize_locale(locale)
    if loc != "en":
        return fortune
    tier_zh = str(fortune.get("tier", ""))
    good_zh = str(fortune.get("good", ""))
    bad_zh = str(fortune.get("bad", ""))
    desc_zh = str(fortune.get("desc", ""))

    tier_en = _FORTUNE_TIER_EN.get(tier_zh, tier_zh)
    good_en = _FORTUNE_LUCK_EN.get(good_zh, good_zh)
    bad_en = _FORTUNE_LUCK_EN.get(bad_zh, bad_zh)
    desc_en = _FORTUNE_DESC_EN.get(desc_zh, desc_zh)

    return {
        "score": fortune.get("score", 50),
        "tier": tier_en,
        "good": good_en,
        "bad": bad_en,
        "desc": desc_en,
    }

async def on_fortune_command(message: Message, ctx: AppContext) -> None:
    """Query daily fortune and divination hash (/fortune or /jrrp)."""
    uid = actor_id(message)
    if not uid:
        await message.reply(i18n.t("game_fortune_no_user"))
        return
    settings = getattr(ctx, "settings", None)
    local_now = datetime.now(local_zone(settings))
    date_str = local_now.strftime("%Y-%m-%d")
    seed_ver = getattr(settings, "fortune_seed_version", "") if settings else ""
    raw_fortune = get_daily_fortune(uid, date_str, seed_ver)
    fortune = _localize_fortune(raw_fortune)
    caller_name = user_name(message.from_user) or i18n.t("game_fortune_default_user")

    lines = [
        i18n.t("game_fortune_title", name=card_html(ctx, caller_name), date=date_str),
        _DIVIDER,
        i18n.t("game_fortune_tier_score", tier=html.escape(str(fortune["tier"])), score=fortune["score"]),
        i18n.t("game_fortune_desc", desc=html.escape(str(fortune["desc"]))),
        _DIVIDER,
        i18n.t("game_fortune_good_bad", good=html.escape(str(fortune["good"])), bad=html.escape(str(fortune["bad"]))),
        i18n.t("game_fortune_footer"),
    ]
    await message.reply("\n".join(lines), parse_mode="HTML")


async def on_choose_command(
    message: Message, ctx: AppContext, command: CommandObject | None = None
) -> None:
    """Quick random option selection helper (/choose or /pick option1 option2 ...)."""
    args = (command.args or "").strip() if command else ""
    if not args:
        words = (message.text or "").split(maxsplit=1)
        args = words[1].strip() if len(words) > 1 else ""

    if not args:
        await message.reply(
            i18n.t("game_choose_usage"),
            parse_mode="HTML",
        )
        return

    delimiters = [",", "，", "、", "/", "|"]
    norm_text = args
    for d in delimiters:
        norm_text = norm_text.replace(d, " ")
    options = [opt.strip() for opt in norm_text.split() if opt.strip()]

    if len(options) == 1:
        await message.reply(
            i18n.t("game_choose_single", option=html.escape(options[0])),
            parse_mode="HTML",
        )
        return

    chosen = random.choice(options)
    comment_keys = [
        "game_choose_comment_1",
        "game_choose_comment_2",
        "game_choose_comment_3",
        "game_choose_comment_4",
        "game_choose_comment_5",
    ]
    chosen_key = random.choice(comment_keys)
    comment = i18n.t(chosen_key)
    await message.reply(
        i18n.t(
            "game_choose_result",
            chosen=html.escape(chosen),
            comment=comment,
        ),
        parse_mode="HTML",
    )


def render_rps_reply(
    user_choice: str, bot_choice: str, result: str, comment: str
) -> str:
    """Render localized rock-paper-scissors duel message."""
    return i18n.t(
        "game_rps_battle",
        user_choice=user_choice,
        bot_choice=bot_choice,
        result=result,
        comment=comment,
    )


__all__ = [
    "build_fun_hub_content",
    "on_choose_command",
    "on_fortune_command",
    "on_game_command",
    "on_guess_command",
    "render_rps_reply",
]


localize_fortune = _localize_fortune
