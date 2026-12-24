#!/usr/bin/env python3
"""Unified domain test suite: Security, Access Control, Sanitization, and PII Guards.

Consolidates legacy test suites:
- Reaction bracket leak defense and bracket regex guards.
- Group access control, chat whitelist, owner authorization.
- Streaming directive leak defenses and text isolation.
- Zero-PII compliance and virtualized identity fixtures.
- Semantic stopword and filler purification.
- Git commit message and hook gates.
- Dangling punctuation removal.
- Directive tag pipe suffix leak defenses.
- Trailing punctuation cleaning.
- HTML and thinking tag sanitization.

Preserves all AST contract assertions and follows talk-normal plain technical standards.
"""

from __future__ import annotations

import contextlib
import itertools
import os
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

os.environ.pop("NO_PROXY", None)
os.environ.pop("no_proxy", None)

import _botroot

ROOT = str(_botroot.code_root())
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from aiogram.types import ReactionTypeCustomEmoji, ReactionTypeEmoji, ReactionTypePaid

from app.access import chat_allowed
from app.i18n import _purify_clauses
from app.persona import format_transcript
from app.reply_parse import _clean_segment, parse_reply, parse_reply_bubbles
from app.textutil import emoji_of

PASS = 0
FAIL = 0


_CHECK_RAISE_ON_FAIL = True
try:
    from ._fixtures import check
except (ImportError, ValueError):
    from tests.suites._fixtures import check


def test_s1_access_control_and_permissions() -> None:
    print("--- Section 1: Access control and chat whitelist ---")
    from types import SimpleNamespace
    s_whitelist = SimpleNamespace(
        allowed_chat_ids=frozenset({-100111, -100222}),
        owner_ids=frozenset({12345}),
        allow_any_chat=False,
    )
    s_wildcard = SimpleNamespace(
        allowed_chat_ids=frozenset(),
        owner_ids=frozenset({12345}),
        allow_any_chat=True,
    )
    check("s1_whitelisted_chat_allowed", chat_allowed(s_whitelist, -100111, is_private=False) is True)
    check("s1_non_whitelisted_chat_blocked", chat_allowed(s_whitelist, -100999, is_private=False) is False)
    check("s1_wildcard_group_allowed", chat_allowed(s_wildcard, -100999, is_private=False) is True)
    check("s1_owner_private_allowed", chat_allowed(s_whitelist, 12345, is_private=True) is True)
    check("s1_stranger_private_blocked", chat_allowed(s_whitelist, 99999, is_private=True) is False)

    # Is_group_chat gives the result of the `chat_id < 0` checks that it replaced, also for 0.
    from app.access import is_group_chat, is_private_chat

    check("s1_group_chat_negative", is_group_chat(-100123) is True)
    check("s1_group_chat_positive", is_group_chat(111) is False)
    check("s1_group_chat_zero", is_group_chat(0) is False and is_private_chat(0) is False)

    # Section 1.1: Behavioral AccessGuard middleware execution
    import asyncio

    from app.access import AccessGuard
    called_handler = []
    async def dummy_handler(event: object, data: dict) -> str:
        called_handler.append(True)
        return "handler_ok"

    guard = AccessGuard(SimpleNamespace(settings=s_whitelist))
    mock_event_allowed = SimpleNamespace(chat=SimpleNamespace(id=-100111, type="supergroup"), from_user=SimpleNamespace(id=123))
    mock_event_denied = SimpleNamespace(chat=SimpleNamespace(id=-9999, type="supergroup"), from_user=SimpleNamespace(id=123))

    res_allowed = asyncio.run(guard(dummy_handler, mock_event_allowed, {}))
    check("s1_access_guard_allowed_passes", res_allowed == "handler_ok" and len(called_handler) == 1)

    res_denied = asyncio.run(guard(dummy_handler, mock_event_denied, {}))
    check("s1_access_guard_denied_blocked", res_denied is None and len(called_handler) == 1)

    # Denial-cache boundedness & LRU eviction
    import app.access as access

    try:
        access._last_denied.clear()
        for cid in range(1000):
            access._cooldown_ok(cid, float(cid) * 1000.0)

        check("s1_denial_cache_bounded", len(access._last_denied) <= access.DENY_LOG_MAX)
        check("s1_denial_cache_exact_max", len(access._last_denied) == access.DENY_LOG_MAX)
        check("s1_denial_cache_retains_newest", 999 in access._last_denied)
        check("s1_denial_cache_evicts_oldest", 0 not in access._last_denied)
    finally:
        access._last_denied.clear()

    # AGENTS.md, "Logs": a group title is a name that members chose, so the WARN line has only the ID.
    import logging

    denied_lines: list[str] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            denied_lines.append(record.getMessage())

    keep = _Keep(level=logging.INFO)
    access.log.addHandler(keep)
    try:
        access._last_denied.clear()
        titled = SimpleNamespace(chat=SimpleNamespace(id=-100777, type="supergroup", title="Synthetic Title Club"))
        asyncio.run(guard(dummy_handler, titled, {}))
    finally:
        access.log.removeHandler(keep)
        access._last_denied.clear()
    check("s1_denied_group_logged_by_id", any("-100777" in line for line in denied_lines), str(denied_lines))
    check("s1_denied_group_line_has_no_title", not any("Synthetic Title Club" in line for line in denied_lines), str(denied_lines))


def test_s2_bracket_and_directive_leak_defense() -> None:
    print("--- Section 2: Bracket and directive leak defense ---")
    t1 = "自己剥，我手也脏 [🤨]"
    cleaned1 = _clean_segment(t1)
    check("s2_square_bracket_reaction_stripped", "[🤨]" not in cleaned1 and cleaned1 == "自己剥，我手也脏", cleaned1)

    t2 = "今天心情算好，赏你一句 [😇]"
    cleaned2 = _clean_segment(t2)
    check("s2_emoji_bracket_stripped", "[😇]" not in cleaned2 and cleaned2 == "今天心情算好，赏你一句", cleaned2)

    directive_text = "[[回复:160120|大]] 这是一个回复内容"
    quote_ids = [b.quote_id for b in parse_reply_bubbles(directive_text)[0]]
    check("s2_segment_quote_ids_extracted", quote_ids == [160120], quote_ids)

    segs, _ = parse_reply(directive_text)
    combined = " ".join(segs)
    check("s2_directive_purged_from_body", "[[回复" not in combined and "160120" not in combined, combined)


def test_s2_a_copied_reaction_mark_stays_home() -> None:
    """The transcript shows the reactions of a line. If she copies such a mark in an answer, it does not go out."""
    names = [
        emoji_of([one]) for one in (
            ReactionTypeEmoji(emoji="❤"), ReactionTypeEmoji(emoji="🤣"), ReactionTypeCustomEmoji(custom_emoji_id="1"), ReactionTypePaid(),
        )
    ]
    check("s2_each_kind_of_reaction_has_a_name", all(names) and len(set(names)) == len(names), str(names))
    row = {"message_id": 7, "user_id": 1001, "name": "Ann", "text": "早点睡", "ts": 0}

    def line(reactions: list[tuple[str, int]]) -> str:
        return format_transcript([{**row, "reactions": reactions}], bot_name="Nami")[-1]["content"]

    plain, marks, leaks = line([]), 0, []
    for size in range(1, len(names) + 1):
        for some in itertools.combinations(names, size):
            for count in (1, 2, 12):
                mark = line([(name, count) for name in some]).removeprefix(plain)
                marks += all(name in mark for name in some)
                for answer in (f"晚安{mark}", f"{mark.strip()}晚安", f"晚安{mark}明天见"):
                    out = " ".join(parse_reply(answer, sticker_enabled=False)[0])
                    if out.replace(" ", "") not in ("晚安", "晚安明天见"):
                        leaks.append((answer, out))
    check("s2_the_transcript_shows_each_reaction", marks == 45, str(marks))
    check("s2_a_copied_reaction_mark_stays_home", not leaks, f"{len(leaks)} {leaks[:2]}")


