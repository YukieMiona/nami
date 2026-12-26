#!/usr/bin/env python3
"""Domain test suite for i18n and prompt template decoupling.

Verifies:
1. Dynamic loading of JSON catalogs from locales/zh.json and locales/en.json.
2. Resilient fallback to default locale and in-memory builtins.
3. Externalization of prompt templates in prompts/zh/ and prompts/en/.
4. Byte-for-byte fidelity and SHA-256 integrity for CORE_PERSONA.
5. Localization decoupling in app/game.py (idiom, number bomb, and rock-paper-scissors).
6. English standardization of docstrings and comments.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import unittest.mock
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

os.environ.pop("NO_PROXY", None)
os.environ.pop("no_proxy", None)

# The checks of this suite read the zh catalog. The runner sets no locale.
os.environ["BOT_LOCALE"] = "zh"

import _botroot

ROOT = Path(_botroot.code_root())
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import game, i18n, persona_text, planner

PASS = 0
FAIL = 0


_CHECK_PASS_MARKER = "  [PASS]"
try:
    from ._fixtures import check
except (ImportError, ValueError):
    from tests.suites._fixtures import check


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()



def _idle_prompt_worker():
    """A ProactiveWorker made by its constructor, with the three chat reads of `_idle_prompt` set."""
    from types import SimpleNamespace

    from app.config import Settings
    from app.db import Store
    from app.proactive import ProactiveWorker

    worker = ProactiveWorker(store=Store(":memory:"), llm=None, settings=Settings.load(), ctx=SimpleNamespace(), bot=None)
    worker._last_human_ts = lambda cid: 1700000000.0
    worker._recent_lines = lambda cid: ["Alice: Hello world"]
    worker._recent_bot_topics = lambda cid: []
    return worker

def test_section_1_locale_catalogs() -> None:
    print("\n--- Section 1: Locales Catalog & Dynamic Loader ---")
    locales_dir = ROOT / "locales"
    check("locales_dir_exists", locales_dir.is_dir())

    zh_file = locales_dir / "zh.json"
    en_file = locales_dir / "en.json"
    check("zh_catalog_exists", zh_file.is_file())
    check("en_catalog_exists", en_file.is_file())

    zh_data = json.loads(zh_file.read_text(encoding="utf-8"))
    en_data = json.loads(en_file.read_text(encoding="utf-8"))

    check("zh_has_strings_and_canned", "strings" in zh_data and "canned" in zh_data)
    check("en_has_strings_and_canned", "strings" in en_data and "canned" in en_data)

    # Key symmetry
    zh_keys = set(zh_data["strings"].keys())
    en_keys = set(en_data["strings"].keys())
    check("key_symmetry_strings", zh_keys == en_keys, f"diff: {zh_keys ^ en_keys}")

    zh_canned_keys = set(zh_data["canned"].keys())
    en_canned_keys = set(en_data["canned"].keys())
    check(
        "key_symmetry_canned",
        zh_canned_keys == en_canned_keys,
        f"diff: {zh_canned_keys ^ en_canned_keys}",
    )


def test_section_2_i18n_translation() -> None:
    print("\n--- Section 2: i18n Translation & Interpolation ---")
    # Reset and reload
    i18n.reload_locales()

    check("translate_zh_default", "智能体控制面板" in i18n.t("panel_title", locale="zh"))
    check("translate_en_explicit", "Agent Control Panel" in i18n.t("panel_title", locale="en"))

    # Interpolation test
    zh_bomb = i18n.t("game_guess_bomb_hit", locale="zh", player_name="张三", target=42, attempts=5)
    en_bomb = i18n.t("game_guess_bomb_hit", locale="en", player_name="Alice", target=42, attempts=5)
    check(
        "zh_bomb_rendered",
        "轰！！！踩中数字炸弹" in zh_bomb and "42" in zh_bomb and "张三" in zh_bomb,
    )
    check(
        "en_bomb_rendered",
        "BOOM! Number bomb detonated" in en_bomb and "42" in en_bomb and "Alice" in en_bomb,
    )

    # Missing key fallback
    check("fallback_missing_key", i18n.t("non_existent_key_xyz") == "non_existent_key_xyz")


def test_section_3_prompt_externalization() -> None:
    print("\n--- Section 3: Prompt Template Externalization ---")
    prompts_dir = ROOT / "prompts"
    check("prompts_dir_exists", prompts_dir.is_dir())

    for lang in ("zh", "en"):
        p_lang = prompts_dir / lang
        check(f"{lang}_prompts_dir_exists", p_lang.is_dir())
        # Localized persona templates (core persona & traits remain localized)
        for template in (
            "core_persona",
            "traits_savage",
            "traits_normal",
            "traits_mild",
        ):
            f = p_lang / f"{template}.txt"
            check(f"{lang}_{template}_exists", f.is_file(), f"missing {f}")
        # Machine-task templates are English-only
        if lang == "en":
            for template in ("planner_week", "planner_day", "planner_mood", "summaries", "memory_extract"):
                f = p_lang / f"{template}.txt"
                check(f"en_{template}_exists", f.is_file(), f"missing {f}")


def test_section_4_persona_integrity() -> None:
    print("\n--- Section 4: CORE_PERSONA Byte Fidelity & SHA-256 ---")
    # Updated with each persona change: admit mistakes, honesty rules (up by 9 or 10).
    expected_sha = "44905ef1b021eb9f422e962d2203096c8c2d5d9b8f7dd540793f72686b1ea3f9"
    expected_len = 2576

    check("persona_sha256_unaltered", sha256(persona_text.CORE_PERSONA) == expected_sha)
    check("persona_length_unaltered", len(persona_text.CORE_PERSONA) == expected_len)
    check("persona_has_single_topic", "【聚焦单一话题】" in persona_text.CORE_PERSONA)
    check("persona_has_name_placeholder", "{name}" in persona_text.CORE_PERSONA)

    # External template loader test
    zh_loaded = persona_text.load_prompt_template("core_persona", "zh")
    check("loaded_zh_matches_core", zh_loaded == persona_text.CORE_PERSONA)
    en_loaded = persona_text.load_prompt_template("core_persona", "en")
    check("loaded_en_distinct", "Focus on a Single Topic" in en_loaded)


def test_section_5_planner_prompts() -> None:
    print("\n--- Section 5: Planner Prompt Templates (English source of truth) ---")
    zh_week = planner.load_planner_prompt("planner_week", "zh")
    zh_day = planner.load_planner_prompt("planner_day", "zh")
    zh_mood = planner.load_planner_prompt("planner_mood", "zh")

    check("planner_week_template_loaded", "You are 小鲸." in zh_week)
    check("planner_day_template_loaded", "You are 小鲸." in zh_day)
    check("planner_mood_template_loaded", "You are 小鲸." in zh_mood)
    check("planner_name_placeholder_filled", "{name}" not in zh_week + zh_day + zh_mood)

    en_week = planner.load_planner_prompt("planner_week", "en")
    check("planner_en_template_loaded", "You are Nami." in en_week)


def test_section_6_game_localization() -> None:
    print("\n--- Section 6: Game Module Localization ---")
    # Idiom session rejection
    sess = game.IdiomGameSession(12345, "心旷神怡")
    ok, msg = sess.accept("abc")
    check("idiom_invalid_length_msg", not ok and "四个字" in msg)

    ok, msg = sess.accept("心旷神怡")
    check("idiom_repeated_msg", not ok and "前面已经接过了" in msg)

    # Number bomb session
    guess_sess = game.GuessNumberGameSession(12345, 100)
    guess_sess.low = 10
    guess_sess.high = 20
    is_valid, msg, is_bomb = guess_sess.guess(5)
    check("guess_out_of_range_msg", not is_valid and not is_bomb and "超出当前有效区间" in msg)

    # Number bomb hit and HTML escaping
    bomb_sess = game.GuessNumberGameSession(12345, 100)
    bomb_sess.target = 50
    _, hit_msg, is_hit = bomb_sess.guess(50, player_name="<b>hacker</b>")
    check(
        "guess_bomb_html_escaped",
        is_hit and "&lt;b&gt;hacker&lt;/b&gt;" in hit_msg and "<b>hacker</b>" not in hit_msg,
    )

    _, none_msg, is_none_hit = bomb_sess.guess(50, player_name=None)
    check("guess_bomb_none_player_fallback", is_none_hit and "群友" in none_msg)


def test_section_7_remaining_decoupling() -> None:
    print("\n--- Section 7: Work Order 2 Edge Modules Decoupling ---")
    # 1. Summaries prompt (English source of truth)
    from app.summaries import load_summary_prompt
    prompts_dir = ROOT / "prompts"
    en_sum = (prompts_dir / "en" / "summaries.txt").read_text(encoding="utf-8")
    check("en_summaries_template_exists", "summarizing historical group chat transcripts" in en_sum)
    zh_sum = load_summary_prompt("zh")
    check("zh_summaries_fallback_en", "summarizing historical group chat transcripts" in zh_sum)

    # 2. Canned tones dynamic resolution
    zh_savage_ping = i18n.pick_canned("ping_awake", locale="zh", tone="savage")
    en_savage_ping = i18n.pick_canned("ping_awake", locale="en", tone="savage")
    check(
        "zh_savage_canned_resolved",
        any(w in zh_savage_ping for w in ("死不了", "催什么", "活得好好", "敲什么")),
    )
    check(
        "en_savage_canned_resolved",
        any(w in en_savage_ping for w in ("Not dead", "rushing", "Alive and well", "broken")),
    )

    # 4. Handlers new UI keys
    check("i18n_btn_hub_zh", "返回大厅" in i18n.t("btn_back_to_hub", locale="zh"))
    check("i18n_btn_hub_en", "Return to Hub" in i18n.t("btn_back_to_hub", locale="en"))
    check("i18n_toast_rank_zh", "已打开本群活跃排行榜" in i18n.t("toast_rank_opened", locale="zh"))
    check(
        "i18n_toast_rank_en",
        "Opened group activity leaderboard" in i18n.t("toast_rank_opened", locale="en"),
    )
    check(
        "i18n_taboo_del_zh", "已解除雷区话题" in i18n.t("taboo_deleted", locale="zh", topic="测试")
    )
    check(
        "i18n_taboo_del_en",
        "Removed taboo topic" in i18n.t("taboo_deleted", locale="en", topic="Test"),
    )


def test_section_8_systemic_decoupling() -> None:
    print("\n--- Section 8: Systemic Prompts & Games Decoupling ---")
    i18n.reload_locales()
    prompts_dir = ROOT / "prompts"
    # Machine-task prompts are English-only
    for tmpl in ("memory_extract", "memory_profile", "media_vision", "media_tag", "media_pick"):
        check(f"en_{tmpl}_prompt_exists", (prompts_dir / "en" / f"{tmpl}.txt").is_file())

    # Handlers games translation
    check("game_hub_title_zh", "社群娱乐" in i18n.t("game_hub_title", locale="zh"))
    check("game_hub_title_en", "Entertainment" in i18n.t("game_hub_title", locale="en"))
    check("game_btn_fortune_zh", "测算今日运势" in i18n.t("game_btn_fortune", locale="zh"))
    check("game_btn_fortune_en", "Fortune" in i18n.t("game_btn_fortune", locale="en"))


def test_section_9_review_remediation() -> None:
    print("\n--- Section 9: Adversarial Review Remediation Verifications ---")
    i18n.reload_locales()
    # 1. link_title_wrap
    zh_wrap = i18n.t("link_title_wrap", locale="zh", title="示例标题")
    en_wrap = i18n.t("link_title_wrap", locale="en", title="Example Title")
    check("link_title_wrap_zh", "（示例标题）" in zh_wrap)
    check("link_title_wrap_en", "(Example Title)" in en_wrap)

    # 2. Prompt Loader resiliency with empty file
    from app import media, media_prompts, memory

    temp_empty = ROOT / "prompts" / "zh" / "temp_empty_test.txt"
    try:
        temp_empty.write_text("", encoding="utf-8")
        # Empty file should not override defaults
        val = media_prompts.load_media_prompt("temp_empty_test")
        check("empty_media_prompt_fallback", val == "")
        mem_val = memory.load_memory_prompt("temp_empty_test")
        check("empty_memory_prompt_fallback", mem_val == "")
    finally:
        if temp_empty.is_file():
            temp_empty.unlink()


def test_section_10_runtime_files_directives_and_prompt_schemas() -> None:
    print("\n--- Section 10: Runtime Files, Directives & Prompt Schemas ---")
    # 1. Dockerfile copies runtime resources
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    check("dockerfile_copies_locales", "COPY locales ./locales" in dockerfile)
    check("dockerfile_copies_prompts", "COPY prompts ./prompts" in dockerfile)

    # 2. Persona parses English directives [[sticker:happy]]
    from app.reply_parse import parse_reply

    _segments, sticker = parse_reply("Hello world [[sticker:happy]]")
    check("english_sticker_directive_parsed", sticker == "happy")

    # 3. memory_extract schema contract
    mem_ex_en = (ROOT / "prompts" / "en" / "memory_extract.txt").read_text(encoding="utf-8")
    check("memory_extract_has_memories_key", '"memories"' in mem_ex_en)
    check("memory_extract_has_slangs_key", '"slangs"' in mem_ex_en)

    # 4. memory_profile schema contract
    mem_pr_en = (ROOT / "prompts" / "en" / "memory_profile.txt").read_text(encoding="utf-8")
    check("memory_profile_has_notes_key", '"notes"' in mem_pr_en)
    check("memory_profile_has_hidden_notes_key", '"hidden_notes"' in mem_pr_en)

    # 5. planner_week schema example
    plan_wk_en = (ROOT / "prompts" / "en" / "planner_week.txt").read_text(encoding="utf-8")
    check("planner_week_has_days_example", '"days"' in plan_wk_en and '"blocks"' in plan_wk_en)

    # 6. HTML ampersand escaping
    zh_cat = json.loads((ROOT / "locales" / "zh.json").read_text(encoding="utf-8"))
    en_cat = json.loads((ROOT / "locales" / "en.json").read_text(encoding="utf-8"))
    raw_and_in_html = False
    for cat in (zh_cat, en_cat):
        for k, v in cat.get("strings", {}).items():
            if "<b>" in v and "&" in v:
                clean = re.sub(r"&(?:amp|lt|gt|quot);", "", v)
                if "&" in clean:
                    raw_and_in_html = True
                    print(f"  [WARN] Unescaped & in string key: {k} -> {v}")
    check("html_ampersands_escaped", not raw_and_in_html)


def test_section_11_real_handlers_i18n_execution() -> None:
    print("\n--- Section 11: Real Handlers Execution & i18n Output Verification ---")
    import asyncio
    import dataclasses
    from types import SimpleNamespace
    from unittest.mock import patch

    from app import handlers
    from app.config import Settings
    from app.db import Store

    class MockMsg:
        def __init__(self, user_id=12345, chat_id=-100999, text=""):
            self.chat = SimpleNamespace(id=chat_id, type="group", title="Test Group")
            self.from_user = SimpleNamespace(id=user_id, full_name="Tester", username="tester")
            self.message_id = 999
            self.text = text
            self.replies = []

        async def reply(self, text: str, **kwargs):
            self.replies.append(text)

    class MockQuery:
        def __init__(self, data="hub:home:-100999", user_id=12345, chat_id=-100999):
            self.data = data
            self.from_user = SimpleNamespace(id=user_id, full_name="Tester", username="tester")
            self.message = SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="group", title="Test Group"),
                message_id=888,
            )
            self.answers = []

        async def answer(self, text=None, **kwargs):
            if text:
                self.answers.append((text, kwargs.get("show_alert", False)))

        async def edit_text(self, text, **kwargs):
            pass

    store = Store(":memory:")
    settings = Settings.load()
    settings = dataclasses.replace(settings, owner_ids=frozenset({88888888}), persona_tone="normal")
    ctx = SimpleNamespace(store=store, settings=settings, bot_name="Nami")

    # --- Chinese Locale Verification (zh) ---
    i18n.set_locale("zh")

    # 1. on_taboo real execution (empty taboos list) in zh
    msg_taboo_zh = MockMsg(user_id=12345, text="/taboo")
    asyncio.run(handlers.on_taboo(msg_taboo_zh, ctx))
    check("real_taboo_replied_zh", len(msg_taboo_zh.replies) == 1)
    check("real_taboo_zh_rendered", "本群暂未设定敏感禁忌雷区" in msg_taboo_zh.replies[0])

    # 2. on_taboo non-owner denial execution in zh
    msg_taboo_del_zh = MockMsg(user_id=12345, text="/taboo del 某话题")
    asyncio.run(handlers.on_taboo(msg_taboo_del_zh, ctx))
    check("real_taboo_deny_replied_zh", len(msg_taboo_del_zh.replies) == 1)
    check("real_taboo_deny_zh_rendered", "只有管理员可以移除" in msg_taboo_del_zh.replies[0])

    # 3. on_price missing hardware execution in zh
    msg_price_zh = MockMsg(user_id=12345, text="/price nonexistent_hardware_xyz")
    asyncio.run(handlers.on_price(msg_price_zh))
    check("real_price_replied_zh", len(msg_price_zh.replies) == 1)
    check("real_price_zh_rendered", "基准行情记录" in msg_price_zh.replies[0])

    # 4. on_price usage execution in zh
    msg_price_usage_zh = MockMsg(user_id=12345, text="/price")
    asyncio.run(handlers.on_price(msg_price_usage_zh))
    check("real_price_usage_replied_zh", len(msg_price_usage_zh.replies) == 1)
    check("real_price_usage_zh_rendered", "行情查询助手" in msg_price_usage_zh.replies[0])

    # 5. on_tone reset execution by owner in zh
    msg_tone_zh = MockMsg(user_id=88888888, text="/tone reset")
    asyncio.run(handlers.on_tone(msg_tone_zh, ctx))
    check("real_tone_replied_zh", len(msg_tone_zh.replies) == 1)
    check("real_tone_zh_rendered", "已重置本群性格" in msg_tone_zh.replies[0])

    # 6. on_hub_callback toast alerts real execution in zh
    q_hub_zh = MockQuery(data="hub:home:-100999", user_id=12345, chat_id=-100999)
    asyncio.run(handlers.on_hub_callback(q_hub_zh, ctx))
    check("real_hub_toast_answered_zh", len(q_hub_zh.answers) >= 1)
    check("real_hub_toast_zh_rendered", "已返回功能大厅" in q_hub_zh.answers[0][0])

    # 7. on_hub_callback rank toast execution in zh
    q_rank_zh = MockQuery(data="hub:rank:-100999", user_id=12345, chat_id=-100999)
    with patch("app.handlers.hub.leaderboard_callback_allowed", return_value=True):
        asyncio.run(handlers.on_hub_callback(q_rank_zh, ctx))
    check(
        "real_hub_rank_toast_zh_rendered",
        len(q_rank_zh.answers) >= 1 and "已打开本群活跃排行榜" in q_rank_zh.answers[0][0],
    )

    # --- English Locale Verification (en) ---
    i18n.set_locale("en")

    # 1. on_taboo real execution (empty taboos list) in en
    msg_taboo_en = MockMsg(user_id=12345, text="/taboo")
    asyncio.run(handlers.on_taboo(msg_taboo_en, ctx))
    check("real_taboo_replied_en", len(msg_taboo_en.replies) == 1)
    check(
        "real_taboo_en_rendered", "No sensitive taboo topics configured" in msg_taboo_en.replies[0]
    )

    # 2. on_taboo non-owner denial execution in en
    msg_taboo_del_en = MockMsg(user_id=12345, text="/taboo del some_topic")
    asyncio.run(handlers.on_taboo(msg_taboo_del_en, ctx))
    check("real_taboo_deny_replied_en", len(msg_taboo_del_en.replies) == 1)
    check(
        "real_taboo_deny_en_rendered",
        "Only group administrators may remove" in msg_taboo_del_en.replies[0],
    )

    # 3. on_price missing hardware execution in en
    msg_price_en = MockMsg(user_id=12345, text="/price nonexistent_hardware_xyz")
    asyncio.run(handlers.on_price(msg_price_en))
    check("real_price_replied_en", len(msg_price_en.replies) == 1)
    check("real_price_en_rendered", "No baseline market data found" in msg_price_en.replies[0])

    # 4. on_price usage execution in en
    msg_price_usage_en = MockMsg(user_id=12345, text="/price")
    asyncio.run(handlers.on_price(msg_price_usage_en))
    check("real_price_usage_replied_en", len(msg_price_usage_en.replies) == 1)
    check("real_price_usage_en_rendered", "Market Query Assistant" in msg_price_usage_en.replies[0])

    # 5. on_tone reset execution by owner in en
    msg_tone_en = MockMsg(user_id=88888888, text="/tone reset")
    asyncio.run(handlers.on_tone(msg_tone_en, ctx))
    check("real_tone_replied_en", len(msg_tone_en.replies) == 1)
    check("real_tone_en_rendered", "Reset chat tone" in msg_tone_en.replies[0])

    # 6. on_hub_callback toast alerts real execution in en
    q_hub_en = MockQuery(data="hub:home:-100999", user_id=12345, chat_id=-100999)
    asyncio.run(handlers.on_hub_callback(q_hub_en, ctx))
    check("real_hub_toast_answered_en", len(q_hub_en.answers) >= 1)
    check("real_hub_toast_en_rendered", "Returned to main hub" in q_hub_en.answers[0][0])

    # 7. on_hub_callback rank toast execution in en
    q_rank_en = MockQuery(data="hub:rank:-100999", user_id=12345, chat_id=-100999)
    with patch("app.handlers.hub.leaderboard_callback_allowed", return_value=True):
        asyncio.run(handlers.on_hub_callback(q_rank_en, ctx))
    check(
        "real_hub_rank_toast_en_rendered",
        len(q_rank_en.answers) >= 1
        and "Opened group activity leaderboard" in q_rank_en.answers[0][0],
    )

    # Clean up locale override
    i18n.set_locale(None)


def test_section_12_planner_schemas_dangling_directives_and_digest() -> None:
    print("\n--- Section 12: Planner Schemas, Dangling Directives & Digest Localization ---")
    i18n.reload_locales()

    # 1. planner_day & planner_mood schema in English
    day_en = (ROOT / "prompts" / "en" / "planner_day.txt").read_text(encoding="utf-8")
    mood_en = (ROOT / "prompts" / "en" / "planner_mood.txt").read_text(encoding="utf-8")
    check("planner_day_has_slots_schema", '"slots"' in day_en and '"s"' in day_en)
    check("planner_mood_has_events_schema", '"baseline"' in mood_en and '"events"' in mood_en)

    # 2. _DANGLING_DIRECTIVE_RE matches English dangling directives
    from app.reply_parse import _DANGLING_DIRECTIVE_RE

    check("dangling_react_matched", bool(_DANGLING_DIRECTIVE_RE.search("Hello [[react:👍")))
    check("dangling_sticker_matched", bool(_DANGLING_DIRECTIVE_RE.search("Hello [[sticker:happy")))
    check("dangling_reply_matched", bool(_DANGLING_DIRECTIVE_RE.search("Hello [[reply:123")))

    # 3. Digest card localization in English
    from app.db import Store
    from app.summaries import build_group_digest

    mem_store = Store(":memory:")
    digest_en = build_group_digest(mem_store, 12345, chat_title="", locale="en")
    check("digest_card_group_en", "Group 12345" in digest_en)
    check("digest_card_empty_en", "No recent conversation summaries" in digest_en)

    # 4. En locale ampersands completely escaped
    en_cat = json.loads((ROOT / "locales" / "en.json").read_text(encoding="utf-8"))
    raw_amp = False
    for k, v in en_cat.get("strings", {}).items():
        if "&" in v:
            clean = re.sub(r"&(?:amp|lt|gt|quot|apos);", "", v)
            if "&" in clean:
                raw_amp = True
                print(f"  [WARN] Unescaped raw & in en string key: {k} -> {v}")
    check("all_en_ampersands_escaped", not raw_amp)


def test_section_13_memory_schemas_and_fortune_locale() -> None:
    print("\n--- Section 13: Memory Schemas & Fortune Localization ---")
    # 1. prompts/en/memory_extract.txt schema (English-only machine tasks)
    en_extract = (ROOT / "prompts" / "en" / "memory_extract.txt").read_text(encoding="utf-8")
    check("en_extract_has_memories_obj", '"memories"' in en_extract)
    check("en_extract_has_slangs_obj", '"slangs"' in en_extract)
    check("en_extract_has_term_field", '"term"' in en_extract and '"meaning"' in en_extract)

    # 2. prompts/en/memory_profile.txt schema
    en_profile = (ROOT / "prompts" / "en" / "memory_profile.txt").read_text(encoding="utf-8")
    check("en_profile_has_notes_map", '"notes"' in en_profile)
    check("en_profile_has_hidden_notes_map", '"hidden_notes"' in en_profile)

    # 4. handlers_games _localize_fortune with authentic get_daily_fortune in English
    from app.game import get_daily_fortune
    from app.handlers.games import _localize_fortune

    real_fortune = get_daily_fortune(12345, "2026-10-13")
    en_fortune = _localize_fortune(real_fortune, locale="en")
    check(
        "fortune_real_tier_localized",
        not any(c in en_fortune["tier"] for c in ("大吉", "中吉", "小吉", "平签", "末吉", "避坑")),
    )
    check("fortune_real_good_localized", not any(ord(c) > 127 for c in en_fortune["good"]))
    check("fortune_real_bad_localized", not any(ord(c) > 127 for c in en_fortune["bad"]))
    check("fortune_real_desc_localized", not any(ord(c) > 127 for c in en_fortune["desc"]))


def test_section_14_system_prompt_whoami_and_fun_hub_locale() -> None:
    print("\n--- Section 14: System Prompt, Whoami & Fun Hub Localization ---")
    import os
    from datetime import datetime, timedelta, timezone

    from app.persona import build_system_prompt

    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 10, 13, 14, 0, tzinfo=tz)

    # 1. System prompt English mode
    old_locale = os.environ.get("BOT_LOCALE")
    try:
        os.environ["BOT_LOCALE"] = "en"
        prompt_en = build_system_prompt(
            bot_name="Nami", chat_title="Group", roster=[], memories=[], now=now
        )
        check(
            "en_system_prompt_has_english_rule",
            "Always communicate in natural, conversational English by default" in prompt_en,
        )
        check("en_system_prompt_no_chinese_default", "默认使用地道的中文群聊口吻" not in prompt_en)

        os.environ["BOT_LOCALE"] = "zh"
        prompt_zh = build_system_prompt(
            bot_name="小鲸", chat_title="测试群", roster=[], memories=[], now=now
        )
        check("zh_system_prompt_has_chinese_rule", "默认使用地道的中文群聊口吻" in prompt_zh)
    finally:
        if old_locale is None:
            os.environ.pop("BOT_LOCALE", None)
        else:
            os.environ["BOT_LOCALE"] = old_locale

    # 2. build_whoami_content in English
    from types import SimpleNamespace

    from app.db import Store
    from app.handlers.whoami import build_whoami_content

    store = Store(":memory:")
    try:
        ctx = SimpleNamespace(
            store=store, settings=SimpleNamespace(owner_ids=frozenset(), tz_offset=8.0)
        )
        try:
            os.environ["BOT_LOCALE"] = "en"
            whoami_en, _ = build_whoami_content(ctx, -100999, 12345, "Tester")
        finally:
            if old_locale is None:
                os.environ.pop("BOT_LOCALE", None)
            else:
                os.environ["BOT_LOCALE"] = old_locale
        check("whoami_en_tier_localized", "New acquaintance" in whoami_en)
        check("whoami_en_bucket_localized", "Hardly spoken yet" in whoami_en)
        check(
            "whoami_en_no_raw_chinese_tier",
            "初见群友" not in whoami_en and "初次相遇" not in whoami_en,
        )

        # 3. Active user profile localization (non-zero counts and high affinity)
        store._conn.execute(
            "INSERT OR REPLACE INTO profiles (chat_id, user_id, name, username, affinity, msg_count) VALUES (?, ?, ?, ?, ?, ?)",
            (-100999, 99999, "ActiveUser", "active", 95, 120),
        )
        store._conn.commit()
        try:
            os.environ["BOT_LOCALE"] = "en"
            whoami_active_en, _ = build_whoami_content(ctx, -100999, 99999, "ActiveUser")
        finally:
            if old_locale is None:
                os.environ.pop("BOT_LOCALE", None)
            else:
                os.environ["BOT_LOCALE"] = old_locale
        check("active_user_tier_en", "Loyal bestie" in whoami_active_en)
        check("active_user_bucket_en", "Very frequent chatter" in whoami_active_en)
        check(
            "active_user_no_chinese",
            not any(
                c in whoami_active_en for c in ("铁杆死党", "默契损友", "话超级多", "话非常多")
            ),
        )

        # 4. build_fun_hub_content fortune localization in English
        from app.handlers.games import build_fun_hub_content

        try:
            os.environ["BOT_LOCALE"] = "en"
            fun_card_en, _ = build_fun_hub_content(ctx, -100999, 12345)
        finally:
            if old_locale is None:
                os.environ.pop("BOT_LOCALE", None)
            else:
                os.environ["BOT_LOCALE"] = old_locale
        check(
            "fun_card_fortune_en_localized",
            not any(
                c in fun_card_en
                for c in ("🌟 大吉", "✨ 中吉", "🌤️ 小吉", "☁️ 平签", "🌧️ 末吉", "⚡ 避坑")
            ),
        )
        check(
            "fun_card_fortune_en_rendered",
            any(t in fun_card_en for t in ("Blessing", "Neutral", "Warning", "Misfortune"))
            and "Status:" in fun_card_en
            and "Favorable:" in fun_card_en,
        )
    finally:
        store.close()


def test_section_15_dual_track_remediation() -> None:
    print("\n--- Section 15: Dual-Track Pre-Commit Review Remediations ---")
    import os
    from types import SimpleNamespace

    from app.handlers.whoami import _AFFINITY_TIER_KEYS, _COUNT_BUCKET_KEYS

    # 1. Exhaustive enum coverage for whoami dictionaries
    check("tier_keys_count", len(_AFFINITY_TIER_KEYS) == 6)
    check("tier_keys_has_bestie", "铁杆死党" in _AFFINITY_TIER_KEYS)
    check("bucket_keys_count", len(_COUNT_BUCKET_KEYS) == 6)
    check("bucket_keys_has_super_many", "话超级多" in _COUNT_BUCKET_KEYS)

    # 2. Pacing level localization
    check("pacing_level_active_zh", i18n.t("pacing_level_active", locale="zh") == "活跃")
    check("pacing_level_active_en", i18n.t("pacing_level_active", locale="en") == "Active")
    check("pacing_level_mute_en", i18n.t("pacing_level_mute", locale="en") == "Mentions only")

    # 3. The fun hub with no settings, and its English text
    from app.db import Store
    from app.handlers.games import build_fun_hub_content

    mem_s = Store(":memory:")
    try:
        ctx_no_settings = SimpleNamespace(store=mem_s)  # missing settings attribute entirely
        card_no_settings, _ = build_fun_hub_content(ctx_no_settings, -100999, 12345)
        check("fun_hub_no_settings_defensive_pass", bool(card_no_settings))

        # A TZ_OFFSET outside -14 to 14 cannot occur: Settings.load refuses it (config.local_zone).

        # 4. Fun hub positive English assertion within active connection lifecycle
        old_loc = os.environ.get("BOT_LOCALE")
        try:
            os.environ["BOT_LOCALE"] = "en"
            card_en, _ = build_fun_hub_content(ctx_no_settings, -100999, 12345)
            check("fun_hub_en_positive_status", "Status:" in card_en and "Favorable:" in card_en)
        finally:
            if old_loc is None:
                os.environ.pop("BOT_LOCALE", None)
            else:
                os.environ["BOT_LOCALE"] = old_loc
    finally:
        mem_s.close()


def test_section_16_memory_expiry_rps_and_privacy_field() -> None:
    print("\n--- Section 16: Memory Expiry, Rock Paper Scissors & Privacy Field ---")
    # 1. memory_extract prompt templates have expires_in_days instructions
    en_ex = (ROOT / "prompts" / "en" / "memory_extract.txt").read_text(encoding="utf-8")
    check("en_extract_has_expires_meta", "expires_in_days" in en_ex)

    # 2. Rock paper scissors gestures in English
    from app.game import play_rock_paper_scissors

    res_en = play_rock_paper_scissors("石头", locale="en")
    check("rps_user_choice_en", res_en["user_choice"] == "Rock")
    check("rps_bot_choice_en", res_en["bot_choice"] in ("Rock", "Scissors", "Paper"))
    check(
        "rps_no_raw_chinese_choice",
        not any(c in res_en["user_choice"] for c in ("石头", "剪刀", "布")),
    )

    res_zh = play_rock_paper_scissors("石头", locale="zh")
    check("rps_user_choice_zh", res_zh["user_choice"] == "石头")

    # 3. Model-provided privacy field honor in app/memory.py
    import asyncio

    from app.db import Store
    from app.memory import MemoryWorker

    class MockLLM:
        async def complete(self, *args, **kwargs):
            return '{"memories": [{"text": "Alice prefers quiet corners without noisy parties", "msg_id": 101, "privacy": "avoid"}]}'

    mem_store = Store(":memory:")
    try:
        worker = MemoryWorker(store=mem_store, llm=MockLLM(), extract_every=10, profile_every=50)
        long_text = "I really prefer quiet library corners and reading alone without noisy parties or crowds"
        rows = [{"id": 101, "text": long_text, "from_id": 123, "name": "Alice", "ts": 1700000000}]
        added = asyncio.run(worker._extract_rows(-100999, "TestChat", rows))
        check("privacy_avoid_extracted", added == 1)
        row = mem_store._conn.execute(
            "SELECT content, privacy FROM memories WHERE chat_id = -100999"
        ).fetchone()
        check("privacy_avoid_stored", row is not None and row["privacy"] == "avoid")

        # 4. Pure string memory item backward compatibility (crash regression defense)
        class MockStrLLM:
            async def complete(self, *a, **kw):
                return '{"memories": ["Bob is an avid reader who loves science fiction novels", "Charlie enjoys morning coffee"]}'

        worker_str = MemoryWorker(
            store=mem_store, llm=MockStrLLM(), extract_every=10, profile_every=50
        )
        long_chat = "Bob and Charlie chatting in library about books and morning routines, discussing upcoming exams and coffee preferences in great detail"
        rows_str = [{"id": 102, "text": long_chat, "from_id": 124, "name": "Bob", "ts": 1700000001}]
        added_str = asyncio.run(worker_str._extract_rows(-100999, "TestChat", rows_str))
        check("pure_string_memories_extracted", added_str == 2)

        # 5. English gesture normalization in normalize_rps_choice
        from app.game import normalize_rps_choice

        check("rps_norm_rock", normalize_rps_choice("rock") == "石头")
        check("rps_norm_scissors_case", normalize_rps_choice("Scissors") == "剪刀")
        check("rps_norm_paper", normalize_rps_choice("paper") == "布")
    finally:
        mem_store.close()


def test_section_17_status_panel_locale() -> None:
    print("\n--- Section 17: Status Panel Localization ---")
    import os
    from datetime import datetime, timedelta, timezone

    from app.db import Store
    from app.planner import render_status

    s = Store(":memory:")
    try:
        now = datetime(2026, 10, 14, 12, 0, tzinfo=timezone(timedelta(hours=8)))
        # 1. render_status English visual output
        res_en = render_status(s, now=now, tz=8.0, bot_name="Nami", visual=True, locale="en")
        check("status_en_has_current_clock", "Current Clock" in res_en)
        check("status_en_has_current_status", "Current Status" in res_en)
        check("status_en_has_timeline", "24h Schedule Timeline" in res_en)
        check("status_en_no_raw_clock", "当前挂钟" not in res_en)
        check("status_en_no_raw_state", "此刻状态" not in res_en)

        # 2. render_status Chinese visual output fidelity
        res_zh = render_status(s, now=now, tz=8.0, bot_name="小鲸", visual=True, locale="zh")
        check("status_zh_has_current_clock", "当前挂钟" in res_zh)
        check("status_zh_has_current_status", "此刻状态" in res_zh)
        check("status_zh_has_timeline", "24h 作息轴" in res_zh)

        # 3. build_panel_content status page English rendering
        from types import SimpleNamespace

        from app.handlers.panel import build_panel_content

        settings = SimpleNamespace(
            owner_ids=frozenset([123]),
            llm_model="gpt-4o",
            persona_tone="normal",
            tz_offset=8.0,
            planner_hour=4,
            planner_schedule=True,
            planner_mood=True,
            interject_probability=0.25,
            recent_context_fill=False,
            token_budget_per_window=10000,
            proactive_enabled=False,
        )
        ctx = SimpleNamespace(store=s, settings=settings, bot_name="Nami")
        old_loc = os.environ.get("BOT_LOCALE")
        try:
            os.environ["BOT_LOCALE"] = "en"
            panel_text, _ = build_panel_content(ctx, -100999, "TestChat", page="status")
            check(
                "panel_status_en_header",
                "Status &amp; Schedule" in panel_text or "Status & Schedule" in panel_text,
            )
            check("panel_status_en_vibe", "Calm and Casual" in panel_text)
            check("panel_status_en_no_zh_vibe", "平静日常" not in panel_text)

            # 4. Dynamic arousal tracker vibe badge localization coverage
            class MockTracker:
                def __init__(self, raw_vibe: str):
                    self._raw_vibe = raw_vibe

                def describe_vibe(self, t: float):
                    return self._raw_vibe, ""

            class MockChatState:
                def __init__(self, raw_vibe: str):
                    self.self_title = "Bot"
                    self.arousal_tracker = MockTracker(raw_vibe)

            ctx_dynamic = SimpleNamespace(
                store=s,
                settings=settings,
                bot_name="Nami",
                state=lambda cid: MockChatState("🔥 兴致高昂 (85%)"),
            )
            dyn_text, _ = build_panel_content(ctx_dynamic, -100999, "TestChat", page="status")
            check(
                "dynamic_vibe_high_spirits",
                "High Spirits" in dyn_text and "兴致高昂" not in dyn_text,
            )

            ctx_no_paren = SimpleNamespace(
                store=s,
                settings=settings,
                bot_name="Nami",
                state=lambda cid: MockChatState("⚡ 精神活跃"),
            )
            noparen_text, _ = build_panel_content(ctx_no_paren, -100999, "TestChat", page="status")
            check(
                "dynamic_vibe_no_paren",
                "Vibrant and Lively" in noparen_text and "精神活跃" not in noparen_text,
            )

            # 5. render_status English mood_enabled=False coverage
            res_no_mood = render_status(
                s, now=now, tz=8.0, bot_name="Nami", mood_enabled=False, visual=True, locale="en"
            )
            check(
                "status_en_mood_disabled",
                "Disabled (PLANNER_MOOD=false)" in res_no_mood and "读不到" not in res_no_mood,
            )
        finally:
            if old_loc is None:
                os.environ.pop("BOT_LOCALE", None)
            else:
                os.environ["BOT_LOCALE"] = old_loc
    finally:
        s.close()


def test_section_18_transport_and_nonvisual_media() -> None:
    print("\n--- Section 18: Transport & Non-Visual Media ---")
    import asyncio
    import os
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from app.db import Store
    from app.handlers.game_transport import handle_instant_game_move
    from app.planner import render_status

    # 1. Non-visual status English rendering
    s = Store(":memory:")
    try:
        now = datetime(2026, 10, 14, 15, 0, tzinfo=timezone(timedelta(hours=8)))
        res_nonvis_en = render_status(
            s, now=now, tz=8.0, bot_name="Nami", visual=False, locale="en"
        )
        check("nonvis_status_en_header", "Nami's Current Status:" in res_nonvis_en)
        check("nonvis_status_en_slot", "Current slot (from" in res_nonvis_en)
        check(
            "nonvis_status_en_no_zh",
            "的此刻" not in res_nonvis_en and "这一格" not in res_nonvis_en,
        )

        res_nonvis_zh = render_status(
            s, now=now, tz=8.0, bot_name="小鲸", visual=False, locale="zh"
        )
        check("nonvis_status_zh_header", "小鲸的此刻：" in res_nonvis_zh)
        check("nonvis_status_zh_slot", "这一格" in res_nonvis_zh)
    finally:
        s.close()

    # 2. handle_instant_game_move English gesture trigger and localized reply
    class MockMsg:
        def __init__(self):
            self.replies = []

        async def reply(self, text, parse_mode=None):
            self.replies.append(text)

    class MockState:
        def note_reply(self, direct=False):
            pass

    old_loc = os.environ.get("BOT_LOCALE")
    try:
        os.environ["BOT_LOCALE"] = "en"
        msg_rock = MockMsg()
        matched_rock = asyncio.run(
            handle_instant_game_move(
                message=msg_rock,
                state=MockState(),
                text="rock",
                chat_id=-100999,
                is_group=True,
                direct=False,
                user=SimpleNamespace(id=123, full_name="Alice"),
                now=1700000000.0,
            )
        )
        check("instant_rps_rock_triggered", matched_rock is True)
        reply_en = msg_rock.replies[0]
        check("instant_rps_en_battle_card", "Rock-Paper-Scissors Battle!" in reply_en)
        check("instant_rps_en_user_choice", "You threw <b>Rock</b>" in reply_en)
        check("instant_rps_en_no_raw_zh", "猜拳对决" not in reply_en and "你出了" not in reply_en)

        # Trigger via plain English "scissors"
        msg_sc = MockMsg()
        matched_sc = asyncio.run(
            handle_instant_game_move(
                message=msg_sc,
                state=MockState(),
                text="Scissors",
                chat_id=-100999,
                is_group=True,
                direct=False,
                user=SimpleNamespace(id=123, full_name="Alice"),
                now=1700000000.0,
            )
        )
        check("instant_rps_scissors_triggered", matched_sc is True)
        reply_sc = msg_sc.replies[0]
        check("instant_rps_en_scissors_choice", "You threw <b>Scissors</b>" in reply_sc)

        # Chinese mode regression
        os.environ["BOT_LOCALE"] = "zh"
        msg_zh = MockMsg()
        matched_zh = asyncio.run(
            handle_instant_game_move(
                message=msg_zh,
                state=MockState(),
                text="石头",
                chat_id=-100999,
                is_group=True,
                direct=False,
                user=SimpleNamespace(id=123, full_name="小李"),
                now=1700000000.0,
            )
        )
        check("instant_rps_zh_triggered", matched_zh is True)
        reply_zh = msg_zh.replies[0]
        check("instant_rps_zh_battle_card", "猜拳对决" in reply_zh)
    finally:
        if old_loc is None:
            os.environ.pop("BOT_LOCALE", None)
        else:
            os.environ["BOT_LOCALE"] = old_loc


def test_section_19_toast_and_html_sanitization() -> None:
    print("\n--- Section 19: Toast & HTML Sanitization ---")
    import os
    from types import SimpleNamespace

    from app.db import Store
    from app.handlers.panel import build_panel_content

    # 1. Verify toast_topic_reset does not contain HTML tags and exists in built-in fallback
    from app.i18n import _BUILTIN_STRINGS, t

    check("builtin_has_toast_topic_zh", "toast_topic_reset" in _BUILTIN_STRINGS["zh"])
    check("builtin_has_toast_topic_en", "toast_topic_reset" in _BUILTIN_STRINGS["en"])
    toast_zh = t("toast_topic_reset", locale="zh")
    toast_en = t("toast_topic_reset", locale="en")
    check(
        "toast_topic_zh_no_html",
        "已开启全新话题" in toast_zh and "<b>" not in toast_zh and "<" not in toast_zh,
    )
    check("toast_topic_en_no_html", "<b>" not in toast_en and "<" not in toast_en)

    # 2. Verify status card under English locale has no bare ampersands
    s = Store(":memory:")
    try:
        settings = SimpleNamespace(
            owner_ids=frozenset([123]),
            llm_model="gpt-4o",
            tz_offset=8.0,
            planner_hour=4,
            planner_schedule=True,
            planner_mood=True,
            persona_tone="normal",
            interject_probability=0.25,
            recent_context_fill=False,
            token_budget_per_window=10000,
            proactive_enabled=False,
        )
        ctx = SimpleNamespace(store=s, settings=settings, bot_name="Nami")
        old_loc = os.environ.get("BOT_LOCALE")
        try:
            os.environ["BOT_LOCALE"] = "en"
            panel_text, _ = build_panel_content(ctx, -100999, "TestChat", page="status")
            # Must not contain bare '&' that isn't part of an HTML entity like '&amp;'
            import re

            bare_amp = re.findall(r"&(?!amp;|lt;|gt;|quot;|#\d+;|#[xX][0-9a-fA-F]+;)", panel_text)
            check("panel_status_no_bare_ampersand", len(bare_amp) == 0)
        finally:
            if old_loc is None:
                os.environ.pop("BOT_LOCALE", None)
            else:
                os.environ["BOT_LOCALE"] = old_loc
    finally:
        s.close()


def test_section_20_phases_1_and_2_decoupling() -> None:
    print("\n--- Section 20: Full Decoupling Verifications ---")
    import os
    from datetime import date

    from app.i18n import t
    from app.persona import build_system_prompt
    from app.planner import default_day_blocks

    # 1. Panel tab title symmetry
    check("panel_tab_settings_en", t("panel_tab_settings", locale="en") == "🎭 Persona and Pacing")
    check("panel_tab_status_en", t("panel_tab_status", locale="en") == "🌊 Status and Schedule")
    check(
        "rank_group_only_en",
        t("rank_group_only_hint", locale="en") == "Leaderboard can only be viewed in group chats.",
    )
    check(
        "rank_denied_alert_en",
        t("rank_denied_alert", locale="en")
        == "⚠️ You do not have permission to view this leaderboard",
    )

    # 2. default_day_blocks English vs Chinese
    old_loc = os.environ.get("BOT_LOCALE")
    try:
        os.environ["BOT_LOCALE"] = "en"
        blocks_en_work = default_day_blocks(date(2026, 10, 14))  # Wednesday
        activities_en = [b[2] for b in blocks_en_work["blocks"]]
        check("day_blocks_en_has_sleeping", "Asleep" in activities_en)
        check("day_blocks_en_only_sleep_labels", set(activities_en) <= {"Awake", "Asleep"}, str(activities_en))
        check("day_blocks_en_no_zh_sleep", "睡了" not in activities_en)

        os.environ["BOT_LOCALE"] = "zh"
        blocks_zh_work = default_day_blocks(date(2026, 10, 14))
        activities_zh = [b[2] for b in blocks_zh_work["blocks"]]
        check("day_blocks_zh_has_sleeping", "睡了" in activities_zh)
        check("day_blocks_zh_only_sleep_labels", set(activities_zh) <= {"醒着", "睡了"}, str(activities_zh))

        # 3. build_system_prompt English dynamic instructions
        os.environ["BOT_LOCALE"] = "en"
        prompt_en = build_system_prompt(
            bot_name="Nami", chat_title="TestChat", roster=[], memories=[]
        )
        check("prompt_en_atmosphere_en", "[Group Atmosphere]" in prompt_en)
        check("prompt_en_referencing_en", "[Referencing Prior Messages]" in prompt_en)
        check("prompt_en_no_zh_atmosphere", "【群聊氛围】" not in prompt_en)
        check("prompt_en_no_zh_referencing", "【怎么指回某一条】" not in prompt_en)

        # 4. build_system_prompt Chinese dynamic instructions
        os.environ["BOT_LOCALE"] = "zh"
        prompt_zh = build_system_prompt(
            bot_name="小鲸", chat_title="TestChat", roster=[], memories=[]
        )
        check("prompt_zh_atmosphere", "【群聊氛围】" in prompt_zh)
        check("prompt_zh_referencing", "【怎么指回某一条】" in prompt_zh)

        # 5. Deep downstream verification for English sleep slot non-interruptible calculation
        os.environ["BOT_LOCALE"] = "en"
        from app.planner import _ascii_timeline, expand_blocks_to_slots, _quiet_at

        slots_en = expand_blocks_to_slots(blocks_en_work["blocks"])
        # Normal night (2026-11-14): asleep 00:00-08:00, awake at 10:00 on a normal day
        check("slot0_en_is_asleep", slots_en[0]["t"] == "Asleep" and slots_en[0]["i"] is False)
        check("slot20_en_is_awake", slots_en[20]["t"] == "Awake" and slots_en[20]["i"] is True)
        check("quiet_at_0200_en_true", _quiet_at(slots_en, 4) is True)
        check("quiet_at_1000_en_false", _quiet_at(slots_en, 20) is False)
        # _ascii_timeline must render sleep symbols
        timeline_en = _ascii_timeline(slots_en, 15)
        check("timeline_en_has_sleep_symbols", "💤" in timeline_en)

        # 6. Builtin strings fallback verification
        from app.i18n import _BUILTIN_STRINGS

        check("builtin_has_tab_ops_zh", "panel_tab_ops" in _BUILTIN_STRINGS["zh"])
        check("builtin_has_tab_ops_en", "panel_tab_ops" in _BUILTIN_STRINGS["en"])
        check("builtin_has_tab_cfg_zh", "panel_tab_config" in _BUILTIN_STRINGS["zh"])
        check("builtin_has_tab_cfg_en", "panel_tab_config" in _BUILTIN_STRINGS["en"])
        check(
            "builtin_en_rank_alert_matches",
            _BUILTIN_STRINGS["en"]["rank_denied_alert"]
            == "⚠️ You do not have permission to view this leaderboard",
        )
    finally:
        if old_loc is None:
            os.environ.pop("BOT_LOCALE", None)
        else:
            os.environ["BOT_LOCALE"] = old_loc


def test_section_21_activity_escape_and_proactive_localization() -> None:
    from types import SimpleNamespace
    print("\n--- Section 21: Activity HTML Escaping & Proactive Localization ---")
    import os
    from datetime import datetime, timedelta, timezone

    from app.db import Store
    from app.planner import render_status
    from app.own_prompts import human_span as _human_span
    from app.proactive import ProactiveWorker

    # 1. Activity HTML Escaping in status card
    s = Store(":memory:")
    try:
        now = datetime(2026, 10, 14, 15, 0, tzinfo=timezone(timedelta(hours=8)))
        # Put a day plan with unescaped ampersand activity
        # 15:00 is slot 30
        slots = [{"s": 30, "t": "Gaming & Anime <chill>", "i": True}]
        s.plans.put("day", "2026-10-14", payload=json.dumps({"slots": slots}), status="done")

        # English visual status
        res_en = render_status(s, now=now, tz=8.0, bot_name="Nami", visual=True, locale="en")
        check("status_activity_amp_escaped_en", "Gaming &amp; Anime &lt;chill&gt;" in res_en)
        check("status_no_bare_amp_in_activity_en", "Gaming & Anime" not in res_en)

        # Chinese visual status
        res_zh = render_status(s, now=now, tz=8.0, bot_name="小鲸", visual=True, locale="zh")
        check("status_activity_amp_escaped_zh", "Gaming &amp; Anime &lt;chill&gt;" in res_zh)

        # Chinese visual status with mood_enabled=False
        res_zh_mood_off = render_status(
            s, now=now, tz=8.0, bot_name="小鲸", visual=True, locale="zh", mood_enabled=False
        )
        check("status_zh_mood_disabled_card", "已关掉（PLANNER_MOOD=false）" in res_zh_mood_off)
        check(
            "status_zh_mood_disabled_no_unread", "读不到，今天的曲线还没生成" not in res_zh_mood_off
        )
    finally:
        s.close()

    # 2. _human_span localization
    check("human_span_en_hours", _human_span(7200, locale="en") == "2 hours")
    check("human_span_en_mins", _human_span(600, locale="en") == "10 minutes")
    check("human_span_en_short", _human_span(30, locale="en") == "a short while")
    check("human_span_zh_hours", _human_span(7200, locale="zh") == "2 小时")
    check("human_span_zh_mins", _human_span(600, locale="zh") == "10 分钟")

    # 3. ProactiveWorker._idle_prompt localization
    pw = _idle_prompt_worker()
    try:
        pw._last_human_ts = lambda cid: 1700000000.0
        pw._recent_lines = lambda cid: ["Alice: Hello world"]
        pw._recent_bot_topics = lambda cid: []

        old_loc = os.environ.get("BOT_LOCALE")
        try:
            os.environ["BOT_LOCALE"] = "en"
            idle_en = pw._idle_prompt(-100999, 1700000600.0)
            check("idle_prompt_en_has_heading", "[Recent group chat]" in idle_en)
            check("idle_prompt_en_has_span", "The last member message was 10 minutes ago" in idle_en)
            check(
                "idle_prompt_en_no_zh", "【群里的近况】" not in idle_en and "安静了" not in idle_en
            )

            os.environ["BOT_LOCALE"] = "zh"
            idle_zh = pw._idle_prompt(-100999, 1700000600.0)
            # The instruction is model-only, so it is English in the zh locale also (rule 6); the last
            # line names the language of her message.
            check("idle_prompt_zh_has_heading", "[Recent group chat]" in idle_zh and "【群里的近况】" not in idle_zh)
            check("idle_prompt_zh_has_span", "The last member message was 10 minutes ago" in idle_zh and "安静了" not in idle_zh)
            check("idle_prompt_zh_names_the_language", idle_zh.endswith("if that is unclear, use Simplified Chinese."), idle_zh[-120:])

            # 4. English avoid_clause verification
            os.environ["BOT_LOCALE"] = "en"
            pw._recent_bot_topics = lambda cid: ["weather", "coffee"]
            idle_en_avoid = pw._idle_prompt(-100999, 1700000600.0)
            check(
                "idle_prompt_en_avoid_clause",
                'You recently mentioned: "weather", "coffee"' in idle_en_avoid,
            )

            # 6. _human_span environment inheritance and None seconds defensive fallback
            check("human_span_inherits_env_en", _human_span(600, locale=None) == "10 minutes")
            check(
                "human_span_none_seconds_defensive",
                _human_span(None, locale="en") == "a short while",
            )

            # _human_span NaN and Inf boundary resilience
            check("human_span_nan_safe", _human_span(float("nan"), locale="en") == "a short while")
            check("human_span_inf_safe", _human_span(float("inf"), locale="en") == "a short while")

            # t() and pick_canned() dialect normalization
            from app.i18n import normalize_locale, pick_canned, t

            check("normalize_locale_en_gb", normalize_locale("en-GB") == "en")
            # "enterprise" must not match "en" by prefix; unknown codes fall
            # back to the deployment's language (zh here), then the default.
            with unittest.mock.patch.dict(os.environ, {"BOT_LOCALE": "zh"}):
                check("normalize_locale_no_prefix_collision", normalize_locale("enterprise") == "zh")
            with unittest.mock.patch.dict(os.environ, {}, clear=True):
                check("normalize_locale_unknown_without_bot_locale_is_en", normalize_locale("klingon") == "en")
            check(
                "t_dialect_en_us_settings",
                t("panel_tab_settings", locale="en_US") == "🎭 Persona and Pacing",
            )
            canned_en_us = pick_canned("not_owner", locale="en_US")
            check(
                "canned_dialect_en_us_has_english",
                canned_en_us
                in (
                    "Who are you?",
                    "Admin-only command, hands off.",
                    "You don't have permission.",
                    "Not your call.",
                ),
            )
            check("canned_dialect_en_us_no_chinese", not any("主人" in canned_en_us for _ in [1]))

            from app.i18n import STRINGS, reload_locales

            reload_locales()
            check("reload_locales_restores_strings_zh", len(STRINGS.get("zh", {})) >= 10)

        finally:
            if old_loc is None:
                os.environ.pop("BOT_LOCALE", None)
            else:
                os.environ["BOT_LOCALE"] = old_loc
    finally:
        pw.store.close()


def test_section_22_dialect_prompt_and_probe_report() -> None:
    print("\n--- Section 22: Dialect Prompts & Probe Localization ---")
    from app.i18n import t
    from app.media_prompts import load_media_prompt
    from app.memory import load_memory_prompt
    from app.persona_text import load_prompt_template
    from app.planner import load_planner_prompt
    from app.summaries import load_summary_prompt

    # 1. Dialect prompt loading across all domain loaders
    check(
        "persona_prompt_dialect_en_us",
        "regular member" in load_prompt_template("core_persona", "en_US"),
    )
    check(
        "media_prompt_dialect_en_gb",
        "analyzing an image" in load_media_prompt("media_vision", "en-GB").lower(),
    )
    check(
        "memory_prompt_dialect_en_ca",
        "long-term" in load_memory_prompt("memory_extract", "en_CA").lower(),
    )
    check(
        "planner_prompt_dialect_en_au",
        "schedule" in load_planner_prompt("planner_day", "en_AU").lower(),
    )
    check("summary_prompt_dialect_en_nz", "summarizing" in load_summary_prompt("en_NZ").lower())

    # 2. Localized probe report catalog strings
    check(
        "probe_report_title_en",
        t("probe_report_title", locale="en")
        == "📡 <b>LLM Endpoint Health &amp; Latency Probe Report</b>",
    )
    check(
        "probe_primary_label_en", t("probe_primary_label", locale="en") == "<b>Primary Endpoint</b>"
    )
    check(
        "probe_fallback_label_en",
        t("probe_fallback_label", locale="en") == "<b>Fallback Endpoint</b>",
    )
    check(
        "probe_healthy_rendered_en",
        t("probe_status_healthy", locale="en", rtt_ms=12.3) == "Healthy (RTT: 12.3ms)",
    )
    check(
        "probe_fallback_none_en",
        t("probe_fallback_not_configured", locale="en")
        == "Not configured (fails directly on primary outage)",
    )


@contextlib.contextmanager
def _locale_kept():
    """Give back the BOT_LOCALE of the start at the end, also after an exception."""
    old_loc = os.environ.get("BOT_LOCALE")
    try:
        yield
    finally:
        if old_loc is None:
            os.environ.pop("BOT_LOCALE", None)
        else:
            os.environ["BOT_LOCALE"] = old_loc


def test_section_23_human_span_and_idle_prompt() -> None:
    print("\n--- Section 23: Proactive, Celebrations & Price Hook ---")
    from app.own_prompts import human_span as _human_span

    # 1. _human_span inherits active locale when locale=None
    with _locale_kept():
        os.environ["BOT_LOCALE"] = "en"
        check("human_span_inherits_en", _human_span(600, locale=None) == "10 minutes")
        check("human_span_inherits_en_hours", _human_span(7200, locale=None) == "2 hours")

        os.environ["BOT_LOCALE"] = "zh"
        check("human_span_inherits_zh", _human_span(600, locale=None) == "10 分钟")

        # 2. _idle_prompt omits inspiration clause when seeds are empty
        pw = _idle_prompt_worker()
        try:
            pw._last_human_ts = lambda cid: 1700000000.0
            pw._recent_lines = lambda cid: ["Bob: Good morning"]
            pw._recent_bot_topics = lambda cid: []

            os.environ["BOT_LOCALE"] = "en"
            idle_no_seeds_en = pw._idle_prompt(-100888, 1700000600.0)
            check("idle_prompt_no_seeds_en_no_clause", "Inspiration reference:" not in idle_no_seeds_en)
            check("idle_prompt_offers_pass_en", "[[pass]]" in idle_no_seeds_en)

            os.environ["BOT_LOCALE"] = "zh"
            idle_no_seeds_zh = pw._idle_prompt(-100888, 1700000600.0)
            check("idle_prompt_no_seeds_zh_no_clause", "灵感参考" not in idle_no_seeds_zh)
            check("idle_prompt_offers_pass_zh", "[[pass]]" in idle_no_seeds_zh)
        finally:
            pw.store.close()


def test_section_23_celebrations_by_locale() -> None:
    from datetime import datetime, timedelta, timezone

    from app.persona import find_upcoming_celebrations

    with _locale_kept():
        # 3. find_upcoming_celebrations English birthday / anniversary recognition
        now = datetime(2026, 10, 15, 12, 0, tzinfo=timezone(timedelta(hours=8)))
        os.environ["BOT_LOCALE"] = "en"
        mems_en = [
            "Alice's birthday is 10/15",
            "Bob's anniversary is on 10/16",
            "Charlie likes playing tennis",
        ]
        cels_en = find_upcoming_celebrations(mems_en, now)
        check("cels_en_count", len(cels_en) == 2)
        check("cels_en_today", any("Today is: Alice's birthday is 10/15" in c for c in cels_en))
        check(
            "cels_en_tomorrow",
            any("Tomorrow is: Bob's anniversary is on 10/16" in c for c in cels_en),
        )

        # Chinese celebrations preserved
        os.environ["BOT_LOCALE"] = "zh"
        mems_zh = [
            "小明10月15日过生日",
            "小红10月16日入职周年",
        ]
        cels_zh = find_upcoming_celebrations(mems_zh, now)
        check("cels_zh_count", len(cels_zh) == 2)
        check("cels_zh_today", any("今天正是：小明10月15日过生日" in c for c in cels_zh))


def test_birthday_uses_the_memory_body() -> None:
    from datetime import UTC, datetime

    from app.persona import find_upcoming_celebrations
    from app.textutil import dated_memory

    recorded = datetime(2026, 4, 12, tzinfo=UTC)
    days = (recorded, datetime(2026, 5, 5, tzinfo=UTC), datetime(2026, 5, 6, tzinfo=UTC))
    wrong = []
    for locale, body in (("zh", "阿蓝生日是5月6日"), ("zh-tw", "生日：5月6日"), ("ja", "誕生日：5月6日"),
                         ("en", "Birthday: 05/06"), ("en", "Birthday on May 6")):
        line = dated_memory({"ts": recorded.timestamp(), "content": body}, UTC)
        prefixes = ("Tomorrow is: ", "Today is: ") if locale == "en" else ("明天即将到来：", "今天正是：")
        for day, prefix in zip(days, ("", *prefixes), strict=True):
            got = find_upcoming_celebrations([line], day, locale)
            expected = [prefix + line] if prefix else []
            if [text[:len(prefix + line)] for text in got] != expected:
                wrong.append(f"birthday_{locale}_{day.date()}")
    assert not wrong, wrong


def test_birthday_relative_to_the_record() -> None:
    from datetime import datetime

    from app.persona import find_upcoming_celebrations

    wrong = []
    for name, locale, body in (
        ("today", "zh", "阿蓝今天过生日"), ("wish", "zh", "生日快乐阿蓝"),
        ("traditional", "zh-tw", "今天是我的生日"), ("english", "en", "Today is my birthday."),
        ("english_end", "en", "My birthday is today."), ("japanese", "ja", "今日は誕生日です。"),
    ):
        line = f"[2026-05-06] {body}"
        for day, when in ((5, "tomorrow"), (6, "today"), (7, "past")):
            got = find_upcoming_celebrations([line], datetime(2026, 5, day), locale)
            if len(got) != (0 if day == 7 else 1):
                wrong.append(f"birth_{name}_{when}")
    for body in ("明天过生日", "今天不是我的生日", "今天讨论生日礼物", "Tomorrow is my birthday.",
                 "誕生日は5月6日", "生日快乐，生日是5月6日", "阿蓝生日是5月6日"):
        assert not find_upcoming_celebrations([f"[2026-04-12] {body}"], datetime(2026, 4, 12)), body
    assert not wrong, wrong


def test_birthday_today_needs_a_complete_statement() -> None:
    from datetime import datetime

    from app.persona import find_upcoming_celebrations

    wrong = []
    for locale, keep, drop in (
        ("zh", ("今天是阿蓝生日", "今天阿蓝生日", "阿蓝今天生日啦！", "今天过生日了。", "阿蓝的生日是今天", "生日快乐阿蓝"),
         ("今天是不是阿蓝的生日，大家没确认", "今天是买小岚的生日礼物的日子", "今天生日蛋糕店打折，阿蓝买了一个",
          "阿蓝的生日是今天才告诉大家的", "生日快乐这首歌阿蓝唱得很难听", "今天是不是阿蓝的生日", "今天是阿蓝的生日吗",
          "生日快乐阿蓝2", "今天是阿 蓝的生日", "生日快乐阿蓝，明天才是生日", "生日快乐阿蓝5月6日")),
        ("en", ("Today is Sam's birthday.", "Alex Lee's birthday is today!", "Happy birthday Kim"),
         ("Alex picked a gift for Sam's birthday today.", "Alex missed today's birthday party.",
          "Alex forgot Kim's birthday today.", "Happy Birthday is the song Alex dislikes.",
          "Happy birthday Song", "Happy birthday 123", "Happy birthday A B C", "Happy birthday ABCDEFGHIJKLM")),
        ("ja", ("今日はアオイの誕生日です。", "アオイの誕生日は今日だ！", "きょうは誕生日"),
         ("誕生日は今日じゃないとアオイが言った", "今日は誰の誕生日", "今日はだれの誕生日")),
    ):
        for expected, bodies in ((True, keep), (False, drop)):
            for index, body in enumerate(bodies):
                line = f"[2026-04-12] {body}"
                got = find_upcoming_celebrations([line], datetime(2027, 4, 12), locale)
                if bool(got) != expected:
                    wrong.append(f"short_{locale}_{'keep' if expected else 'drop'}_{index}")
    assert not wrong, wrong


def test_section_23_price_hits_by_locale() -> None:
    from app.price_hook import match_hardware_benchmarks

    with _locale_kept():
        os.environ["BOT_LOCALE"] = "zh"  # the locale that the celebration scenario leaves
        # 4. match_hardware_benchmarks English localization
        hits_en = match_hardware_benchmarks("RTX 3080", locale="en")
        check("price_hit_en_found", len(hits_en) > 0)
        if hits_en:
            check("price_hit_en_currency", "$" in hits_en[0][1])
            check(
                "price_hit_en_tips", "crypto" in hits_en[0][2] or "mining" in hits_en[0][2].lower()
            )

        hits_zh = match_hardware_benchmarks("RTX 3080", locale="zh")
        check("price_hit_zh_found", len(hits_zh) > 0)
        if hits_zh:
            check("price_hit_zh_currency", "元" in hits_zh[0][1])
            check("price_hit_zh_tips", "矿潮" in hits_zh[0][2] or "温度" in hits_zh[0][2])

        # 5. format_price_context English localization
        from app.price_hook import format_price_context

        ctx_en = format_price_context(hits_en, locale="en")
        check("format_price_context_en_has_header", "[Secondhand Hardware Price Context" in ctx_en)
        check("format_price_context_en_no_chinese", "小鲸数码二手行情" not in ctx_en)


def test_section_23_celebration_date_formats() -> None:
    from datetime import datetime, timedelta, timezone

    from app.persona import find_upcoming_celebrations

    with _locale_kept():
        os.environ["BOT_LOCALE"] = "zh"  # the locale that the celebration scenario leaves
        now = datetime(2026, 10, 15, 12, 0, tzinfo=timezone(timedelta(hours=8)))
        # 6. find_upcoming_celebrations ISO date, UK date order, and range anti-hijacking
        mems_iso_and_uk = [
            "Bob's birthday is 2005-10-15",
            "Carol's anniversary is on 16th October",
            "David bought 2-3 books for his birthday on 10/15",
            "小明买了2-3个礼物，10月15日过生日",
        ]
        cels_iso_uk = find_upcoming_celebrations(mems_iso_and_uk, now, locale="en")
        check(
            "cels_iso_today",
            any("Bob's birthday is 2005-10-15" in c and "Today is:" in c for c in cels_iso_uk),
        )
        check(
            "cels_uk_tomorrow",
            any(
                "Carol's anniversary is on 16th October" in c and "Tomorrow is:" in c
                for c in cels_iso_uk
            ),
        )
        check(
            "cels_range_anti_hijack_en",
            any("David bought 2-3 books" in c and "Today is:" in c for c in cels_iso_uk),
        )

        cels_cn_anti_hijack = find_upcoming_celebrations(mems_iso_and_uk, now, locale="zh")
        check(
            "cels_range_anti_hijack_zh",
            any("小明买了2-3个礼物" in c and "今天正是：" in c for c in cels_cn_anti_hijack),
        )

        # 7. Chinese right-side date syntax and abbreviation dot support
        now_oct15 = datetime(2026, 10, 15, 12, 0, tzinfo=timezone(timedelta(hours=8)))
        mems_right_and_dot = [
            "小明的生日是10月15日",
            "小红的生日在10月15号",
            "Eve was born on Oct. 15",
            "Frank's celebration is on 15th Oct.",
            "小刚买了2-3个生日蛋糕",
            "小刚买了 2-3 个生日蛋糕",  # Space measure word probe: should NOT trigger on Feb 3
            "Grace bought 2-3 birthday gifts",  # False positive probe: should NOT trigger on Feb 3
        ]
        cels_oct15 = find_upcoming_celebrations(mems_right_and_dot, now_oct15, locale="zh")
        check("cels_cn_right_side_is", any("小明的生日是10月15日" in c for c in cels_oct15))
        check("cels_cn_right_side_at", any("小红的生日在10月15号" in c for c in cels_oct15))

        # Chinese hyphen date without '日/号' (regression guard)
        mems_hyphen = ["[2026-09-01] 群友甲是 10-15 过生日，喜欢吃巧克力蛋糕"]
        cels_hyphen = find_upcoming_celebrations(mems_hyphen, now_oct15, locale="zh")
        check("cels_cn_hyphen_no_unit", len(cels_hyphen) == 1 and "群友甲" in cels_hyphen[0])

        # Measure word rejection on Feb 3 probe (multi-digit, expanded units, English nouns)
        now_feb3 = datetime(2026, 2, 3)
        cels_feb3 = find_upcoming_celebrations(
            [
                "小刚买了 2-3 个生日蛋糕",
                "小刚买了2-3个生日蛋糕",
                "小刚买了2-35个生日蛋糕",
                "买了2-3顶生日帽",
                "买了2-3包生日蜡烛",
                "买了2-3套生日礼盒",
                "Grace bought 2/3 birthday cakes",
                "Alice bought 2/3 birthday gifts",
            ],
            now_feb3,
            locale="zh",
        )
        check("cels_cn_measure_word_space_rejected", len(cels_feb3) == 0)

        cels_feb3_en_nouns = find_upcoming_celebrations(
            [
                "Grace bought 2/3 birthday cakes",
                "Alice bought 2/3 birthday gifts",
            ],
            now_feb3,
            locale="en",
        )
        check("cels_en_noun_rejected_feb3", len(cels_feb3_en_nouns) == 0)

        # English prepositionless and colon formats across all 4 branches
        mems_prep_free = [
            "Alice's birthday 10/15",
            "Bob's bday: 10/15",
            "10/15 anniversary",
            "10/15 is my birthday",
            "10-15 is our anniversary",
            "Charlie's 2026-10-15 birthday",
            "David's 10-15 is birthday",
        ]
        cels_prep_free = find_upcoming_celebrations(mems_prep_free, now_oct15, locale="en")
        check("cels_en_prep_free_count", len(cels_prep_free) == 7)
        check(
            "cels_en_prep_free_alice",
            any("Alice's birthday 10/15" in c and "Today is:" in c for c in cels_prep_free),
        )
        check(
            "cels_en_colon_bob",
            any("Bob's bday: 10/15" in c and "Today is:" in c for c in cels_prep_free),
        )
        check(
            "cels_en_branch3_charlie",
            any("Charlie's 2026-10-15 birthday" in c and "Today is:" in c for c in cels_prep_free),
        )
        check(
            "cels_en_branch4_david",
            any("David's 10-15 is birthday" in c and "Today is:" in c for c in cels_prep_free),
        )

        cels_en_dot = find_upcoming_celebrations(mems_right_and_dot, now_oct15, locale="en")
        check(
            "cels_en_dot_abbr",
            any("Eve was born on Oct. 15" in c and "Today is:" in c for c in cels_en_dot),
        )
        check(
            "cels_en_uk_dot_abbr",
            any(
                "Frank's celebration is on 15th Oct." in c and "Today is:" in c for c in cels_en_dot
            ),
        )

        # 8. Non-celebration quantity range must NEVER trigger false positive on Feb 3
        now_feb3 = datetime(2026, 2, 3, 12, 0, tzinfo=timezone(timedelta(hours=8)))
        cels_feb3_cn = find_upcoming_celebrations(mems_right_and_dot, now_feb3, locale="zh")
        cels_feb3_en = find_upcoming_celebrations(mems_right_and_dot, now_feb3, locale="en")
        check(
            "cels_feb3_no_cn_false_positive",
            not any("买了2-3个生日蛋糕" in c for c in cels_feb3_cn),
        )
        check(
            "cels_feb3_no_en_false_positive",
            not any("bought 2-3 birthday gifts" in c for c in cels_feb3_en),
        )


def test_section_23_price_questions_in_english() -> None:
    with _locale_kept():
        os.environ["BOT_LOCALE"] = "zh"  # the locale that the celebration scenario leaves
        # 9. is_asking_price English intent recognition
        from app.price_hook import is_asking_price

        check("is_asking_price_en_how_much", is_asking_price("How much is a 3080 worth?"))
        check("is_asking_price_en_price_check", is_asking_price("Price check on 5800x3d"))
        check("is_asking_price_en_cost", is_asking_price("What is the cost of 4060?"))
        check("is_asking_price_en_irrelevant", not is_asking_price("I love playing games on 4090"))


def test_section_24_downstream_media_placeholders() -> None:
    print("\n--- Section 24: Downstream Media Quote Placeholders ---")
    from app.db import Store
    from app.handlers.compose import enrich_quote_from_store
    from app.handlers.quoting import is_synthetic_quote_label, strip_synthetic_tags
    from app.quotes import Quote

    # 1. is_synthetic_quote_label recognizes English placeholders
    check("is_synthetic_photo", is_synthetic_quote_label("[Photo]"))
    check("is_synthetic_photo_caption", is_synthetic_quote_label("[Photo: sunset]"))
    check("is_synthetic_gif", is_synthetic_quote_label("[GIF]"))
    check("is_synthetic_sticker", is_synthetic_quote_label("[Sticker]"))
    check("is_synthetic_sticker_emoji", is_synthetic_quote_label("[Sticker: 🐱]"))
    check("is_synthetic_unreadable", is_synthetic_quote_label("[Unreadable message]"))
    check("is_not_synthetic_normal_text", not is_synthetic_quote_label("Hello world"))

    # 2. strip_synthetic_tags strips English placeholders
    check(
        "strip_photo_tag", strip_synthetic_tags("[Photo] Look at this cat") == "Look at this cat"
    )
    check("strip_gif_tag", strip_synthetic_tags("[GIF] Funny reaction") == "Funny reaction")
    check("strip_sticker_tag", strip_synthetic_tags("[Sticker] Nice one") == "Nice one")
    check("strip_file_tag", strip_synthetic_tags("[File: doc.pdf] Report") == "Report")

    # 3. enrich_quote_from_store backfills vision descriptions for English placeholders
    store = Store(":memory:")
    try:
        chat_id = -100999888
        msg_id = 42
        # Save stored vision description into messages table
        store.messages._add(
            chat_id, 1001, "Alice", "A cute orange cat sleeping on a sofa", message_id=msg_id
        )

        # Bare [Photo] placeholder quote
        bare_photo_quote = Quote(text="[Photo]", author="Alice")
        enriched = enrich_quote_from_store(store, chat_id, bare_photo_quote, msg_id)
        check(
            "enrich_photo_backfilled",
            enriched is not None and enriched.text == "A cute orange cat sleeping on a sofa",
        )

        # Bare [GIF] placeholder quote
        bare_gif_quote = Quote(text="[GIF]", author="Alice")
        enriched_gif = enrich_quote_from_store(store, chat_id, bare_gif_quote, msg_id)
        check(
            "enrich_gif_backfilled",
            enriched_gif is not None
            and enriched_gif.text == "A cute orange cat sleeping on a sofa",
        )

        # Bare [Sticker] placeholder quote
        bare_sticker_quote = Quote(text="[Sticker]", author="Alice")
        enriched_sticker = enrich_quote_from_store(store, chat_id, bare_sticker_quote, msg_id)
        check(
            "enrich_sticker_backfilled",
            enriched_sticker is not None
            and enriched_sticker.text == "A cute orange cat sleeping on a sofa",
        )

        # 4. Forwarded from strip in strip_synthetic_tags across locales
        check(
            "strip_forwarded_from_en",
            strip_synthetic_tags("(forwarded from Alice) Hello world") == "Hello world",
        )
        check(
            "strip_forwarded_from_capital",
            strip_synthetic_tags("(Forwarded from Bob) Nice reply") == "Nice reply",
        )
        check(
            "strip_forwarded_from_ja",
            strip_synthetic_tags("（佐藤 から転送） こんにちは") == "こんにちは",
        )
        check(
            "strip_forwarded_from_zhtw",
            strip_synthetic_tags("（轉發自 王小明） 你好") == "你好",
        )

        # 4b. Japanese & Traditional Chinese synthetic tag stripping
        check("strip_photo_tag_ja", strip_synthetic_tags("[写真] こんにちは") == "こんにちは")
        check("strip_video_tag_ja", strip_synthetic_tags("[動画] こんにちは") == "こんにちは")
        check("strip_photo_caption_ja", strip_synthetic_tags("[写真 富士山] こんにちは") == "こんにちは")
        check("strip_voice_dur_ja", strip_synthetic_tags("[ボイス：3秒] こんにちは") == "こんにちは")
        check("strip_image_note_ja", strip_synthetic_tags("[画像：夕焼け] こんにちは") == "こんにちは")
        check("strip_photo_tag_zhtw", strip_synthetic_tags("[圖片] 你好") == "你好")
        check("strip_video_tag_zhtw", strip_synthetic_tags("[影片] 你好") == "你好")
        check("strip_photo_caption_zhtw", strip_synthetic_tags("[圖：台北101] 你好") == "你好")

        # 4c. Exact match safety: regular user bracketed text must NOT be stripped
        check("strip_safety_tushu", strip_synthetic_tags("[图书推荐] 强烈推荐") == "[图书推荐] 强烈推荐")
        check("strip_safety_gazou", strip_synthetic_tags("[画像処理] OpenCV入門") == "[画像処理] OpenCV入門")
        check("strip_safety_tushuguan", strip_synthetic_tags("[圖書館] 明天借書") == "[圖書館] 明天借書")

        # 6. Sticker tagger localized user prompt
        from app.media import _TAG_PROMPT, _TAG_PROMPT_EN

        check("tag_prompt_zh_has_chinese", "输入类型：" in _TAG_PROMPT)
        check("tag_prompt_en_has_english", "Input type: {image_type}" in _TAG_PROMPT_EN)
        check("tag_prompt_en_no_chinese", "表情包" not in _TAG_PROMPT_EN)

        # 7. Sticker tagger parser length localization
        from app.media import _clean_tags

        en_raw = "sarcastic reaction, awkward silence, funny meme"
        tags_en = _clean_tags(en_raw, locale="en")
        check(
            "clean_tags_en_keeps_long_tags",
            "sarcastic reaction" in tags_en and "awkward silence" in tags_en,
        )
        tags_zh = _clean_tags(en_raw, locale="zh")
        check("clean_tags_zh_discards_over_12", "sarcastic reaction" not in tags_zh)

        # 5. [Unreadable message] in DB must NOT overwrite specific placeholder [Photo]
        msg_unreadable_id = 99
        store.messages._add(
            chat_id, 1002, "Bob", "[Unreadable message]", message_id=msg_unreadable_id
        )
        quote_photo = Quote(text="[Photo]", author="Bob")
        enriched_unreadable = enrich_quote_from_store(
            store, chat_id, quote_photo, msg_unreadable_id
        )
        check(
            "enrich_unreadable_not_overwritten",
            enriched_unreadable is not None and enriched_unreadable.text == "[Photo]",
        )
    finally:
        store.close()


def test_section_25_system_prompt_branches_and_new_cmd() -> None:
    print(
        "\n--- Section 25: System Prompt Branches & /new Command Localization ---"
    )
    import os
    from datetime import datetime, timedelta, timezone

    from app.i18n import t
    from app.persona import affinity_tier, build_system_prompt

    # 1. /new command localization
    msg_zh = t("new_chat_cleared", locale="zh")
    msg_en = t("new_chat_cleared", locale="en")
    check("new_cmd_zh_has_chinese", "翻篇啦" in msg_zh)
    check("new_cmd_en_has_english", "turned a page" in msg_en)

    # 2. affinity_tier localization
    tier_en, _ = affinity_tier(70, msg_count=10, locale="en")
    check("affinity_tier_en_regular", tier_en == "Frequent chat buddy")

    # 3. build_system_prompt full English branches coverage
    old_locale = os.environ.get("BOT_LOCALE")
    try:
        os.environ["BOT_LOCALE"] = "en"
        now = datetime(2026, 10, 15, 12, 0, tzinfo=timezone(timedelta(hours=8)))
        roster = [
            {
                "name": "Alice",
                "msg_count": 25,
                "affinity": 80,
                "note": "A regular developer",
                "hidden_note": "Secretly studying Rust",
            }
        ]
        memories = ["[2026-10-01] Alice released v1.0"]
        taboos = {"salary": "Declared private trauma topic"}
        celebrations = ["Alice's birthday is today"]

        prompt_en = build_system_prompt(
            bot_name="WhaleBot",
            chat_title="Tech Chat",
            roster=roster,
            memories=memories,
            now=now,
            muted_names=["DepartedMember"],
            self_look="a cute mechanical whale",
            self_title="Group Mascot",
            self_state="Resting after coding",
            taboos=taboos,
            celebrations=celebrations,
        )

        check("bsp_en_has_identity", "[Your Identity]" in prompt_en)
        check("bsp_en_has_departed", "[Departed Members]" in prompt_en)
        check("bsp_en_has_taboos", "[Member Taboos and Boundaries]" in prompt_en)
        check("bsp_en_has_celebrations", "[Upcoming Celebrations and Milestones]" in prompt_en)
        check("bsp_en_has_roster", "[Member Impressions]" in prompt_en)
        check(
            "bsp_en_has_hidden_note_guard",
            "Private note, internal awareness only, never disclose publicly:" in prompt_en,
        )
        check("bsp_en_has_memories", "[Things You Remember]" in prompt_en)
        check("bsp_en_has_state", "[Your Current State]" in prompt_en)
        check("bsp_en_has_scene", "[Current Scene]" in prompt_en)

        # Confirm Chinese headers are absent
        check("bsp_en_no_zh_identity", "【你自己】" not in prompt_en)
        check("bsp_en_no_zh_departed", "【不能再提的人】" not in prompt_en)
        check("bsp_en_no_zh_taboos", "【群友敏感禁忌与雷区】" not in prompt_en)
        check("bsp_en_no_zh_roster", "【群友印象】" not in prompt_en)
        check("bsp_en_no_zh_memories", "【你还记得的事】" not in prompt_en)
        check("bsp_en_no_zh_scene", "【当前场景】" not in prompt_en)

        # 4. Strict prefix-collision defenses across all loaders
        from app.media_prompts import load_media_prompt
        from app.memory import load_memory_prompt
        from app.persona_text import load_prompt_template
        from app.i18n import normalize_locale
        from app.i18n import t as i18n_t
        from app.planner import load_planner_prompt
        from app.summaries import load_summary_prompt

        for invalid_en in ("enterprise", "environment", "entity", "entry"):
            with unittest.mock.patch.dict(os.environ, {"BOT_LOCALE": "zh"}):
                p_core = load_prompt_template("core_persona", locale=invalid_en)
            check(f"loader_collision_persona_{invalid_en}", "id 是「{name}」" in p_core)

            # Machine-task templates are English-only; persona is localized
            p_media = load_media_prompt("media_vision", locale=invalid_en)
            check(f"loader_collision_media_{invalid_en}", "analyzing an image" in p_media.lower())

            p_mem = load_memory_prompt("memory_extract", locale=invalid_en)
            check(f"loader_collision_mem_{invalid_en}", "organizing long-term memories" in p_mem.lower())

            p_plan = load_planner_prompt("planner_week", locale=invalid_en)
            # Unknown locales fall back to the default locale's catalog name.
            fallback_name = i18n_t("bot_name_fallback", locale=normalize_locale(invalid_en))
            check(f"loader_collision_plan_{invalid_en}", f"You are {fallback_name}." in p_plan)

            p_sum = load_summary_prompt(locale=invalid_en)
            check(f"loader_collision_sum_{invalid_en}", "summarizing historical group chat transcripts" in p_sum.lower())
    finally:
        if old_locale is None:
            os.environ.pop("BOT_LOCALE", None)
        else:
            os.environ["BOT_LOCALE"] = old_locale


def test_section_26_pick_prompt_and_probe_result() -> None:
    print("\n--- Section 26: Summary/Memory/Media/Probe Localization ---")
    from app.i18n import t
    from app.media import _PICK_PROMPT, _PICK_PROMPT_EN

    # 1. Sticker pick prompt bilingual templates
    check("pick_prompt_zh_has_chinese", "候选（序号从 1 到" in _PICK_PROMPT)
    check("pick_prompt_en_has_english", "Candidates (numbered from 1 to {count}" in _PICK_PROMPT_EN)
    check("pick_prompt_en_no_chinese", "候选" not in _PICK_PROMPT_EN)

    # 2. Control panel probe wrapper and result bilingual templates
    res_zh = t("panel_probe_result", info="RTT 12.5ms (正常)", locale="zh")
    res_en = t("panel_probe_result", info="RTT 12.5ms (Healthy)", locale="en")
    check("panel_probe_result_zh_rendered", "探活结果" in res_zh and "正常" in res_zh)
    check(
        "panel_probe_result_en_rendered",
        "Probe Result" in res_en and "Healthy" in res_en and "探活结果" not in res_en,
    )


@contextlib.contextmanager
def _section_26_store():
    """A store in memory with two stickers, and a fake model that keeps its last prompt (section 26)."""
    from app.db import Store

    # 3. Real runtime mock test for choose_sticker English dispatch
    class MockLLM:
        def __init__(self):
            self.last_system = ""
            self.last_prompt = ""

        async def complete(self, system, prompt, **kwargs):
            self.last_system = system
            self.last_prompt = prompt
            return '{"emoji_index": 1, "reason": "testing"}'

    store = Store(":memory:")
    mock_llm = MockLLM()
    try:
        # Seed two stickers
        store._conn.execute(
            "INSERT INTO stickers (unique_id, file_id, kind, emoji, tags, tag_tries, ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("uniq1", "file1", "sticker", "🐱", "cool, nice", 1, 123456),
        )
        store._conn.execute(
            "INSERT INTO stickers (unique_id, file_id, kind, emoji, tags, tag_tries, ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("uniq2", "file2", "sticker", "🐱", "funny, cat", 1, 123456),
        )
        # A sticker is a candidate only in a chat of sticker_chats; chat 0 = every chat.
        store._conn.executemany(
            "INSERT INTO sticker_chats (unique_id, chat_id) VALUES (?, 0)", [("uniq1",), ("uniq2",)]
        )
        store._conn.commit()
        yield store, mock_llm
    finally:
        store.close()


def test_section_26_runtime_prompts() -> None:
    """The scenarios share one store: the digest at the end reads what the summary and the reply wrote."""
    with _section_26_store() as (store, mock_llm):
        _section_26_sticker_pick_prompt(store, mock_llm)
        _section_26_summary_prompt(store, mock_llm)
        _section_26_sticker_pick_of_a_reply(store, mock_llm)
        _section_26_memory_prompts_and_digest(store, mock_llm)


def _section_26_sticker_pick_prompt(store, mock_llm) -> None:
    import asyncio

    from app.media import choose_sticker

    # Call in English mode
    asyncio.run(
        choose_sticker(store, mock_llm, emotion="开心", use_llm=True, context="", locale="en")
    )
    check("choose_sticker_en_runtime_prompt", "Recent conversation:" in mock_llm.last_prompt)
    check("choose_sticker_en_runtime_fallback", "(No context)" in mock_llm.last_prompt)
    check("choose_sticker_en_no_chinese", "候选" not in mock_llm.last_prompt)

    # Call in Chinese mode
    asyncio.run(
        choose_sticker(store, mock_llm, emotion="开心", use_llm=True, context="", locale="zh")
    )
    check("choose_sticker_zh_runtime_prompt", "当前对话：" in mock_llm.last_prompt)
    check("choose_sticker_zh_runtime_fallback", "（没什么上下文）" in mock_llm.last_prompt)


def _section_26_summary_prompt(store, mock_llm) -> None:
    import asyncio

    # 4. Real runtime mock test for maybe_summarize English dispatch
    from pathlib import Path
    from types import SimpleNamespace

    from app.summaries import maybe_summarize

    rows = [
        {
            "id": 1,
            "chat_id": -100999,
            "sender_name": "Alice",
            "text": "Hello world",
            "ts": 1729000000,
        },
        {
            "id": 2,
            "chat_id": -100999,
            "sender_name": "Bob",
            "text": "Hi Alice",
            "ts": 1729000010,
        },
    ]
    settings = SimpleNamespace(tz_offset=8.0)
    asyncio.run(maybe_summarize(store, mock_llm, settings, -100999, rows, locale="en"))
    check("summary_en_runtime_prompt", "Date of this chat segment:" in mock_llm.last_prompt)
    check("summary_en_runtime_count", "Total messages: 2." in mock_llm.last_prompt)
    check("summary_en_runtime_system", "You are summarizing" in mock_llm.last_system)


def _section_26_sticker_pick_of_a_reply(store, mock_llm) -> None:
    import asyncio

    # 5. The sticker pick of a reply gets the locale of the reply.
    import dataclasses as _dc
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from app.config import Settings as _Settings
    from app.handlers.stream import send_segments
    from app.i18n import set_context_locale

    class _StickerBot:
        id = 999

        async def send_message(self, chat_id, text, **kwargs):
            return SimpleNamespace(message_id=8801)

        async def send_chat_action(self, *args, **kwargs):
            return True

    sticker_settings = _dc.replace(_Settings.load(), sticker_enabled=True, segment_delay_min=0.0, segment_delay_max=0.0)
    sticker_msg = SimpleNamespace(chat=SimpleNamespace(id=-100999, type="supergroup"), message_id=7, from_user=SimpleNamespace(id=1), message_thread_id=None)
    for want in ("en", "ja"):
        async def _send_in(loc):
            set_context_locale(loc)
            return await send_segments(
                _StickerBot(), sticker_msg, settings=sticker_settings, store=store, llm=mock_llm, bot_name="Nami",
                segments=["hi"], emotion="happy", anchor=7,
            )

        with patch("app.handlers.stream.choose_sticker", new=AsyncMock(return_value=None)) as pick:
            asyncio.run(_send_in(want))
        check(f"handlers_choose_sticker_has_locale_{want}", pick.await_count == 1 and pick.await_args.kwargs.get("locale") == want,
              pick.await_args)


def _section_26_memory_prompts_and_digest(store, mock_llm) -> None:
    import asyncio

    # 6. Real runtime mock test for MemoryWorker._extract_rows bilingual dispatch
    import os

    from app.memory import MemoryWorker

    worker = MemoryWorker(store=store, llm=mock_llm, extract_every=10, profile_every=20)
    extract_rows = [
        {
            "id": 101,
            "name": "Alice",
            "text": "I am traveling to Tokyo next month for an engineering conference about distributed databases",
            "ts": 1729000000,
        },
        {
            "id": 102,
            "name": "Bob",
            "text": "Have wonderful travels and do not forget to sample authentic ramen during your stay in Tokyo!",
            "ts": 1729000010,
        },
    ]
    old_env_loc = os.environ.get("BOT_LOCALE")
    try:
        os.environ["BOT_LOCALE"] = "en"
        asyncio.run(worker._extract_rows(-100999, "Tech Group", extract_rows))
        check("memory_extract_en_runtime_prompt", "Group: Tech Group" in mock_llm.last_prompt)
        check(
            "memory_extract_en_runtime_date",
            "Date of this chat segment:" in mock_llm.last_prompt,
        )
        check(
            "memory_extract_en_runtime_system",
            "long-term memories" in mock_llm.last_system.lower(),
        )
        check("memory_extract_en_no_chinese", "群名：" not in mock_llm.last_prompt)

        os.environ["BOT_LOCALE"] = "zh"
        asyncio.run(worker._extract_rows(-100999, "技术交流群", extract_rows))
        check("memory_extract_zh_runtime_prompt", "群名：技术交流群" in mock_llm.last_prompt)
        check("memory_extract_zh_runtime_system", "long-term memories" in mock_llm.last_system.lower())

        # 7. Mock disk prompt missing to test in-memory English constants prioritization
        from unittest.mock import patch

        from app.media_prompts import PICK_SYSTEM_EN, load_media_prompt
        from app.memory import _MEMORY_SYSTEM_EN, _memory_source, load_memory_prompt

        with patch("app.prompt_files.prompt_text", return_value=None):
            res_mem_en = load_memory_prompt("memory_extract", locale="en")
            check("memory_en_fallback_prioritized", res_mem_en.startswith(_MEMORY_SYSTEM_EN))

        with patch("app.prompt_files.prompt_text", return_value=None):
            res_pick_en = load_media_prompt("media_pick", locale="en")
            check("media_en_fallback_prioritized", res_pick_en == PICK_SYSTEM_EN)

        # 8. Defensive OverflowError handling in _memory_source
        text, _src, days = _memory_source(
            {"fact": "Test memory fact", "expires_in_days": "inf"}
        )
        check("memory_source_inf_days_handled", days == 0 and text == "Test memory fact")

        # 9. Super large numeric days bound to 36500 to prevent SQLite integer overflow
        text, _src, days_huge = _memory_source(
            {"fact": "Test huge days", "expires_in_days": 1e100}
        )
        check("memory_source_huge_days_clamped", days_huge == 0 and text == "Test huge days")

        # 10. Summary English in-memory fallback prioritized over disk Chinese prompt
        from app.summaries import (
            _DEFAULT_SUMMARY_SYSTEM_EN,
            build_group_digest,
            load_summary_prompt,
        )

        with patch("app.prompt_files.prompt_text", return_value=None):
            res_sum_en = load_summary_prompt("en")
            check("summary_en_fallback_prioritized", res_sum_en.startswith(_DEFAULT_SUMMARY_SYSTEM_EN))

        # 11. Empty disk file fallback guard
        with patch("app.prompt_files.prompt_text", return_value="   \n  "):
            res_empty_fallback = load_summary_prompt("en")
            check(
                "summary_empty_file_fallback_en",
                res_empty_fallback.startswith(_DEFAULT_SUMMARY_SYSTEM_EN),
            )

        # 12. Western punctuation in build_group_digest under English locale
        store.messages._add(-100999, 10, "Alice", "Hello world from Tokyo", 1729000000)
        card_en = build_group_digest(store, -100999, "Test Chat", locale="en")
        check("digest_en_no_chinese_colon", "：" not in card_en)
        check("digest_en_no_chinese_quote", "「" not in card_en and "」" not in card_en)
        check("digest_en_no_chinese_bracket", "（" not in card_en and "）" not in card_en)
    finally:
        if old_env_loc is None:
            os.environ.pop("BOT_LOCALE", None)
        else:
            os.environ["BOT_LOCALE"] = old_env_loc


def test_section_27_interactive_language_selection() -> None:
    print("\n--- Section 27: Interactive Language Selection & /start Onboarding ---")
    import asyncio
    from types import SimpleNamespace

    from app.db import Store
    from app.handlers.hub import on_lang_command
    from app.handlers.hub import _build_hub_content
    from app.chat_settings import set_chat_locale
    from app.chat_settings import effective_locale
    from app.handlers.panel import build_panel_content

    store = Store(":memory:")
    try:
        # 1. effective_locale & set_chat_locale
        with unittest.mock.patch.dict(os.environ, {"BOT_LOCALE": "zh"}):
            check("locale_default_is_zh", effective_locale(store, -1001) == "zh")
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            check("locale_default_without_bot_locale_is_en", effective_locale(store, -1001) == "en")
        check("locale_client_en_falls_back", effective_locale(store, -1001, "en-US") == "en")

        set_chat_locale(store, -1001, "en")
        check("locale_saved_is_en", effective_locale(store, -1001) == "en")

        set_chat_locale(store, -1001, "zh")
        check("locale_saved_is_zh", effective_locale(store, -1001) == "zh")

        # 2. _build_hub_content: onboarding vs configured
        settings = SimpleNamespace(
            owner_ids=frozenset([999]),
            interject_probability=0.15,
            persona_tone="normal",
            llm_model="test-model",
            tz_offset=8.0,
            planner_hour=4,
            planner_schedule=True,
            planner_mood=True,
            proactive_enabled=False,
        )
        ctx = SimpleNamespace(store=store, bot_name="小鲸", settings=settings)

        # New chat (-1002) has no explicit locale: in private mode it presents onboarding prompt & buttons
        lines_new, kb_new = _build_hub_content(ctx, -1002, is_private=True, is_owner=False)
        flat_kb_new = [btn.text for row in kb_new.inline_keyboard for btn in row]
        check("hub_onboarding_has_prompt", any("Please select" in line or "请选择" in line for line in lines_new))
        check("hub_onboarding_has_zh_btn", any("🇨🇳 简体中文" in t for t in flat_kb_new))
        check("hub_onboarding_has_en_btn", any("🇬🇧 English" in t for t in flat_kb_new))

        # Configured chat (-1001) has explicit locale: onboarding prompt omitted, switch button present
        lines_cfg, kb_cfg = _build_hub_content(ctx, -1001, is_private=True, is_owner=False)
        flat_kb_cfg = [btn.text for row in kb_cfg.inline_keyboard for btn in row]
        check("hub_cfg_omits_onboarding_prompt", not any("Please select" in line for line in lines_cfg))
        check("hub_cfg_has_switch_btn", any("🌐 语言/Lang" in t for t in flat_kb_cfg))

        # 3. Control panel settings page has language toggle button
        panel_text, panel_kb = build_panel_content(ctx, -1001, "TestChat", page="settings")
        flat_panel_btns = [btn.text for row in panel_kb.inline_keyboard for btn in row]
        check("panel_has_lang_line", "🌐 语言/Language:" in panel_text)
        check("panel_has_lang_toggle_btn", any("🌐 切换语言 / Switch Language" in b for b in flat_panel_btns))

        # 4. on_lang_command execution
        class MockLangMsg:
            def __init__(self, text, chat_id=-1001):
                self.text = text
                self.chat = SimpleNamespace(id=chat_id, type="private")
                self.from_user = SimpleNamespace(id=123, language_code="zh")
                self.replies = []
            async def reply(self, text, reply_markup=None, parse_mode=None):
                self.replies.append((text, reply_markup))

        msg_view = MockLangMsg("/lang")
        asyncio.run(on_lang_command(msg_view, ctx))
        check("lang_cmd_view_replied", len(msg_view.replies) == 1)
        check("lang_cmd_view_has_markup", msg_view.replies[0][1] is not None)

        msg_switch = MockLangMsg("/lang en")
        asyncio.run(on_lang_command(msg_switch, ctx))
        check("lang_cmd_switch_updated_store", effective_locale(store, -1001) == "en")

        # 5. Subsequent handler & callback localization governed by saved chat locale
        from app.handlers.hub import on_hub_callback

        class MockQueryMsg:
            def __init__(self, chat_id=-1001):
                self.chat = SimpleNamespace(id=chat_id, type="private")
                self.edits = []

            async def edit_text(self, text, reply_markup=None, parse_mode=None):
                self.edits.append((text, reply_markup))

        class MockQuery:
            def __init__(self, data, chat_id=-1001):
                self.data = data
                self.from_user = SimpleNamespace(id=123, full_name="Alice", language_code="zh")
                self.message = MockQueryMsg(chat_id)
                self.answers = []

            async def answer(self, text="", show_alert=False):
                self.answers.append(text)

        # Chat -1001 has been set to 'en': whoami callback renders in English
        q_whoami = MockQuery("hub:whoami:-1001", -1001)
        asyncio.run(on_hub_callback(q_whoami, ctx))
        check("subsequent_whoami_in_english", "New acquaintance" in q_whoami.message.edits[0][0])
        check("subsequent_whoami_no_chinese", "初见群友" not in q_whoami.message.edits[0][0])

        # Status callback renders in English
        q_status = MockQuery("hub:status:-1001", -1001)
        asyncio.run(on_hub_callback(q_status, ctx))
        check(
            "subsequent_status_in_english",
            "Schedule Timeline" in q_status.message.edits[0][0]
            or "Current Clock" in q_status.message.edits[0][0],
        )

        # 6. Panel toggle immediately redraws all buttons and titles in English without stale Chinese mixing
        from app.handlers.panel import on_panel_callback

        # In multi-locale setup ("zh", "zh-tw", "ja", "en"), cycling from ja reaches en
        set_chat_locale(store, -1001, "ja")
        q_toggle = MockQuery("pnl:lang_toggle:-1001", -1001)
        q_toggle.from_user.id = 999  # owner
        asyncio.run(on_panel_callback(q_toggle, ctx))
        panel_edit_text, panel_edit_kb = q_toggle.message.edits[0]
        check("panel_toggle_redraw_text_en", "Persona" in panel_edit_text and "Pacing" in panel_edit_text)
        flat_toggle_btns = [btn.text for row in panel_edit_kb.inline_keyboard for btn in row]
        check(
            "panel_toggle_redraw_btns_en",
            any("New Topic" in b for b in flat_toggle_btns)
            and any("Reset Defaults" in b for b in flat_toggle_btns),
        )
        check("panel_toggle_redraw_no_stale_zh", not any("新话题" in b for b in flat_toggle_btns))

        # 7. Hub active rank and period rnk: callback render in English when group has saved English
        from unittest.mock import patch

        from app.handlers.whoami import on_rank_callback

        set_chat_locale(store, -100888, "en")
        q_hub_rank = MockQuery("hub:rank:-100888", -100888)
        with patch("app.handlers.hub.leaderboard_callback_allowed", return_value=True):
            asyncio.run(on_hub_callback(q_hub_rank, ctx))
        hub_rank_text, _ = q_hub_rank.message.edits[0]
        check(
            "hub_rank_renders_in_english",
            "Activity Leaderboard" in hub_rank_text
            and "This Week" in hub_rank_text,
        )
        check("hub_rank_no_chinese", "本周活跃榜" not in hub_rank_text and "排行榜" not in hub_rank_text)

        # Period change callback rnk:
        q_rnk_month = MockQuery("rnk:-100888:month", -100888)
        with patch("app.handlers.whoami.leaderboard_callback_allowed", return_value=True):
            asyncio.run(on_rank_callback(q_rnk_month, ctx))
        rnk_month_text, _ = q_rnk_month.message.edits[0]
        check(
            "rnk_month_renders_in_english",
            "Activity Leaderboard" in rnk_month_text
            and "This Month" in rnk_month_text,
        )
        check("rnk_month_no_chinese", "本月活跃榜" not in rnk_month_text and "排行榜" not in rnk_month_text)
    finally:
        store.close()



def test_section_28_locale_aware_media_tags() -> None:
    print("\n--- Section 28: Locale-Aware Media Tags and English Reply Stripping ---")
    from types import SimpleNamespace
    from app.handlers.game_transport import render_dice_turn_annotation
    from app.handlers.compose import enrich_quote_from_store
    from app.handlers.batching import incoming_for as _incoming_for
    from app.i18n import set_context_locale
    from app.media import sticker_line
    from app.reply_parse import _REPLY_PREFIX_RE, _BARE_REPLY_PREFIX_RE
    from app.quotes import Quote
    from app.db import Store

    # 1. sticker_line output adapts to current locale
    stk = SimpleNamespace(emoji="🐱", set_name="cats")
    set_context_locale("zh")
    zh_stk = sticker_line(stk, tags="可爱", kind="sticker")
    zh_anim = sticker_line(stk, tags="开心", kind="animation")
    check("zh_sticker_line_label", "[表情包 可爱 · cats]" == zh_stk)
    check("zh_animation_line_label", "[动图 开心 · cats]" == zh_anim)

    set_context_locale("en")
    en_stk = sticker_line(stk, tags="cute", kind="sticker")
    en_anim = sticker_line(stk, tags="happy", kind="animation")
    check("en_sticker_line_label", "[Sticker cute · cats]" == en_stk)
    check("en_animation_line_label", "[GIF happy · cats]" == en_anim)

    # 2. _incoming_for media tags adapt to locale
    t_photo = SimpleNamespace(text="", media_kind="photo", message=SimpleNamespace(sticker=None, voice=None, video_note=None), stored="")
    t_anim = SimpleNamespace(text="", media_kind="animation", message=SimpleNamespace(sticker=None, voice=None, video_note=None), stored="")
    t_voice = SimpleNamespace(text="", media_kind="voice", message=SimpleNamespace(sticker=None, voice=SimpleNamespace(duration=20), video_note=None), stored="")
    t_msg = SimpleNamespace(text="", media_kind="unknown", message=SimpleNamespace(sticker=None, voice=None, video_note=None), stored="")

    set_context_locale("zh")
    check("incoming_photo_zh", _incoming_for(t_photo, "") == "[图]")
    check("incoming_anim_zh", _incoming_for(t_anim, "") == "[动图]")
    check("incoming_voice_long_zh", "（群友发来了一段长语音倾诉）" in _incoming_for(t_voice, ""))
    check("incoming_message_fallback_zh", _incoming_for(t_msg, "") == "[消息]")

    set_context_locale("en")
    check("incoming_photo_en", _incoming_for(t_photo, "") == "[Image]")
    check("incoming_photo_note_en", _incoming_for(t_photo, "sunset") == "sunset")
    check("incoming_anim_en", _incoming_for(t_anim, "") == "[GIF]")
    check("incoming_voice_long_en", "(sent a long voice message)" in _incoming_for(t_voice, ""))
    check("incoming_message_fallback_en", _incoming_for(t_msg, "") == "[Message]")

    # 3. render_dice_turn_annotation in en vs zh
    t_dice = SimpleNamespace(stored="", message=SimpleNamespace(dice=SimpleNamespace(emoji="🎲", value=6)))
    set_context_locale("zh")
    dice_zh = render_dice_turn_annotation(t_dice)
    check("dice_annotation_zh", "[骰子]" in (dice_zh or ""))

    set_context_locale("en")
    dice_en = render_dice_turn_annotation(t_dice)
    check("dice_annotation_en", "[Dice]" in (dice_en or ""))

    # 4. enrich_quote_from_store recognizes [Image] and [Message] as bare placeholders
    store = Store(":memory:")
    try:
        chat_id = -100777
        mid = 99
        store.messages._add(chat_id, 2002, "Bob", "A lovely white cat on the porch", message_id=mid)

        bare_img = Quote(text="[Image]", author="Bob")
        enriched_img = enrich_quote_from_store(store, chat_id, bare_img, mid)
        check("enrich_image_placeholder", enriched_img is not None and enriched_img.text == "A lovely white cat on the porch")

        bare_msg = Quote(text="[Message]", author="Bob")
        enriched_msg = enrich_quote_from_store(store, chat_id, bare_msg, mid)
        check("enrich_msg_placeholder", enriched_msg is not None and enriched_msg.text == "A lovely white cat on the porch")
    finally:
        store.close()

    # 5. English reply prefix stripping
    check("strip_en_reply_bare", _BARE_REPLY_PREFIX_RE.sub("", "reply @alice: good morning") == "good morning")
    check("strip_en_reply_parens", _REPLY_PREFIX_RE.sub("", "(reply @bob: sure) confirmed") == "confirmed")
    check("strip_zh_reply_bare", _BARE_REPLY_PREFIX_RE.sub("", "回复 @alice: 早上好") == "早上好")
    check("strip_zh_reply_parens", _REPLY_PREFIX_RE.sub("", "(回复 @bob: 好的) 确认") == "确认")
def test_section_30_output_language_directive() -> None:
    """English machine-task prompts name the output language per locale."""
    print("\n=== Section 30: Output-language line on English machine-task prompts ===")
    from app.media_prompts import load_media_prompt
    from app.memory import load_memory_prompt
    from app.planner import load_planner_prompt
    from app.summaries import load_summary_prompt

    cases = {"zh": "Simplified Chinese", "zh-tw": "Traditional Chinese", "ja": "Japanese", "en": "English"}
    for loc, lang in cases.items():
        mem = load_memory_prompt("memory_extract", loc)
        prof = load_memory_prompt("memory_profile", loc)
        summ = load_summary_prompt(loc)
        tag = load_media_prompt("media_tag", loc)
        vision = load_media_prompt("media_vision", loc)
        plan = load_planner_prompt("planner_day", loc)
        for name, text in (("memory", mem), ("profile", prof), ("summary", summ), ("tag", tag), ("vision", vision), ("planner", plan)):
            check(f"s30_{name}_{loc}_names_language", f"in {lang}." in text or f"use {lang}." in text, text[-160:])
            check(f"s30_{name}_{loc}_single_directive", text.count("Output language:") == 1)
        check(f"s30_memory_{loc}_follows_chat", "language the chat itself mostly uses" in mem)
        check(f"s30_tag_{loc}_binding", f"Write the tags in {lang}." in tag)
    check("s30_no_hardcoded_default_chinese", "default: Chinese" not in load_memory_prompt("memory_extract", "ja"))
    check("s30_pick_has_no_directive", "Output language:" not in load_media_prompt("media_pick", "ja"))


def test_section_29_zhtw_and_ja_locales() -> None:
    print("\n--- Section 29: Traditional Chinese (zh-TW) and Japanese (ja) Locales ---")
    import asyncio
    from types import SimpleNamespace
    from app.db import Store
    from app.i18n import STRINGS, normalize_locale, reload_locales, t, SUPPORTED_LOCALES
    from app.chat_settings import set_chat_locale
    from app.chat_settings import effective_locale
    from app.handlers.hub import on_lang_command
    from app.handlers.hub import _build_hub_content

    reload_locales()

    # 1. Supported locales contains zh, en, zh-tw, ja
    check("supported_locales_contains_all", all(loc in SUPPORTED_LOCALES for loc in ("zh", "en", "zh-tw", "ja")))
    check("zhtw_catalog_loaded", "zh-tw" in STRINGS and len(STRINGS["zh-tw"]) >= 500)
    check("ja_catalog_loaded", "ja" in STRINGS and len(STRINGS["ja"]) >= 500)

    # 2. Dialect normalization
    check("norm_zhtw_dash", normalize_locale("zh-TW") == "zh-tw")
    check("norm_zhhk_underscore", normalize_locale("zh_HK") == "zh-tw")
    check("norm_zhhant", normalize_locale("zh-Hant") == "zh-tw")
    check("norm_jajp", normalize_locale("ja-JP") == "ja")
    check("norm_ja_plain", normalize_locale("ja") == "ja")

    # 3. Key translations fidelity
    check("zhtw_panel_title", "智慧體控制面板" in t("panel_title", locale="zh-tw"))
    check("zhtw_new_topic", "已開啟全新話題" in t("new_topic_reset", locale="zh-tw"))
    check("ja_panel_title", "コントロールパネル" in t("panel_title", locale="ja"))
    check("ja_new_topic", "新しい話題を開始しました" in t("new_topic_reset", locale="ja"))

    # 3b. build_system_prompt respects ja and zh-tw language directives
    from app.persona import build_system_prompt
    from datetime import datetime
    p_ja = build_system_prompt(bot_name="Nami", chat_title="テスト", roster=[], memories=[], locale="ja", now=datetime(2026, 10, 26, 12, 0))
    check("bsp_ja_has_japanese_directive", "デフォルトで自然な日本語のグループチャット口調" in p_ja)
    check("bsp_ja_no_chinese_directive", "默认使用地道的中文群聊口吻" not in p_ja)

    p_tw = build_system_prompt(bot_name="Nami", chat_title="測試", roster=[], memories=[], locale="zh-tw", now=datetime(2026, 10, 26, 12, 0))
    check("bsp_zhtw_has_traditional_directive", "預設使用地道的繁體中文" in p_tw)
    check("bsp_zhtw_no_simplified_directive", "默认使用地道的中文群聊口吻" not in p_tw)

    # 4. Persistence in Store via set_chat_locale & effective_locale
    store = Store(":memory:")
    try:
        set_chat_locale(store, -2001, "zh-tw")
        check("persist_zhtw_locale", effective_locale(store, -2001) == "zh-tw")

        set_chat_locale(store, -2002, "ja")
        check("persist_ja_locale", effective_locale(store, -2002) == "ja")

        # Fallback from user language code
        check("client_lang_zhtw", effective_locale(store, -2003, user_language_code="zh-HK") == "zh-tw")
        check("client_lang_ja", effective_locale(store, -2004, user_language_code="ja-JP") == "ja")
    finally:
        store.close()

    # 5. /lang command with zh-tw and ja arguments
    store = Store(":memory:")
    try:
        ctx = SimpleNamespace(store=store, settings=SimpleNamespace(owner_ids=[1001]))

        class MockMsg:
            def __init__(self, text, chat_id=-3001):
                self.text = text
                self.chat = SimpleNamespace(id=chat_id, type="group")
                self.from_user = SimpleNamespace(id=1001, language_code=None)
                self.replies = []

            async def reply(self, text, reply_markup=None, parse_mode=None):
                self.replies.append((text, reply_markup))

        msg_tw = MockMsg("/lang zh-tw", -3001)
        asyncio.run(on_lang_command(msg_tw, ctx))
        check("lang_cmd_zhtw_updated", effective_locale(store, -3001) == "zh-tw")

        msg_ja = MockMsg("/lang ja", -3002)
        asyncio.run(on_lang_command(msg_ja, ctx))
        check("lang_cmd_ja_updated", effective_locale(store, -3002) == "ja")

        # In a group, the command follows the rule of the button: an owner or an administrator of the group.
        class GroupBot:
            async def get_chat_member(self, chat_id, user_id):
                if user_id == 9:
                    raise RuntimeError("synthetic: Telegram did not answer")
                return SimpleNamespace(status={7: "administrator", 8: "creator"}.get(user_id, "member"))

        for n, (who, user_id, sender_chat, kind, allowed) in enumerate((
            ("member", 6, None, "supergroup", False), ("administrator", 7, None, "supergroup", True),
            ("creator", 8, None, "group", True), ("unknown_status", 9, None, "group", False),
            ("anonymous_administrator", 1087968824, "group", "supergroup", True),
            ("a_channel_that_writes_here", 136817688, "other", "supergroup", False),
            ("member_in_a_private_chat", 6, None, "private", True),
        )):
            chat_id = -3100 - n
            msg = MockMsg("/lang ja", chat_id)
            msg.chat.type, msg.from_user.id = kind, user_id
            msg.sender_chat = {None: None, "group": SimpleNamespace(id=chat_id), "other": SimpleNamespace(id=-3999)}[sender_chat]
            before = effective_locale(store, chat_id)
            asyncio.run(on_lang_command(msg, ctx, GroupBot()))
            now = effective_locale(store, chat_id)
            check(f"lang_cmd_{who}_{allowed}", (now == "ja") is allowed and (allowed or now == before) and len(msg.replies) == 1,
                  (before, now, msg.replies))

        # /lang view has 4 buttons
        msg_view = MockMsg("/lang", -3003)
        asyncio.run(on_lang_command(msg_view, ctx))
        view_kb = msg_view.replies[0][1]
        buttons = [btn.text for row in view_kb.inline_keyboard for btn in row]
        check("lang_cmd_has_4_langs", any("繁體" in b for b in buttons) and any("日本" in b for b in buttons))
    finally:
        store.close()

def test_section_32_panel_shows_the_reply_model() -> None:
    """With a reply model on, the panel and the inline status show two models; off, one."""
    import shutil
    import tempfile
    from types import SimpleNamespace

    from app.db import Store
    from app.handlers.panel import build_panel_content
    from app.chat_settings import set_chat_locale
    from app.handlers.panel import model_lines
    from app.i18n import t as i18n_t

    class Llm:
        def __init__(self, reply_model: str) -> None:
            self.reply_model = reply_model

        def provider_status(self):
            return {"active_model": "fb-model", "reply_model": self.reply_model}

    tmp = tempfile.mkdtemp(prefix="test_panel_reply_model_")
    store = Store(os.path.join(tmp, "bot.db"))
    old_loc = os.environ.get("BOT_LOCALE")
    try:
        os.environ["BOT_LOCALE"] = "zh"
        set_chat_locale(store, -100778, "en")
        settings = SimpleNamespace(
            owner_ids=frozenset([123]), llm_model="primary-model", persona_tone="normal", tz_offset=8.0,
            planner_hour=4, planner_schedule=True, planner_mood=True, interject_probability=0.25,
            recent_context_fill=False, token_budget_per_window=10000,
        )
        for page in ("ops", "settings"):
            texts = {}
            for name, reply in (("on", "reply-model-x"), ("off", "")):
                ctx = SimpleNamespace(store=store, settings=settings, bot_name="Nami", llm=Llm(reply))
                texts[name], _ = build_panel_content(ctx, -100778, "TestChat", page=page)
            check(f"s32_{page}_on_shows_both_models",
                  "reply-model-x" in texts["on"] and "fb-model" in texts["on"]
                  and i18n_t("model_line_direct", model="reply-model-x", locale="en") in texts["on"], texts["on"])
            check(f"s32_{page}_off_shows_only_the_active_model",
                  "fb-model" in texts["off"] and "reply-model" not in texts["off"]
                  and i18n_t("model_line_direct", model="", locale="en").split("<")[0] not in texts["off"], texts["off"])
        # The inline status card has the lines in each locale.
        for loc in ("en", "zh", "zh-tw", "ja"):
            on = "\n".join(model_lines({"reply_model": "rm"}, "inline_status_model", "other-m", loc))
            off = "\n".join(model_lines({"reply_model": ""}, "inline_status_model", "other-m", loc))
            card = i18n_t("inline_status_card", locale=loc, name="N", handle="", hours="1", tone="t", models=on,
                          username="u")
            check(f"s32_inline_{loc}_two_lines", "rm" in card and "other-m" in card and on.count("\n") == 1, card)
            check(f"s32_inline_{loc}_off_one_line", "rm" not in off and "other-m" in off and "\n" not in off, off)
    finally:
        if old_loc is None:
            os.environ.pop("BOT_LOCALE", None)
        else:
            os.environ["BOT_LOCALE"] = old_loc
        store.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_section_31_panel_follows_chat_locale_and_zero_pacing() -> None:
    """The panel uses the chat's language, not the process default; 0% pacing never interjects."""
    import shutil
    import tempfile
    from types import SimpleNamespace

    from app.db import Store
    from app.decide import pass_probability
    from app.handlers.panel import build_panel_content
    from app.chat_settings import set_chat_locale
    from app.i18n import set_context_locale
    from app.i18n import t as i18n_t

    check("s31_zero_base_high_score_is_zero", pass_probability(99, threshold=3, soft_hi=6, base=0.0) == 0.0)
    check("s31_nonzero_base_still_ramps", pass_probability(6, threshold=3, soft_hi=6, base=0.1) == 1.0)

    tmp = tempfile.mkdtemp(prefix="test_panel_locale_")
    store = Store(os.path.join(tmp, "bot.db"))
    old_loc = os.environ.get("BOT_LOCALE")
    try:
        os.environ["BOT_LOCALE"] = "zh"
        set_context_locale("zh")
        set_chat_locale(store, -100777, "en")
        settings = SimpleNamespace(
            owner_ids=frozenset([123]),
            llm_model="gpt-4o",
            persona_tone="normal",
            tz_offset=8.0,
            planner_hour=4,
            planner_schedule=True,
            planner_mood=True,
            interject_probability=0.25,
            recent_context_fill=False,
            token_budget_per_window=10000,
        )
        ctx = SimpleNamespace(store=store, settings=settings, bot_name="Nami")
        _, kb = build_panel_content(ctx, -100777, "TestChat", page="settings")
        labels = {b.text for row in kb.inline_keyboard for b in row}
        for key in ("btn_close", "btn_tone_savage", "btn_pacing_0", "btn_reset_default"):
            check(f"s31_settings_{key}_en", i18n_t(key, locale="en") in labels, f"labels={sorted(labels)}")
            check(f"s31_settings_{key}_not_zh", i18n_t(key, locale="zh") not in labels)
    finally:
        if old_loc is None:
            os.environ.pop("BOT_LOCALE", None)
        else:
            os.environ["BOT_LOCALE"] = old_loc
        set_context_locale(None)
        store.close()
        shutil.rmtree(tmp, ignore_errors=True)


