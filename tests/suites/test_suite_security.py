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

    guard = AccessGuard(s_whitelist)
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
    guard = AccessGuard(s_whitelist)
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

    print(f"\nSECURITY DOMAIN SUITE FINISHED: PASS={PASS}, FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