def test_s3_html_and_think_tag_sanitization() -> None:
    print("--- Section 3: HTML and think tag sanitization ---")
    think_text = "<think>这是思考过程</think>最终回复答案"
    segs, _ = parse_reply(think_text)
    combined = " ".join(segs)
    check("s3_think_tag_stripped", "<think>" not in combined and "这是思考过程" not in combined, combined)
    check("s3_answer_preserved", "最终回复答案" in combined, combined)

    html_text = "这是 <b>粗体</b> 和 <tg-spoiler>剧透</tg-spoiler> 测试"
    segs_html, _ = parse_reply(html_text)
    combined_html = " ".join(segs_html)
    check("s3_html_tags_removed_or_safe", "<b>" not in combined_html and "<tg-spoiler>" not in combined_html, combined_html)


def test_s4_stopword_and_punctuation_purification() -> None:
    print("--- Section 4: Stopword and punctuation purification ---")
    filler_input = "我觉得不是吧，哈哈哈哈，不知道为什么"
    purified_clauses = _purify_clauses(filler_input)
    check("s4_pure_filler_purified_empty", len(purified_clauses) == 0, purified_clauses)

    substantive_input = "我觉得明天去北京开会，哈哈哈哈，票已经买好了"
    sub_clauses = _purify_clauses(substantive_input)
    check("s4_substantive_clauses_retained", any("北京" in c or "开会" in c for c in sub_clauses), sub_clauses)


def test_s5_the_hook_stops_a_key() -> None:
    """The git hook refuses a commit with a key or with CJK text in a comment, and lets a clean one pass."""
    print("--- Section 5: the pre-commit hook ---")
    import shutil
    import subprocess
    import tempfile

    if os.name != "posix" or not shutil.which("git"):
        print("  s5 unavailable: it needs a POSIX shell and git")
        return
    cjk = "x = 1  # \u4e2d\u6587\n"
    cases = {"clean": ("new.py", "x = 1  # one\n", 0), "key": ("new.py", "KEY = 'sk-" + "a1B2" * 12 + "'\n", 1), "cjk": ("new.py", cjk, 1),
             "cjk_in_a_name_with_a_space": ("my file.py", cjk, 1), "cjk_in_a_name_with_an_accent": ("n\u00e9.py", cjk, 1)}
    for name, (file, text, code) in cases.items():
        with tempfile.TemporaryDirectory() as tmp:
            for part in ("ops", ".githooks"):
                shutil.copytree(Path(ROOT) / part, Path(tmp) / part, ignore=shutil.ignore_patterns("__pycache__"))
            (Path(tmp) / file).write_text(text, encoding="utf-8")
            env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
            for command in (["git", "init", "-q"], ["git", "add", file]):
                subprocess.run(command, cwd=tmp, env=env, check=True, capture_output=True)
            got = subprocess.run(["sh", ".githooks/pre-commit"], cwd=tmp, env=env, capture_output=True, text=True, encoding="utf-8")
            check(f"s5_hook_{name}", min(got.returncode, 1) == code, (got.stdout + got.stderr)[-300:].replace("FAIL", "F-A-I-L").replace("ERROR", "E-R-R-O-R"))


def test_s6_streaming_directive_leak() -> None:
    """The stream never shows a tag, closed or half typed: at each start of the answer, `stream_text` has no
    part of it."""
    print("\n--- Section 6: Streaming directive leak defense ---")
    from app.reply_parse import stream_text
    check("s6_stream_full_directive_stripped", stream_text("[[回应:😂]]|||好") == "", stream_text("[[回应:😂]]|||好"))
    answer = "你好[[回应:😂]]|||好的"
    shown = [stream_text(answer[:n]) for n in range(1, len(answer) + 1)]
    check("s6_stream_partial_directive_held", not any("[" in s or "回应" in s for s in shown), str(shown))
    check("s6_stream_text_before_directive", shown[-1] == "你好", str(shown[-1:]))


def test_s6_stream_holds_a_directive_that_spans_a_separator() -> None:
    """The parse removes a directive as a whole, also when a separator is inside it (a line break in a quote). The
    stream must not cut the answer there: at each start of each answer, `stream_text` gives "" or the start of the
    first bubble that the full answer gets, and the first bubble when it is complete. (Synthetic text.)"""
    print("\n--- Section 6: the stream holds a directive with a separator inside ---")
    from app.reply_parse import drop_reasoning_lines, parse_reply_bubbles, stream_text

    quote = "周末的时候我打算去海边看日出然后吃一顿很丰盛的早餐顺便拍一些照片"
    body = "好的呀，我们一起去海边玩吧，今天的天气真的很不错呢"
    answers = {
        "line_break": f"[[reply:12|{quote}\n第二行引用的内容]]{body}|||明天再见",
        "blank_line": f"[[reply:12|{quote}\n\n第二段引用的内容]]{body}|||明天再见",
        "pipes": f"[[reply:12|{quote}|||第二段引用的内容]]{body}|||明天再见",
        "after_text": f"{body}[[reply:12|{quote}\n第二行引用的内容]]|||明天再见",
        "short_felt": f"{body}[[felt:\nwarm]]|||明天再见",
    }
    options = {"max_segments": 5, "max_sentences": 2, "hour": -1, "names": {"Nami"}}
    for name, full in answers.items():
        bubbles, _ = parse_reply_bubbles(drop_reasoning_lines(full, "Nami"), sticker_enabled=False, **options)
        first = bubbles[0].text if bubbles else ""
        shown = [stream_text(full[:end], bot_name="Nami", **options) for end in range(len(full) + 1)]
        wrong = [text for text in shown if not first.startswith(text)]
        check(f"s6_stream_directive_{name}_shows_only_the_start", bool(first) and not wrong,
              f"{wrong[:1]} first={first!r}")
        check(f"s6_stream_directive_{name}_shows_the_complete_bubble", shown[-1] == first,
              f"last={shown[-1]!r} first={first!r}")