# Rule 6: each model-only prompt ends with the `Output language:` line. Each file of `prompts/en/` is in one
# of these groups, so a new prompt file fails here until it is put in one.
_LANG_LINE = "\n\nOutput language:\nWrite "
# Not a full model-only prompt, with the reason.
_NO_LANGUAGE_LINE = {
    "core_persona.txt": "her persona, the head of a reply; the reply answers in the language of the chat",
    "traits_mild.txt": "a part of the persona (her tone)",
    "traits_normal.txt": "a part of the persona (her tone)",
    "traits_savage.txt": "a part of the persona (her tone)",
    "world_repeat.txt": "one line inside the visit prompt, which has the line",
    "media_pick.txt": "the answer is an index of a list, not text (app/media_prompts.py, _MEDIA_OUTPUT_SUBJECTS)",
}
# Checked by a test of their own suite, with the name of the check.
_CHECKED_ELSEWHERE = {
    "world_visit.txt": "test_suite_world_time.py: w1_prompt_ends_with_output_language",
    "first_message_group.txt": "test_suite_proactive.py: the first message ends with the Output language line",
}


def test_section_33_each_prompt_file_has_the_language_line() -> None:
    print("\n--- Section 33: each model-only prompt file ends with the Output language line (rule 6) ---")
    from app.diary_evening import evening_prompt
    from app.hobby import hobby_prompt
    from app.media_prompts import load_media_prompt
    from app.memory import load_memory_prompt
    from app.planner import load_planner_prompt
    from app.reply_model import style_prompt
    from app.summaries import load_summary_prompt
    from app.phone_time import phone_prompt
    from app.world_prompt import note_prompt

    built = {
        "memory_extract.txt": lambda: load_memory_prompt("memory_extract", "zh"),
        "memory_profile.txt": lambda: load_memory_prompt("memory_profile", "zh"),
        "media_vision.txt": lambda: load_media_prompt("media_vision", "zh"),
        "media_tag.txt": lambda: load_media_prompt("media_tag", "zh"),
        "planner_day.txt": lambda: load_planner_prompt("planner_day", "zh"),
        "planner_week.txt": lambda: load_planner_prompt("planner_week", "zh"),
        "planner_mood.txt": lambda: load_planner_prompt("planner_mood", "zh"),
        "summaries.txt": lambda: load_summary_prompt("zh"),
        "hobby_page.txt": lambda: hobby_prompt("the patch notes of a game", "zh", name="Nami"),
        "diary_evening.txt": lambda: evening_prompt("zh", "Nami"),
        "world_note.txt": lambda: note_prompt(name="Nami", can_tell=False, locale="zh"),
        "reply_style_examples.txt": lambda: style_prompt("examples", "zh"),
        "phone_turn.txt": lambda: phone_prompt(name="Nami", steps=12, look="App in front: org.example.app", locale="zh"),
    }
    files = sorted(p.name for p in (ROOT / "prompts" / "en").glob("*.txt"))
    unknown = [f for f in files if f not in built and f not in _NO_LANGUAGE_LINE and f not in _CHECKED_ELSEWHERE]
    check("s33_each_prompt_file_is_in_a_group", not unknown,
          f"put these in a group of this test (a builder, _NO_LANGUAGE_LINE or _CHECKED_ELSEWHERE): {unknown}")
    gone = sorted((set(built) | set(_NO_LANGUAGE_LINE) | set(_CHECKED_ELSEWHERE)) - set(files))
    check("s33_each_group_entry_is_a_file", not gone, gone)
    for name, make in built.items():
        text = make()
        check(f"s33_{name[:-4]}_ends_with_the_language_line", _LANG_LINE in text and text.rstrip().splitlines()[-2]
              == "Output language:", text[-160:])


