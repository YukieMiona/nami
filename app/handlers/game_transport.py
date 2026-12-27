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

from ..db.messages import statement_kind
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
from ..messages import is_statement
from .games import render_rps_reply


def _roll(message: Any) -> Any:
    """Only a new roll has an outcome and changes the excitement of the chat."""
    dice = getattr(message, "dice", None)
    return dice if dice is not None and is_statement(message) else None


def render_dice_turn_annotation(turn: Any) -> str | None:
    """提取并渲染 Telegram 原生骰子动效赛果注解，包含动效时返回带注解的文本。"""
    dice_obj = _roll(getattr(turn, "message", None))
    if dice_obj is None:
        return None
    emoji = getattr(dice_obj, "emoji", "") or "🎲"
    val = int(getattr(dice_obj, "value", 0) or 0)
    outcome = describe_dice_outcome(emoji, val)
    base_stored = getattr(turn, "stored", "") or i18n_t("quote_dice")
    return base_stored + i18n_t("tag_dice_outcome", outcome=outcome) if outcome else base_stored


def get_dice_arousal_stimulus(message: Any) -> float:
    """计算 Telegram 原生动效骰子对群聊情绪的刺激增量。"""
    msg_dice = _roll(message)
    if msg_dice is None:
        return 0.0
    emoji = getattr(msg_dice, "emoji", "") or "🎲"
    val = int(getattr(msg_dice, "value", 0) or 0)
    return 0.08 if is_high_excitement_dice(emoji, val) else 0.0


# An invitation: a clause of the name of the game and words of an invitation only. So a clause about the game is none
# ("什么是猜拳", "how do you play rock paper scissors").
_RPS_INVITE_RE = re.compile(
    r"(?:要不|不如|那|就|要|想|来|來|再|玩|一起|陪我|和我|跟我|我们|我們|咱们|咱|我|你|一局|一把|一盘|一盤|个|個)*"
    r"(?:猜拳|石头剪刀布|剪刀石头布|石頭剪刀布|剪刀石頭布)(?:吗|嗎|吧|么|嘛|不|呀|啊|呗|啦|喽|哦|呢|好|怎么样|怎麼樣|如何|一局|一把|一盘|一盤)*"
    r"|(?:(?:hey|ok|okay|so|then|let's|lets|let us|shall we|can we|could we|do you want to|want to|wanna|why not|how about|up for|play|playing"
    r"|a game of|a round of|some|we|you|another) *)*rock[ ,-]*paper[ ,-]*scissors(?: *(?:with me|again|now|together|then))*"
    r"|(?:(?:ねえ|ねぇ|じゃあ|一緒に|もう一回|また|今から)[ 、]*)*(?:じゃんけん|ジャンケン)"
    r"(?:しよう?|しようよ|しようか|する|やろう?|やろうよ|しない|しませんか|しましょう|ぽん|ポン)?",
    re.IGNORECASE,
)
_RPS_REFUSE_RE = re.compile(
    r"不玩|不猜|不来|不來|不想|不要|不了|别玩|別玩|别再|別再|算了|下次吧|改天|没兴趣|沒興趣|才不|\b(?:no thanks|no way|nope|nah|not now|don't|later)\b|^no\b(?! (?:problem|worries))|しない|やめ|無理|また今度", re.IGNORECASE
)
# A mood sign at the end is no part of a clause: an emoji, or a word in brackets. The pattern reads the reversed clause:
# with "$" behind the repeat, a line of 50 brackets took 20 seconds.
_RPS_MOOD_RE = re.compile(r"(?:[）)][^（）()]*[（(]|\W)*")
# An invitation holds for the next lines of the chat and for some minutes.
_RPS_INVITE_LINES = 4
_RPS_INVITE_SECONDS = 300.0


def _rps_open(ctx: Any, chat_id: int, message_id: int, now: float) -> bool:
    """In a private chat: did she or the member propose the game just before, and nobody refused since?"""
    if ctx is None:
        return False
    for row in reversed(ctx.store.messages.recent(chat_id, _RPS_INVITE_LINES + 1)):
        if int(row.get("message_id") or 0) == message_id or not statement_kind(row.get("kind")):
            continue
        if now - float(row.get("ts") or 0) > _RPS_INVITE_SECONDS:
            return False
        # The form "want not want" (X, the negation, X) is a question, and no refusal.
        line = re.sub(r"(\w)不\1", r"\1", str(row.get("text") or "").replace("’", "'"))
        for clause in reversed(re.split(r"[。，！？!?~～\n]+|, (?!paper|scissors)|\. ", line)):
            end = len(clause) - len(_RPS_MOOD_RE.match(clause[::-1]).group())
            clause, mood = clause[:end].strip(" 、…"), clause[end:]
            if _RPS_REFUSE_RE.search(mood):
                return False
            if _RPS_INVITE_RE.fullmatch(clause):
                return True
            if _RPS_REFUSE_RE.search(clause):
                return False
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
    if not clean_text or not is_statement(message):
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