def test_s6_stream_shows_only_the_start_of_the_sent_bubble() -> None:
    """The first bubble of the reply can end before a line of the answer ends, and the limit can leave it out: a
    directive at the start of the next line joins the two lines, and with one bubble for each reply the longer line
    is sent. At each start of the answer the stream gives "" or the start of the first sent bubble."""
    print("\n--- Section 6: the stream shows only the start of the sent bubble ---")
    import re

    from app.reply_parse import drop_reasoning_lines, parse_reply_bubbles, stream_reader

    long_line = (
        "这个问题其实要分开看，先说天气吧，周末两天气象台报的是多云转晴，白天二十度左右，早晚会凉一点，所以出门的话带一件薄外套就够了，"
        "伞倒是不用带，路上的人应该也不会太多，我们可以早点出发，坐第一班车过去，这样到公园门口的时候还能赶上刚开门。"
        "然后是吃的，我打算做几个饭团，再带一壶热茶，你要是想吃别的就提前跟我说一声")
    second = "对了，上次你说想看的那片花田今年开得很早，听说现在过去正好，再晚一个星期可能就谢了，所以别拖到下个月"
    short = "今天天气很好我们一起去公园里面看看那些刚刚开放的樱花然后再去吃点好吃的东西吧"
    cases = {
        "felt_line": (5, 2, f"{long_line}\n[[felt:warm]]{second}|||明天见"),
        "sticker_line": (5, 2, f"{long_line}\n[[sticker:开心]]{second}|||明天见"),
        "reply_line": (5, 2, f"{short}\n[[reply:12]]{second}|||明天见"),
        "one_bubble": (1, 0, f"{short}\n" + re.sub("[，。]", "", f"{long_line}{second}还有上次借给你的那本书记得一起带来我想再翻一遍里面讲花的那几页")),
    }
    for name, (most, sentences, full) in cases.items():
        options = {"max_segments": most, "max_sentences": sentences, "hour": -1, "names": {"Nami"}}
        bubbles, _ = parse_reply_bubbles(drop_reasoning_lines(full, "Nami"), sticker_enabled=False, **options)
        first = bubbles[0].text if bubbles else ""
        read = stream_reader(bot_name="Nami", **options)
        shown = [read(full[:end]) for end in range(len(full) + 1)]
        wrong = [text for text in shown if not first.startswith(text)]
        check(f"s6_stream_{name}_shows_only_the_start", bool(first) and not wrong, f"{wrong[:1]} first={first!r}")
        check(f"s6_stream_{name}_last", shown[-1] == ("" if most == 1 else first), f"last={shown[-1]!r} first={first!r}")


def test_s7_callback_authorization() -> None:
    print("--- Section 7: Callback authorization ---")
    import asyncio
    import dataclasses
    from types import SimpleNamespace

    from app import handlers
    from app.access import AccessGuard
    from app.config import Settings
    from app.db import Store
    from app.chat_settings import effective_locale

    group = -100777
    other = -100888
    owner = 88888888

    # AccessGuard judges callback queries by the clicked message's chat.
    s_whitelist = SimpleNamespace(owner_ids=frozenset({owner}), allowed_chat_ids=frozenset({group}), allow_any_chat=False)
    guard = AccessGuard(SimpleNamespace(settings=s_whitelist))
    seen: list[bool] = []

    async def handler(event: object, data: dict) -> str:
        seen.append(True)
        return "ok"

    def cq(chat_id: int) -> SimpleNamespace:
        return SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=chat_id, type="supergroup")), from_user=SimpleNamespace(id=1))

    check("s7_guard_callback_allowed_chat", asyncio.run(guard(handler, cq(group), {})) == "ok")
    check("s7_guard_callback_foreign_chat_blocked", asyncio.run(guard(handler, cq(other), {})) is None and len(seen) == 1)
    # The real entry point puts an AccessGuard on the callback queries: a click from a chat outside the
    # allow list reaches no handler.
    from tests.suites._fixtures import run_main_until_polling

    started = run_main_until_polling(allowed_chat_id=group)
    guards = [m for m in started.dispatcher.callback_query.outer_middleware if isinstance(m, AccessGuard)]
    check("s7_guard_registered_for_callbacks", len(guards) == 1, len(guards))
    entry_seen: list[bool] = []

    async def entry_handler(event: object, data: dict) -> str:
        entry_seen.append(True)
        return "ok"

    check("s7_entry_guard_blocks_a_foreign_chat_callback",
          asyncio.run(guards[0](entry_handler, cq(other), {})) is None and entry_seen == [])
    check("s7_entry_guard_passes_the_allowed_chat_callback",
          asyncio.run(guards[0](entry_handler, cq(group), {})) == "ok" and entry_seen == [True])

    class Query:
        def __init__(self, data: str, user_id: int, chat_id: int, status: str = "member") -> None:
            self.data = data
            self.from_user = SimpleNamespace(id=user_id, full_name="T", username="t", language_code="zh")
            self.message = SimpleNamespace(chat=SimpleNamespace(id=chat_id, type="supergroup", title="G"), message_id=1)
            self.answers: list[tuple[str, bool]] = []

            async def get_chat_member(cid: int, uid: int) -> SimpleNamespace:
                return SimpleNamespace(status=status)

            self.bot = SimpleNamespace(get_chat_member=get_chat_member)

        async def answer(self, text: str | None = None, **kwargs: object) -> None:
            self.answers.append((text or "", bool(kwargs.get("show_alert"))))

    store = Store(":memory:")
    try:
        settings = dataclasses.replace(Settings.load(), owner_ids=frozenset({owner}))
        ctx = SimpleNamespace(store=store, settings=settings, bot_name="Nami")

        def lang(cid: int) -> str:
            return effective_locale(store, cid)

        before = lang(group)
        q = Query(f"hub:set_lang:{group}:en", user_id=5, chat_id=group, status="member")
        asyncio.run(handlers.on_hub_callback(q, ctx))
        check("s7_member_cannot_change_group_language", lang(group) == before and q.answers and q.answers[-1][1], q.answers)

        q = Query(f"hub:set_lang:{other}:en", user_id=5, chat_id=group, status="administrator")
        before_other = lang(other)
        asyncio.run(handlers.on_hub_callback(q, ctx))
        check("s7_cross_chat_set_lang_refused", lang(other) == before_other, q.answers)

        q = Query(f"hub:status:{other}", user_id=5, chat_id=group)
        asyncio.run(handlers.on_hub_callback(q, ctx))
        check("s7_cross_chat_read_refused", q.answers and q.answers[-1][1], q.answers)

        q = Query(f"hub:set_lang:{group}:en", user_id=6, chat_id=group, status="administrator")
        asyncio.run(handlers.on_hub_callback(q, ctx))
        check("s7_admin_can_change_group_language", lang(group) == "en", lang(group))

        q = Query(f"who:refresh:{other}:5", user_id=5, chat_id=group)
        asyncio.run(handlers.on_whoami_callback(q, ctx))
        check("s7_profile_refresh_cross_chat_refused", q.answers and q.answers[-1][1], q.answers)
    finally:
        store.close()


def test_focused_leaderboard_callback_authorization() -> None:
    """A leaderboard callback from a group outside the allow list is refused."""
    print("\n--- Focused: leaderboard callback authorization ---")
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from aiogram.enums import ChatType
    from aiogram.types import Chat, Message

    from app.handlers.whoami import leaderboard_callback_allowed

    def query_for(chat_id: int):
        chat = Chat.model_construct(id=chat_id, type=ChatType.SUPERGROUP, title="Synthetic Group")
        msg = Message.model_construct(
            message_id=101,
            date=datetime.fromtimestamp(2_000_000_000, UTC),
            chat=chat,
            text="Synthetic text",
        )
        return SimpleNamespace(
            data=f"rnk:{chat_id}:week",
            from_user=SimpleNamespace(id=67890),
            message=msg,
        )

    settings = SimpleNamespace(
        owner_ids=frozenset({12345}),
        allowed_chat_ids=frozenset({-100123}),
        allow_any_chat=False,
    )
    ctx = SimpleNamespace(settings=settings)

    allowed = leaderboard_callback_allowed(query_for(-100123), ctx, -100123)
    denied = leaderboard_callback_allowed(query_for(-100456), ctx, -100456)
    check("focused_admitted_group_callback_allowed", allowed is True, allowed)
    check(
        "focused_disallowed_group_callback_refused",
        denied is False,
        denied,
    )


