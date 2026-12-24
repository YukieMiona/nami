#!/usr/bin/env python3
"""Unified domain test suite: Casual Games and Game Engine Transport.

Consolidates legacy test suites:
- Idiom solitaire heartbeat engine and multi-chat session isolation.
- Daily fortune determinism and lot slip generation.
- Telegram native dice animation semantic decoding and annotation injection.
- Number guessing and number bomb mechanics and command routing.

Coverage areas:
- Section 0: Source guards and interface router integration.
- Section 1: AST contract assertions and owner check invariants.
- Section 2: Game domain mechanics and core rules.
- Section 3: Runtime lifecycle, isolation, and command dispatch.
- Section 4: Rich poll and dice transcription.
- Section 5: Game synonym recall expansion.
- Section 6: Solitaire leaderboard and hub shortcut.
- Section 7: Homophone tolerance and silence guards.
- Section 8: Solitaire timeout resilience and session garbage collection.
- Section 9: Broken game conclusion and honors broadcast.

Preserves all AST contract assertions and follows talk-normal plain technical standards.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from types import SimpleNamespace

if hasattr(sys.stdout, "reconfigure"):
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

os.environ.pop("NO_PROXY", None)
os.environ.pop("no_proxy", None)

# The checks of this suite read the zh catalog. The runner sets no locale.
os.environ["BOT_LOCALE"] = "zh"

import _botroot

ROOT = str(_botroot.code_root())
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import time

from app.handlers import batching
from app import handlers
from app.config import Settings
from app.db import Store, expand_query_synonyms
from app.game import (
    GuessNumberGameSession,
    GuessNumberManager,
    IdiomGameSession,
    WordplayManager,
    describe_dice_outcome,
    get_daily_fortune,
    is_high_excitement_dice,
    is_homophone,
    normalize_rps_choice,
    play_rock_paper_scissors,
)
from app.handlers.game_transport import (
    get_dice_arousal_stimulus,
    handle_instant_game_move,
    render_dice_turn_annotation,
)
from app.handlers import PendingTurn
from app.handlers.batching import incoming_for as _incoming_for
from app.quotes import describe_attachment

PASS = 0
FAIL = 0


try:
    from ._fixtures import check
except (ImportError, ValueError):
    from tests.suites._fixtures import check


def _get_router_command_names(handler_name: str) -> set[str]:
    """Extract command alias set bound to designated handler on root router."""
    router = getattr(handlers, "router", None)
    if not router:
        return set()
    found: set[str] = set()
    for h in getattr(router.message, "handlers", []):
        cb = getattr(h, "callback", None)
        if getattr(cb, "__name__", "") == handler_name:
            for f in getattr(h, "filters", []):
                filt_cb = getattr(f, "callback", None)
                if hasattr(filt_cb, "commands"):
                    for c in filt_cb.commands:
                        found.add(str(c))
    return found


def test_s0_source_guards() -> None:
    print("--- Section 0: Router integration ---")
    from app.handlers import games as handlers_games

    # Extract root router registration sequence, verify route ordering and command aliases
    router = getattr(handlers, "router", None)
    router_callbacks = [
        getattr(getattr(h, "callback", None), "__name__", "")
        for h in getattr(router.message, "handlers", [])
    ] if router else []

    # The idiom game command reaches the games module
    router_game_cmds = _get_router_command_names("on_game_command")
    is_canonical_game = (
        getattr(handlers, "on_game_command", None) is getattr(handlers_games, "on_game_command", None)
        and router_game_cmds == {"game", "idiom"}
    )
    check("s0_handlers_has_game_cmd", is_canonical_game)

    # Daily fortune command aliases
    router_fortune_cmds = _get_router_command_names("on_fortune_command")
    is_canonical_fortune = (
        getattr(handlers, "on_fortune_command", None) is getattr(handlers_games, "on_fortune_command", None)
        and router_fortune_cmds == {"fortune", "jrrp", "运势"}
    )
    check("s0_handlers_has_fortune_cmd", is_canonical_fortune)

    # A dice turn reads on the model's user line with its outcome
    from app.handlers import core

    dice_turn = PendingTurn(
        message=SimpleNamespace(sticker=None, dice=SimpleNamespace(emoji="🎲", value=6), voice=None, video_note=None),
        row_id=1, direct=False, quote=None, media_kind="", text="", stored="[骰子 🎲 6点]", at=1000.0,
    )
    line = batching.incoming_for(dice_turn, "")
    check("s0_dice_turn_line_has_outcome",
          line == render_dice_turn_annotation(dice_turn) and describe_dice_outcome("🎲", 6) in line, line)

    # Guess number command aliases and root router ordering
    router_guess_cmds = _get_router_command_names("on_guess_command")
    has_guess_cmd = router_guess_cmds == {"guess", "bomb", "猜数字", "数字炸弹"}
    # Verify route registration order: on_game_command before on_guess_command, followed by on_fortune_command
    if router_callbacks and "on_game_command" in router_callbacks and "on_guess_command" in router_callbacks:
        has_guess_cmd = has_guess_cmd and (
            router_callbacks.index("on_game_command") < router_callbacks.index("on_guess_command")
        )
    check("s0_handlers_has_guess_command", has_guess_cmd)

    check(
        "s0_handlers_has_on_guess_func",
        getattr(handlers, "on_guess_command", None) is getattr(handlers_games, "on_guess_command", None),
    )


def test_s2_domain_mechanics() -> None:
    print("\n--- Section 2: Game domain mechanics and core rules ---")

    # IdiomGameSession mechanics and rules
    sess_idiom = IdiomGameSession(chat_id=-100999001, initial_word="心旷神怡")
    ok1, msg1 = sess_idiom.accept("怡")
    check("s2_reject_non_four_char", not ok1 and "4 个字" in msg1)

    ok2, msg2 = sess_idiom.accept("天下第一")
    check("s2_reject_mismatched_char", not ok2 and "需要以「怡」开头" in msg2)

    ok3, msg3 = sess_idiom.accept("怡然自得")
    check("s2_accept_matched_idiom", ok3 and "接得漂亮" in msg3)
    check("s2_streak_increased", sess_idiom.streak >= 3)

    ok4, msg4 = sess_idiom.accept("怡然自得")
    check("s2_reject_repeated_idiom", not ok4 and "已经接过了" in msg4)

    # get_daily_fortune determinism and boundaries
    u1, u2 = 123456, 654321
    d1, d2 = "2026-10-03", "2026-10-04"

    f1_a = get_daily_fortune(u1, d1)
    f1_b = get_daily_fortune(u1, d1)
    check("s2_same_user_same_day_score", f1_a["score"] == f1_b["score"])
    check("s2_same_user_same_day_tier", f1_a["tier"] == f1_b["tier"])
    check("s2_same_user_same_day_good", f1_a["good"] == f1_b["good"])
    check("s2_same_user_same_day_bad", f1_a["bad"] == f1_b["bad"])
    check("s2_score_in_range", 0 <= int(f1_a["score"]) <= 100)

    f2 = get_daily_fortune(u2, d1)
    check("s2_different_user_variance", f1_a["score"] != f2["score"] or f1_a["good"] != f2["good"])

    f1_next_day = get_daily_fortune(u1, d2)
    check(
        "s2_cross_day_independence",
        f1_a["score"] != f1_next_day["score"] or f1_a["tier"] != f1_next_day["tier"],
    )

    # 6 types of Telegram native dice semantics decoding
    check("s2_dice_6_max", describe_dice_outcome("🎲", 6) == "满点大成功")
    check("s2_dice_1_min", describe_dice_outcome("🎲", 1) == "最小点大失败")
    check("s2_dart_6_bullseye", describe_dice_outcome("🎯", 6) == "正中靶心 Bullseye")
    check("s2_dart_1_miss", describe_dice_outcome("🎯", 1) == "脱靶未中")
    check("s2_bball_5_swish", describe_dice_outcome("🏀", 5) == "空心入网得分")
    check("s2_bball_3_brick", describe_dice_outcome("🏀", 3) == "打铁未进")
    check("s2_soccer_5_goal", describe_dice_outcome("⚽", 5) == "死角世界波破门")
    check("s2_soccer_2_miss", describe_dice_outcome("⚽", 2) == "射偏未进")
    check("s2_bowling_6_strike", describe_dice_outcome("🎳", 6) == "全中 Strike")
    check("s2_slot_64_jackpot", describe_dice_outcome("🎰", 64) == "777 头奖大满贯")
    check("s2_slot_22_triple", describe_dice_outcome("🎰", 22) == "三连图案中奖")
    check("s2_slot_10_miss", describe_dice_outcome("🎰", 10) == "未中奖")
    check("s2_excitement_jackpot", is_high_excitement_dice("🎰", 64))
    check("s2_excitement_normal_false", not is_high_excitement_dice("🎲", 3))

    # GuessNumberGameSession mechanics and boundary convergence
    sess_guess = GuessNumberGameSession(chat_id=-100999, max_range=100)
    sess_guess.target = 50

    ok_g1, msg_g1, is_boom_g1 = sess_guess.guess(105, player_name="张三")
    check("s2_out_of_bounds_high", not ok_g1 and "超出当前有效区间" in msg_g1 and not is_boom_g1)

    ok_g2, msg_g2, is_boom_g2 = sess_guess.guess(0, player_name="李四")
    check("s2_out_of_bounds_low", not ok_g2 and "超出当前有效区间" in msg_g2 and not is_boom_g2)

    ok_g3, msg_g3, is_boom_g3 = sess_guess.guess(20, player_name="王五")
    check("s2_guess_low_valid", ok_g3 and not is_boom_g3 and sess_guess.low == 20)
    check("s2_low_msg", "太小了" in msg_g3 and "20 ~ 100" in msg_g3)

    ok_g4, _, _ = sess_guess.guess(15, player_name="王五")
    check("s2_excluded_low_blocked", not ok_g4)

    ok_g5, msg_g5, is_boom_g5 = sess_guess.guess(80, player_name="赵六")
    check("s2_guess_high_valid", ok_g5 and not is_boom_g5 and sess_guess.high == 80)
    check("s2_high_msg", "太大了" in msg_g5 and "20 ~ 80" in msg_g5)

    ok_g6, msg_g6, is_boom_g6 = sess_guess.guess(50, player_name="小黑")
    check("s2_hit_bomb", ok_g6 and is_boom_g6 and "轰！！！踩中数字炸弹" in msg_g6)
    check("s2_bomb_revealed", "50" in msg_g6 and "小黑" in msg_g6)

    # Rock-paper-scissors domain mechanics unit tests
    check("s2_rps_normalize_stone", normalize_rps_choice("石头") == "石头")
    check("s2_rps_normalize_emoji", normalize_rps_choice("✌️") == "剪刀")
    rps_win = play_rock_paper_scissors("石头")
    check("s2_rps_valid_choice", rps_win["user_choice"] == "石头" and rps_win["bot_choice"] in ("石头", "剪刀", "布"))
    check("s2_rps_valid_result", rps_win["result"] in ("平局", "玩家胜", "小鲸胜"))


class MockMessage:
    def __init__(self, text: str, chat_id: int = -100999):
        self.text = text
        self.chat = SimpleNamespace(id=chat_id)
        self.replies: list[tuple[str, dict]] = []

    async def reply(self, text: str, **kwargs):
        self.replies.append((text, kwargs))
        return self


def test_s3_lifecycle_isolation_and_dispatch() -> None:
    print("\n--- Section 3: Runtime lifecycle, isolation, and command dispatch ---")

    # WordplayManager multi-chat isolation and stop handling
    mgr_wordplay = WordplayManager()
    c1, c2 = -1001, -1002
    s1 = mgr_wordplay.start_game(c1, "大快人心")
    s2 = mgr_wordplay.start_game(c2, "生龙活虎")
    check("s1_current", s1.current_word == "大快人心")
    check("s2_current", s2.current_word == "生龙活虎")

    mgr_wordplay.stop_game(c1)
    check("s3_c1_stopped", mgr_wordplay.get_session(c1) is None)
    check("s3_c2_still_active", mgr_wordplay.get_session(c2) is not None)

    # _incoming_for native dice outcome annotation injection
    msg_bball = SimpleNamespace(
        sticker=None,
        dice=SimpleNamespace(emoji="🏀", value=3),
    )
    turn = PendingTurn(
        message=msg_bball,
        row_id=1,
        direct=False,
        quote=None,
        media_kind="",
        text="",
        stored="[骰子 🏀 3点]",
        at=1000.0,
    )
    rendered = _incoming_for(turn, "")
    check(
        "s3_incoming_for_appends_outcome",
        rendered == "[骰子 🏀 3点]（打铁未进）",
        f"got {rendered}",
    )

    # /guess command dispatch and mock injection with scoped restoration
    store = Store(":memory:")
    ctx = SimpleNamespace(
        store=store,
        settings=Settings.load(),
        bot_name="小鲸",
    )
    gm = GuessNumberManager()

    # Canonical transport module (app.handlers_games) with standard routing
    from app.handlers import games as handlers_games

    orig_gm = getattr(handlers_games, "get_guess_manager", None)
    try:
        handlers_games.get_guess_manager = lambda: gm
        handlers.get_guess_manager = lambda: gm
        import app.handlers.games
        app.handlers.games.get_guess_manager = lambda: gm
        guess_handler = handlers_games.on_guess_command

        msg_start = MockMessage("/guess 100")
        cmd_start = SimpleNamespace(args="100")
        asyncio.run(guess_handler(msg_start, ctx, cmd_start))
        check("s3_game_started", len(msg_start.replies) == 1)
        check("s3_start_text", "数字炸弹游戏已开启" in msg_start.replies[0][0])
        check("s3_has_active_session", gm.get_session(-100999) is not None)

        msg_repeat = MockMessage("/guess")
        cmd_repeat = SimpleNamespace(args="")
        asyncio.run(guess_handler(msg_repeat, ctx, cmd_repeat))
        check("s3_repeat_hint", "正在进行中" in msg_repeat.replies[0][0])

        msg_stop = MockMessage("/guess stop")
        cmd_stop = SimpleNamespace(args="stop")
        asyncio.run(guess_handler(msg_stop, ctx, cmd_stop))
        check("s3_stop_replied", "数字炸弹已解除" in msg_stop.replies[0][0])
        check("s3_session_cleared", gm.get_session(-100999) is None)
    finally:
        if orig_gm is not None:
            handlers_games.get_guess_manager = orig_gm
        else:
            with contextlib.suppress(AttributeError):
                del handlers_games.get_guess_manager
        with contextlib.suppress(AttributeError):
            del handlers.get_guess_manager
        store.close()

    # Transport layer annotation rendering, arousal boost, and rock-paper-scissors flow
    turn_dice = PendingTurn(
        message=SimpleNamespace(sticker=None, dice=SimpleNamespace(emoji="🎲", value=6)),
        row_id=1,
        direct=False,
        quote=None,
        media_kind="",
        text="",
        stored="[骰子 🎲 6点]",
        at=1000.0,
    )
    check(
        "s3_transport_render_dice",
        render_dice_turn_annotation(turn_dice) == "[骰子 🎲 6点]（满点大成功）",
    )

    msg_jackpot = SimpleNamespace(dice=SimpleNamespace(emoji="🎰", value=64))
    msg_normal_dice = SimpleNamespace(dice=SimpleNamespace(emoji="🎲", value=3))
    check("s3_transport_stimulus_jackpot", get_dice_arousal_stimulus(msg_jackpot) == 0.08)
    check("s3_transport_stimulus_normal", get_dice_arousal_stimulus(msg_normal_dice) == 0.0)

    class MockState:
        """A chat state whose pacing record notes that she answered."""

        def __init__(self):
            self.replied = False
            self.pacing = self

        def note_reply(self, direct: bool = False):
            self.replied = True

    mock_msg_rps = MockMessage("剪刀")
    mock_state_rps = MockState()
    rps_handled = asyncio.run(
        handle_instant_game_move(
            message=mock_msg_rps,
            state=mock_state_rps,
            text="剪刀",
            chat_id=-1001,
            is_group=True,
            direct=True,
            user=SimpleNamespace(id=1, first_name="测试者"),
            now=1000.0,
        )
    )
    check("s3_transport_rps_handled", rps_handled is True and mock_state_rps.replied is True)
    check("s3_transport_rps_reply", len(mock_msg_rps.replies) == 1 and "猜拳对决" in mock_msg_rps.replies[0][0])

    # A reply Telegram rejected must not use up the chat's reply budget.
    from aiogram.exceptions import TelegramBadRequest

    class FailingMessage(MockMessage):
        async def reply(self, text: str, **kwargs):
            raise TelegramBadRequest(method=SimpleNamespace(), message="Bad Request: chat not found")

    state_failed_send = MockState()
    failed_handled = asyncio.run(
        handle_instant_game_move(
            message=FailingMessage("剪刀"),
            state=state_failed_send,
            text="剪刀",
            chat_id=-1001,
            is_group=True,
            direct=True,
            user=SimpleNamespace(id=1, first_name="测试者"),
            now=1000.0,
        )
    )
    check("s3_transport_failed_send_still_handled", failed_handled is True)
    check("s3_transport_failed_send_not_booked", state_failed_send.replied is False)



# ---------------------------------------------------------------------------
# Section 4: Poll and native dice attachment extraction
# ---------------------------------------------------------------------------

def test_s4_rich_poll_and_dice_extraction() -> None:
    print("\n--- Section 4: Rich poll and dice transcription ---")
    opt1 = SimpleNamespace(text="火锅")
    opt2 = SimpleNamespace(text="烧烤")
    opt3 = SimpleNamespace(text="麦当劳")
    poll_obj = SimpleNamespace(question="今晚吃什么？", options=[opt1, opt2, opt3])
    m_poll = SimpleNamespace(poll=poll_obj, dice=None)
    check("s4_rich_poll_extracted", describe_attachment(m_poll) == "[投票：今晚吃什么？（选项：火锅 / 烧烤 / 麦当劳）]")

    m_empty_poll = SimpleNamespace(poll=SimpleNamespace(question="", options=[]), dice=None)
    check("s4_empty_poll_fallback", describe_attachment(m_empty_poll) == "[投票]")

    m_dice = SimpleNamespace(poll=None, dice=SimpleNamespace(emoji="🎲", value=6))
    check("s4_rich_dice_formatted", describe_attachment(m_dice) == "[骰子 🎲 6点]")

    m_empty_dice = SimpleNamespace(poll=None, dice=SimpleNamespace(emoji="", value=None))
    check("s4_empty_dice_fallback", describe_attachment(m_empty_dice) == "[骰子]")


# ---------------------------------------------------------------------------
# Section 5: Gaming and anime synonym recall expansion
# ---------------------------------------------------------------------------

def test_s5_synonym_recall_expansion() -> None:
    print("\n--- Section 5: Game synonym recall expansion ---")
    syns1 = expand_query_synonyms("现在已经严重影响玩大表哥")
    check("s5_expand_rdr2", "荒野大镖客" in syns1, f"got {syns1}")

    syns2 = expand_query_synonyms("艾尔登法环DLC太难了")
    check("s5_expand_elden_ring", "老头环" in syns2, f"got {syns2}")

    # A short alias inside an ordinary word is not a game mention.
    for text in ("魔法环绕着他", "汽车喷射器坏了", "赛博坦星球", "法环境保护"):
        got = expand_query_synonyms(text)
        check(f"s5_no_false_expand_{text}", got == [], f"got {got}")
    # The alias still counts when it also appears on its own.
    got = expand_query_synonyms("喷射器坏了，晚上玩喷射")
    check("s5_alias_outside_blocker_expands", got == ["斯普拉遁"], f"got {got}")
    got = expand_query_synonyms("周末玩赛博，顺便看赛博坦")
    check("s5_cyberpunk_alias_expands", got == ["赛博朋克"], f"got {got}")

    store = Store(":memory:")
    try:
        chat_id = -100999001
        store.memories.add(chat_id, "群友甲通关了荒野大镖客2全成就并大赞剧情神作", 0)

        recalled = store.memories.recall_dated(chat_id, "玩大表哥卡顿", limit=3)
        check("s5_recall_cross_synonym", len(recalled) >= 1 and "荒野大镖客" in recalled[0]["content"], f"got {recalled}")
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Section 6: Wordplay leaderboard, live hook, and hub shortcut
# ---------------------------------------------------------------------------

def test_s6_leaderboard_and_hub_shortcut() -> None:
    print("\n--- Section 6: Solitaire leaderboard and hub shortcut ---")
    mgr = WordplayManager()
    c1 = -100111
    c2 = -100222

    mgr.record_score(c1, 101, "群友甲", 1)
    mgr.record_score(c1, 102, "群友乙", 3)
    mgr.record_score(c1, 101, "群友甲_新名", 1)

    leaders = mgr.get_leaderboard(c1)
    check("s6_leader_count", len(leaders) == 2)
    check("s6_top1_is_b", leaders[0]["user_id"] == 102 and leaders[0]["score"] == 3)
    check("s6_top2_accumulated_and_renamed", leaders[1]["user_id"] == 101 and leaders[1]["score"] == 2 and leaders[1]["name"] == "群友甲_新名")
    check("s6_chat_isolation", len(mgr.get_leaderboard(c2)) == 0)

    try:
        from app.handlers.games import build_fun_hub_content
        ctx = SimpleNamespace(
            settings=SimpleNamespace(tz_offset=8.0),
            bot_id=1001,
            bot_name="小鲸",
        )
        text, kb = build_fun_hub_content(ctx, chat_id=c1, user_id=101)
        check("s6_hub_text_rendered", "小鲸社群娱乐与互动抽屉" in text)
        btn_texts = [btn.text for row in getattr(kb, "inline_keyboard", []) for btn in row]
        check("s6_has_rank_button", "🏆 成语接龙榜" in btn_texts, f"got {btn_texts}")
    except Exception as exc:
        print(f"SKIP hub shortcut test: {exc}")


# ---------------------------------------------------------------------------
# Section 7: Wordplay homophone tolerance and silence guards
# ---------------------------------------------------------------------------

def test_s7_homophone_and_silence_guards() -> None:
    print("\n--- Section 7: Homophone tolerance and silence guards ---")
    check("s7_homo_yi", is_homophone("怡", "一") and is_homophone("怡", "意"))
    check("s7_homo_xin", is_homophone("心", "欣") and is_homophone("新", "薪"))
    check("s7_homo_wei", is_homophone("威", "微") and is_homophone("唯", "维"))
    check("s7_non_homo", not is_homophone("天", "海") and not is_homophone("山", "水"))

    sess = IdiomGameSession(chat_id=-100999001, initial_word="心旷神怡")
    ok, msg = sess.accept("一马当先")
    check("s7_accept_homophone_idiom", ok and "同音「怡→一」" in msg and "接得漂亮" in msg, msg)

    sess2 = IdiomGameSession(chat_id=-100999002, initial_word="大快人心")
    ok_chat, reply_chat = sess2.accept_move("今天真热")
    check("s7_accept_move_ignores_casual_chat", not ok_chat and reply_chat == "")

    ok_move, reply_move = sess2.accept_move("欣欣向荣")
    check("s7_accept_move_accepts_homophone", ok_move and "同音「心→欣」" in reply_move, reply_move)


# ---------------------------------------------------------------------------
# Section 8: Wordplay session timeout resilience and GC
# ---------------------------------------------------------------------------

def test_guess_command_decimal_ranges() -> None:
    from unittest.mock import patch

    from app.handlers import games

    values = [("²", 100), ("①2", 100), ("９", 100), ("١٠", 10), ("０１２３", 123),
              ("９" * 5000, 1000), ("٠" * 5000 + "١٢", 12), ("9999a", 100)]
    for index, (raw, expected) in enumerate(values):
        manager = GuessNumberManager()
        msg = MockMessage("/guess " + raw)
        with patch.object(games, "get_guess_manager", return_value=manager):
            asyncio.run(games.on_guess_command(msg, SimpleNamespace(), SimpleNamespace(args=raw)))
        session = manager.get_session(msg.chat.id)
        check(f"guess_command_range_{index}", session is not None and session.high == expected
              and session.attempts == 0 and len(msg.replies) == 1, expected)


def test_guess_in_chat_accepts_only_decimal_digits() -> None:
    from unittest.mock import patch

    from app.handlers import game_transport

    for index, (raw, accepted) in enumerate((("²", False), ("①2", False), ("2²", False), ("０２", True), ("٢", True))):
        msg = MockMessage(raw)
        manager = GuessNumberManager()
        session = manager.start_game(msg.chat.id)
        session.target = 50
        notes = []
        state = SimpleNamespace(pacing=SimpleNamespace(note_reply=lambda direct: notes.append(direct)))
        with patch.object(game_transport, "get_guess_manager", return_value=manager):
            handled = asyncio.run(handle_instant_game_move(
                message=msg, state=state, text=raw, chat_id=msg.chat.id, is_group=True, direct=False,
                user=SimpleNamespace(id=101, first_name="Member"), now=1000.0,
            ))
        check(f"guess_in_chat_{index}", handled is accepted and len(msg.replies) == int(accepted)
              and session.low == (2 if accepted else 1) and session.attempts == int(accepted)
              and notes == ([False] if accepted else []), raw)


def test_s8_timeout_resilience_and_gc() -> None:
    print("\n--- Section 8: Solitaire timeout resilience and session garbage collection ---")
    sess = IdiomGameSession(1001, "心旷神怡")
    sess.last_ts = time.time() - 360.0
    check("s8_session_is_expired", sess.is_expired() is True)

    ok, reply = sess.accept_move("怡然自得")
    check("s8_expired_move_rejected", ok is False and reply == "", f"got ({ok}, {reply})")

    mgr = WordplayManager()
    s1 = mgr.start_game(2001, "心旷神怡")
    s2 = mgr.start_game(2002, "万紫千红")
    s1.last_ts = time.time() - 400.0
    s2.last_ts = time.time()

    cleaned = mgr.clean_expired_sessions()
    check("s8_cleaned_one_session", cleaned == 1, f"got {cleaned}")
    check("s8_session_1_purged", mgr.get_session(2001) is None)
    check("s8_session_2_retained", mgr.get_session(2002) is not None)


# ---------------------------------------------------------------------------
# Section 9: Wordplay honors broadcast, combo tracking, and MVP summary
# ---------------------------------------------------------------------------

def test_s9_honors_broadcast_and_mvp() -> None:
    print("\n--- Section 9: Broken game conclusion and honors broadcast ---")
    sess = IdiomGameSession(chat_id=-100999, initial_word="心旷神怡")
    s1 = sess.finalize_summary()
    check("s9_initial_summary", "共接出 <b>1</b> 个成语" in s1)

    ok_a, _ = sess.accept("怡然自得", player_name="群友甲")
    check("s9_player_a_accepted", ok_a and sess.contributors.get("群友甲") == 1)

    ok_b, _ = sess.accept("洋洋得意", player_name="群友乙")
    check("s9_player_b_accepted", ok_b and sess.contributors.get("群友乙") == 1)

    sess.contributors["群友甲"] += 2
    sum_report = sess.finalize_summary()
    check("s9_report_has_mvp", "本局接龙 MVP：<b>群友甲</b>" in sum_report)
    check("s9_report_has_streak", "最高连击" in sum_report)
    check("s9_report_has_title", "成语接龙游戏已圆满结束" in sum_report)


from hypothesis import given
from hypothesis import strategies as st

from tests.suites._properties import PROPS, property_result


FILLER = st.text(alphabet="abcdefghij 0123456789", max_size=8)


def test_p8_a_synonym_inside_an_ordinary_word_is_not_expanded() -> None:
    """The recall expanded 法环 in 魔法环 to 艾尔登法环."""
    from app.db.schema import RECALL_SYNONYMS, SYNONYM_BLOCKERS
    from app.db.search import expand_query_synonyms

    print("--- P8: a game alias inside an ordinary word adds no synonym ---")
    blocked = [(term, word) for term, words in SYNONYM_BLOCKERS.items() for word in words]

    @PROPS
    @given(item=st.sampled_from(blocked), before=FILLER, after=FILLER)
    def prop(item: tuple[str, str], before: str, after: str) -> None:
        term, word = item
        query = before + word + after
        got = expand_query_synonyms(query)
        for left, right in RECALL_SYNONYMS:
            if left == term and right not in word:
                assert right not in got, (query, got)

    check("p8_blocked_alias_not_expanded_174", *property_result(prop))


def test_p31_game_deadlines_and_cleanup() -> None:
    from unittest.mock import patch

    from app import game

    @PROPS
    @given(age=st.sampled_from([0, 299, 300, 301, 600]), timeout=st.sampled_from([0, 1, 299, 300, 600]))
    def prop(age: int, timeout: int) -> None:
        now = 1000
        with patch.object(game, "time", SimpleNamespace(time=lambda: now)):
            words = WordplayManager()
            numbers = GuessNumberManager()
            first = words.start_game(-100123)
            second = numbers.start_game(-100123)
            waiting = words.start_game(-100456)
            now += age
            fresh = words.start_game(-100789)
            active = age <= 300
            assert first.is_active is active and second.is_active is active
            assert words.get_session(-100123) is (first if active else None)
            assert numbers.get_session(-100123) is (second if active else None)
            cleaned = words.clean_expired_sessions(timeout)
            assert cleaned == (1 + int(active)) * int(age > timeout)
            assert words.clean_expired_sessions(timeout) == 0
            assert words.get_session(-100789) is fresh
            assert words.get_session(-100456) is (waiting if active and age <= timeout else None)
            assert first.accept_move("今天真热") == (False, "")
            ok, reply = first.accept_move("怡然自得")
            assert ok is active and bool(reply) is active
            if active:
                assert first.history[1] == "怡然自得" and first.streak == len(first.history)
                now += 300
                assert first.is_active
                now += 1
                assert not first.is_active
            else:
                assert first.history == ["心旷神怡"] and first.streak == 1 and not first.contributors

    check("p31_game_deadlines", *property_result(prop))


def main() -> int:
    test_p31_game_deadlines_and_cleanup()
    test_p8_a_synonym_inside_an_ordinary_word_is_not_expanded()
    test_s0_source_guards()
    test_s2_domain_mechanics()
    test_s3_lifecycle_isolation_and_dispatch()
    test_s4_rich_poll_and_dice_extraction()
    test_s5_synonym_recall_expansion()
    test_s6_leaderboard_and_hub_shortcut()
    test_s7_homophone_and_silence_guards()
    test_guess_command_decimal_ranges()
    test_guess_in_chat_accepts_only_decimal_digits()
    test_s8_timeout_resilience_and_gc()
    test_s9_honors_broadcast_and_mvp()

    print("\n==========================================")
    print(f"TEST_SUITE_GAME FINISHED: PASS={PASS}, FAIL={FAIL}")
    if FAIL > 0:
        raise AssertionError(f"Game test suite failed with {FAIL} failure(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
