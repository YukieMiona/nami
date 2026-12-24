"""Game moves and dice in the chat transport.

The reply path calls these functions:
- the outcome note of a Telegram dice, and the arousal that a dice adds;
- the instant game moves (idiom chain, number bomb, rock-paper-scissors).

The game rules are in app.game. The game commands are in app.handlers.games.
"""

from __future__ import annotations

import contextlib
from typing import Any

from aiogram.types import Message

from ..game import (
    describe_dice_outcome,
    get_guess_manager,
    get_wordplay_manager,
    is_high_excitement_dice,
    normalize_rps_choice,
    play_rock_paper_scissors,
)
from ..i18n import current_locale
from ..i18n import t as i18n_t
from .games import render_rps_reply


def render_dice_turn_annotation(turn: Any) -> str | None:
    """提取并渲染 Telegram 原生骰子动效赛果注解，包含动效时返回带注解的文本。"""
    msg = getattr(turn, "message", None)
    dice_obj = getattr(msg, "dice", None) if msg is not None else None
    if dice_obj is None:
        return None
    emoji = getattr(dice_obj, "emoji", "") or "🎲"
    val = int(getattr(dice_obj, "value", 0) or 0)
    outcome = describe_dice_outcome(emoji, val)
    base_stored = getattr(turn, "stored", "") or i18n_t("quote_dice")
    return base_stored + i18n_t("tag_dice_outcome", outcome=outcome) if outcome else base_stored


def get_dice_arousal_stimulus(message: Any) -> float:
    """计算 Telegram 原生动效骰子对群聊情绪的刺激增量。"""
    msg_dice = getattr(message, "dice", None)
    if msg_dice is None:
        return 0.0
    emoji = getattr(msg_dice, "emoji", "") or "🎲"
    val = int(getattr(msg_dice, "value", 0) or 0)
    return 0.08 if is_high_excitement_dice(emoji, val) else 0.0


async def handle_instant_game_move(
    *,
    message: Message,
    state: Any,
    text: str,
    chat_id: int,
    is_group: bool,
    direct: bool,
    user: Any,
    now: float,
) -> bool:
    """处理即时休闲游戏收发与状态流转，包括成语接龙、数字炸弹与猜拳互动。"""
    clean_text = text.strip() if text else ""
    if not clean_text:
        return False

    # 1. 活跃成语接龙游戏判定（4字汉字）
    if is_group and len(clean_text) == 4:
        wm = get_wordplay_manager()
        sess = wm.get_session(chat_id)
        if sess and sess.is_active:
            p_name = getattr(user, "full_name", None) or getattr(user, "first_name", None) or i18n_t("quote_someone")
            ok_move, game_reply = sess.accept_move(clean_text, player_name=p_name)
            if ok_move or game_reply:
                uid = getattr(user, "id", 0) if user else 0
                if ok_move and uid:
                    wm.record_score(chat_id, uid, p_name, 1)
                with contextlib.suppress(Exception):
                    await message.reply(game_reply, parse_mode="HTML")
                    state.pacing.note_reply(direct=False)
                return True

    # 2. 活跃数字炸弹游戏判定（纯数字）
    if is_group and len(clean_text) <= 4 and clean_text.isdecimal():
        gm = get_guess_manager()
        sess_g = gm.get_session(chat_id)
        if sess_g and sess_g.is_active:
            val = int(clean_text)
            p_name = getattr(user, "full_name", None) or getattr(user, "first_name", None) or i18n_t("quote_someone")
            valid, reply_text, is_boom = sess_g.guess(val, player_name=p_name)
            if valid:
                if is_boom:
                    gm.stop_game(chat_id)
                with contextlib.suppress(Exception):
                    await message.reply(reply_text, parse_mode="HTML")
                    state.pacing.note_reply(direct=False)
                return True

    # 3. 猜拳即时互动（收紧群聊触发门禁，防止抢占日常未点名交流）
    gesture = normalize_rps_choice(clean_text)
    clean_lower = clean_text.lower().strip()
    is_explicit_rps = (
        "猜拳" in clean_text
        or clean_text in ("石头", "剪刀", "布", "✊", "✌️", "🖐️")
        or clean_lower in ("rock", "scissors", "paper", "rps")
    )
    if gesture and (direct or is_explicit_rps):
        loc = current_locale()
        rps_result = play_rock_paper_scissors(gesture, locale=loc)
        reply_msg = render_rps_reply(
            user_choice=rps_result["user_choice"],
            bot_choice=rps_result["bot_choice"],
            result=rps_result["result"],
            comment=rps_result["comment"],
        )
        with contextlib.suppress(Exception):
            await message.reply(reply_msg, parse_mode="HTML")
            state.pacing.note_reply(direct=False)
        return True

    return False