def test_focused_leaderboard_group_context() -> None:
    """Leaderboard callbacks require an admitted group context that matches the target."""
    print("\n--- Focused: leaderboard group context ---")
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from aiogram.enums import ChatType
    from aiogram.types import Chat, Message

    from app.handlers.whoami import leaderboard_callback_allowed

    def query_for(chat_id: int):
        chat = Chat.model_construct(id=chat_id, type=ChatType.SUPERGROUP, title="Synthetic Group")
        msg = Message.model_construct(
            message_id=101,
            date=datetime.fromtimestamp(2_000_000_000, UTC),
            chat=chat,
            text="Synthetic text",
        )
        return SimpleNamespace(
            data=f"rnk:{chat_id}:week",
            from_user=SimpleNamespace(id=67890),
            message=msg,
        )

    settings = SimpleNamespace(
        owner_ids=frozenset({12345}),
        allowed_chat_ids=frozenset({-100123}),
        allow_any_chat=False,
    )
    ctx = SimpleNamespace(settings=settings)

    mismatch = leaderboard_callback_allowed(query_for(-100456), ctx, -100123)
    denied = leaderboard_callback_allowed(query_for(-100456), ctx, -100456)
    check(
        "focused_message_chat_mismatch_refused",
        mismatch is False,
        mismatch,
    )
    check(
        "focused_disallowed_group_context_refused",
        denied is False,
        denied,
        raise_on_fail=False,
    )


def test_focused_settings_fallback() -> None:
    """Stats and health alert paths accept settings that lack optional fields."""
    print("\n--- Focused: stats and health alert settings fallback ---")
    import asyncio
    from types import SimpleNamespace

    from app.db import Store
    from app.handlers import core as handlers_core
    from app.handlers import stats as handlers_stats
    from app.llm_types import LLMError

    store = Store(":memory:")
    health = handlers_core.HEALTH
    saved = (health.failures, health.last_error, health.last_alert_at, health.alerted)
    try:
        fake_settings = SimpleNamespace(
            cost_prices={},
            cost_budget_daily=0.0,
            cost_gate="off",
        )
        ctx = SimpleNamespace(store=store, settings=fake_settings, bot_name="Nami")
        health.failures = 0
        health.last_error = ""
        health.last_alert_at = 0.0
        health.alerted = False

        try:
            text = handlers_stats._stats_overall(ctx, 0, 0.0)
            stats_error = None
        except Exception as exc:
            text = ""
            stats_error = type(exc).__name__
        check(
            "focused_stats_overall_without_optional_settings",
            stats_error is None and isinstance(text, str) and len(text) > 0,
            (stats_error, text[:80]),
            raise_on_fail=False,
        )

        # Each member can read the last error with /stats. The answer of a provider can echo the prompt of another chat.
        for name, error, shown, hidden in (
            ("echo_of_no_choices", LLMError("No choices in LLM response: {'echo': 'synthetic private line'}"), "LLMError: No choices in LLM response", "private line"),
            ("echo_of_bad_json", LLMError("Response is not valid JSON: synthetic private line"), "LLMError: Response is not valid JSON", "private line"),
            ("echo_in_another_error", ValueError("synthetic private line"), "ValueError", "private line"),
            ("reason_of_the_status", LLMError("HTTP 429: quota exceeded"), "HTTP 429: quota exceeded", "private line"),
        ):
            health.note_failure(error, 0.0)
            text = handlers_stats._stats_overall(ctx, 0, 0.0)
            check(f"stats_shows_no_answer_of_a_provider_{name}", shown in text and hidden not in text, text[-200:], raise_on_fail=False)

        sent: list[tuple[int, str]] = []

        class FakeBot:
            async def send_message(self, chat_id: int, text: str, **kwargs: object) -> None:
                sent.append((chat_id, text))

        health.failures = 3
        health.last_error = "synthetic failure"
        health.last_alert_at = 0.0
        health.alerted = False
        try:
            asyncio.run(handlers_core._health_alert(ctx, FakeBot()))
            alert_error = None
        except Exception as exc:
            alert_error = type(exc).__name__
        check(
            "focused_health_alert_without_optional_settings",
            alert_error is None and sent == [],
            (alert_error, sent),
            raise_on_fail=False,
        )

        health.failures = 0
        health.last_alert_at = 0.0
        health.alerted = False
        try:
            asyncio.run(handlers_core._health_recovered(ctx, FakeBot(), failures=3, minutes=1.0))
            recovered_error = None
        except Exception as exc:
            recovered_error = type(exc).__name__
        check(
            "focused_health_recovered_without_optional_settings",
            recovered_error is None and sent == [],
            (recovered_error, sent),
        )
    finally:
        health.failures, health.last_error, health.last_alert_at, health.alerted = saved
        store.close()


_OLD_GROUP, _NEW_GROUP = -4100123, -1002000000123
_ELSEWHERE, _ELSEWHERE_NEW = -4100999, -1002000000999


def _group_update(chat_id: int, message_id: int, *, edited: bool = False, **fields: object) -> object:
    """An update as Telegram sends it: a message in a group (a basic group or a supergroup, by its ID)."""
    from datetime import UTC, datetime

    from aiogram.types import Chat, Message, Update, User

    kind = "supergroup" if chat_id < -(10**12) else "group" if chat_id < 0 else "private"
    message = Message(
        message_id=message_id, date=datetime.now(UTC), chat=Chat(id=chat_id, type=kind, title="Synthetic"),
        from_user=User(id=111, is_bot=False, first_name="Mio"), **fields,
    )
    return Update(update_id=message_id, **{"edited_message" if edited else "message": message})


def _probe(dispatcher: object) -> list[int]:
    """The chat ID of each message that passes the access control. No handler runs."""
    passed: list[int] = []

    async def probe(_handler: object, event: object, _data: dict) -> None:
        passed.append(event.chat.id)

    dispatcher.message.outer_middleware(probe)
    return passed


def _chat_tables(store: object) -> list[str]:
    names = [row[0] for row in store._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()]
    return sorted(n for n in names if any(c[1] == "chat_id" for c in store._conn.execute(f"PRAGMA table_info({n})").fetchall()))


def _rows_of(store: object, chat_id: int) -> dict[str, int]:
    """The row count of a chat in each table that has a chat_id (read from the database, so a new table is here too)."""
    return {n: store._conn.execute(f"SELECT COUNT(*) FROM {n} WHERE chat_id = ?", (chat_id,)).fetchone()[0] for n in _chat_tables(store)}


def _fill_chat(store: object, chat_id: int) -> None:
    """One synthetic row of the chat in each table that has a chat_id."""
    for table in _chat_tables(store):
        columns = [c for c in store._conn.execute(f"PRAGMA table_info({table})").fetchall() if c[1] != "id" and c[2] != "BLOB"]
        values = [chat_id if c[1] == "chat_id" else 900 + i if c[2] == "INTEGER" else f"w{i}" for i, c in enumerate(columns)]
        store._conn.execute(
            f"INSERT INTO {table} ({', '.join(c[1] for c in columns)}) VALUES ({', '.join('?' for _ in columns)})", values
        )
    store._conn.commit()