def main() -> int:
    test_section_1_locale_catalogs()
    test_section_2_i18n_translation()
    test_section_3_prompt_externalization()
    test_section_4_persona_integrity()
    test_section_5_planner_prompts()
    test_section_6_game_localization()
    test_section_7_remaining_decoupling()
    test_section_8_systemic_decoupling()
    test_section_9_review_remediation()
    test_section_10_runtime_files_directives_and_prompt_schemas()
    test_section_11_real_handlers_i18n_execution()
    test_section_12_planner_schemas_dangling_directives_and_digest()
    test_section_13_memory_schemas_and_fortune_locale()
    test_section_14_system_prompt_whoami_and_fun_hub_locale()
    test_section_15_dual_track_remediation()
    test_section_16_memory_expiry_rps_and_privacy_field()
    test_section_17_status_panel_locale()
    test_section_18_transport_and_nonvisual_media()
    test_section_19_toast_and_html_sanitization()
    test_section_20_phases_1_and_2_decoupling()
    test_section_21_activity_escape_and_proactive_localization()
    test_section_22_dialect_prompt_and_probe_report()
    test_section_23_human_span_and_idle_prompt()
    test_section_23_celebrations_by_locale()
    test_birthday_uses_the_memory_body()
    test_birthday_relative_to_the_record()
    test_birthday_today_needs_a_complete_statement()
    test_section_23_price_hits_by_locale()
    test_section_23_celebration_date_formats()
    test_section_23_price_questions_in_english()
    test_section_24_downstream_media_placeholders()
    test_section_25_system_prompt_branches_and_new_cmd()
    test_section_26_pick_prompt_and_probe_result()
    test_section_26_runtime_prompts()
    test_section_27_interactive_language_selection()
    test_section_28_locale_aware_media_tags()
    test_section_29_zhtw_and_ja_locales()
    test_section_30_output_language_directive()
    test_section_31_panel_follows_chat_locale_and_zero_pacing()
    test_section_32_panel_shows_the_reply_model()
    test_section_33_each_prompt_file_has_the_language_line()

    print("\n==========================================")
    print(f"I18N & PROMPT DECOUPLING FINISHED: PASS={PASS}, FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
