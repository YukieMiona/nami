"""Game moves and dice in the chat transport.

The reply path calls these functions:
- the outcome note of a Telegram dice, and the arousal that a dice adds;
- the instant game moves (idiom chain, number bomb, rock-paper-scissors).

The game rules are in app.game. The game commands are in app.handlers.games.
"""

from __future__ import annotations

import contextlib
import re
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


# An invitation to the game. A question about it ("猜拳是什么意思") is not one.
_RPS_INVITE_RE = re.compile(
    r"(?:来|玩|一起|陪我|再)[^\s，,。？?！!]{0,4}(?:猜拳|石头剪刀布|剪刀石头布)|(?:猜拳|石头剪刀布|剪刀石头布)(?:吗|吧|么|嘛|[！!]|$)"
    r"|(?:來|玩|一起)[^\s，,。？?！!]{0,4}(?:猜拳|剪刀石頭布)|(?:猜拳|剪刀石頭布)(?:嗎|吧|[！!]|$)"
    r"|(?:play|start|up for)\b.{0,12}\brock[ ,-]*paper[ ,-]*scissors|(?:じゃんけん|ジャンケン)(?:しよ|する|やろ|[！!]|$)",
    re.IGNORECASE,
)
_RPS_REFUSE_RE = re.compile(
    r"不玩|不猜|不来|不來|不想|不要|别玩|別玩|算了|下次|\bno\b|\bnot\b|don't|later|しない|やめ|また今度", re.IGNORECASE
)
# An invitation holds for the next lines of the chat and for some minutes.
_RPS_INVITE_LINES = 4
_RPS_INVITE_SECONDS = 300.0


def _rps_open(ctx: Any, chat_id: int, message_id: int, now: float) -> bool:
    """In a private chat: did she or the member propose the game just before, and nobody refused since?"""
    if ctx is None:
        return False
    for row in reversed(ctx.store.messages.recent(chat_id, _RPS_INVITE_LINES + 1)):
        if int(row.get("message_id") or 0) == message_id:
            continue
        line = str(row.get("text") or "").strip()
        if now - float(row.get("ts") or 0) > _RPS_INVITE_SECONDS or _RPS_REFUSE_RE.search(line):
            return False
        if _RPS_INVITE_RE.search(line):
            return True
    return False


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
    ctx: Any = None,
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
    # A private line is always direct, and `布` or `paper` can be the answer to a question of hers.
    if gesture and not is_group and "猜拳" not in clean_text and not _rps_open(
        ctx, chat_id, int(getattr(message, "message_id", 0) or 0), now
    ):
        return False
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