def test_s8_an_allowed_group_becomes_a_supergroup() -> None:
    """Telegram gives a group a new chat ID when it becomes a supergroup, and tells it with one service message in
    each of the two chats. She goes on in the new chat, also after a restart, with what she knows of the group."""
    print("--- Section 8: An allowed group becomes a supergroup ---")
    import tempfile

    from app import chat_settings, diary
    from app.persona import format_transcript, tail_ref_maps
    from tests.suites._fixtures import run_main_until_polling

    told_old = {"chat_id": _OLD_GROUP, "message_id": 5001, "migrate_to_chat_id": _NEW_GROUP}
    told_new = {"chat_id": _NEW_GROUP, "message_id": 1, "migrate_from_chat_id": _OLD_GROUP}
    env = {"PROACTIVE_CHAT_IDS": f"{_OLD_GROUP},{_ELSEWHERE}", "AUTO_UNPIN_CHAT_IDS": str(_OLD_GROUP),
           "OWNER_IDS": "777", "PROACTIVE_ENABLED": "true"}
    for order, (first, second) in {"old_first": (told_old, told_new), "new_first": (told_new, told_old)}.items():
        got: dict = {}

        async def live(dispatcher, bot, ctx, first=first, second=second, got=got) -> None:
            store = ctx.store
            passed = _probe(dispatcher)
            _fill_chat(store, _OLD_GROUP)
            store.messages._add(_OLD_GROUP, 222, "Ren", "a line of Ren", message_id=1)
            store.messages._add(_OLD_GROUP, 111, "Mio", "I agree", message_id=2, reply_to_id=1, reply_to_name="x")
            store.memories.add(_OLD_GROUP, "Mio keeps a quokka plush", weight=3, source_user_id=111)
            store.memories.add(_OLD_GROUP, "她喜欢红茶", weight=3, source_user_id=111)
            store.profiles.touch(_OLD_GROUP, 222, "Ren", "ren_s8")
            store.profiles.set_note(_OLD_GROUP, 222, "likes tea")
            store.profiles.touch(_OLD_GROUP, 333, "Kai", "kai_s8")
            store.profiles.reset_affinity(_OLD_GROUP, 333)
            store.plans.set_slang(_OLD_GROUP, "zzq", "a nap")
            store.stickers.add("f", "u8", "x", "s", chat_id=_OLD_GROUP)
            store.stickers.set_note("u8", "a sleepy cat", user_id=111, chat_id=_OLD_GROUP)
            store.reactions.add(chat_id=_OLD_GROUP, message_id=1, user_id=111, new_emoji="x")
            chat_settings.set_pacing(store, _OLD_GROUP, 0.25)
            chat_settings.set_paused(store, _OLD_GROUP, True)
            diary.write_entry(ctx.settings, "a quiet morning", source=diary.chat_source(ctx.settings, _OLD_GROUP))
            store.forgetme.set(222, True)
            before = _rows_of(store, _OLD_GROUP)
            await dispatcher.feed_update(bot, _group_update(**first))
            await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 2, text="hello"))
            got["passed"] = list(passed)
            got["moved"] = _rows_of(store, _NEW_GROUP) == before and not any(_rows_of(store, _OLD_GROUP).values())
            got["rows"] = (before, _rows_of(store, _NEW_GROUP), _rows_of(store, _OLD_GROUP))
            await dispatcher.feed_update(bot, _group_update(**second))
            await dispatcher.feed_update(bot, _group_update(**first))
            got["again"] = _rows_of(store, _NEW_GROUP) == before and not any(_rows_of(store, _OLD_GROUP).values())
            got["lists"] = [sorted(getattr(ctx.settings, f"{name}_chat_ids")) for name in ("allowed", "proactive", "auto_unpin")]
            got["worker"] = ctx.proactive.chat_ids()
            got["old_keys"] = [tuple(r) for r in store._conn.execute(
                "SELECT kind, key FROM plans WHERE key LIKE ? AND kind <> 'group_moved'", (f"{_OLD_GROUP}%",)).fetchall()]
            got["pacing"] = chat_settings.pacing_of(store, _NEW_GROUP, 0.5)
            got["paused"] = chat_settings.is_paused(store, _NEW_GROUP)
            got["recall"] = [r["content"] for r in store.memories.recall_dated(_NEW_GROUP, "quokka", 5)]
            got["two_characters"] = [r["content"] for r in store.memories.recall_dated(_NEW_GROUP, "红茶", 5)]
            got["slang"] = store.plans.list_slangs(_NEW_GROUP)
            got["sticker"] = store.stickers.words("u8", chat_id=_NEW_GROUP)
            got["reset"] = store.profiles._affinity_was_reset(_NEW_GROUP, 333)
            got["diary"] = diary.read_entries(ctx.settings, {}, group=True).text
            # The messages of a supergroup start again at ID 1: an old message with the ID 1 is another message.
            got["visible"] = [r["text"] for r in store.messages.visible(_NEW_GROUP, 20, read="s8")]
            got["new_line"] = store.messages.record(_NEW_GROUP, 111, "Mio", "first line", message_id=1, once=True)
            got["edited"] = store.messages.update_by_message_id(_NEW_GROUP, 2, "an edit of another message")
            got["reactions"] = store.reactions.counts_for_messages(_NEW_GROUP, [1, 2])
            got["ids"] = [r["message_id"] for r in store.messages.recent(_NEW_GROUP, 20)]
            rows = store.messages.recent(_NEW_GROUP, 20)
            got["numbers"] = [part.split(")")[0] for entry in format_transcript(rows, "Nami", index_tail=12)
                              for part in entry["content"].split("#")[1:]]
            got["quotes"] = [{n: r["text"] for n, r in rows_of.items()} for rows_of in tail_ref_maps(rows, 12)]
            store.forgetme.set(222, False)
            got["note_back"] = (store.profiles.get(_NEW_GROUP, 222) or {}).get("note")

        async def restarted(dispatcher, bot, ctx, got=got) -> None:
            passed = _probe(dispatcher)
            await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 9, text="hello again"))
            await dispatcher.feed_update(bot, _group_update(_OLD_GROUP, 9, text="nobody can write here"))
            got["after_restart"] = passed
            got["lists_after_restart"] = [sorted(getattr(ctx.settings, f"{n}_chat_ids")) for n in ("allowed", "proactive", "auto_unpin")]

        async def removed(dispatcher, bot, ctx, second=second, got=got) -> None:
            passed = _probe(dispatcher)
            await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 10, text="still here?"))
            await dispatcher.feed_update(bot, _group_update(**second))
            await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 11, text="and now?"))
            got["after_removal"] = passed

        with tempfile.TemporaryDirectory() as folder:
            run = run_main_until_polling(_OLD_GROUP, during=live, folder=folder, env=env)
            run_main_until_polling(_OLD_GROUP, during=restarted, folder=folder, env=env)
            run_main_until_polling(_ELSEWHERE, during=removed, folder=folder, env=env)
        name = f"s8_{order}"
        lists = [[_NEW_GROUP], [_NEW_GROUP, _ELSEWHERE], [_NEW_GROUP]]
        soft = {"raise_on_fail": False}
        check(f"{name}_a_line_in_the_new_chat_passes", got["passed"] == [_NEW_GROUP], got["passed"], **soft)
        check(f"{name}_each_row_is_under_the_new_id", got["moved"], got["rows"], **soft)
        check(f"{name}_the_second_message_changes_nothing", got["again"], **soft)
        check(f"{name}_each_list_of_chats_has_the_new_id", got["lists"] == lists, got["lists"], **soft)
        check(f"{name}_her_own_messages_go_to_the_new_chat", got["worker"] == [_NEW_GROUP], got["worker"], **soft)
        check(f"{name}_no_small_record_stays", got["old_keys"] == [], got["old_keys"], **soft)
        check(f"{name}_settings_of_the_chat", got["pacing"] == (0.25, False) and got["paused"], (got["pacing"], got["paused"]), **soft)
        check(f"{name}_memories", "Mio keeps a quokka plush" in got["recall"], got["recall"], **soft)
        check(f"{name}_memories_by_two_characters", "她喜欢红茶" in got["two_characters"], got["two_characters"], **soft)
        check(f"{name}_slang_and_sticker_note", got["slang"] == {"zzq": "a nap"} and got["sticker"] == "a sleepy cat",
              (got["slang"], got["sticker"]), **soft)
        check(f"{name}_affinity_reset", got["reset"], **soft)
        check(f"{name}_diary_entry_of_the_group", "a quiet morning" in got["diary"], got["diary"], **soft)
        check(f"{name}_an_answer_to_a_forgetme_member_stays_hidden",
              "I agree" not in got["visible"] and "w3" in got["visible"], got["visible"], **soft)
        check(f"{name}_a_new_message_id_is_not_an_old_message",
              got["new_line"] > 0 and got["edited"] == 0 and got["reactions"] == {}, (got["new_line"], got["edited"], got["reactions"]), **soft)
        check(f"{name}_no_old_message_id_is_a_target", sorted(set(got["ids"])) == [0, 1], got["ids"], **soft)
        # The number 1 in the prompt is the new message 1 only: a quote of an old line would go to a new message.
        check(f"{name}_an_old_line_has_no_number", got["numbers"] == ["1"] and all(
              set(rows_of.values()) == {"first line"} for rows_of in got["quotes"]), (got["numbers"], got["quotes"]), **soft)
        check(f"{name}_rememberme_brings_the_note_back", got["note_back"] == "likes tea", got["note_back"], **soft)
        check(f"{name}_after_a_restart", got["after_restart"] == [_NEW_GROUP] and got["lists_after_restart"] == lists,
              (got["after_restart"], got["lists_after_restart"]), **soft)
        check(f"{name}_the_owner_removes_the_group_by_its_old_id", got["after_removal"] == [], got["after_removal"], **soft)
        lines = [r.getMessage() for r in run.records if str(_NEW_GROUP) in r.getMessage() and str(_OLD_GROUP) in r.getMessage()]
        check(f"{name}_one_log_line_has_both_ids", len(lines) == 1, lines, **soft)


def test_s8_a_group_change_gives_no_other_access() -> None:
    """Only the service message of Telegram for an allowed group moves a group, and never into the rows of another one."""
    print("--- Section 8: What does not move a group ---")
    from aiogram.types import Chat, Message

    from tests.suites._fixtures import run_main_until_polling

    in_use = -1002000000555
    refused = {
        "a_group_that_is_not_allowed": dict(chat_id=_ELSEWHERE, migrate_to_chat_id=_ELSEWHERE_NEW),
        "a_new_chat_from_a_group_that_is_not_allowed": dict(chat_id=_ELSEWHERE_NEW, migrate_from_chat_id=_ELSEWHERE),
        "to_a_private_chat": dict(chat_id=_OLD_GROUP, migrate_to_chat_id=666),
        "from_a_private_chat": dict(chat_id=_ELSEWHERE_NEW, migrate_from_chat_id=777),
        "to_the_same_id": dict(chat_id=_OLD_GROUP, migrate_to_chat_id=_OLD_GROUP),
        "to_a_basic_group": dict(chat_id=_OLD_GROUP, migrate_to_chat_id=_ELSEWHERE),
        "a_private_chat_that_names_a_group": dict(chat_id=666, migrate_from_chat_id=_OLD_GROUP),
        "to_a_chat_that_has_rows": dict(chat_id=_OLD_GROUP, migrate_to_chat_id=in_use),
        "an_edit": dict(chat_id=_ELSEWHERE_NEW, migrate_from_chat_id=_OLD_GROUP, edited=True),
        "a_quote_of_a_service_message": dict(
            chat_id=_ELSEWHERE_NEW, text="look",
            reply_to_message=Message(message_id=4, date=0, chat=Chat(id=_ELSEWHERE_NEW, type="supergroup"), migrate_from_chat_id=_OLD_GROUP)),
    }
    results: dict = {}

    async def live(dispatcher, bot, ctx) -> None:
        store = ctx.store
        passed = _probe(dispatcher)
        for chat in (_OLD_GROUP, _ELSEWHERE, 777):
            _fill_chat(store, chat)
        store.memories.add(in_use, "a fact of another group", weight=3)
        chats = (_OLD_GROUP, _ELSEWHERE, _ELSEWHERE_NEW, in_use, 777, 666)
        before = {chat: _rows_of(store, chat) for chat in chats}
        for number, (name, fields) in enumerate(refused.items(), start=10):
            passed.clear()
            await dispatcher.feed_update(bot, _group_update(message_id=number, **fields))
            for chat in (_ELSEWHERE, _ELSEWHERE_NEW, in_use, 666):
                await dispatcher.feed_update(bot, _group_update(chat, number + 100, text="can I come in"))
            results[name] = ([c for c in passed if c != _OLD_GROUP], {chat: _rows_of(store, chat) for chat in chats} == before)
        # The control: the same group with a real change.
        passed.clear()
        await dispatcher.feed_update(bot, _group_update(_OLD_GROUP, 90, migrate_to_chat_id=_NEW_GROUP))
        # Telegram never moves one group two times, and two groups never become one.
        await dispatcher.feed_update(bot, _group_update(_OLD_GROUP, 91, migrate_to_chat_id=_ELSEWHERE_NEW))
        for chat in (_NEW_GROUP, _ELSEWHERE_NEW):
            await dispatcher.feed_update(bot, _group_update(chat, 92, text="hello"))
        results["control"] = passed

    async def each_group(dispatcher, bot, ctx) -> None:
        # ALLOWED_CHAT_IDS=*: the old chat stays allowed, so the record of the move is what stops a second one.
        store = ctx.store
        _probe(dispatcher)
        _fill_chat(store, _OLD_GROUP)
        await dispatcher.feed_update(bot, _group_update(_OLD_GROUP, 90, migrate_to_chat_id=_NEW_GROUP))
        _fill_chat(store, _OLD_GROUP)
        await dispatcher.feed_update(bot, _group_update(_OLD_GROUP, 91, migrate_to_chat_id=_ELSEWHERE_NEW))
        results["each_group"] = [any(_rows_of(store, chat).values()) for chat in (_NEW_GROUP, _ELSEWHERE_NEW)]

    run_main_until_polling(_OLD_GROUP, during=live, env={"OWNER_IDS": "777"})
    run_main_until_polling(during=each_group, env={"ALLOWED_CHAT_IDS": "*"})
    check("s8_one_group_moves_one_time", results["each_group"] == [True, False], results["each_group"], raise_on_fail=False)
    for name in refused:
        entered, same = results[name]
        check(f"s8_{name}_gives_no_access", entered == [], entered, raise_on_fail=False)
        check(f"s8_{name}_moves_no_row", same, raise_on_fail=False)
    check("s8_the_real_change_works_after_them", results["control"] == [_NEW_GROUP], results["control"])


def _place_update(chat_id: int, number: int, by: int, before: str, after: str, *, kind: str | None = None) -> object:
    """An update as Telegram sends it when the user `by` changes her place in a chat (`my_chat_member`)."""
    from datetime import UTC, datetime

    from aiogram import types

    def status(name: str) -> object:
        her = types.User(id=4242, is_bot=True, first_name="Nami")
        if name == "administrator":
            rights = {f: False for f, info in types.ChatMemberAdministrator.model_fields.items() if info.is_required() and f != "user"}
            return types.ChatMemberAdministrator(user=her, **rights)
        return {"left": types.ChatMemberLeft, "member": types.ChatMemberMember}[name](user=her)

    kind = kind or ("supergroup" if chat_id < -(10**12) else "group")
    change = types.ChatMemberUpdated(
        chat=types.Chat(id=chat_id, type=kind, title="Tea club"), from_user=types.User(id=by, is_bot=False, first_name="Mio"),
        date=datetime.now(UTC), old_chat_member=status(before), new_chat_member=status(after),
    )
    return types.Update(update_id=number, my_chat_member=change)


def test_s8_an_owner_adds_her_to_a_group() -> None:
    """An owner who adds her to a group in Telegram gives the permission: she talks there at once and after a restart.
    Any other user gives none, and the permission ends when another user brings her back."""
    print("--- Section 8: An owner adds her to a group ---")
    import tempfile
    from unittest.mock import AsyncMock

    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendMessage

    from app.access import her_groups
    from tests.suites._fixtures import run_main_until_polling

    owner, other = 777, 111
    club, silent, others, channel = -1002000000888, -1002000000777, -1002000000666, -1002000000444
    got: dict = {}
    numbers = iter(range(10, 10_000))

    async def lines(dispatcher, bot, passed, *chats) -> list[int]:
        passed.clear()
        for chat in chats:
            await dispatcher.feed_update(bot, _group_update(chat, next(numbers), text="hello"))
        return list(passed)

    async def place(dispatcher, bot, ctx, chat, by, before, after, **kind) -> None:
        await dispatcher.feed_update(bot, _place_update(chat, next(numbers), by, before, after, **kind), ctx=ctx)

    async def first(dispatcher, bot, ctx) -> None:
        passed = _probe(dispatcher)
        bot.send_message = AsyncMock()
        everywhere = (club, others, channel, _OLD_GROUP)
        got["before"] = await lines(dispatcher, bot, passed, *everywhere)
        await place(dispatcher, bot, ctx, club, owner, "left", "member")
        await place(dispatcher, bot, ctx, others, other, "left", "member")
        await place(dispatcher, bot, ctx, others, owner, "member", "administrator")
        await place(dispatcher, bot, ctx, channel, owner, "left", "administrator", kind="channel")
        await place(dispatcher, bot, ctx, _OLD_GROUP, owner, "left", "member")
        got["after"] = await lines(dispatcher, bot, passed, *everywhere)
        got["told"] = [(c.args[0], "Tea club" in c.args[1]) for c in bot.send_message.await_args_list]
        got["worker"] = ctx.proactive.chat_ids()
        bot.send_message = AsyncMock(side_effect=TelegramForbiddenError(method=SendMessage(chat_id=owner, text="x"), message="synthetic"))
        await place(dispatcher, bot, ctx, silent, owner, "left", "member")
        got["with_no_private_chat"] = await lines(dispatcher, bot, passed, silent)

    async def second(dispatcher, bot, ctx) -> None:
        passed = _probe(dispatcher)
        got["restart"] = await lines(dispatcher, bot, passed, club, silent, others)
        for chat in (club, silent, _OLD_GROUP):
            await place(dispatcher, bot, ctx, chat, other, "member", "left")
        got["worker_when_she_left"] = ctx.proactive.chat_ids()
        await place(dispatcher, bot, ctx, club, other, "left", "member")
        await place(dispatcher, bot, ctx, silent, owner, "left", "member")
        await place(dispatcher, bot, ctx, _OLD_GROUP, other, "left", "member")
        got["back"] = await lines(dispatcher, bot, passed, club, silent, _OLD_GROUP)
        got["worker_after"] = ctx.proactive.chat_ids()

    async def third(dispatcher, bot, ctx) -> None:
        passed = _probe(dispatcher)
        got["back_restart"] = await lines(dispatcher, bot, passed, club, silent, _OLD_GROUP)
        await place(dispatcher, bot, ctx, silent, other, "administrator", "member")
        got["another_right"] = await lines(dispatcher, bot, passed, silent)

    async def with_another_owner(dispatcher, bot, ctx) -> None:
        got["with_another_owner"] = await lines(dispatcher, bot, _probe(dispatcher), silent, _OLD_GROUP)

    async def fourth(dispatcher, bot, ctx) -> None:
        passed = _probe(dispatcher)
        got["owner_is_back"] = await lines(dispatcher, bot, passed, silent)
        # She was off when a member removed her, and Telegram keeps an update for 24 hours only.
        await place(dispatcher, bot, ctx, silent, other, "left", "member")
        got["back_with_no_word_that_she_left"] = await lines(dispatcher, bot, passed, silent)

    async def each_group(dispatcher, bot, ctx) -> None:
        bot.send_message = AsyncMock()
        await place(dispatcher, bot, ctx, club, owner, "left", "member")
        got["each_group"] = (bot.send_message.await_count, her_groups(ctx.settings))

    async def then_a_list(dispatcher, bot, ctx) -> None:
        got["then_a_list"] = await lines(dispatcher, bot, _probe(dispatcher), club, others)

    env = {"OWNER_IDS": str(owner), "PROACTIVE_ENABLED": "true"}
    with tempfile.TemporaryDirectory() as folder:
        for during in (first, second, third, with_another_owner, fourth):
            settings = {**env, "OWNER_IDS": "888"} if during is with_another_owner else env
            run = run_main_until_polling(_OLD_GROUP, during=during, folder=folder, env=settings)
    with tempfile.TemporaryDirectory() as folder:
        run_main_until_polling(during=each_group, folder=folder, env={**env, "ALLOWED_CHAT_IDS": "*"})
        run_main_until_polling(_OLD_GROUP, during=then_a_list, folder=folder, env=env)
    # Telegram sends only the kinds of updates that the polling asks for.
    missing = set(run.dispatcher.resolve_used_update_types()) - set(run.asked)
    check("s8_the_polling_asks_for_each_kind_with_a_handler", missing == set(), missing, raise_on_fail=False)
    wanted = {
        "before": [_OLD_GROUP], "after": [club, _OLD_GROUP], "told": [(owner, True)], "worker": sorted([club, _OLD_GROUP]),
        "with_no_private_chat": [silent], "restart": [club, silent], "back": [silent, _OLD_GROUP],
        "worker_when_she_left": [_OLD_GROUP], "worker_after": sorted([silent, _OLD_GROUP]), "back_restart": [silent, _OLD_GROUP],
        "another_right": [silent], "with_another_owner": [_OLD_GROUP], "owner_is_back": [silent], "back_with_no_word_that_she_left": [],
        "each_group": (0, set()), "then_a_list": [club],
    }
    for name, value in wanted.items():
        check(f"s8_owner_adds_her_{name}", got.get(name) == value, got.get(name), raise_on_fail=False)


def test_s8_a_group_of_an_owner_becomes_a_supergroup() -> None:
    """The change to a supergroup can look like "she left, and a user added her". The permission of the owner stays, and
    what she knows of the group moves, in each order of the updates."""
    print("--- Section 8: A group that an owner added her to becomes a supergroup ---")
    import itertools
    import tempfile

    from tests.suites._fixtures import run_main_until_polling

    owner, other = 777, 111
    steps = {
        "told": lambda: _group_update(_ELSEWHERE, 50, migrate_to_chat_id=_ELSEWHERE_NEW),
        "left": lambda: _place_update(_ELSEWHERE, 51, other, "member", "left"),
        "came_by_other": lambda: _place_update(_ELSEWHERE_NEW, 52, other, "left", "member"),
        "came_by_owner": lambda: _place_update(_ELSEWHERE_NEW, 53, owner, "left", "member"),
    }
    results: dict = {}
    for came, from_env in itertools.product(("came_by_other", "came_by_owner"), (False, True)):
        for order in itertools.permutations(("told", "left", came)):
            async def live(dispatcher, bot, ctx, order=order, from_env=from_env) -> None:
                passed = _probe(dispatcher)
                if not from_env:
                    await dispatcher.feed_update(bot, _place_update(_ELSEWHERE, 40, owner, "left", "member"), ctx=ctx)
                ctx.store.memories.add(_ELSEWHERE, "a fact of the group", weight=3)
                for step in order:
                    await dispatcher.feed_update(bot, steps[step](), ctx=ctx)
                await dispatcher.feed_update(bot, _group_update(_ELSEWHERE_NEW, 60, text="hello"))
                results[key] = [list(passed), _rows_of(ctx.store, _ELSEWHERE_NEW)["memories"]]
                # Later, she leaves the supergroup and another user brings her back.
                passed.clear()
                for number, (before, after) in enumerate((("member", "left"), ("left", "member")), start=70):
                    await dispatcher.feed_update(bot, _place_update(_ELSEWHERE_NEW, number, other, before, after), ctx=ctx)
                await dispatcher.feed_update(bot, _group_update(_ELSEWHERE_NEW, 72, text="and now?"))
                results[key].append(list(passed))

            async def restarted(dispatcher, bot, ctx) -> None:
                passed = _probe(dispatcher)
                await dispatcher.feed_update(bot, _group_update(_ELSEWHERE_NEW, 61, text="hello again"))
                results[key].append(list(passed))

            key = f"{'setting' if from_env else 'owner'}_{'_'.join(order)}"
            allowed = _ELSEWHERE if from_env else _OLD_GROUP
            with tempfile.TemporaryDirectory() as folder:
                run_main_until_polling(allowed, during=live, folder=folder, env={"OWNER_IDS": str(owner)})
                run_main_until_polling(allowed, during=restarted, folder=folder, env={"OWNER_IDS": str(owner)})
    # The permission of the setting stays when another user brings her back. The one of an owner ends.
    wrong = {k: v for k, v in results.items() if v != [[_ELSEWHERE_NEW], 1, *([[_ELSEWHERE_NEW]] * 2 if k.startswith("setting") else [[], []])]}
    check("s8_each_order_keeps_the_group", len(results) == 24 and wrong == {}, wrong)


def test_s8_a_refused_message_tells_the_new_chat() -> None:
    """She got no service message, because she was off for too long. Telegram refuses her next message to the old chat
    and names the new one: she goes on there. A refusal for another chat moves nothing."""
    print("--- Section 8: A refused message tells the new chat ---")
    from aiogram.exceptions import TelegramMigrateToChat
    from aiogram.methods import SendMessage

    from tests.suites._fixtures import request_through_bot, run_main_until_polling

    got: dict = {}

    async def live(dispatcher, bot, ctx) -> None:
        store = ctx.store
        passed = _probe(dispatcher)
        for chat in (_OLD_GROUP, _ELSEWHERE):
            _fill_chat(store, chat)
        before = _rows_of(store, _OLD_GROUP)

        async def send(chat: int, new: int) -> bool:
            """One message through the request middlewares of the bot. True when the caller gets the refusal."""
            method = SendMessage(chat_id=chat, text="a synthetic line")

            async def request(_bot, _method):
                raise TelegramMigrateToChat(method=method, message="Bad Request: group chat was upgraded", migrate_to_chat_id=new)

            try:
                await request_through_bot(bot, request, method)
            except TelegramMigrateToChat:
                return True
            return False

        got["told"] = [await send(_ELSEWHERE, _ELSEWHERE_NEW), await send(777, _ELSEWHERE_NEW), await send(_OLD_GROUP, 666)]
        got["other"] = [any(_rows_of(store, chat).values()) for chat in (_ELSEWHERE_NEW, 666)] + [_rows_of(store, _OLD_GROUP) == before]
        got["told"].append(await send(_OLD_GROUP, _NEW_GROUP))
        got["moved"] = _rows_of(store, _NEW_GROUP) == before and not any(_rows_of(store, _OLD_GROUP).values())
        await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 2, text="hello"))
        got["passed"] = passed

    run_main_until_polling(_OLD_GROUP, during=live)
    check("s8_the_caller_gets_each_refusal", got["told"] == [True] * 4, got["told"], raise_on_fail=False)
    check("s8_a_refusal_for_another_chat_moves_nothing", got["other"] == [False, False, True], got["other"], raise_on_fail=False)
    check("s8_a_refusal_moves_the_group", got["moved"] and got["passed"] == [_NEW_GROUP], (got["moved"], got["passed"]))


def test_s8_a_failed_move_changes_nothing() -> None:
    """An error of the database in the middle of the move leaves all rows and the allow list. The second service message
    of Telegram does the move."""
    print("--- Section 8: A move is all rows or none ---")
    from tests.suites._fixtures import run_main_until_polling

    got: dict = {}

    async def live(dispatcher, bot, ctx) -> None:
        store = ctx.store
        passed = _probe(dispatcher)
        _fill_chat(store, _OLD_GROUP)
        store.plans.put("chat_pacing", str(_OLD_GROUP), payload="0.25")
        before = _rows_of(store, _OLD_GROUP)
        tables = _chat_tables(store)
        for table in tables:
            store._conn.execute(f"CREATE TRIGGER stop_s8 BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
            await dispatcher.feed_update(bot, _group_update(_OLD_GROUP, 5001, migrate_to_chat_id=_NEW_GROUP))
            store._conn.execute("DROP TRIGGER stop_s8")
            got[table] = (_rows_of(store, _OLD_GROUP) == before and not any(_rows_of(store, _NEW_GROUP).values())
                          and store.plans.get("chat_pacing", str(_OLD_GROUP)) is not None)
        passed.clear()
        await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 2, text="hello"))
        got["not_yet"] = list(passed)
        await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 1, migrate_from_chat_id=_OLD_GROUP))
        await dispatcher.feed_update(bot, _group_update(_NEW_GROUP, 3, text="hello"))
        got["then"] = passed
        got["rows"] = _rows_of(store, _NEW_GROUP) == before
        got["tables"] = tables

    run = run_main_until_polling(_OLD_GROUP, during=live)
    check("s8_an_error_in_each_table_moves_no_row", all(got[t] for t in got["tables"]), got, raise_on_fail=False)
    check("s8_a_failed_move_gives_no_access", got["not_yet"] == [], got["not_yet"], raise_on_fail=False)
    check("s8_the_next_service_message_does_the_move", got["then"] == [_NEW_GROUP] and got["rows"], got["then"], raise_on_fail=False)
    errors = [r.getMessage() for r in run.records if r.levelname == "ERROR" and str(_OLD_GROUP) in r.getMessage()]
    check("s8_a_failed_move_writes_an_error_line", len(errors) == len(got["tables"]), errors[:2])


def main() -> int:
    print("=== Domain Test Suite: Security and Access Control (test_suite_security.py) ===")
    test_focused_leaderboard_group_context()
    test_focused_leaderboard_callback_authorization()
    test_focused_settings_fallback()
    test_s1_access_control_and_permissions()
    test_s2_bracket_and_directive_leak_defense()
    test_s2_a_copied_reaction_mark_stays_home()
    test_s3_html_and_think_tag_sanitization()
    test_s4_stopword_and_punctuation_purification()
    test_s5_the_hook_stops_a_key()
    test_s6_streaming_directive_leak()
    test_s6_stream_holds_a_directive_that_spans_a_separator()
    test_s6_stream_shows_only_the_start_of_the_sent_bubble()
    test_s7_callback_authorization()
    test_s8_an_allowed_group_becomes_a_supergroup()
    test_s8_a_group_change_gives_no_other_access()
    test_s8_an_owner_adds_her_to_a_group()
    test_s8_a_group_of_an_owner_becomes_a_supergroup()
    test_s8_a_refused_message_tells_the_new_chat()
    test_s8_a_failed_move_changes_nothing()

    print(f"\nSECURITY DOMAIN SUITE FINISHED: PASS={PASS}, FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
