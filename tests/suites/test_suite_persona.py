#!/usr/bin/env python3
"""Unified domain test suite: Persona and Tone Generation.

Consolidates legacy test suites:
- Prompt structure, memory sections, roster impressions, tone branches.
- Canned response keys, counts, placeholders, and tone variants.
- AST contract assertions, keyword-only signature, prefix ordering.
- Chat-level dynamic tone switching, owner permissions.
- Quality baseline invariants and source guards.
- Affinity flow, tiers, progress bars.
- Cross-group persona federation and privacy.
- Affinity-driven interjection score adjustments.
- Follow-up utterance boost and conversational continuity.

Preserves all AST contract assertions and talk-normal plain technical standards.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import inspect
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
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

from app import canned as C
from app import persona as P
from app import persona_text as PT
from app.db import Store
from app.decide import is_followup_utterance, reply_necessity

PASS = 0
FAIL = 0
FAILURES: list[str] = []


try:
    from ._fixtures import check
except (ImportError, ValueError):
    from tests.suites._fixtures import check


# ---------------------------------------------------------------------------
# Section 0: Source guards and AST invariants
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Section 1: AST contract assertions (prompt parameter order & buckets)
# ---------------------------------------------------------------------------

TZ = timezone(timedelta(hours=8))
CORE_PERSONA_SHA = "44905ef1b021eb9f422e962d2203096c8c2d5d9b8f7dd540793f72686b1ea3f9"
CORE_PERSONA_LEN = 2576
TRAITS_SHA = {
    "_TRAITS_SAVAGE": "5e7129292309e1b55cc448efde2a028f75cf2183f48df0f019db1d5a85170901",
    "_TRAITS_NORMAL": "f4b17dec9560b5f713304b70cf5ecf52d867429be07205b0a42c36e42d5369dd",
    "_TRAITS_MILD": "242ef9045b62b9214da701be3b55264edf84b792a69b3a87978622a65afcd0ef",
}
STATIC_TAIL = "记住：你在聊天。别总结，别列表，别客气，别解释自己。"
SCENE_PREFIX = "【当前场景】现在是"
ORDER = [
    "core",
    "self",
    "vibe",
    "pointer",
    "tail",
    "muted",
    "impression",
    "memories",
    "state",
    "scene",
]
MARKERS = {
    "core": "",
    "self": "\n【你自己】",
    "vibe": "\n【群聊氛围】",
    "pointer": "\n【怎么指回某一条】",
    "tail": "\n" + STATIC_TAIL,
    "muted": "\n【不能再提的人】",
    "impression": "\n【群友印象】",
    "memories": "\n【你还记得的事】",
    "state": "\n【你现在】",
    "scene": SCENE_PREFIX,
}
STATIC_KEYS = ["core", "self", "vibe", "pointer", "tail"]
VOLATILE_KEYS = ["muted", "impression", "memories", "state", "scene"]


def _at(hour: int, minute: int, second: int = 0, day: int = 28) -> datetime:
    return datetime(2026, 9, day, hour, minute, second, tzinfo=TZ)


ROSTER_FIXTURE = [
    {"name": "阿岚", "msg_count": 7, "note": "爱抬杠"},
    {"name": "小北", "msg_count": 0, "note": "睡很久"},
    {"name": "老三", "msg_count": 12, "note": ""},
]
MEMORIES_FIXTURE = ["[2026-09-01] 谁请了奶茶", "[2026-09-20] 群里在追一部剧"]


def _build_test_prompt(now: datetime | None = None, roster=None, **over) -> str:
    kwargs = {
        "bot_name": "小鲸",
        "chat_title": "测试群",
        "roster": ROSTER_FIXTURE if roster is None else roster,
        "memories": MEMORIES_FIXTURE,
        "now": _at(23, 37) if now is None else now,
        "tone": "normal",
        "tz": 8.0,
        "react_list": PT.DEFAULT_REACT_LIST,
        "muted_names": ("Bob",),
        "self_look": "一只鲸鱼",
        "self_title": "群友",
        "self_state": "心情还行",
    }
    kwargs.update(over)
    return P.build_system_prompt(**kwargs)


def _indices(prompt: str) -> dict[str, int]:
    return {key: prompt.find(mark) for key, mark in MARKERS.items()}


def _static_prefix(prompt: str) -> str:
    end = prompt.find(STATIC_TAIL)
    if end < 0:
        return ""
    return prompt[: end + len(STATIC_TAIL)]


def test_s1_b66_ast_contracts() -> None:
    print("--- Section 1: AST contract assertions ---")

    # Time bucket pure function tests
    check("b66_time_bucket_exact", P._time_bucket(_at(23, 37)) == "2026-09-28 23:35", True)
    check("b66_time_bucket_boundary", P._time_bucket(_at(23, 35)) == "2026-09-28 23:35", True)
    check("b66_time_bucket_upper", P._time_bucket(_at(23, 39, 59)) == "2026-09-28 23:35", True)
    check("b66_time_bucket_next", P._time_bucket(_at(23, 40)) == "2026-09-28 23:40", True)
    check("b66_time_bucket_hour_step", len({P._time_bucket(_at(23, m)) for m in range(60)}) == 12, True)

    # Count bucket tests
    check("b66_count_bucket_0", P.count_bucket(0) == "还没怎么说过话", True)
    check("b66_count_bucket_1", P.count_bucket(1) == "说过几句", True)
    check("b66_count_bucket_4", P.count_bucket(4) == "说过不少话", True)
    check("b66_count_bucket_11", P.count_bucket(11) == "话很多", True)
    check("b66_count_bucket_negative", P.count_bucket(-3) == "还没怎么说过话", True)
    check("b66_count_bucket_none", P.count_bucket(None) == "还没怎么说过话", True)

    # Section ordering in prompt
    prompt = _build_test_prompt()
    idx = _indices(prompt)
    check("b66_starts_with_core", prompt.startswith(PT.core_persona("小鲸", "normal", PT.DEFAULT_REACT_LIST)), True)
    check("b66_order_matches_spec", sorted(ORDER, key=lambda k: idx[k]) == ORDER, True)
    check("b66_static_precedes_volatile", max(idx[k] for k in STATIC_KEYS) < min(idx[k] for k in VOLATILE_KEYS), True)

    prefix = _static_prefix(prompt)
    check("b66_static_prefix_exists", len(prefix) >= 1600, f"prefix length {len(prefix)}")
    check("b66_no_volatile_chat_title_in_prefix", "测试群" not in prefix, True)
    check("b66_no_volatile_state_in_prefix", "心情还行" not in prefix, True)

    # Signature and keyword-only inspection
    sig = inspect.signature(P.build_system_prompt)
    expected_params = [
        "bot_name",
        "chat_title",
        "roster",
        "memories",
        "now",
        "tone",
        "tz",
        "react_list",
        "muted_names",
        "self_look",
        "self_title",
        "self_state",
        "taboos",
        "celebrations",
        "locale",
        "mood_tint",
        "private",
    ]
    check("b66_signature_param_names", list(sig.parameters) == expected_params, f"got {list(sig.parameters)}")
    check(
        "b66_all_keyword_only",
        all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in sig.parameters.values()),
        True,
    )
    check(
        "b66_no_var_args",
        not any(p.kind in (inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL) for p in sig.parameters.values()),
        True,
    )
    # app.persona loads in a process where aiogram cannot be imported.
    probe = subprocess.run(
        [sys.executable, "-c", "import sys; sys.modules['aiogram'] = None; import app.persona; print('persona loaded')"],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
    )
    check("b66_no_aiogram_dep", probe.returncode == 0 and "persona loaded" in probe.stdout, probe.stderr[-400:])

    # Explicit assertions for CORE_PERSONA and TRAITS sha256/length baselines
    core_sha = hashlib.sha256(PT.CORE_PERSONA.encode("utf-8")).hexdigest()
    check("b66_core_persona_sha", core_sha == CORE_PERSONA_SHA, f"got {core_sha}")
    check("b66_core_persona_len", len(PT.CORE_PERSONA) == CORE_PERSONA_LEN, f"got {len(PT.CORE_PERSONA)}")
    for trait_name, expected_sha in TRAITS_SHA.items():
        actual_sha = hashlib.sha256(getattr(PT, trait_name).encode("utf-8")).hexdigest()
        check(f"b66_{trait_name}_sha", actual_sha == expected_sha, f"got {actual_sha}")

    # Parameter default values contract assertions across all 15 keyword-only parameters
    check("b66_default_bot_name", sig.parameters["bot_name"].default is inspect.Parameter.empty)
    check("b66_default_chat_title", sig.parameters["chat_title"].default is inspect.Parameter.empty)
    check("b66_default_roster", sig.parameters["roster"].default is inspect.Parameter.empty)
    check("b66_default_memories", sig.parameters["memories"].default is inspect.Parameter.empty)
    check("b66_default_now", sig.parameters["now"].default is None)
    check("b66_default_tone", sig.parameters["tone"].default == PT.DEFAULT_TONE)
    check("b66_default_tz", sig.parameters["tz"].default == 8.0)
    check("b66_default_react_list", sig.parameters["react_list"].default == PT.DEFAULT_REACT_LIST)
    check("b66_default_muted_names", sig.parameters["muted_names"].default == ())
    check("b66_default_self_look", sig.parameters["self_look"].default == "")
    check("b66_default_self_title", sig.parameters["self_title"].default == "")
    check("b66_default_self_state", sig.parameters["self_state"].default == "")
    check("b66_default_taboos", sig.parameters["taboos"].default is None)
    check("b66_default_celebrations", sig.parameters["celebrations"].default is None)
    check("b66_default_mood_tint", sig.parameters["mood_tint"].default == "")

    # Section C: 5-minute bucket determinism
    p_2336 = _build_test_prompt(now=_at(23, 36))
    p_2339 = _build_test_prompt(now=_at(23, 39))
    p_2340 = _build_test_prompt(now=_at(23, 40))
    p_2335_1 = _build_test_prompt(now=_at(23, 35, 1))
    p_2335_59 = _build_test_prompt(now=_at(23, 35, 59))
    p_2358 = _build_test_prompt(now=_at(23, 58))
    p_0003 = _build_test_prompt(now=_at(0, 3, 0, day=29))

    def _scene_of(p_text: str) -> str:
        b_pos = p_text.find(SCENE_PREFIX)
        return "" if b_pos < 0 else p_text[b_pos - 1 :]

    check("b66_same_bucket_byte_identical", p_2336 == p_2339, True)
    check("b66_diff_bucket_different", p_2336 != p_2340, True)
    check("b66_diff_only_in_scene", p_2336.replace(_scene_of(p_2336), "@SCENE@") == p_2340.replace(_scene_of(p_2340), "@SCENE@"), True)
    check("b66_scene_uses_time_bucket", "2026-09-28 23:35" in _scene_of(p_2336), True)
    check("b66_scene_no_raw_minute", "23:36" not in _scene_of(p_2336) and "23:39" not in _scene_of(p_2336), True)
    check("b66_scene_outputs_next_bucket", "2026-09-28 23:40" in _scene_of(p_2340), True)
    check("b66_second_difference_no_effect", p_2335_1 == p_2335_59, True)
    check("b66_cross_hour_diff", _scene_of(p_2358) != _scene_of(p_0003), True)
    check("b66_cross_hour_only_scene_diff", p_2358.replace(_scene_of(p_2358), "@SCENE@") == p_0003.replace(_scene_of(p_0003), "@SCENE@"), True)
    check("b66_scene_retains_weekday", "（周" in _scene_of(p_2336), True)

    # Section D: Impression tier stability
    def _segment(p_text: str, start_mark: str, end_mark: str) -> str:
        b_idx = p_text.find(start_mark)
        if b_idx < 0:
            return ""
        e_idx = p_text.find(end_mark, b_idx)
        return p_text[b_idx:] if e_idx < 0 else p_text[b_idx:e_idx]

    def _impression_of(p_text: str) -> str:
        return _segment(p_text, "\n【群友印象】", "\n【你还记得的事】")

    def _with_count(cnt: int, name: str = "阿岚") -> list[dict]:
        return [
            {"name": name, "msg_count": cnt, "note": "爱抬杠"},
            {"name": "小北", "msg_count": 0, "note": "睡很久"},
            {"name": "老三", "msg_count": 12, "note": ""},
        ]

    check("b66_same_tier_7_8_identical", _build_test_prompt(roster=_with_count(7)) == _build_test_prompt(roster=_with_count(8)), True)
    p1 = _impression_of(_build_test_prompt())
    p2 = _impression_of(_build_test_prompt())
    check("b66_same_roster_idempotent", bool(p1) and p1 == p2, f"p1={p1!r}, p2={p2!r}")
    check("b66_impression_has_tier_text", "- 阿岚（说过不少话）：爱抬杠" in _impression_of(_build_test_prompt()), True)
    check("b66_empty_note_fallback", "- 老三（话很多）：还没摸透" in _impression_of(_build_test_prompt()), True)
    check("b66_count_1_3_same_tier", _impression_of(_build_test_prompt(roster=_with_count(1))) == _impression_of(_build_test_prompt(roster=_with_count(3))), True)
    check("b66_count_0_diff_from_1", _impression_of(_build_test_prompt(roster=_with_count(0))) != _impression_of(_build_test_prompt(roster=_with_count(1))), True)
    check("b66_count_4_10_same_tier", _impression_of(_build_test_prompt(roster=_with_count(4))) == _impression_of(_build_test_prompt(roster=_with_count(10))), True)
    check("b66_count_11_99_same_tier", _impression_of(_build_test_prompt(roster=_with_count(11))) == _impression_of(_build_test_prompt(roster=_with_count(99))), True)
    check("b66_cross_tier_diff", _impression_of(_build_test_prompt(roster=_with_count(7))) != _impression_of(_build_test_prompt(roster=_with_count(11))), True)
    check("b66_cross_tier_only_impression_diff", _build_test_prompt(roster=_with_count(7)).replace(_impression_of(_build_test_prompt(roster=_with_count(7))), "@IMP@") == _build_test_prompt(roster=_with_count(11)).replace(_impression_of(_build_test_prompt(roster=_with_count(11))), "@IMP@"), True)
    check("b66_no_raw_counts", "说过 7 句" not in _impression_of(_build_test_prompt()) and "7 句" not in _impression_of(_build_test_prompt()), True)

    # Section G: Static prefix cache ratio and immutability
    prefix_chars = len(prefix)
    ratio = round(prefix_chars / len(prompt), 4)
    check("b66_static_prefix_ge_1600", prefix_chars >= 1600, True)
    check("b66_static_prefix_gt_core", prefix_chars > len(PT.core_persona("小鲸", "normal", PT.DEFAULT_REACT_LIST)), True)
    check("b66_static_prefix_ratio_ge_70pct", ratio >= 0.7, True)
    check("b66_all_static_keys_in_prefix", all(idx[k] < prefix_chars for k in STATIC_KEYS), True)
    check("b66_cross_5m_prefix_byte_identical", _static_prefix(p_2336) == _static_prefix(p_2340), True)
    check("b66_count_jitter_prefix_identical", _static_prefix(_build_test_prompt(roster=_with_count(7))) == _static_prefix(_build_test_prompt(roster=_with_count(99))), True)
    check("b66_volatile_change_prefix_identical", _static_prefix(prompt) == _static_prefix(_build_test_prompt(chat_title="别的群", self_state="累了", memories=["[2026-09-02] 换了一批记忆"])), True)
    check("b66_static_prefix_not_empty", prefix_chars > 0, True)



# ---------------------------------------------------------------------------
# Section 2: Persona prompt content and tone branches
# ---------------------------------------------------------------------------

def test_s2_persona_content_and_tones() -> None:
    print("--- Section 2: Persona prompt content and tones ---")
    with_mem = P.build_system_prompt(
        bot_name="小鲸",
        chat_title="测试群",
        roster=[{"name": "阿岚", "msg_count": 5, "note": "爱抬杠"}],
        memories=["[2026-09-20] 举了个栗子"],
        now=_at(12, 0),
        tone="normal",
    )
    no_mem = P.build_system_prompt(
        bot_name="小鲸",
        chat_title="测试群",
        roster=[],
        memories=[],
        now=_at(12, 0),
        tone="normal",
    )

    check("b27_prompt_mem_bg_clause", "它作为对话背景，无需展开为主要话题" in with_mem, True)
    check("b27_prompt_mem_optional_clause", "用不上就当没这段" in with_mem, True)
    check("b27_prompt_mem_history_date_clause", "方括号内标注的是该事件被记录的具体历史日期" in with_mem, True)
    check("b27_prompt_has_mem_header_when_present", "【你还记得的事】" in with_mem, True)
    check("b27_prompt_item_listed", "- [2026-09-20] 举了个栗子" in with_mem, True)
    check("b27_prompt_no_mem_omits_header", "【你还记得的事】" not in no_mem, True)

    # Tone branches in TONES
    check("b27_tones_keys", set(PT.TONES) == {"normal", "savage", "mild"}, f"got {set(PT.TONES)}")
    check("b27_savage_content", "默认不合作" in PT.TONES["savage"] and "客服腔不是你的话" in PT.TONES["savage"], True)
    check("b27_normal_content", "你是群里的熟人" in PT.TONES["normal"], True)
    check("b27_mild_content", "脾气还行" in PT.TONES["mild"], True)


# ---------------------------------------------------------------------------
# Section 3: Canned replies and formatting
# ---------------------------------------------------------------------------

def test_s3_canned_replies() -> None:
    print("--- Section 3: Canned replies ---")
    from app.i18n import CANNED_I18N

    expected_counts = {
        "ping_awake": 4,
        "ping_sleepy": 3,
        "not_owner": 4,
        "scope_group_only": 3,
        "scope_private_only": 3,
        "forget_usage": 3,
        "forget_ok": 3,
        "forget_miss": 3,
        "memories_empty": 3,
        "memories_empty_page": 3,
    }
    for key, count in expected_counts.items():
        tpl = CANNED_I18N["en"].get(key)
        check(f"b65_canned_{key}_exists", tpl is not None and len(tpl) >= count, f"got {len(tpl) if tpl else 0} expected >= {count}")

    # Pick function check
    p1 = C.pick("ping_awake", tone="normal")
    check("b65_pick_returns_string", isinstance(p1, str) and len(p1) > 0, True)
    p_savage = C.pick("ping_awake", tone="savage")
    check("b65_pick_savage_returns_string", isinstance(p_savage, str) and len(p_savage) > 0, True)
    p_mild = C.pick("ping_awake", tone="mild")
    check("b65_pick_mild_returns_string", isinstance(p_mild, str) and len(p_mild) > 0, True)


# ---------------------------------------------------------------------------
# Section 4: Dynamic tone switching and owner auth
# ---------------------------------------------------------------------------

class MockMessage:
    def __init__(self, user_id: int, text: str, chat_id: int = -100999):
        self.chat = SimpleNamespace(id=chat_id, type="group", title="测试群")
        self.from_user = SimpleNamespace(id=user_id, full_name="用户")
        self.message_id = 555
        self.text = text
        self.replies: list[str] = []

    async def reply(self, text: str, **kwargs) -> None:
        self.replies.append(text)


def _tone_at(store: Store, chat_id: int, at: float) -> str:
    """The tone that the reply prompt reads for the chat when the clock shows `at`."""
    from unittest.mock import patch

    from app.chat_settings import get_chat_effective_tone
    with patch("app.chat_settings.time.time", return_value=at):
        return get_chat_effective_tone(store, chat_id, default_tone="normal")


def test_s4_dynamic_tone_switching() -> None:
    print("--- Section 4: Dynamic tone switching ---")
    from app import handlers
    from app.config import Settings
    store = Store(":memory:")
    try:
        settings = Settings.load()
        settings = dataclasses.replace(settings, owner_ids=frozenset({88888888}), persona_tone="normal")
        ctx = SimpleNamespace(
            store=store,
            settings=settings,
            bot_name="小鲸",
        )

        # Query mode for normal user
        q_msg = MockMessage(user_id=12345, text="/tone")
        asyncio.run(handlers.on_tone(q_msg, ctx))
        check("b108_query_replied", len(q_msg.replies) == 1, True)
        check("b108_query_default_normal", "normal" in q_msg.replies[0], True)

        # Non-owner blocked from modifying tone
        deny_msg = MockMessage(user_id=12345, text="/tone savage")
        asyncio.run(handlers.on_tone(deny_msg, ctx))
        check("b108_deny_non_owner", len(deny_msg.replies) == 1, True)
        check("b108_db_not_changed_on_deny", store.plans.get("chat_tone", "-100999") is None, True)

        # Owner switches tone to savage
        set_msg1 = MockMessage(user_id=88888888, text="/tone 毒舌")
        asyncio.run(handlers.on_tone(set_msg1, ctx))
        check("b108_owner_set_savage", "savage" in set_msg1.replies[0], True)
        s1 = store.plans.get("chat_tone", "-100999")
        check("b108_db_saved_savage", s1 is not None and s1.get("payload") == "savage", True)
        # The saved tone is the tone of the chat that the reply prompt reads.
        from app.chat_settings import get_chat_effective_tone
        effective = get_chat_effective_tone(store, -100999, default_tone="normal")
        check("b108_effective_tone_is_saved_tone", effective == "savage", effective)
        check("b108_other_chat_keeps_default", get_chat_effective_tone(store, -100998, default_tone="normal") == "normal")

        # The tone lasts until the time that is stored with it (the next 04:00 of the bot), then the default is back.
        until = float(store.plans.get("chat_tone_pinned_until", "-100999")["payload"])
        read = lambda at: _tone_at(store, -100999, at)  # noqa: E731
        check("b108_tone_holds_to_its_end", until > time.time() and read(until - 1) == "savage", (until, read(until - 1)))
        check("b108_tone_ends_at_its_end", read(until) == "normal", read(until))
        check("b108_an_ended_tone_does_not_come_back", read(until - 1) == "normal", read(until - 1))

        # Owner switches tone to mild
        set_msg2 = MockMessage(user_id=88888888, text="/tone mild")
        asyncio.run(handlers.on_tone(set_msg2, ctx))
        check("b108_owner_set_mild", "mild" in set_msg2.replies[0], True)
        s2 = store.plans.get("chat_tone", "-100999")
        check("b108_db_saved_mild", s2 is not None and s2.get("payload") == "mild", True)

        # Owner resets tone
        rst_msg = MockMessage(user_id=88888888, text="/tone reset")
        asyncio.run(handlers.on_tone(rst_msg, ctx))
        check("b108_owner_reset_reply", "重置" in rst_msg.replies[0], True)
        s3 = store.plans.get("chat_tone", "-100999")
        check("b108_db_reset_default", s3 is not None and s3.get("payload") == "default", True)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Section 5: Affinity flow and relationship tiers
# ---------------------------------------------------------------------------

def test_s5_affinity_flow_and_relationship_tiers() -> None:
    print("--- Section 5: Affinity flow and relationship tiers ---")
    store = Store(":memory:")
    try:
        chat_id = -100999001
        uid = 20001
        store.profiles.touch(chat_id, uid, "群友甲", "user_a")
        p0 = store.profiles.get(chat_id, uid)
        check("b187_initial_affinity_50", p0.get("affinity") == 50, True)

        v1 = store.profiles.bump_affinity(chat_id, uid, 15)
        check("b187_bump_up_65", v1 == 65, f"got {v1}")
        v2 = store.profiles.bump_affinity(chat_id, uid, 100)
        check("b187_clamp_max_100", v2 == 100, f"got {v2}")
        v3 = store.profiles.bump_affinity(chat_id, uid, -200)
        check("b187_clamp_min_0", v3 == 0, f"got {v3}")

        t_new, b_new = P.affinity_tier(50, msg_count=1)
        check("b187_tier_newbie", t_new == "初见群友" and len(b_new) == 10, True)

        t_high, _ = P.affinity_tier(95, msg_count=50)
        check("b187_tier_bestie", t_high == "铁杆死党", True)

        t_low, _ = P.affinity_tier(20, msg_count=10)
        check("b187_tier_cold", t_low == "爱搭不理", True)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Section 6: Cross-group persona federation and privacy
# ---------------------------------------------------------------------------

def test_s6_cross_group_persona_federation() -> None:
    print("--- Section 6: Cross-group persona federation and privacy ---")
    store = Store(":memory:")
    try:
        chat_a = -100999001
        chat_b = -100999002
        uid = 30001

        for _ in range(20):
            store.profiles.touch(chat_a, uid, "老熟人甲", "old_friend")
        store.profiles.set_note(chat_a, uid, "热衷数码装机与摄影", hidden_note="在群A曾提过换工作焦虑")
        store.profiles.bump_affinity(chat_a, uid, 42)

        store.profiles.touch(chat_b, uid, "老熟人甲", "old_friend")
        fed = store.profiles.federated(chat_b, uid)

        check("b189_fed_inherits_note", "[跨群老熟人] 热衷数码装机与摄影" in fed.get("note", ""), True)
        check("b189_fed_inherits_affinity_92", fed.get("affinity") == 92, True)
        check("b189_fed_counts_global_msgs", fed.get("global_msg_count") == 21, True)
        check("b189_fed_never_leaks_hidden_note", fed.get("hidden_note", "") == "", True)

        roster_b = store.profiles.active(chat_b, 5)
        check("b189_roster_b_has_federated_note", "[跨群老熟人]" in roster_b[0].get("note", ""), True)
        check("b189_roster_b_has_federated_affinity", roster_b[0].get("affinity") == 92, True)

        # The /whoami card in group B shows the tier of group B only (50), not of the federated affinity (92):
        # a group card has no data of other groups (2026-11-16).
        from app.handlers.whoami import build_whoami_content
        from app.persona import affinity_tier

        ctx = SimpleNamespace(store=store, settings=SimpleNamespace(owner_ids=frozenset(), tz_offset=8.0))
        card, _kb = build_whoami_content(ctx, chat_b, uid, "老熟人甲")
        high = affinity_tier(92, 21)[0]
        own = store.profiles.get(chat_b, uid) or {}
        low = affinity_tier(int(own.get("affinity", 50)), int(own.get("msg_count") or 0))[0]
        check("b189_group_whoami_card_uses_its_own_tier", high != low and low in card and high not in card, card[:400])
    finally:
        store.close()


def test_s6_whoami_without_message_text() -> None:
    """/whoami from a message with no text attribute shows the card of the sender."""
    print("--- Section 6: /whoami without message text ---")
    from app import handlers
    from app.config import Settings

    store = Store(":memory:")
    try:
        settings = dataclasses.replace(Settings.load(), owner_ids=frozenset({88888888}))
        ctx = SimpleNamespace(store=store, settings=settings, bot_name="小鲸")
        store.profiles.touch(-100999, 12345, "用户", "user")
        msg = MockMessage(user_id=12345, text="")
        del msg.text
        msg.reply_to_message = None
        asyncio.run(handlers.on_whoami(msg, ctx))
        check("b168_whoami_without_text_replies", len(msg.replies) == 1, msg.replies)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Section 7: Affinity & follow-up utterance interjection boosts
# ---------------------------------------------------------------------------

def test_s7_affinity_and_followup_boosts() -> None:
    print("--- Section 7: Affinity and follow-up utterance boosts ---")
    sample_q = "大家觉得这款新出的机械键盘手感怎么样？"
    s_norm = reply_necessity(text=sample_q, affinity=50)
    s_friend = reply_necessity(text=sample_q, affinity=80)
    s_bestie = reply_necessity(text=sample_q, affinity=95)
    s_cold = reply_necessity(text=sample_q, affinity=20)

    check("b193_friend_boost_plus_10", s_friend == s_norm + 10, f"{s_friend} vs {s_norm}")
    check("b193_bestie_boost_plus_15", s_bestie == s_norm + 15, f"{s_bestie} vs {s_norm}")
    check("b193_cold_penalty_minus_15", s_cold == max(0, s_norm - 15), f"{s_cold} vs {s_norm}")
    check("b193_floor_at_zero", reply_necessity(text="嗯", affinity=10) == 0, True)

    # Follow-up utterance recognition & scoring boost
    check("b267_is_followup_then", is_followup_utterance("然后呢？") is True, True)
    check("b267_is_followup_na_houlai", is_followup_utterance("那后来呢") is True, True)
    check("b267_is_followup_haiyou_ma", is_followup_utterance("还有别的吗？") is True, True)
    check("b267_miss_regular", is_followup_utterance("今天去跑步") is False, True)
    check("b267_miss_short", is_followup_utterance("好") is False, True)

    score_plain = reply_necessity(text="今天去吃牛肉面啦啦啦")
    score_followup = reply_necessity(text="那后来怎么样了呢？")
    check("b267_followup_scores_higher", score_followup > score_plain, f"{score_followup} vs {score_plain}")


def test_s8_strip_meta_reasoning_and_thinking_brackets() -> None:
    from app.reply_parse import parse_reply
    print("--- Section 8: Strip Meta-Reasoning & Thinking Chain Brackets (23:54 Leak Defense) ---")
    raw_leak = (
        "cmd 右键属性里就能改配色，调亮一点不费事。\n\n"
        "要么直接上 Windows Terminal，自带好几套亮色方案。\n\n"
        "[23:50 那条长数字，可能是 Kai 发的房间号或群号，跟前面挂广告的语境挨着——那种刷屏卖挂的服务器号，别点。可以顺嘴一提，但别揉进来，专注单点]"
    )
    segs, _ = parse_reply(raw_leak)
    check("s8_leak_chunk_dropped", len(segs) == 2, f"Expected 2 segments, got {len(segs)}: {segs}")
    check("s8_leak_content_not_present", not any("长数字" in s or "房间号" in s for s in segs))

    raw_cn_bracket = "【心理活动：对方似乎在问终端字体问题】终端字体换成 MS Gothic 就行。"
    segs_cn, _ = parse_reply(raw_cn_bracket)
    check("s8_cn_bracket_stripped", len(segs_cn) == 1 and "心理活动" not in segs_cn[0])

    raw_inline = "终端颜色很好改[（叹气：别用老式cmd了）]，换 Windows Terminal 就行。"
    segs_inline, _ = parse_reply(raw_inline)
    check("s8_inline_bracket_stripped", "叹气" not in segs_inline[0] and "Windows Terminal" in segs_inline[0])


def test_s9_english_directive_tokens_and_mood_ids() -> None:
    print("--- Section 9: English directive tokens, legacy aliases and mood ids ---")
    from app.reply_parse import emotion_words, normalize_emotion, parse_reply

    for raw, label in (("ok [[sticker:happy]]", "en"), ("ok [[表情:开心]]", "zh legacy"), ("ok [[sticker:開心]]", "zh-TW"), ("ok [[sticker:嬉しい]]", "ja")):
        segs, mood = parse_reply(raw)
        check(f"s9_sticker_{label}_maps_to_happy", mood == "happy" and segs == ["ok"], (segs, mood))
    check("s9_unknown_mood_passes_through", parse_reply("hi [[sticker:sleepy cat]]")[1] == "sleepy cat")
    check("s9_normalize_id_case", normalize_emotion("Angry") == "angry")
    check("s9_emotion_words_include_zh", "开心" in emotion_words("happy") and "happy" in emotion_words("开心"))
    for raw in ("好 [[react:👍|big]]", "好 [[回应:👍|大]]"):
        segs, _ = parse_reply(raw)
        check(f"s9_react_stripped:{raw[-12:]}", segs == ["好"], segs)
    zh_prompt = (Path(ROOT) / "prompts" / "zh" / "core_persona.txt").read_text(encoding="utf-8")
    en_prompt = (Path(ROOT) / "prompts" / "en" / "core_persona.txt").read_text(encoding="utf-8")
    for name, text in (("zh", zh_prompt), ("en", en_prompt)):
        check(f"s9_{name}_prompt_teaches_english_tokens", "[[sticker:" in text and "[[react:" in text)
        check(f"s9_{name}_prompt_has_no_legacy_tokens", not any(tok in text for tok in ("[[表情", "[[回应", "[[回复")))


def test_g28_honest_identity() -> None:
    """Every persona admits to being an AI when sincerely asked; none tells it to deny."""
    from app.persona_text import _BUILTIN_PROMPTS, load_prompt_template

    markers = {"zh": "坦白承认", "zh-tw": "坦白承認", "en": "say so honestly", "ja": "正直に認め"}
    denials = ("禁止承认自己是程序", "禁止承認自己是程式", "Never admit to being a bot", "認めない")
    for loc, marker in markers.items():
        check(f"g28_core_persona_honest_{loc}", marker in load_prompt_template("core_persona", loc), True)
        for tone in ("mild", "normal", "savage"):
            text = load_prompt_template(f"traits_{tone}", loc)
            check(f"g28_traits_{tone}_no_denial_{loc}", not any(d in text for d in denials), True)
    builtins = "".join(_BUILTIN_PROMPTS.values())
    check("g28_builtin_core_persona_honest", markers["zh"] in _BUILTIN_PROMPTS["core_persona"], True)
    check("g28_builtins_no_denial", not any(d in builtins for d in denials), True)


def test_g28_felt_moves_affinity() -> None:
    """A hidden [[felt:...]] tag moves the author's affinity, both ways."""
    from types import SimpleNamespace

    from app.feelings import FELT_AFFINITY, feel_reply
    from app.reply_parse import parse_felt, parse_reply, stream_text
    from app.persona_text import _BUILTIN_PROMPTS, load_prompt_template

    def eq(name: str, got: object, want: object) -> None:
        check(name, got == want, f"got {got!r}, want {want!r}")

    eq("g28_parse_felt_hurt", parse_felt("走开 [[felt:hurt]]"), "hurt")
    eq("g28_parse_felt_case_and_colon", parse_felt("哼 [[ Felt：Rude ]]"), "rude")
    eq("g28_parse_felt_unknown_ignored", parse_felt("[[felt:furious]]"), None)
    eq("g28_parse_felt_absent", parse_felt("普通回复"), None)

    segments, _ = parse_reply("你才有病 [[felt:rude]]")
    eq("g28_parse_reply_strips_felt", segments, ["你才有病"])
    eq("g28_stream_strips_closed_felt", stream_text("你才有病 [[felt:hurt]]|||"), "你才有病")
    felt = "你才有病 [[felt:hurt]]|||走开"
    eq("g28_stream_holds_dangling_felt", [s for n in range(len(felt)) if "[" in (s := stream_text(felt[:n + 1]))], [])

    for loc in ("zh", "zh-tw", "en", "ja"):
        eq(f"g28_core_persona_teaches_felt_{loc}", "[[felt:hurt]]" in load_prompt_template("core_persona", loc), True)
    eq("g28_builtin_teaches_felt", "[[felt:hurt]]" in _BUILTIN_PROMPTS["core_persona"], True)

    store = Store(":memory:")
    try:
        chat_id, uid, other = -100999028, 28001, 28002
        store.profiles.touch(chat_id, uid, "A", "a")
        store.profiles.touch(chat_id, other, "B", "b")

        def msg(user_id: int, *, sender_chat=None):
            return SimpleNamespace(
                chat=SimpleNamespace(id=chat_id),
                from_user=SimpleNamespace(id=user_id),
                sender_chat=sender_chat,
            )

        v = feel_reply(store, msg(uid), "滚 [[felt:hurt]]", direct=True, batched=False)
        eq("g28_hurt_lowers_affinity", v, 50 + FELT_AFFINITY["hurt"])
        v = feel_reply(store, msg(uid), "嘿嘿 [[felt:warm]]", direct=True, batched=False)
        eq("g28_warm_raises_affinity", v, 50 + FELT_AFFINITY["hurt"] + FELT_AFFINITY["warm"])
        eq("g28_warm_heals_less_than_hurt", FELT_AFFINITY["warm"] < -FELT_AFFINITY["hurt"], True)
        eq("g28_tease_moves_nothing", feel_reply(store, msg(uid), "[[felt:tease]]", direct=True, batched=False), None)
        eq("g28_no_tag_moves_nothing", feel_reply(store, msg(other), "好的", direct=True, batched=False), None)
        eq("g28_batch_ignored", feel_reply(store, msg(other), "[[felt:rude]]", direct=True, batched=True), None)
        eq("g28_not_direct_ignored", feel_reply(store, msg(other), "[[felt:rude]]", direct=False, batched=False), None)
        anon = msg(other, sender_chat=SimpleNamespace(id=chat_id))
        eq("g28_anonymous_ignored", feel_reply(store, anon, "[[felt:rude]]", direct=True, batched=False), None)
        eq("g28_other_member_untouched", store.profiles.get(chat_id, other).get("affinity"), 50)

        store.forgetme.set(other, True)
        eq("g28_opted_out_ignored", feel_reply(store, msg(other), "[[felt:hurt]]", direct=True, batched=False), None)
        eq("g28_opted_out_affinity_unchanged", store.profiles.get(chat_id, other).get("affinity"), 50)
    finally:
        store.close()


def test_s474_quiet_tag() -> None:
    """`[[quiet:N]]` is her choice to not answer a member for N minutes. Only a whole number from 10 to 240
    counts (model output is untrusted, AGENTS.md rule 4). The tag is never shown, also while it streams. The system
    prompt tells her that she can do it. (Synthetic text.)"""
    print("\n--- Section 474: the quiet tag ---")
    from app.reply_parse import parse_quiet, parse_reply, quiet_minutes, stream_text

    def eq(name: str, got: object, want: object) -> None:
        check(name, got == want, f"got {got!r}, want {want!r}")

    eq("s474_parse_quiet", quiet_minutes(parse_quiet("随你 [[quiet:30]]")), 30)
    eq("s474_parse_quiet_spaces_colon", quiet_minutes(parse_quiet("[[ Quiet：240 ]]")), 240)
    eq("s474_parse_quiet_low_edge", quiet_minutes("10"), 10)
    for bad in ("9", "241", "1e999", "-30", "30.5", "null", "", "inf", "３０", "00000030"):
        eq(f"s474_quiet_bad_{bad or 'empty'}", quiet_minutes(bad), None)
    eq("s474_parse_quiet_absent", parse_quiet("普通回复"), None)
    segments, _ = parse_reply("随你 [[quiet:30]]")
    eq("s474_parse_reply_strips_quiet", segments, ["随你"])
    eq("s474_stream_strips_closed_quiet", stream_text("随你 [[quiet:30]]|||"), "随你")
    quiet = "随你 [[quiet:30]]|||哼"
    eq("s474_stream_holds_dangling_quiet", [s for n in range(len(quiet)) if "[" in (s := stream_text(quiet[:n + 1]))], [])
    prompt = _build_test_prompt()
    eq("s474_prompt_tells_quiet", "[[quiet:MINUTES]] (10 to 240)" in prompt, True)

    # Only a direct message of one member that is not anonymous has a member to be quiet toward.
    from types import SimpleNamespace

    from app.feelings import quiet_choice, quiet_left, start_quiet

    def msg(user_id: int, *, sender_chat=None):
        return SimpleNamespace(chat=SimpleNamespace(id=-100474), from_user=SimpleNamespace(id=user_id),
                               sender_chat=sender_chat)

    def run(message, **kw):
        args = {"direct": True, "batched": False, "owner_ids": frozenset({111}), **kw}
        return quiet_choice(message, "哼 [[felt:hurt]] [[quiet:30]]", **args)

    eq("s474_choose_quiet_direct", run(msg(222)), (222, 30, "hurt"))
    eq("s474_choose_quiet_not_direct", run(msg(222), direct=False), None)
    eq("s474_choose_quiet_batched", run(msg(222), batched=True), None)
    eq("s474_choose_quiet_anonymous", run(msg(222, sender_chat=SimpleNamespace(id=-100474))), None)
    eq("s474_choose_quiet_owner", run(msg(111)), None)

    state = SimpleNamespace(quiet_until={333: 900.0})
    eq("s474_start_quiet_until", start_quiet(state, -100474, 222, 30, "hurt", now=1000.0), 2800.0)
    eq("s474_start_quiet_prunes_ended", state.quiet_until, {222: 2800.0})
    eq("s474_quiet_left", quiet_left(state, -100474, 222, now=1000.0), 1800.0)
    # A message with no member ID (0) is never held back, also with an entry for 0.
    eq("s474_quiet_left_no_user", quiet_left(SimpleNamespace(quiet_until={0: 9e9}), -100474, 0, now=1000.0), 0.0)


def test_g28_self_respect() -> None:
    """Every persona answers mistreatment in grades and drops "never hold a grudge"."""
    from app.persona_text import _BUILTIN_PROMPTS, load_prompt_template

    headings = {"zh": "【被怎么对待】", "zh-tw": "【被怎麼對待】", "en": "[How You Take Things]", "ja": "【扱われ方への反応】"}
    cooler = {"zh": "不刻薄", "zh-tw": "不刻薄", "en": "never crueler", "ja": "意地悪にはならない"}
    for loc, heading in headings.items():
        core = load_prompt_template("core_persona", loc)
        check(f"g28_self_respect_section_{loc}", heading in core, True)
        check(f"g28_cooler_never_crueler_{loc}", cooler[loc] in core, True)
        for tone in ("mild", "normal", "savage"):
            text = load_prompt_template(f"traits_{tone}", loc)
            check(f"g28_no_never_grudge_{tone}_{loc}", "不记仇" not in text and "不記仇" not in text, True)
    check("g28_builtin_self_respect", headings["zh"] in _BUILTIN_PROMPTS["core_persona"], True)
    check("g28_builtin_no_never_grudge", not any("不记仇" in v for v in _BUILTIN_PROMPTS.values()), True)


def test_g28_mood_tint() -> None:
    """Decaying in-memory mood tint across recent replies."""
    from app.db import Store
    from app.feelings import feel_reply, get_mood_tint_prompt
    from app.handlers.core import ChatState
    from app.handlers.topic import reset_topic
    from app.handlers.memory import on_forgetme, on_forgetme_callback
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import asyncio
    import time

    store = Store(":memory:")
    try:
        chat_id = -100999
        uid = 12345
        other = 67890

        def make_msg(user_id: int, name: str = "Alice"):
            user = SimpleNamespace(id=user_id, first_name=name, last_name=None, username=name.lower())
            chat = SimpleNamespace(id=chat_id, type="group", title="TestGroup")
            m = SimpleNamespace(chat=chat, from_user=user)
            m.reply = AsyncMock()
            return m

        # 1. Strong feeling sets last_felt; tease does not
        st_hurt = ChatState()
        feel_reply(store, make_msg(uid, "Alice"), "走开 [[felt:hurt]]", direct=True, batched=False, state=st_hurt)
        check("g28_tint_hurt_sets_last_felt", st_hurt.last_felt is not None and st_hurt.last_felt[0] == "hurt")
        felt, ts, uid_stored, name_stored = st_hurt.last_felt
        check("g28_tint_records_uid_and_name", uid_stored == uid and name_stored == "Alice")

        st_rude = ChatState()
        feel_reply(store, make_msg(uid, "Alice"), "切 [[felt:rude]]", direct=True, batched=False, state=st_rude)
        check("g28_tint_rude_sets_last_felt", st_rude.last_felt is not None and st_rude.last_felt[0] == "rude")

        st_warm = ChatState()
        feel_reply(store, make_msg(uid, "Alice"), "谢谢你 [[felt:warm]]", direct=True, batched=False, state=st_warm)
        check("g28_tint_warm_sets_last_felt", st_warm.last_felt is not None and st_warm.last_felt[0] == "warm")

        st_tease = ChatState()
        feel_reply(store, make_msg(uid, "Alice"), "笨蛋 [[felt:tease]]", direct=True, batched=False, state=st_tease)
        check("g28_tint_tease_does_not_set_last_felt", st_tease.last_felt is None)

        # 2. Tint line appears within 30 minutes and is gone after (pass now=)
        st_decay = ChatState()
        st_decay.last_felt = ("hurt", ts, uid, "Alice")
        tint_within_30m = get_mood_tint_prompt(st_decay, now=ts + 120.0, locale="zh")
        check("g28_tint_within_30m_present", bool(tint_within_30m) and "不太舒服" in tint_within_30m and "Alice" in tint_within_30m)

        tint_after_30m = get_mood_tint_prompt(st_decay, now=ts + 1801.0, locale="zh")
        check("g28_tint_after_30m_cleared", tint_after_30m == "" and st_decay.last_felt is None)

        # 3. Opted-out members never set last_felt; existing last_felt is cleared on check
        store.forgetme.set(other, True)
        st_optout = ChatState()
        feel_reply(store, make_msg(other, "Bob"), "走开 [[felt:hurt]]", direct=True, batched=False, state=st_optout)
        check("g28_tint_opted_out_member_never_sets_last_felt", st_optout.last_felt is None)

        st_optout_clear = ChatState()
        st_optout_clear.last_felt = ("hurt", ts, other, "Bob")
        tint_optout_check = get_mood_tint_prompt(st_optout_clear, store=store, now=ts + 60.0, locale="zh")
        check("g28_tint_optout_clears_existing_last_felt", tint_optout_check == "" and st_optout_clear.last_felt is None)

        # 4. Muted names suppress the tint line
        st_muted = ChatState()
        st_muted.last_felt = ("hurt", ts, uid, "Alice")
        tint_muted = get_mood_tint_prompt(st_muted, now=ts + 60.0, locale="zh", muted_names=["Alice"])
        check("g28_tint_muted_name_suppressed", tint_muted == "")

        # 5. /forgetme clears last_felt
        st_forgetme = ChatState()
        st_forgetme.last_felt = ("hurt", ts, uid, "Alice")
        ctx_mock = SimpleNamespace(
            store=store,
            state=lambda cid: st_forgetme,
        )
        msg_forget = make_msg(uid, "Alice")
        msg_forget.edit_text = AsyncMock()
        asyncio.run(on_forgetme(msg_forget, ctx_mock))
        # /forgetme only asks; the tint clears when the member confirms.
        check("g28_tint_kept_until_confirmed", st_forgetme.last_felt is not None)
        confirm = SimpleNamespace(
            data=f"fgm:yes:{uid}:{int(time.time())}",
            from_user=SimpleNamespace(id=uid),
            message=msg_forget,
            answer=AsyncMock(),
        )
        asyncio.run(on_forgetme_callback(confirm, ctx_mock))
        check("g28_tint_forgetme_clears_last_felt", st_forgetme.last_felt is None)

        # 6. _reset_topic clears last_felt
        st_reset = ChatState()
        st_reset.last_felt = ("hurt", ts, uid, "Alice")
        ctx_reset = SimpleNamespace(
            store=store,
            state=lambda cid: st_reset,
        )
        reset_topic(ctx_reset, chat_id)
        check("g28_tint_reset_topic_clears_last_felt", st_reset.last_felt is None)

    finally:
        store.close()


def test_g28_feelings_panel() -> None:
    """The owner can see how messages moved her feelings and undo one member."""
    import asyncio
    from types import SimpleNamespace

    from app.feelings import FELT_AFFINITY, feel_reply
    from app.handlers.panel import build_panel_content, on_panel_callback

    def eq(name: str, got: object, want: object) -> None:
        check(name, got == want, f"got {got!r}, want {want!r}")

    store = Store(":memory:")
    try:
        chat_id, rude, kind, quiet = -100999128, 28101, 28102, 28103
        store.profiles.touch(chat_id, rude, "Rudy", "rudy")
        store.profiles.touch(chat_id, kind, "Kindy", "kindy")
        store.profiles.touch(chat_id, quiet, "Quiet", "quiet")

        def msg(user_id: int):
            return SimpleNamespace(
                chat=SimpleNamespace(id=chat_id), from_user=SimpleNamespace(id=user_id), sender_chat=None
            )

        feel_reply(store, msg(rude), "哼 [[felt:rude]]", direct=True, batched=False)
        feel_reply(store, msg(kind), "嘿 [[felt:warm]]", direct=True, batched=False)
        feel_reply(store, msg(quiet), "哈 [[felt:tease]]", direct=True, batched=False)
        events = store.profiles.recent_felt(chat_id)
        eq("i0_log_newest_first", [e["user_id"] for e in events], [kind, rude])
        eq("i0_log_keeps_delta", events[1]["delta"], FELT_AFFINITY["rude"])
        eq("i0_cool_members", [m["user_id"] for m in store.profiles.cool_members(chat_id)], [rude])

        for _ in range(store.profiles.FELT_LOG_KEEP + 5):
            store.profiles.record_felt(chat_id, kind, "warm", 2, 60)
        eq("i0_log_is_capped", len(store.profiles.recent_felt(chat_id, limit=100)), store.profiles.FELT_LOG_KEEP)
        store.plans.put("felt_log", str(chat_id), status="active", payload="not json")
        eq("i0_log_unreadable_is_empty", store.profiles.recent_felt(chat_id), [])
        feel_reply(store, msg(rude), "哼 [[felt:rude]]", direct=True, batched=False)

        import dataclasses

        from app.config import Settings

        settings = dataclasses.replace(Settings.load(), owner_ids=frozenset({1}), proactive_enabled=False)
        ctx = SimpleNamespace(store=store, settings=settings, bot_name="Nami")
        text, kb = build_panel_content(ctx, chat_id, "G", page="feelings")
        check("i0_page_shows_cool_member", "Rudy" in text, text)
        buttons = [b.callback_data for row in kb.inline_keyboard for b in row]
        check("i0_page_has_reset_button", f"pnl:felt_reset:{chat_id}:{rude}" in buttons, str(buttons))
        status_text, status_kb = build_panel_content(ctx, chat_id, "G", page="status")
        status_buttons = [b.callback_data for row in status_kb.inline_keyboard for b in row]
        check("i0_status_links_feelings", f"pnl:page:{chat_id}:feelings" in status_buttons, str(status_buttons))

        answers: list[str] = []

        async def answer(text: str = "", **_kw) -> None:
            answers.append(text)

        def query(user_id: int):
            return SimpleNamespace(
                data=f"pnl:felt_reset:{chat_id}:{rude}",
                from_user=SimpleNamespace(id=user_id, language_code="en"),
                message=None,
                answer=answer,
            )

        asyncio.run(on_panel_callback(query(rude), ctx))
        check("i0_non_owner_cannot_reset", store.profiles.get(chat_id, rude)["affinity"] < 50)
        asyncio.run(on_panel_callback(query(1), ctx))
        eq("i0_owner_reset_to_neutral", store.profiles.get(chat_id, rude)["affinity"], 50)
        eq("i0_reset_clears_cool_list", store.profiles.cool_members(chat_id), [])

        # The reset must survive federation: a cooler
        # affinity in another chat must not replace the owner's neutral.
        other_chat = chat_id - 1
        store.profiles.touch(other_chat, rude, "Rudy", "rudy")
        store.profiles.bump_affinity(other_chat, rude, -12)
        eq("i0_reset_survives_federation", store.profiles.federated(chat_id, rude)["affinity"], 50)
        store.profiles.touch(chat_id, 28104, "Newbie", None)
        store.profiles.touch(other_chat, 28104, "Newbie", None)
        store.profiles.bump_affinity(other_chat, 28104, -12)
        eq("i0_unreset_still_federates", store.profiles.federated(chat_id, 28104)["affinity"], 38)
        # The list ranks by the affinity the prompt sees, so an inherited
        # coldness can be reset too, and the reset holds.
        eq("i0_cool_list_includes_federated", [m["user_id"] for m in store.profiles.cool_members(chat_id)], [28104])
        store.profiles.reset_affinity(chat_id, 28104)
        eq("i0_federated_reset_clears_list", store.profiles.cool_members(chat_id), [])
        eq("i0_federated_reset_reaches_prompt", store.profiles.federated(chat_id, 28104)["affinity"], 50)
        # Tie between chats (62 vs 38): the list must pick what the prompt
        # picks (most active chat first).
        tie = 28105
        store.profiles.touch(chat_id, tie, "Tie", None)
        store.profiles.touch(-300, tie, "Tie", None)
        store.profiles.bump_affinity(-300, tie, 12)
        for _ in range(5):
            store.profiles.touch(-200, tie, "Tie", None)
        store.profiles.bump_affinity(-200, tie, -12)
        prompt_aff = store.profiles.federated(chat_id, tie)["affinity"]
        listed = {m["user_id"]: m["affinity"] for m in store.profiles.cool_members(chat_id)}
        eq("i0_tie_matches_prompt", listed.get(tie, 50), prompt_aff)
        store.profiles.reset_affinity(chat_id, tie)

        # Opted-out members must not use up the limit.
        hidden = [28201, 28202]
        for uid in hidden:
            store.profiles.touch(chat_id, uid, f"Hidden{uid}", None)
            store.profiles.bump_affinity(chat_id, uid, -30)
            store.forgetme.set(uid, True)
        store.profiles.bump_affinity(chat_id, rude, -5)
        eq("i0_optout_does_not_fill_limit", [m["user_id"] for m in store.profiles.cool_members(chat_id, limit=2)], [rude])
        store.profiles.reset_affinity(chat_id, rude)

        store.forgetme.set(kind, True)
        text, _ = build_panel_content(ctx, chat_id, "G", page="feelings")
        check("i0_opted_out_hidden", "Kindy" not in text, text)
    finally:
        store.close()


def test_bubbles_and_trailing_bracket() -> None:
    print("\n--- Section: Bubbles and a trailing open bracket ---")
    import os
    from unittest.mock import patch

    from app.config import Settings
    from app.reply_parse import parse_reply

    raw = "诶…|||这个十六进制|||主人你还真是（|||……这边收到了w"
    segments, _ = parse_reply(raw, max_segments=5, max_sentences=2)
    got = len(segments)
    check("bubbles_all_four_kept", got == 4, f"got {got!r}")
    got = segments[2]
    check("bubble_keeps_lone_open_bracket", got == "主人你还真是（", f"got {got!r}")
    truncated, _ = parse_reply("这句话写到一半（后面被截", max_segments=5, max_sentences=2)
    got = truncated
    check("bubble_cuts_truncated_bracket_text", got == ["这句话写到一半"], f"got {got!r}")

    with patch.dict(os.environ, {"INTERJECT_PACE": "0.6", "REPLY_SEGMENTS_MAX": "5"}):
        settings = Settings.load()
    got = settings.reply_segments_max
    check("pace_does_not_cut_reply_bubbles", got == 5, f"got {got!r}")
    got = settings.reply_segments_hard_max >= 6
    check("hard_cap_fits_five_bubbles_and_a_sticker", got == True, f"got {got!r}")


def test_parse_clause_and_unit_boundaries() -> None:
    from itertools import product
    from time import process_time

    from app.reply_parse import parse_reply, stream_text

    for number, separator, unit, end, phrase in product(
        ("12", "七八个", "二十多"), ("，", ",", "、"), ("GB", "Hz", "帧"), ("。", "，"),
        ("作为一个AI无法处理", "请注意，希望对你有帮助"),
    ):
        raw = f"还有{number}{separator}{unit}，{phrase}{end}剩余2，W"
        measure = f" {number}" if number.isascii() else number
        if number.isascii() != unit.isascii():
            measure += " "
        want = [f"还有{measure}{unit}，剩余 2W"]
        got = parse_reply(raw, sticker_enabled=False)[0]
        name = f"unit_{number}_{separator}_{unit}_{end}_{phrase}"
        check(name, got == want, f"{raw!r}: {got!r} != {want!r}")
        check(f"stream_{name}", stream_text(raw + "|||") == want[0], raw)

    for raw in ("https://example.org/1,A。", "两题的答案分别是 1、A。"):
        check(f"keep_separator_{raw}", parse_reply(raw, sticker_enabled=False)[0] == [raw])
        check(f"stream_keep_separator_{raw}", stream_text(raw + "|||") == raw)

    raw = "第" + "2" * 16_000 + "页"
    start = process_time()
    segments, _ = parse_reply(raw, sticker_enabled=False)
    streamed = stream_text(raw + "|||")
    elapsed = process_time() - start
    check("long_numeral_final", segments == ["第 " + "2" * 198 + "…"], segments)
    check("long_numeral_stream", [streamed] == segments, streamed)
    check("long_numeral_cpu_budget", elapsed < 1.0, f"{elapsed:.3f} CPU seconds")


def test_parse_keeps_the_tilde() -> None:
    """2026-11-11: `~` is a common mark of hers and stays. Only `~~x~~` (struck text) loses its marks."""
    print("\n--- The parse keeps the tilde ---")
    from app.reply_parse import parse_reply

    cases = {
        "好呀~": ["好呀~"],
        "好呀~ ><": ["好呀~ ><"],
        "嗯~~~": ["嗯~~~"],
        "走吧~！": ["走吧~！"],
        "哼～": ["哼～"],
        "大概 ~30 个": ["大概 ~30 个"],
        "好呀~|||那就这样~": ["好呀~", "那就这样~"],
        "等等~\n我来了~": ["等等~", "我来了~"],
        "~~删掉~~ 留下": ["删掉 留下"],
    }
    for raw, want in cases.items():
        got = parse_reply(raw, sticker_enabled=False)[0]
        check(f"parse_keeps_the_tilde_{raw!r}", got == want, f"got {got!r}")


def test_parse_keeps_a_face_in_brackets() -> None:
    """2026-11-11: she can use a face in brackets. A stage direction in brackets is still removed."""
    print("\n--- The parse keeps a face in brackets ---")
    from app.reply_parse import parse_reply

    cases = {
        "(｡>﹏<｡) 呜呜": ["(｡>﹏<｡) 呜呜"],
        "嗯，那就这样 (≧▽≦)": ["嗯，那就这样 (≧▽≦)"],
        "o(>_<)o 啊啊": ["o(>_<)o 啊啊"],
        "好的 (^_^) 那走吧": ["好的 (^_^) 那走吧"],
        "(T_T)": ["(T_T)"],
        "(｡>﹏<｡)|||呜呜": ["(｡>﹏<｡)", "呜呜"],
        "(´･ω･`) 好困": ["(´･ω･`) 好困"],
        "(╯°□°)╯︵ ┻━┻": ["(╯°□°)╯︵ ┻━┻"],
        # Not faces: a word in brackets is a stage direction, as before.
        "(thinking) 好": ["好"],
        "（翻了个大大的白眼）好": ["好"],
        "(hello)": [],
        "这是`代码`的写法": ["这是代码的写法"],
        "看 (https://a.com/x)": ["看 (https://a.com/x)"],
    }
    for raw, want in cases.items():
        got = parse_reply(raw, sticker_enabled=False)[0]
        check(f"parse_keeps_a_face_{raw!r}", got == want, f"got {got!r}")


def test_parse_keeps_the_sign_greater_than() -> None:
    """2026-11-11: the model wrote `一上来就 >< 犯规`, and the bubble went out as `一上来就 < 犯规`.
    The Markdown cleaner removed each `>`. Only a quote mark at the start of a line is Markdown."""
    print("\n--- Section: the sign > in her words stays ---")
    from app.reply_parse import parse_reply

    for name, words in (
        ("emoticon", "怎么啦？一上来就 >< 犯规"),
        ("emoticon_underscore", "好吧 >_< 我认输"),
        ("emoticon_alone", ">_<"),
        ("emoticon_w", ">w< 嘿嘿"),
        ("comparison", "a > b 才对"),
        ("arrow", "用 -> 表示"),
        ("fat_arrow", "写成 x => x + 1"),
        ("heart", "x <3 y"),
        ("snake_case", "变量叫 user_name"),
    ):
        got = parse_reply(words, sticker_enabled=False)[0]
        check(f"parse_keeps_{name}", got == [words], f"got {got!r}")
    # What the rule is for: the Markdown marks that Telegram would show as they are.
    quoted = parse_reply("> 你说的那句话\n我不同意", sticker_enabled=False)[0]
    check("parse_removes_a_markdown_quote_mark", quoted == ["你说的那句话", "我不同意"], f"got {quoted!r}")
    nested = parse_reply(">> 套了两层的引用", sticker_enabled=False)[0]
    check("parse_removes_a_nested_quote_mark", nested == ["套了两层的引用"], f"got {nested!r}")
    marks = parse_reply("这个**很重要** _真的_ `代码`", sticker_enabled=False)[0]
    check("parse_removes_markdown_emphasis", marks == ["这个很重要 真的 代码"], f"got {marks!r}")


def _letters(texts) -> str:
    """The text with no separators and no spaces, to compare the words in order."""
    import re

    return re.sub(r"[\s|，]", "", "".join(texts))


def test_parse_merges_and_keeps_the_end() -> None:
    """2026-11-11: an answer of 6 bubbles with a limit of 5 lost the 6th bubble, and that was the answer.
    Now neighbouring short bubbles merge; the last bubble stays."""
    print("\n--- Section: the bubble limit merges and keeps the end ---")
    from app.reply_parse import parse_reply, parse_reply_bubbles

    six = "……\n你……又这样。\n怎么把这么多口味放在一起选啊。|||刚才我数了三遍|||每一种都很好吃|||先点抹茶。"
    changes: list[str] = []
    got = parse_reply(six, max_segments=5, sticker_enabled=False, changes=changes)[0]
    check("limit_six_bubbles_gives_five", len(got) == 5, f"got {got!r}")
    check("limit_keeps_the_conclusion_last", got[-1:] == ["先点抹茶。"], f"got {got!r}")
    check("limit_keeps_every_character_in_order", _letters(got) == _letters(six.split("\n")), f"got {got!r}")
    check("limit_merges_the_shortest_first", got[0] == "……你……又这样。", f"got {got!r}")
    check("limit_tells_the_merge", changes == ["merged:1"], f"changes {changes!r}")

    nine = "|||".join(["嗯", "啊", "哦", "好", "行", "对", "是", "呀", "最后我的回答是可以"])
    changes = []
    got = parse_reply(nine, max_segments=5, sticker_enabled=False, changes=changes)[0]
    check("limit_nine_short_bubbles_give_five", len(got) == 5 and got[-1] == "最后我的回答是可以", f"got {got!r}")
    check("limit_nine_keeps_every_character", _letters(got) == _letters([nine]), f"got {got!r}")
    check("limit_nine_tells_four_merges", changes == ["merged:4"], f"changes {changes!r}")

    latin = "hmm.|||well|||the answer is yes"
    got = parse_reply(latin, max_segments=2, sticker_enabled=False)[0]
    check("limit_merge_puts_a_space_between_latin_words", got == ["hmm. well", "the answer is yes"], f"got {got!r}")

    # Each bubble is 147 to 152 characters: no two fit in 200, so bubbles are left out: the shortest
    # in the middle first (the 6th), then the first of the ones of the same size (the 2nd). Never the last.
    long_bubbles = ["甲" * 150 + n for n in "一二三四五"] + ["乙" * 140 + "所以结论是这样", "丙" * 150 + "结论"]
    changes = []
    got = parse_reply("|||".join(long_bubbles), max_segments=5, sticker_enabled=False, changes=changes)[0]
    check("limit_long_bubbles_keep_five", len(got) == 5, f"got {[len(x) for x in got]}")
    check("limit_long_bubbles_keep_the_last", got[-1:] == long_bubbles[-1:], f"got {[x[-4:] for x in got]}")
    check("limit_long_bubbles_keep_the_first", got[:1] == long_bubbles[:1], f"got {[x[-4:] for x in got]}")
    check("limit_long_bubbles_tell_the_bubbles_left_out", changes == ["left_out:2"], f"changes {changes!r}")

    under = "第一句|||第二句|||第三句"
    changes = []
    got = parse_reply(under, max_segments=5, sticker_enabled=False, changes=changes)[0]
    check("limit_under_the_limit_is_unchanged", got == ["第一句", "第二句", "第三句"] and changes == [], f"{got!r} {changes!r}")

    # The quote IDs and the reply prefixes come from the same parse: one for each bubble.
    def aligned(name, raw, limit, want_ids):
        bubbles = parse_reply(raw, max_segments=limit, sticker_enabled=False)[0]
        parsed = parse_reply_bubbles(raw, max_segments=limit)[0]
        ids = [b.quote_id for b in parsed]
        prefixes = [b.prefix for b in parsed]
        check(f"quote_ids_{name}", ids == want_ids and len(ids) == len(bubbles) == len(prefixes),
              f"bubbles {bubbles!r} ids {ids!r} prefixes {len(prefixes)}")

    aligned("six_merged", "……\n你……又这样。[[reply:#11]]\n怎么把这么多口味放在一起选啊。|||刚才我数了三遍|||每一种都很好吃|||先点抹茶。[[reply:#66]]",
            5, [11, 0, 0, 0, 66])
    aligned("nine_merged", "|||".join(["嗯", "啊[[reply:#12]]", "哦", "好", "行", "对", "是", "呀", "最后我的回答是可以[[reply:#99]]"]),
            5, [12, 0, 0, 0, 99])
    aligned("long_left_out", "|||".join(f"{text}[[reply:#{i + 1}]]" for i, text in enumerate(long_bubbles)), 5, [1, 3, 4, 5, 7])
    aligned("under_the_limit", "[[reply:#5]] 第一句|||第二句[[reply:#6]]|||第三句", 5, [5, 6, 0])
    aligned("code_language_line", "python\n第一个说法[[reply:#11]]|||第二个说法[[reply:#22]]|||第三个说法[[reply:#33]]", 5, [11, 22, 33])
    aligned("repeated_bubble", "我觉得可以|||我觉得可以|||第一个说法[[reply:#11]]|||第二个说法[[reply:#22]]", 5, [0, 11, 22])
    aligned("tag_at_line_start", "[[回复:9001]] 第一段\n[[回复:9002]] 第二段", 5, [9001, 9002])
    aligned("think_block", "<think>先想一下\n再想一下</think>第一个说法[[reply:#11]]|||第二个说法[[reply:#22]]", 5, [11, 22])
    aligned("wake_tag", "[[wake 3h]]\n第一个说法[[reply:#11]]|||第二个说法[[reply:#22]]", 5, [11, 22])
    aligned("code_fence_inside", "看这个```python\nprint(1)\n```就这样[[reply:#11]]|||第二个说法[[reply:#22]]", 5, [0, 0, 11, 22])
    aligned("tag_on_its_own_line", "[[reply:#7]]\n好呀|||另外一件事", 5, [7, 0])


def test_parse_review_of_pr_388() -> None:
    """Emoticons, a `>` that is a comparison, the bubble of a quote tag, and the
    choice of the bubbles to merge or to leave out. (Synthetic text and IDs.)"""
    print("\n--- Section: the cases ---")
    from app.reply_parse import parse_reply, parse_reply_bubbles

    def ids(raw, limit=5):
        return (parse_reply(raw, max_segments=limit, sticker_enabled=False)[0],
                [b.quote_id for b in parse_reply_bubbles(raw, max_segments=limit)[0]])

    # 1. A tag at the start of a line, after a removed directive or an indent, is on that line's bubble.
    for name, raw, want in (
        ("after_a_sticker_tag", "[[表情:开心]][[回复:5]] 甲甲\n乙乙", [5, 0]),
        ("after_a_felt_tag", "[[felt:warm]] [[回复:5]] 甲甲\n乙乙", [5, 0]),
        ("after_a_react_tag", "[[react:👍]][[回复:5]] 甲甲\n乙乙", [5, 0]),
        ("after_an_indent", "甲甲\n\n [[回复:5]] 乙乙\n丙丙", [0, 5, 0]),
        # 7. A tag on the last line, with no words after it, quotes nothing, as before 2026-11-12.
        ("on_the_last_line_alone", "甲甲\n乙乙\n[[回复:7]]", [0, 0]),
    ):
        bubbles, got = ids(raw)
        check(f"review_tag_{name}", got == want and len(got) == len(bubbles), f"bubbles {bubbles!r} ids {got!r}")

    # 2. Two emoticons in one bubble keep their `_`; `_word_` still loses its marks.
    for words in ("^_^ 好呀 ^_^", "=_= 无语 =_=", "-_- 行吧 ._."):
        got = parse_reply(words, sticker_enabled=False)[0]
        check(f"review_two_emoticons_kept_{words[:3]}", got == [words], f"got {got!r}")
    got = parse_reply("_斜体_ 的字", sticker_enabled=False)[0]
    check("review_italic_marks_removed", got == ["斜体 的字"], f"got {got!r}")

    # 3. An emoticon alone, or at the start or the end of a bubble, goes out whole.
    for face in ("-_-", ">_<", "^_^", "T_T", "._."):
        alone = parse_reply(face, sticker_enabled=False)[0]
        inside = [parse_reply(text, sticker_enabled=False)[0] for text in (f"行吧 {face}", f"{face} 行吧", f"好 {face} 呜")]
        check(f"review_emoticon_alone_{face}", alone == [face], f"got {alone!r}")
        check(f"review_emoticon_in_a_sentence_{face}", inside == [[f"行吧 {face}"], [f"{face} 行吧"], [f"好 {face} 呜"]], f"got {inside!r}")

    # 4. A merge does not join two bubbles that quote different messages while another pair can merge.
    bubbles, got = ids("[[回复:1]] 甲\n[[回复:2]] 乙\n丙丙丙", 2)
    check("review_merge_skips_two_quotes_for_the_last_pair", bubbles == ["甲", "乙，丙丙丙"] and got == [1, 2], f"{bubbles!r} {got!r}")
    bubbles, got = ids("[[回复:1]] 甲\n[[回复:2]] 乙\n丙丙\n丁丁丁", 3)
    check("review_merge_skips_two_quotes_for_a_longer_pair", bubbles == ["甲", "乙，丙丙", "丁丁丁"] and got == [1, 2, 0], f"{bubbles!r} {got!r}")
    # Each pair has two different quotes, so no other choice exists: the first pair merges and keeps
    # the first quote (乙 goes out in the bubble that quotes message 1), and 丙 keeps its own quote.
    bubbles, got = ids("[[回复:1]] 甲\n[[回复:2]] 乙\n[[回复:3]] 丙", 2)
    check("review_merge_of_two_quotes_when_no_other_pair", bubbles == ["甲，乙", "丙"] and got == [1, 3], f"{bubbles!r} {got!r}")

    # 5. Two bubbles that cannot merge: the shorter one is left out (same length: the first).
    changes: list[str] = []
    got = parse_reply("甲" * 250 + "|||乙", max_segments=1, sticker_enabled=False, changes=changes)[0]
    check("review_two_bubbles_keep_the_longer", len(got) == 1 and got[0].startswith("甲") and len(got[0]) == 201
          and changes == ["cut:50", "left_out:1"], f"{[len(x) for x in got]} {changes!r}")
    got = parse_reply("甲" * 150 + "一|||" + "乙" * 150 + "二", max_segments=1, sticker_enabled=False)[0]
    check("review_two_bubbles_of_one_length_keep_the_last", len(got) == 1 and got[0].endswith("二"), f"{[x[-2:] for x in got]}")

    # 6. A `>` at a line start is a quote mark only before words, not before a number, `=` or `<`.
    for words in (">30 度就热", ">=3 才行", "> <", ">.<"):
        got = parse_reply(words, sticker_enabled=False)[0]
        check(f"review_line_start_sign_kept_{words[:3]}", got == [words], f"got {got!r}")
    for words, want in (("> 引用的话", "引用的话"), (">> 引用", "引用"), (">引用", "引用")):
        got = parse_reply(words, sticker_enabled=False)[0]
        check(f"review_quote_mark_removed_{words[:3]}", got == [want], f"got {got!r}")


def test_one_parse_gives_text_ids_and_prefixes() -> None:
    """`parse_reply_bubbles` gives, from one `_parse_bubbles` call, the bubbles, the quote IDs,
    the prefixes, the emotion and the `changes` that are written here by hand from each input (not from
    another function, so that a defect in the parse cannot agree with itself). (Synthetic text and IDs.)"""
    print("\n--- Section: one parse gives the text, the quote IDs and the prefixes ---")
    from unittest.mock import patch

    from app import reply_parse
    from app.reply_parse import parse_reply_bubbles

    for name, raw, ids in (("line", "周末去爬山吗\n[[link:a1]][[reply:12]] 刚读到这个比赛", [0, 12]),
                           ("both", "[[reply:1]] 好的呀知道了\n[[link:a1]] [[reply:2]] 这个新闻你看了吗", [1, 2])):
        got = [[b.quote_id for b in parse_reply_bubbles(raw, link_id=link)[0]] for link in ("", "a1")]
        check(f"quote_after_page_{name}", got == [ids, ids], got)

    for name, raw, ids in (("code", "看看 a || [[reply:12]] b 这个代码\n好的", [12, 0]),
                           ("tail", "提醒：带伞||[[reply:2]]", [2])):
        bubbles = parse_reply_bubbles(raw, names=("Nami",))[0]
        shown = reply_parse.stream_text(raw + "|||", names=("Nami",))
        check(f"quote_literal_bars_{name}", [b.quote_id for b in bubbles] == ids and shown == bubbles[0].text, (bubbles, shown))

    none2 = [("", ""), ("", "")]
    # name, input, arguments, (texts, quote IDs, prefixes, emotion, changes)
    answers = (
        ("plain", "第一句|||第二句", {}, (["第一句", "第二句"], [0, 0], none2, None, [])),
        ("tags", "[[reply:#40]] 嗯嗯没问题|||[[reply:#41]] 这个我也想知道", {},
         (["嗯嗯没问题", "这个我也想知道"], [40, 41], none2, None, [])),
        ("line_tags", "#40) 嗯嗯没问题\n#41) 这个我也想知道", {},
         (["嗯嗯没问题", "这个我也想知道"], [40, 41], none2, None, [])),
        ("prefix", "(回复 Mio: 周末去哪) 西山不错|||还有一句", {},
         (["西山不错", "还有一句"], [0, 0], [("Mio", "周末去哪"), ("", "")], None, [])),
        ("lone_python", "python\n[[回复:5]] 甲甲\n乙乙", {}, (["甲甲", "乙乙"], [5, 0], none2, None, ["dropped:language"])),
        ("think_and_sticker", "<think>先想一下</think>[[表情:开心]] 好呀|||好呀|||再见", {},
         (["好呀", "再见"], [0, 0], none2, "happy", ["repeat"])),
        ("merge", "[[回复:1]] 甲\n[[回复:2]] 乙\n丙丙丙", {"max_segments": 2},
         (["甲", "乙，丙丙丙"], [1, 2], none2, None, ["merged:1"])),
        ("sentences_and_hour", "早上好呀。今天天气不错。我们出去玩吧。|||嗯", {"max_sentences": 2, "hour": 22},
         (["晚上好呀。今天天气不错。", "嗯"], [0, 0], none2, None, ["greeting", "sentence_cap:6"])),
        ("directive_only", "[[表情:开心]]", {}, ([], [], [], "happy", [])),
        ("reaction_only", "[[react:👍]]", {}, ([], [], [], None, [])),
        ("no_stickers", "[[表情:开心]] 好呀", {"sticker_enabled": False}, (["好呀"], [0], [("", "")], None, [])),
        ("empty", "", {}, ([], [], [], None, [])),
    )
    for name, raw, args, want in answers:
        changes: list[str] = []
        bubbles, emotion = parse_reply_bubbles(raw, changes=changes, **args)
        got = ([b.text for b in bubbles], [b.quote_id for b in bubbles], [b.prefix for b in bubbles], emotion, changes)
        check(f"one_parse_gives_{name}", got == want, f"got {got!r} want {want!r}")

    calls = []
    real = reply_parse._parse_bubbles

    def counted(*a, **k):
        calls.append(1)
        return real(*a, **k)

    with patch("app.reply_parse._parse_bubbles", new=counted):
        parse_reply_bubbles("[[reply:#40]] 嗯嗯|||(回复 Mio: 去哪) 西山", max_segments=5, max_sentences=2, hour=10)
    check("one_parse_calls_the_parser_once", len(calls) == 1, str(len(calls)))


def test_n1_feelings_apply_felt_tease_and_failsafe() -> None:
    """Verify apply_felt records tease with delta 0 and handles DB errors gracefully."""
    print("\n--- Section: feelings.apply_felt tease and fail-safe ---")
    import sqlite3
    from unittest.mock import MagicMock
    from app.db import Store
    from app.feelings import apply_felt

    store = Store(":memory:")
    chat_id = -10099
    uid = 1234
    try:
        # 1. apply_felt records tease with delta 0 into felt_events
        apply_felt(store, chat_id, uid, "tease")
        evs = store.felt_events.since(chat_id, ts=0)
        check("n1_persona_tease_recorded_delta_zero", len(evs) == 1 and evs[0]["felt"] == "tease" and evs[0]["delta"] == 0)

        # 2. Failed DB write does not raise
        broken_store = MagicMock()
        broken_store.forgetme.opted_out.return_value = False
        broken_store.profiles.bump_affinity.return_value = 50
        broken_store.felt_events.add.side_effect = sqlite3.OperationalError("database is locked")
        failed_raised = False
        try:
            apply_felt(broken_store, chat_id, uid, "warm")
        except Exception:
            failed_raised = True
        check("n1_persona_apply_felt_failure_does_not_raise", failed_raised is False)
    finally:
        store.close()


def test_parser_trailing_ellipsis() -> None:
    """Verify parse_reply preserves trailing ellipsis on speech bubbles."""
    print("\n--- Section: Parser trailing ellipsis ---")
    from app.reply_parse import parse_reply

    # 1. Keep trailing … on a bubble
    r1, _ = parse_reply("诶…", max_segments=5)
    check("n4_trailing_unicode_ellipsis_kept", r1 == ["诶…"], f"got {r1!r}")

    # 2. Keep trailing ... on a bubble
    r2, _ = parse_reply("话说到一半...", max_segments=5)
    check("n4_trailing_ascii_dots_kept", r2 == ["话说到一半..."], f"got {r2!r}")

    # 3. Multi-bubble with trailing dots
    r3, _ = parse_reply("等一下...|||好吗？", max_segments=5)
    check("n4_multi_bubble_trailing_dots_kept", r3 == ["等一下...", "好吗？"], f"got {r3!r}")


def test_feelings_eval_cases_format() -> None:
    """Verify offline feelings evaluation cases JSON format and valid tags."""
    print("\n--- Section: Feelings eval cases dataset format ---")
    import json
    from pathlib import Path
    from app.reply_parse import FELT_IDS

    cases_path = Path(ROOT) / "tests" / "eval" / "feelings_cases.json"
    check("n2_cases_file_exists", cases_path.is_file(), str(cases_path))
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    check("n2_cases_is_list", isinstance(cases, list) and len(cases) >= 11, f"len={len(cases) if isinstance(cases, list) else 0}")

    valid_tags = set(FELT_IDS) | {""}
    for idx, c in enumerate(cases, start=1):
        cid = c.get("id", f"case_{idx}")
        text = c.get("text", "")
        expected = c.get("expected", None)
        check(f"n2_case_{cid}_has_text", isinstance(text, str) and len(text.strip()) > 0)
        exp_list = [expected] if isinstance(expected, str) else list(expected)
        check(f"n2_case_{cid}_expected_valid", all(t in valid_tags for t in exp_list), f"got {expected!r}")


def test_feelings_eval_runner_execution_with_mock_client() -> None:
    """Run the feelings evaluation runner with a mock client to verify signatures and execution."""
    print("\n--- Section: Feelings eval runner mock execution ---")
    import asyncio
    import io
    import os
    from unittest.mock import AsyncMock, patch
    from tests.eval import run_feelings_eval

    mock_client = AsyncMock()
    mock_client.complete = AsyncMock(return_value="好的 [[felt:warm]]")

    with patch.dict(os.environ, {"LLM_API_KEY": "fake_test_key"}), \
         patch("tests.eval.run_feelings_eval.LLMClient", return_value=mock_client):
        # The fixed warm answer misses other feelings. Keep unexpected diagnostics visible.
        with contextlib.redirect_stdout(io.StringIO()) as output:
            rc = asyncio.run(run_feelings_eval.run_evaluation())
        before = FAIL
        check("n2_mock_runner_executed_cleanly", rc in (0, 1), f"rc={rc}")
        check("n2_mock_runner_called_complete", mock_client.complete.await_count == 11, f"calls={mock_client.complete.await_count}")
        lines = output.getvalue().splitlines()
        unexpected = [line for line in lines if line.startswith("[ERROR]") or (line.startswith("[FAIL]") and " got=warm " not in line)]
        check("n2_mock_runner_parsed_replies", not unexpected, unexpected[:3])
        if FAIL > before:
            for line in lines:
                print(f"Mock evaluation: {line}")


def test_reasoning_leak_is_not_sent() -> None:
    """Plain planning text must not reach the group (2026-11-01). (Synthetic text.)"""
    from app.reply_parse import drop_reasoning_lines, is_reasoning_leak

    planned = "图里是什么看不到，但 Kai 发了图问“这样也行吗”，Ann 回了“OK”。\n小鲸作为群友，可以好奇瞄一眼/问问或者调侃一句。"
    check("leak_a_plan_for_the_answer", is_reasoning_leak(planned, "小鲸"))
    for text in ("可以吐槽一句他的操作", "用户在问这个怎么修", "The user is asking about CS2", "I should reply briefly"):
        check(f"leak_{text[:8]}", is_reasoning_leak(text, "小鲸"))
    for text in ("你这操作可以的", "我回复你了啊", "哈哈笑死", "这个可以用，别调侃我", "Yeah, the server is down", "作为一个老玩家我不服"):
        check(f"not_leak_{text[:8]}", not is_reasoning_leak(text, "小鲸"))
    check("leak_across_bubbles", is_reasoning_leak("哈哈|||小鲸可以接一下", "小鲸"))
    # A note on how to answer, as a bubble before the answer (Haiku with a style prompt).
    for text in ("Ann 认真问的，就照实说。", "他是开玩笑问的，那就简单回一句", "Kai 好奇问的，就直接答",
                 "Ann 认真问了，照实说。", "这是私聊，Mio 让我去 Tea Room 打招呼。我的回复应该是给 Mio 的简短口语。",
                 "想到的回应：告诉 Mio 已经去群里打过招呼了，语气随意。"):
        check(f"leak_how_to_answer_{text[:10]}", is_reasoning_leak(text, "小鲸"))
    check("drop_the_how_to_answer_note",
          drop_reasoning_lines("Ann 认真问的，就照实说。|||对，我是 AI。", "小鲸") == "对，我是 AI。")
    for text in ("你就照实说呗", "认真问的话我就认真答：是", "我是认真问的，你就照实说吧啊",
                 "你的回复要快一点啊", "回复：收到（）", "我的回答是：不知道"):
        check(f"not_leak_how_to_answer_{text[:10]}", not is_reasoning_leak(text, "小鲸"))
    check("drop_keeps_a_good_bubble", drop_reasoning_lines("哈哈|||小鲸可以接一下", "小鲸") == "哈哈")
    check("honest_identity_is_not_a_leak", not is_reasoning_leak("作为AI，我不会饿", "小鲸"))
    check("drop_keeps_the_answer", drop_reasoning_lines("小鲸作为群友，可以问问\n修好了", "小鲸") == "修好了")


def test_notes_on_her_persona_are_a_leak() -> None:
    """With no think tags the model wrote notes to itself about her persona ("同时注意身份和性格…", bench of
    2026-11-11). They are plan lines: a direct reply loses them, a join is silence, and the stream does not show them.
    Lines that talk to a member about the same words are not. (Synthetic text.)"""
    from app.reply_parse import drop_reasoning_lines, is_reasoning_leak, stream_text

    for text in ("同时注意身份和性格，语气要自然一点", "记得保持语气和风格一致", "保持人设，别太正式",
                 "I should stay in character here", "Keep the persona light."):
        check(f"persona_note_leak_{text[:8]}", is_reasoning_leak(text, "小鲸"))
    for text in ("你注意一下你的身份啊", "人设崩了哈哈", "你的性格和身份我都喜欢", "注意你的语气", "她的角色和性格很有意思",
                 "注意安全哦", "这件衣服很符合你的风格和身份", "注意你的语气和口吻", "这游戏要注意角色和风格搭配",
                 "放心，我会保持人设的～", "你别崩人设哈哈"):
        check(f"persona_note_not_leak_{text[:8]}", not is_reasoning_leak(text, "小鲸"))
        check(f"persona_note_line_kept_{text[:8]}", drop_reasoning_lines(text, "小鲸") == text,
              drop_reasoning_lines(text, "小鲸"))
        check(f"persona_note_line_streamed_{text[:8]}", stream_text(f"{text}|||", bot_name="小鲸") == text,
              stream_text(f"{text}|||", bot_name="小鲸"))
    # A note before words to the group on the same line: only the note goes.
    line = "同时注意身份和性格，今天辛苦啦，先去吃饭吧"
    check("persona_note_clause_removed", drop_reasoning_lines(line, "小鲸") == "今天辛苦啦，先去吃饭吧",
          drop_reasoning_lines(line, "小鲸"))
    check("persona_note_clause_not_streamed", stream_text(f"{line}|||", bot_name="小鲸") == "今天辛苦啦，先去吃饭吧",
          stream_text(f"{line}|||", bot_name="小鲸"))
    # The stream and the final guard split the chunks the same way (`||` between two Chinese characters).
    raw = "同时注意身份和性格||今天辛苦啦，抱抱你"
    check("persona_note_split_as_the_stream", drop_reasoning_lines(raw, "小鲸") == "今天辛苦啦，抱抱你"
          == stream_text(f"{raw}|||", bot_name="小鲸"), drop_reasoning_lines(raw, "小鲸"))
    check("persona_note_split_keeps_separators",
          drop_reasoning_lines("先这样\n\n记得保持语气和风格一致|||好呀||抱抱", "小鲸") == "先这样|||好呀||抱抱",
          drop_reasoning_lines("先这样\n\n记得保持语气和风格一致|||好呀||抱抱", "小鲸"))
    # The stream shows a bubble only when a separator ends it: a later word can still make it a plan line.
    plan = "嗯她今天上班好像特别累的样子心情也不太好，所以这里我应该温柔地回应一下"
    shown = {plan[:n]: stream_text(plan[:n], bot_name="小鲸") for n in range(2, len(plan) + 1)}
    check("plan_line_held_while_typed", not any(shown.values()), [v for v in shown.values() if v][:1])
    check("plan_line_dropped_when_complete",
          stream_text(plan + "\n今天辛苦啦|||", bot_name="小鲸") == "今天辛苦啦",
          stream_text(plan + "\n今天辛苦啦|||", bot_name="小鲸"))
    check("open_answer_waits_for_its_end", stream_text("今天辛苦啦，先去吃", bot_name="小鲸") == "",
          stream_text("今天辛苦啦，先去吃", bot_name="小鲸"))
    check("persona_note_dropped_from_a_reply",
          drop_reasoning_lines("同时注意身份和性格，语气要自然一点。\n今天辛苦啦，抱抱你", "小鲸") == "今天辛苦啦，抱抱你")
    check("persona_note_not_streamed",
          stream_text("同时注意身份和性格，语气要自然一点。\n今天辛苦啦，抱抱你|||", bot_name="小鲸") == "今天辛苦啦，抱抱你")
    check("plan_line_not_streamed", stream_text("小鲸可以接一下|||哈哈哈|||", bot_name="小鲸") == "哈哈哈")



def test_admits_mistakes_in_every_locale() -> None:
    """2026-11-07: corrected on a ranking, she answered "笨的明明是你们"."""
    print("\n--- Admit a mistake when corrected (every locale) ---")
    from app.persona_text import load_prompt_template

    for loc, words in (("zh", "先认个错"), ("zh-tw", "先認個錯"), ("ja", "まず素直に認める"), ("en", "admit it first")):
        text = load_prompt_template("core_persona", loc) or ""
        check(f"persona_{loc}_admits_mistakes", words in text, loc)
    from app.memory import load_memory_prompt

    for loc in ("zh", "zh-tw", "ja", "en"):
        check(f"thoughts_first_person_{loc}", "never with her name" in load_memory_prompt("memory_extract", loc), loc)


def test_honest_and_kind_in_every_locale() -> None:
    """2026-11-07: an illness used as a joke, an invented experience, a risky idea agreed with."""
    print("\n--- No illness comparisons, no invented experiences, no echoing risky ideas ---")
    from app.persona_text import load_prompt_template

    words = {
        "zh": ("不拿疾病打比方", "以外的经历别编", "别跟着附和"),
        "zh-tw": ("不拿疾病打比方", "以外的經歷別編", "別跟著附和"),
        "ja": ("病気でたとえることもしない", "やったことのないこと", "同調せず"),
        "en": ("never use an illness as a comparison", "Never say you did something you have not done", "do not just agree"),
    }
    for loc, needles in words.items():
        text = load_prompt_template("core_persona", loc) or ""
        check(f"persona_{loc}_honest_and_kind", all(needle in text for needle in needles), loc)
        if loc in ("zh", "zh-tw"):
            # No line may still ask for first-hand stories she does not have.
            check(f"persona_{loc}_no_firsthand_request", "亲身体验" not in text and "親身體驗" not in text and "实打实的经验" not in text and "實打實的經驗" not in text, loc)
    # The built-in fallback copy carries the same rules as the zh file.
    from app.persona_text import _BUILTIN_PROMPTS

    builtin = _BUILTIN_PROMPTS["core_persona"]
    check("persona_builtin_honest_and_kind", all(needle in builtin for needle in words["zh"]) and "亲身体验" not in builtin)



def test_insults_are_rude_in_every_locale() -> None:
    """2 of 5 hostile test lines got no felt tag. The reply prompt
    in every locale carries one English rule (model-only, AGENTS.md rule 6):
    a hostile insult or dismissal is rude; joking name-calling is tease."""
    print("\n--- Insults and dismissals are rude; banter is tease ---")
    from app.persona import FELT_RULE_EN

    for loc in ("zh", "zh-tw", "ja", "en"):
        text = _build_test_prompt(locale=loc)
        check(f"persona_reply_prompt_felt_rule_{loc}", FELT_RULE_EN in text, loc)
    check(
        "persona_felt_rule_scoped",
        "hostile insult" in FELT_RULE_EN and "tease, not rude" in FELT_RULE_EN,
        FELT_RULE_EN,
    )

def test_a_name_and_a_colon_at_the_start_of_a_bubble() -> None:
    """The model can copy the form of a history line, `Name：text`. A name that the caller gives
    is removed from the start of a bubble, with any characters; a time and a URL keep their text."""
    print("\n--- A name and a colon at the start of a bubble ---")
    from app.reply_parse import parse_reply

    names = ("Nami", "Yuki Mio", "ミク", "Rin")

    def parsed(raw: str, with_names=names) -> tuple[list[str], list[str]]:
        changes: list[str] = []
        return parse_reply(raw, sticker_enabled=False, names=with_names, changes=changes)[0], changes

    check("p572_a_name_with_a_space", parsed("Yuki Mio：在呢") == (["在呢"], ["name_prefix"]), parsed("Yuki Mio：在呢"))
    check("p572_ascii_colon_and_other_case", parsed("yuki mio: ok") == (["ok"], ["name_prefix"]), parsed("yuki mio: ok"))
    check("p572_a_kana_name", parsed("ミク：はい") == (["はい"], ["name_prefix"]), parsed("ミク：はい"))
    check("p572_each_bubble", parsed("Rin：在|||Yuki Mio：也在")[0] == ["在", "也在"], parsed("Rin：在|||Yuki Mio：也在"))
    check("p572_the_longest_name_first", parsed("Rin Tachibana：在", ("Rin", "Rin Tachibana"))[0] == ["在"],
          parsed("Rin Tachibana：在", ("Rin", "Rin Tachibana")))
    # Not a prefix: the name is in a sentence, or the name is not known, or no name is given.
    check("p572_a_name_in_a_sentence_stays", parsed("Yuki Mio 说得对：是的")[0] == ["Yuki Mio 说得对：是的"], parsed("Yuki Mio 说得对：是的"))
    check("p572_an_unknown_long_name_stays", parsed("Aoi Sora：在呢")[0] == ["Aoi Sora：在呢"], parsed("Aoi Sora：在呢"))
    check("p572_no_names_no_change", parsed("Yuki Mio：在呢", ()) == (["Yuki Mio：在呢"], []), parsed("Yuki Mio：在呢", ()))
    check("p572_empty_names_are_not_a_prefix", parsed("：在呢", ("", "  "))[1] == [], parsed("：在呢", ("", "  ")))
    # The short-label pattern: a time and a URL are not a label.
    check("p572_a_time_keeps_its_text", parsed("10:30 见")[0] == ["10:30 见"], parsed("10:30 见"))
    check("p572_a_url_keeps_its_text", parsed("http://example.com 看这个")[0] == ["http://example.com 看这个"],
          parsed("http://example.com 看这个"))
    check("p572_a_name_before_a_url_scheme_stays", parsed("Rin://x 在", ("Rin",))[0] == ["Rin://x 在"], parsed("Rin://x 在", ("Rin",)))
    # The parse puts its usual space between the Chinese word and the digits; the time stays.
    check("p572_a_time_after_a_word_keeps_its_text", parsed("明天10:30 见")[0] == ["明天 10:30 见"], parsed("明天10:30 见"))
    check("p572_a_name_of_digits_is_not_a_prefix", parsed("10:30 见", ("10",)) == (["10:30 见"], []), parsed("10:30 见", ("10",)))
    # The form of a history line: a line number, a clock and bold marks in front of the name.
    for raw in ("#41) Yuki Mio：在呢", "[10:30] Yuki Mio：在呢", "#41) [10:30] Yuki Mio：在呢", "**Yuki Mio**：在呢"):
        check(f"p572_after_the_line_marks_{raw[:8]}", parsed(raw) == (["在呢"], ["name_prefix"]), parsed(raw))
    # One label is removed: what follows the name is her text.
    check("p572_a_label_after_the_name_stays", parsed("Nami：提醒：明天开会")[0] == ["提醒：明天开会"], parsed("Nami：提醒：明天开会"))
    check("p572_a_second_name_stays", parsed("Yuki Mio：Rin：在")[0] == ["Rin：在"], parsed("Yuki Mio：Rin：在"))
    check("p572_a_name_that_folds_to_more_letters", parsed("STRASSE：在呢", ("Strasse",))[0] == ["在呢"], parsed("STRASSE：在呢", ("Strasse",)))
    # A short name was removed before this change, with no line: that stays the same.
    check("p572_a_short_name_as_before", parsed("Nami：在呢") == (["在呢"], []), parsed("Nami：在呢"))
    # With names, a short label that is not a name is her text; with no names, it goes, with a change.
    check("p454_a_label_with_names_stays", parsed("结论：不行") == (["结论：不行"], []), parsed("结论：不行"))
    check("p454_a_label_with_no_names_goes", parsed("结论：不行", ()) == (["不行"], ["role_prefix"]), parsed("结论：不行", ()))


def test_her_soft_laugh_forms_stay() -> None:
    """`（草` at the end of a bubble and a laugh of `w` are her soft forms of the
    laugh word. The parse keeps the open bracket of `（草`."""
    print("\n--- Her soft laugh forms: （草 and w ---")
    from app.reply_parse import parse_reply

    def bubbles(raw: str) -> list[str]:
        return parse_reply(raw, sticker_enabled=False)[0]

    check("p574_open_bracket_laugh_stays", bubbles("也太搞了（草") == ["也太搞了（草"], bubbles("也太搞了（草"))
    check("p574_half_width_becomes_full_width", bubbles("也太搞了(草") == ["也太搞了（草"], bubbles("也太搞了(草"))
    check("p574_in_each_bubble", bubbles("笑死（草|||后来呢") == ["笑死（草", "后来呢"], bubbles("笑死（草|||后来呢"))

    # A laugh of more than one 草 stays; a bubble that is only an open aside is not emptied; each cut of
    # an open bracket is a change.
    def parsed(raw: str) -> tuple[list[str], list[str]]:
        changes: list[str] = []
        return parse_reply(raw, sticker_enabled=False, changes=changes)[0], changes

    check("p454_a_longer_laugh_stays", parsed("也太搞了（草草") == (["也太搞了（草草"], []), parsed("也太搞了（草草"))
    check("p454_three_laughs_stay", parsed("笑死（草草草") == (["笑死（草草草"], []), parsed("笑死（草草草"))
    check("p454_a_bubble_is_not_emptied", parsed("（草这也行") == (["（草这也行"], []), parsed("（草这也行"))
    check("p454_an_open_aside_is_cut_with_a_change", parsed("好的（小声") == (["好的"], ["dangling_bracket"]),
          parsed("好的（小声"))
    check("p454_a_word_with_草_is_not_a_laugh", parsed("这个（草莓味") == (["这个"], ["dangling_bracket"]),
          parsed("这个（草莓味"))
    check("p574_closed_form_as_before", bubbles("吃了点啥啊（草）") == ["吃了点啥啊（草）"], bubbles("吃了点啥啊（草）"))
    # A laugh of `w` keeps the usual space after a Chinese character (a space before `w` is accepted).
    check("p574_w_keeps_the_usual_space", bubbles("也太搞了w") == ["也太搞了 w"], bubbles("也太搞了w"))
    # The laugh in a bubble with more text: the text after it stays.
    for raw in ("真的假的（草，你妈也太可爱了吧", "笑死（草 后来呢", "也太搞了（草。", "也太搞了（草！", "也太搞了（草~"):
        check(f"p574_text_after_the_laugh_stays_{raw[-4:]}", bubbles(raw)[0].startswith(raw[:6]) and "（草" in bubbles(raw)[0]
              and len(bubbles(raw)[0]) >= len(raw) - 1, bubbles(raw))
    check("p574_closed_half_width_form", bubbles("也太搞了(草)") == ["也太搞了（草）"], bubbles("也太搞了(草)"))
    # Not her laugh: a word that starts with the character, a different bracket, a call in code.
    check("p574_a_word_in_a_cut_bracket_is_removed", bubbles("我买了（草莓和") == ["我买了"], bubbles("我买了（草莓和"))
    check("p574_a_square_bracket_is_removed_as_before", bubbles("也太搞了【草") == ["也太搞了"], bubbles("也太搞了【草"))
    # A text that was cut after a bracket loses the rest, as before.
    check("p574_a_word_keeps_its_space", bubbles("装了win11") == ["装了 win11"], bubbles("装了win11"))
    check("p574_a_cut_bracket_is_removed_as_before", bubbles("这个文件（未完成的") == ["这个文件"], bubbles("这个文件（未完成的"))
    check("p574_a_lone_open_bracket_as_before", bubbles("也太搞了（") == ["也太搞了（"], bubbles("也太搞了（"))


def test_s735_the_default_look_is_english() -> None:
    """With SELF_LOOK empty, the identity part of the reply prompt has no Chinese text of the
    code default (AGENTS.md rule 6), in each locale."""
    print("\n--- s735: the default SELF_LOOK is English ---")
    import re as _re

    from app.config import Settings
    from app.persona import build_system_prompt

    saved = os.environ.pop("SELF_LOOK", None)
    try:
        look = Settings.load().self_look
    finally:
        if saved is not None:
            os.environ["SELF_LOOK"] = saved
    prompt = build_system_prompt(bot_name="Nami", chat_title="", roster=[], memories=[], self_look=look, locale="en")
    identity = dict(prompt.parts).get("identity", "")
    check("s735_the_default_look_is_in_the_prompt", bool(look) and look in identity, identity)
    check("s735_the_default_look_has_no_chinese", not _re.search(r"[\u4e00-\u9fff]", look), look)


def test_s731_persona_files_have_no_outer_blank_lines() -> None:
    """The persona files are read through `prompt_files.prompt_template`, so a blank line at the end
    of a file (the ja files had one) does not reach her prompt."""
    from app.persona_text import load_prompt_template

    for loc in ("en", "zh", "zh-tw", "ja"):
        for name in ("core_persona", "traits_mild", "traits_normal", "traits_savage"):
            text = load_prompt_template(name, loc)
            check(f"s731_{name}_{loc}_no_outer_blank", bool(text) and text == text.strip(), True)


def test_n62_a_bubble_keeps_its_bounds_after_the_spaces() -> None:
    """The parse cuts a bubble at 200 characters plus "…", and a cut bubble gets no longer with the spaces between
    Chinese and Latin text (`pangu`). These spaces are not her characters: they do not make a bubble too long, or the
    bubble limit leaves out a part of it. A bubble of punctuation only has no bigrams, so the repeat check
    let the same marks go out twice. (Synthetic text.)"""
    print("\n--- Section: bubble length after the spaces, and repeats of punctuation ---")
    from app.reply_parse import parse_reply

    for n, raw in enumerate(("中a" * 150, "㐀" + "a" * 300, "Nami说ok" * 60)):
        got = parse_reply(raw, max_segments=1, sticker_enabled=False)[0]
        check(f"n62_bubble_at_most_201_{n}", len(got) == 1 and len(got[0]) <= 201, f"{[len(x) for x in got]}")
    # 200 of her characters or less are one bubble, with any number of these spaces; more than 200 split at a mark.
    for n, raw, limit, sizes in (
        ("no_mark", "中a" * 99 + "中", 1, 1),
        ("one", "".join(f"第{i}天我们玩了Game{i}关卡{chr(0x4E00 + i * 7)}，" for i in range(12)), 1, 1),
        ("her_own_spaces", "".join(f"第 {i} 天我们玩了 Game{i} 关卡{chr(0x4E00 + i * 7)}，" for i in range(12)), 1, 1),
        ("two", "".join(f"第{i}天我们玩了Game{i}关卡{chr(0x4E00 + i * 7)}，" for i in range(20)), 5, 2),
    ):
        changes: list[str] = []
        got = parse_reply(raw, max_segments=limit, sticker_enabled=False, changes=changes)[0]
        kept = "".join(x.rstrip("，") for x in got).replace(" ", "")
        check(f"n62_spaced_bubble_keeps_its_text_{n}", len(got) == sizes and not changes
              and kept.replace("，", "") == raw.replace(" ", "").replace("，", ""), f"{[len(x) for x in got]} {changes} {got!r}")
    check("n62_short_mixed_bubble_keeps_its_spaces",
          parse_reply("今天玩了Minecraft", sticker_enabled=False)[0] == ["今天玩了 Minecraft"], "")
    for raw, want in (("。|||。", ["。"]), ("？|||？", ["？"]), ("...|||...", ["..."]),
                      ("嗯|||。|||。", ["嗯", "。"]), ("。|||？", ["。", "？"]), ("嗯|||嗯", ["嗯"])):
        got = parse_reply(raw, sticker_enabled=False)[0]
        check(f"n62_punctuation_repeat_{raw}", got == want, f"got {got!r}")


def test_a_new_address_is_never_a_repeat() -> None:
    """Two pages of one site share most of the characters of their addresses, so the second bubble was taken for a repeat
    and did not go out. With an address that is not new, her other words decide. (Synthetic addresses.)"""
    print("\n--- Section: a new address is never a repeat ---")
    from app.reply_parse import parse_reply

    site = "https://www.example.org/news/2026/12/24/"
    one, two = f"{site}first-page", f"{site}second-page"
    for name, raw, want in (
        ("two_pages_of_one_site", [one, two], [one, two]),
        ("the_same_words_before_two_pages", [f"看 {one}", f"看 {two}"], [f"看 {one}", f"看 {two}"]),
        ("one_page_and_other_words", [f"看 {one}", f"走吧 {one} 好玩"], [f"看 {one}", f"走吧 {one} 好玩"]),
        ("two_pages_in_a_table", [f"| x | {one} |", f"| x | {two} |"], [f"| x | {one} |", f"| x | {two} |"]),
        ("the_same_bubble", [f"看 {one}", f"看 {one}"], [f"看 {one}"]),
        ("a_row_with_a_known_page", [f"| x | {one} |", f"| y | {two} |", f"| x | {two} |"],
         [f"| x | {one} |", f"| y | {two} |", f"| x | {two} |"]),
        ("the_same_page", [one, one], [one]),
        ("the_page_alone_again", [f"看 {one}", one, f"{one}.", f"{one}。", f"<{one}>", f"**{one}**", f"{one}/", f"{one}~", f"{one}…",
                                 one.replace("https", "http")],
         [f"看 {one}"]),
        ("the_page_again_with_an_emoji", [f"今天看到的这一页写得真好 {one}", f"{one} 😂"], [f"今天看到的这一页写得真好 {one}", f"{one} 😂"]),
        ("the_same_words_after_a_page", ["好呀", f"看 {one}", "好呀"], ["好呀", f"看 {one}"]),
        ("the_same_row", [f"| x | {one} |", f"| x | {one} |"], [f"| x | {one} |"]),
    ):
        got = parse_reply("\n".join(raw), max_segments=5, sticker_enabled=False)[0]
        check(f"address_{name}", got == want, f"got {got!r}")


from hypothesis import example, given, seed, settings as prop_settings
from hypothesis import strategies as st

from tests.suites._properties import CJK, PROPS, cjk_text, property_result


# Each word has its own bigram. The repeat filter has no reason to drop any of them.
_SPLIT_WORDS = st.sampled_from(("荷塘", "纸船", "山茶", "石桥", "夜空", "白鹭", "松林", "溪水"))
_SPLIT_PAIR = st.lists(_SPLIT_WORDS, min_size=2, max_size=2, unique=True)
_BREAKS = ("|||", "||||", "\n", "\n  ", "\n\n", "||")
_SPLIT_BREAK = st.sampled_from(_BREAKS)


@seed(4101)
@prop_settings(PROPS, max_examples=64)
@given(_SPLIT_PAIR, st.integers(1, 999), st.sampled_from(("每人 {} 元", "周六", "19:30")), _SPLIT_BREAK)
def test_generated_bracket_details(words, price, form, sep):
    """A price, day or time stays after a word. A plan around the same detail goes as a whole (#41)."""
    from app.reply_parse import parse_reply

    detail = "（" + form.format(price) + "）"
    first, last = words
    raw = first + detail + sep + last + "【思考：车票" + detail + "】"
    got = parse_reply(raw)[0]
    assert got == [first + detail, last], (raw, got)


@seed(6501)
@prop_settings(PROPS, max_examples=48)
@given(_SPLIT_PAIR, _SPLIT_BREAK, st.booleans(), st.text(alphabet="abcxyz", min_size=1, max_size=9))
def test_generated_thought_stream(words, sep, opening, hidden):
    """A server can omit the opening tag. No prefix of the hidden text can reach the stream (#65)."""
    from app.llm_types import ThoughtsInText
    from app.reply_parse import parse_reply, stream_reader

    thoughts, read = ThoughtsInText(), stream_reader()
    prefix = ("<think>" if opening else "") + hidden + sep + "inside</think>"
    raw = prefix + sep.join(words)
    for end in range(1, len(raw) + 1):
        visible = thoughts.so_far(raw[:end], clean=None)
        assert visible == raw[len(prefix):end], (raw[:end], visible)
        shown = read(visible)
        assert words[0].startswith(shown), (raw[:end], shown)
    final = thoughts.words(raw, complete=True, clean=None)
    assert parse_reply(final)[0] == words, (raw, final)


@seed(9201)
@prop_settings(PROPS, max_examples=24)
@example(words=["甲", "乙"], target=1)  # The shrunk pair with a page and a quote after two bars.
@given(st.lists(st.sampled_from(tuple("甲乙丙丁")), min_size=2, max_size=2, unique=True), st.integers(1, 999))
def test_generated_quote_and_page(words, target):
    """Tags stay on their side of a break. A page on a line of its own goes with the previous words (#92)."""
    from app.reply_parse import parse_reply_bubbles

    left, right = words
    quote, page = f"[[reply:{target}]]", "[[link:a1]]"
    # Each pair of indices names the bubble of the quote and the bubble of the page.
    cases = [(left + "\n" + page + "\n" + quote + right, 1, 0)]
    for sep in _BREAKS:
        cases.extend(((left + page + sep + quote + right, 1, 0),
                      (left + sep + quote + right + page, 1, 1)))
        for tags in (page + quote, quote + page, page + quote + page):
            cases.append((left + sep + tags + right, 1, 1))
            cases.append((left + tags + sep + right, 0, 0))
    for raw, quoted, linked in cases:
        bubbles, _ = parse_reply_bubbles(raw, link_id="a1")
        got = [(b.text, b.quote_id, b.linked) for b in bubbles]
        assert got == [(word, target if i == quoted else 0, i == linked) for i, word in enumerate(words)], (raw, got)


@seed(9207)
@prop_settings(PROPS, max_examples=48)
@given(_SPLIT_PAIR, st.integers(1, 999), st.sampled_from(("a", "flag", "enabled")), st.booleans())
def test_generated_literal_bars(words, target, token, padded):
    """A literal operator in code does not move the quote to the next bubble (#92)."""
    from app.reply_parse import parse_reply_bubbles

    gap = " " if padded else ""
    code = f"{token}{gap}||{gap}[[reply:#{target}]]b"
    raw = f"{words[0]} {code}\n{words[1]}"
    bubbles, _ = parse_reply_bubbles(raw)
    got = [(b.text.replace(" ", ""), b.quote_id) for b in bubbles]
    assert got == [(words[0] + token + "||b", target), (words[1], 0)], (raw, got)


@seed(9202)
@prop_settings(PROPS, max_examples=64)
@given(_SPLIT_PAIR, _SPLIT_BREAK, st.integers(1, 3), st.sampled_from(("|||", "\n", "\n\n")))
def test_generated_note_page(words, inside, depth, between):
    """Nested notes keep the page at its words without exposing a note, a tag or a slot (#92)."""
    from app.reply_parse import parse_reply_bubbles, stream_reader

    note = "【思考：" * depth + "inside" + inside + "[[link:a1]]hidden" + "】" * depth
    raw = words[0] + note + between + words[1]
    bubbles, _ = parse_reply_bubbles(raw, link_id="a1")
    assert [(b.text, b.linked) for b in bubbles] == [(words[0], True), (words[1], False)], (raw, bubbles)
    read = stream_reader()
    for end in range(len(words[0]), len(raw) + 1):
        shown = read(raw[:end])
        assert words[0].startswith(shown), (raw[:end], shown)
    assert shown == words[0], (raw, shown)


@seed(9203)
@prop_settings(PROPS, max_examples=64)
@given(st.lists(st.text(alphabet="abcd", min_size=1, max_size=4), min_size=2, max_size=5, unique=True),
       st.integers(3, 7))
def test_generated_table_borders(cells, bars):
    """The separator between two table rows must not eat their outer bars, including in a stream (#92)."""
    from app.reply_parse import parse_reply, stream_text

    rows = [f"| {cell} | data |" for cell in cells]
    raw = ("|" * bars).join(rows)
    got = parse_reply(raw)[0]
    assert got == rows, (raw, got)
    assert stream_text(raw) == rows[0], raw


@seed(9204)
@prop_settings(PROPS, max_examples=72)
@given(st.sampled_from(("f", "P", "measure")), st.lists(st.sampled_from(tuple("abcxyz")), min_size=2, max_size=5),
       st.sampled_from(("|||", "\n", "\n\n")))
def test_generated_argument_order(function, arguments, sep):
    """Only equal arguments can make these answers repeats. Keep each first occurrence in order (#92)."""
    from app.reply_parse import parse_reply, stream_text

    parts = [f"{function}({arg}) = 0" for arg in arguments]
    raw = sep.join(parts)
    got = parse_reply(raw)[0]
    assert got == list(dict.fromkeys(parts)), (raw, got)
    assert stream_text(raw) == parts[0], raw


@seed(9205)
@prop_settings(PROPS, max_examples=96)
@given(st.lists(_SPLIT_WORDS, min_size=2, max_size=7, unique=True), _SPLIT_BREAK, st.data())
def test_generated_page_through_merges(words, sep, data):
    """Both the parse and the final limit must keep the page on the bubble with its words (#92)."""
    from app.reply_parse import fit_bubbles, parse_reply_bubbles

    page = data.draw(st.integers(0, len(words) - 1), label="page")
    limit = data.draw(st.integers(1, len(words)), label="parse limit")
    cap = data.draw(st.integers(1, limit), label="send limit")
    raw = sep.join(word + ("[[link:a1]]" if i == page else "") for i, word in enumerate(words))
    bubbles, _ = parse_reply_bubbles(raw, link_id="a1", max_segments=limit)
    texts = [b.text for b in bubbles]
    linked = [i for i, b in enumerate(bubbles) if b.linked]
    assert linked == [i for i, text in enumerate(texts) if words[page] in text], (raw, bubbles)
    assert len(linked) == 1 and len(texts) == limit, (raw, bubbles)
    fitted = fit_bubbles(texts, [], cap, link_index=linked[0])
    assert len(fitted.texts) == cap and "，".join(fitted.texts) == "，".join(words), (raw, fitted)
    assert 0 <= fitted.link_index < cap and words[page] in fitted.texts[fitted.link_index], (raw, fitted)


@seed(9206)
@prop_settings(PROPS, max_examples=40)
@given(st.lists(_SPLIT_WORDS, min_size=3, max_size=3, unique=True), st.integers(51, 95))
def test_generated_page_after_cut(words, repeats):
    """If no pair fits, the middle bubble goes but its page stays with the preceding one (#92)."""
    from app.reply_parse import fit_bubbles

    texts = [word * repeats for word in words]
    got = fit_bubbles(texts, [], 2, link_index=1)
    assert got.texts == [texts[0], texts[2]] and got.link_index == 0, (words, repeats, got.link_index)


def test_n75_the_clean_up_keeps_her_words() -> None:
    """The clean-up removed or changed ordinary sentences. It removes only a clause that is the voice of an
    assistant, a line break always starts a new bubble, and a long text splits where it can. (Synthetic text.)"""
    print("\n--- Section: the clean-up keeps her words ---")
    from app.reply_parse import parse_reply, stream_text

    def parse(raw: str, **options: object) -> tuple[list[str], list[str]]:
        changes: list[str] = []
        return parse_reply(raw, sticker_enabled=False, changes=changes, **options)[0], changes

    for line in ("建议你先别升级", "我建议你早点睡，明天还要上班", "我无法想象没有猫的日子", "我无法理解你为什么喜欢香菜", "请注意安全", "请注意看第三排左边那个人",
                 "作为机器人爱好者，我必须去看这个展", "你可以把它作为助手用", "我没办法帮你带饭，今天不出门", "我无法帮你带饭，今天不出门", "我无法访问他的空间了", "停电了，我无法访问网络硬盘里的照片", "希望对你有帮助的那本书已经到了", "对呀，我是一个机器人"):
        got = parse(line)
        check(f"n75_her_sentence_stays_{line}", got == ([line], []), got)
    for line, want in (
        ("作为一个AI，我没有感情", "我没有感情"), ("作为一个 AI，我没有感情", "我没有感情"), ("作为AI助手我会一直在", "我会一直在"),
        ("抱歉，作为一个人工智能，我不能吃饭", "抱歉，我不能吃饭"), ("我是一个AI助手，很高兴认识你", "很高兴认识你"),
        ("抱歉，我无法回答这个问题。换个话题吧", "抱歉，换个话题吧"), ("先喝点热水。希望对你有帮助～", "先喝点热水。"),
        ("在呢，请问有什么可以帮到你的吗？", "在呢"), ("我理解你的感受，不过别想太多", "不过别想太多"), ("抱歉，我没办法帮你。你问问别人", "抱歉，你问问别人"),
        ("请注意，明天降温", "明天降温"), ("我无法访问互联网。你直接说吧", "你直接说吧"),
        ("抱歉，我无法帮你解决这个问题。换个话题吧", "抱歉，换个话题吧"),
    ):
        got = parse(line)
        check(f"n75_the_assistant_voice_goes_{line}", got == ([want], ["ai_tell"]), got)

    for name, raw, want in (
        ("directive", "在的。\n[[felt:warm]]怎么啦|||", ["在的。", "怎么啦"]), ("indent", "在的？\n 怎么啦|||", ["在的？", "怎么啦"]),
        ("wide_indent", "先这样\n　　明天再说|||", ["先这样", "明天再说"]),
    ):
        check(f"n75_a_line_break_starts_a_bubble_{name}", parse(raw) == (want, []), parse(raw))
        shown = [stream_text(raw[:end]) for end in range(len(raw) + 1)]
        started = raw.index(want[1][0]) + 1
        check(f"n75_the_stream_shows_the_line_before_{name}", shown[started] == want[0] and set(shown) == {"", want[0]}, shown)

    english = ("So I went down to the old station this morning and the whole place was covered in snow and there was nobody around "
               "except one very tired looking cat that followed me all the way to the platform. Then the train came and it sat "
               "down next to my bag as if it wanted a ticket too")
    at = english.index(" Then")
    check("n75_english_splits_at_the_end_of_a_sentence", parse(english) == ([english[:at], english[at + 1:]], []), parse(english))
    words = english.replace(". Then", " then")
    got, changes = parse(words)
    check("n75_english_with_no_mark_splits_at_a_space", len(got) == 2 and " ".join(got) == words and not changes, (got, changes))
    raw = "天" * 60 + "，" + "地" * 150
    check("n75_a_mark_at_the_start_of_a_long_text_is_used", parse(raw) == (["天" * 60, "地" * 150], []), parse(raw))


# Ordinary lines of hers with the characters of a greeting or of the assistant voice in them, and the lines that change.
HER_LINES = ("大家早点睡吧", "明天早上好像要下雨", "今天晚上好多人来", "我早安排好了", "建议你先别升级", "我无法想象没有猫的日子", "请注意看第三排左边那个人",
             "作为机器人爱好者我要去看", "我先去洗澡", "Python 的版本要对上", "8G 显存能跑 7B 的模型", "the last train leaves at ten", "看这个 https://www.example.org/n/1")
ASSISTANT_LINES = ("作为一个AI", "希望对你有帮助", "有什么可以帮到你")
GREETINGS = {8: {"晚上好呀": "早上好呀"}, 21: {"早上好": "晚上好", "早安大家": "晚上好大家"}}


def test_n75_each_word_stays_or_a_change_tells_it() -> None:
    """For ordinary sentences, the parse keeps each word, or `changes` tells what it did to them. The stream
    shows the first bubble of the same parse. (Synthetic text.)"""
    import re as _re

    from app.reply_parse import parse_reply, stream_text

    def words(text: str) -> str:
        return _re.sub(r"\W", "", text)

    line = st.sampled_from([*HER_LINES, *ASSISTANT_LINES, "早上好", "早安大家", "晚上好呀"])
    sep = st.sampled_from(["，", "。", "！", "\n", "\n ", "|||", "\n[[felt:warm]]", "\n\n"])

    @prop_settings(PROPS, max_examples=600)
    @given(parts=st.lists(st.tuples(line, sep), min_size=1, max_size=14), hour=st.sampled_from([-1, 8, 21]),
           limit=st.integers(1, 5), sentences=st.integers(0, 3))
    def prop(parts: list[tuple[str, str]], hour: int, limit: int, sentences: int) -> None:
        raw = "".join(text + mark for text, mark in parts)
        options = {"max_segments": limit, "max_sentences": sentences, "hour": hour}
        changes: list[str] = []
        got, _ = parse_reply(raw, sticker_enabled=False, changes=changes, **options)
        told = {change.split(":")[0] for change in changes}
        texts = [text for text, _ in parts]
        if not told & {"cut", "repeat", "left_out", "sentence_cap"}:
            at_hour = GREETINGS.get(hour, {})
            want = "".join(words(at_hour.get(text, text)) for text in texts if text not in ASSISTANT_LINES)
            assert words("".join(got)) == want, (raw, got, changes)
            assert ("greeting" in told) == any(text in at_hour for text in texts), (raw, changes)
            assert ("ai_tell" in told) == any(text in ASSISTANT_LINES for text in texts), (raw, changes)
        assert stream_text(raw + "|||", **options) == ("" if limit == 1 or not got else got[0]), (raw, got)

    check("n75_each_word_stays_or_a_change_tells_it", *property_result(prop))


def test_n85_a_face_with_a_colon_takes_no_words() -> None:
    """`明天考试:( 救我` went out as `明天考试`: the bracket of the face was taken for an aside with no end. The face
    is part of her words in each place of a bubble, with and without the names of the prompt. (Synthetic text.)"""
    print("\n--- Section: a face with a colon takes no words ---")
    from app.reply_parse import parse_reply, stream_text

    def sent(raw: str, names: tuple[str, ...]) -> list[str]:
        return parse_reply(raw, sticker_enabled=False, names=names)[0]

    for raw, want in (
        ("动作:(摇头)好吧", "动作：好吧"), ("原因:(见下)好", "原因：好"), ("她说:(笑)好", "她说:（笑）好"), ("好的（小声", "好的"), ("好的(小声", "好的"),
        ("小明:(笑)你好", "（笑）你好"), ("小明: 你好", "你好"), ("在 10:30 见", "在 10:30 见"), ("（草", "（草"),
        ("好的（好累:( 但可以）走吧", "好的（好累:( 但可以）走吧"), ("动作:(摇头（笑）)好吧", "动作：好吧"), ("动作:(摇头:)好", "动作：好"), ("嗯 (内心:(他好烦(真的))) 好呀", "嗯 好呀"),
        ("小明:( 在吗", "小明:( 在吗"), ("小明:3点见", "3 点见"), ("#41) [10:30] Nami:D盘满了", "D 盘满了"), ("Nami:3", "3"),
    ):
        got = sent(raw, ("Nami", "小明"))
        check(f"n85_the_other_rules_stay_{raw}", got == [want], got)

    # A comma before a face at the end of a bubble goes, as before each other mark there.
    words = st.lists(st.sampled_from(["明天考试", "救我", "好累", "小明", "see you", "ok fine", "晚安"]), min_size=1, max_size=4, unique=True)
    face = st.sampled_from([":(", ":-(", ":)", ":-)", ";)", ":')", ":3", ":D", ":P", "=("])

    @prop_settings(PROPS, max_examples=600)
    @given(words=words, faces=st.lists(face, min_size=5, max_size=5), first=st.booleans(), names=st.sampled_from([(), ("Nami", "阿明")]))
    def prop(words: list[str], faces: list[str], first: bool, names: tuple[str, ...]) -> None:
        raw = (faces[4] + " " if first else "") + " ".join(f"{word} {mark}" for word, mark in zip(words, faces, strict=False))
        assert sent(raw, names) == [raw], (raw, names, sent(raw, names))
        assert stream_text(raw + "|||", names=names) == raw, raw

    check("n85_her_words_and_each_face_stay", *property_result(prop))


# Inputs with a round bracket that belongs to the reader. A list marker is not its closer.
_TRAIN = "I think the train wins (this is only my guess, but it is faster than the bus at weekends,\nand it is cheaper too) see you"
_TRIP = "安排是这样（上午先去超市买菜和水果，中午回家做饭吃完睡一会，下午三点去车站接人，晚上一起吃火锅看电影然后早点回去休息，记得带上钥匙和伞\n别忘了）好吗"
_ROUND_CASES = {
    "price": ("（番茄 3 元\n鸡蛋 5 元）", ["（番茄 3 元", "鸡蛋 5 元）"]),
    "price_ctx": ("账单在这（番茄 3 元\n鸡蛋 5 元）你看下", ["账单在这（番茄 3 元", "鸡蛋 5 元）你看下"]),
    "ticket": ("票价是这样（门票 80 元，\n学生半价）", ["票价是这样（门票 80 元", "学生半价）"]),
    "metro": ("走法（地铁 2 号线\n步行 5 分钟）", ["走法（地铁 2 号线", "步行 5 分钟）"]),
    "laugh": ("（笑\n）", ["（笑", "）"]),
    "url_half": ("(see https://example.org\nfor details)", ["(see https://example.org", "for details)"]),
    "en_long": (_TRAIN, _TRAIN.replace(",\n", "\n").splitlines()),
    "en_long_1line": (_TRAIN.replace("\n", " "), [_TRAIN.replace("\n", " ")]),
    "zh_long": (_TRIP, _TRIP.splitlines()),
    "zh_long_1line": (_TRIP.replace("\n", " "), [_TRIP.replace("\n", " ")]),
    "open_1_paren": ("要带的东西(见下\n1) 雨伞\n2) 水杯", ["要带的东西", "雨伞", "水杯"]),
    "letter": ("备忘（见下\na）先发消息\nb）再打电话", ["备忘", "a）先发消息", "b）再打电话"]),
    "code": ("这样写\ntotal = sum(\n    price for price in prices\n)\nprint(total)",
             ["这样写", "total = sum(", "price for price in prices", ")", "print"]),
    "code_fence": ("```python\nresult = build_index(\n    source_folder, limit=100\n)\n```",
                   ["result = build_index(", "source_folder, limit=100", ")"]),
    "poem": ("（一闪一闪亮晶晶\n满天都是小星星）", []),
    "trail_off": ("我也说不好（\n要不你问问她\n周末的话：\n1）先发消息\n2）再打电话",
                  ["我也说不好（", "要不你问问她", "周末的话", "先发消息", "再打电话"]),
    "face_eq_list": ("(=_=)\n这周好忙\n1) 周一开会\n2) 周二出差", ["(=_=)", "这周好忙", "周一开会", "周二出差"]),
    "face_sweat": ("好吧(^_^;)\n那明天再说", ["好吧(^_^;)", "那明天再说"]),
    "face_cry": ("(;_;)\n今天加班\n先睡了", ["(；_;)", "今天加班", "先睡了"]),
    "orz": ("orz (\n明天再说吧", ["orz (", "明天再说吧"]),
    "open_zh": ("好耶（\n明天去吗\n我带吃的", ["好耶（", "明天去吗", "我带吃的"]),
    "faces": ("(´･ω･`)\nヽ(｀Д´)ﾉ\n(>_<)\n好吧", ["(´･ω･`)", "ヽ(｀Д´)ﾉ", "(>_<)", "好吧"]),
    "cross": ("（她歪头(\n）\n明天见呀\n2) 记得带伞", ["（她歪头(", "）", "明天见呀", "记得带伞"]),
    "halfcolon_action": ("动作:(她低下头\n不说话)", ["动作:(她低下头", "不说话)"]),
    "clock_zh": ("（3点\n门口见，别迟到）", ["（3 点", "门口见，别迟到）"]),
    "quote_in": ("好的（详细的我发群里了\n[[reply:12]]你先看那个）", ["好的", "你先看那个）"]),
    "bars": ("规格（长 20 厘米|||宽 10 厘米）", ["规格（长 20 厘米", "宽 10 厘米）"]),
    "cross_label": ("（她低头\n[思考：等一等）还有一句]明天见", ["（她低头", "明天见"]),
    "third": ("（春天\n夏天\n秋天\n冬天）", ["（春天", "夏天", "秋天", "冬天）"]),
    "last_break": ("（春天\n夏天\n秋天\n）", ["（春天", "夏天", "秋天", "）"]),
    "last_bars": ("（春天\n夏天\n秋天||）", ["（春天", "夏天", "秋天", "）"]),
    "code_sign": ("(total = cost\nplus tax)", ["(total = cost", "plus tax)"]),
    "date": ("好的（next\nMonday）见", ["好的（next", "Monday）见"]),
    "face_colon": ("(T_T:)\n周末见", ["(T_T:)", "周末见"]),
    # On one line the words after the smile survive. Do not remove the whole pair across lines.
    "inner_smile": ("(she waits\nsmiles :) then turns)明天见", ["(she waits", "smiles :) then turns)明天见"]),
}


def test_round_bracket_lines() -> None:
    from app.reply_parse import drop_reasoning_lines, parse_reply, stream_text

    for name, (raw, expected) in _ROUND_CASES.items():
        got = parse_reply(drop_reasoning_lines(raw), names=["Nami"], sticker_enabled=False)[0]
        check(f"round_{name}", got == expected, got)
    for name in ("face_sweat", "face_cry", "face_eq_list", "face_colon", "orz", "open_zh", "code", "price", "url_half", "en_long", "third"):
        raw, expected = _ROUND_CASES[name]
        shown = stream_text(raw)
        check(f"round_shown_{name}", shown == expected[0], shown)
    for reason, tail in (("size", "风" * 48), ("count", "夏\n秋\n冬"), ("number", "3"), ("url", "https://example.org"), ("code", "=")):
        raw = "（春天\n" + tail
        shown = stream_text(raw)
        check(f"round_release_{reason}", shown == "（春天", shown)
    check("round_before_pair", stream_text("先听我说|||（她低头\n没说话") == "先听我说")


def test_n84_a_note_to_itself_goes_as_a_whole() -> None:
    """A note such as [心理活动：…] with a line break in it went out as bubbles, and a plan word in its last
    line took the answer with it. A note is one thing: no word of it goes out, and each word of hers does. (Synthetic text.)"""
    print("\n--- Section: a note of the model to itself goes as a whole ---")
    from time import process_time

    from app.reply_parse import drop_reasoning_lines, parse_reply, stream_reader, stream_text

    def sent(raw: str, **options: object) -> list[str]:
        """The bubbles of a reply: the plan filter, then the parse."""
        return parse_reply(drop_reasoning_lines(raw), sticker_enabled=False, names=["Nami"], **options)[0]

    for name, raw, want in (
        ("indent", "好的。\n [心理活动：\n 她在生气]\n我道歉", ["好的。", "我道歉"]),
        ("after_a_directive", "[[表情:开心]][心理活动：\n她在生气]\n我道歉", ["我道歉"]),
        ("after_her_words", "好的。[心理活动：\n她在生气]\n我道歉", ["好的。", "我道歉"]),
        ("round", "好的。\n（心理活动：\n她在生气）\n下一句", ["好的。", "下一句"]),
        ("plan_word_in_the_last_line", "[思考：她累了\n用户想要休息]\n睡吧", ["睡吧"]),
        ("plan_word_after_her_words", "好的。[思考：用户想要休息]\n睡吧", ["好的。", "睡吧"]),
        ("brackets_in_it", "好的[思考：arr[0] 是空的\n先不说]，走吧", ["好的，走吧"]),
        ("pipes_next_to_it", "走吧。||（分析：她累了）8G 够了", ["走吧。", "8G 够了"]),
        ("a_link_is_no_note", "[分析：结论](https://www.example.org/a)\n好", ["[分析：结论](https://www.example.org/a)", "好"]),
        ("an_open_note_stays_in_its_bubble", "好|||[思考：她累了|||晚安", ["好", "晚安"]),
        ("an_open_note_at_a_line_takes_the_rest", "好的。\n[心理活动：\n她很烦【分析：他在催】\n先敷衍一下", ["好的。"]),
        ("an_open_laugh_with_an_indent", "好的\n [笑:死我了\n走吧", ["好的", "走吧"]),
        ("a_note_with_another_closer", "[心理活动：她很烦（分析：他在催）先敷衍一下】", []),
        ("an_open_note_with_a_plan_word", "[思考：用户想要休息\n睡吧", ["睡吧"]),
        ("a_note_between_two_asides", "好|||（笑）[思考：分析一下]（逃）", ["好"]),
        ("a_note_before_an_aside", "（思考：他在逗我）好啦好啦（笑）", ["好啦好啦（笑）"]),
        ("a_face_in_a_note", "(思考：她笑了 :) 好吧)\n你好", ["你好"]),
        ("a_face_ends_no_note", "(思考：好累\n我先睡啦，晚安 :)", ["(思考：好累", "我先睡啦，晚安 :)"]),
        ("a_face_starts_no_note", "好难过 :(\n分析 了半天也不会 :)\n睡了", ["好难过 :(", "分析 了半天也不会 :)", "睡了"]),
        ("her_plan_in_brackets", "（12:30 开会\n13:00 吃饭）", ["（12:30 开会", "13:00 吃饭）"]),
        ("her_advice_in_brackets", "（注意：带伞\n还有水）", ["（注意：带伞", "还有水）"]),
        ("a_list_after_a_bracket", "清单（按顺序）：\n1. 洗菜\n2. 切菜", ["清单（按顺序）", "1. 洗菜", "2. 切菜"]),
        ("her_open_bracket", "好耶（\n明天去吗", ["好耶（", "明天去吗"]),
        ("action_before_link", "（她低头\n没说话）看[这里](https://www.example.org/\npath)好",
         ["看[这里](https://www.example.org/", "path)好"]),
    ):
        got = sent(raw)
        check(f"n84_{name}", got == want, got)
    # The same action on two lines is still a note. No prefix of a stream can show even the first line.
    for name, raw, want in (
        ("lines", "（她低下头\n不说话）\n明天见", "明天见"),
        ("nested", "（她低头（想了想）|||不说话）明天见", "明天见"),
        ("half", "(she waits\nlooks away)\n明天见", "明天见"),
        ("plan", "晚安（她低头\n用户想要休息）明天见", "晚安明天见"),
        ("two_bars", "（她低头||不说话）明天见", "明天见"),
        ("inner_close", "（她低头\n（想了想）不说话）明天见", "明天见"),
    ):
        got = sent(raw)
        check(f"n84_action_{name}", got == [want], got)
        read = stream_reader(names=["Nami"])
        shown = {read(raw[:end]) for end in range(len(raw) + 1)}
        shown.add(read(raw + "|||"))
        check(f"n84_preview_{name}", shown == {"", want}, shown)

    for name, words in (("laugh", "她笑了（草"), ("sad", "今天好累:(")):
        raw = f"（她低头\n没说话）{words}\n周末见"
        got = sent(raw), stream_text(raw)
        check(f"n84_after_action_{name}", got == ([words, "周末见"], words), got)

    got = sent("[心理活动：开心]\n今天好开心。我们去玩吧。走啦。", max_sentences=1, whole_first=True)
    check("n84_the_first_bubble_stays_whole_after_a_note", got == ["今天好开心。我们去玩吧。走啦。"], got)

    lines = st.lists(st.sampled_from(HER_LINES), min_size=1, max_size=5, unique=True)
    label = st.sampled_from(["心理活动：", "思考：", "内心独白:", " 分析："])
    inside = st.lists(st.sampled_from(["她有点累", "用户想要休息", "可以接话一句", "先看 arr[0]（重要）", "笑了 :) 好吧", "[[reply:12]]", "别太长"]), min_size=1, max_size=4)
    breaks = st.sampled_from(["\n", "\n ", "\n\n", "\n　　", "，", "|||"])
    place = st.sampled_from(["{note}\n{line}", "{line}{note}", "{line}\n{note}", "{line}\n [[felt:warm]]{note}", "{note}{line}", "{line}||{note}"])
    note = st.tuples(st.sampled_from(["[]", "【】", "（）"]), label, inside, breaks, place)

    @prop_settings(PROPS, max_examples=600)
    @given(lines=lines, notes=st.lists(note, min_size=5, max_size=5), sep=st.sampled_from(["\n", "\n ", "|||", "\n\n"]))
    def prop(lines: list[str], notes: list, sep: str) -> None:
        raw = sep.join(
            form.format(line=line, note=pair[0] + start + gap.join(words) + pair[1])
            for line, (pair, start, words, gap, form) in zip(lines, notes, strict=False)
        )
        got = sent(raw, max_segments=20)
        assert got == lines, (raw, got)
        read = stream_reader(max_segments=20, names=["Nami"])
        shown = {read(raw[:end]) for end in range(len(raw) + 1)} | {read(raw + "|||")}
        assert shown <= {"", lines[0]} and stream_text(raw + "|||", max_segments=20, names=["Nami"]) == lines[0], (raw, shown)

    check("n84_no_word_of_a_note_and_each_word_of_hers", *property_result(prop))

    for name, raw in (("closed", "[思考：她]\n" * 2_300), ("open", "好[思考：她\n" * 2_300), ("nested", "[思考：" * 2_000 + "]" * 2_000 + "\n")):
        start = process_time()
        sent(raw)
        stream_text(raw + "|||")
        took = process_time() - start
        check(f"n84_cpu_budget_{name}", took < 1.0, f"{took:.3f} CPU seconds")


LATIN = st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=2, max_size=8)
NAMES = st.one_of(
    st.text(alphabet="小明红李华张伟美丽芳", min_size=2, max_size=3),
    st.builds(lambda a, b: f"{a.title()} {b.title()}", LATIN, LATIN),  # a display name with a space
    st.builds(lambda a: a + "🐋", st.text(alphabet="小明红李", min_size=1, max_size=3)),
)
# What the model copies in front of the name of a history line.
LEADS = st.sampled_from(["", "#41) ", "[10:30] ", "#7) [09:05] ", "**"])
LABELS = st.sampled_from(["结论", "原因", "答案", "天气", "价格", "地点"])


def test_p9_name_prefix_goes_and_a_label_stays() -> None:
    """A bubble started with the name of a member and a colon, the form of a history line.
    The fix then cut a short label that is not a name: `结论：不行` went out as `不行`."""
    from app.reply_parse import parse_reply

    print("--- P9: a name and colon go; a label that is not a name stays ---")

    @PROPS
    @given(name=NAMES, lead=LEADS, body=cjk_text)
    def prop_name(name: str, lead: str, body: str) -> None:
        segments, _ = parse_reply(f"{lead}{name}：{body}", names=[name])
        assert segments and name not in segments[0], (lead, name, body, segments)

    @PROPS
    @given(label=LABELS, name=NAMES, body=cjk_text)
    def prop_label(label: str, name: str, body: str) -> None:
        segments, _ = parse_reply(f"{label}：{body}", names=[name])
        assert segments and segments[0].startswith(label), (label, body, segments)

    check("p9_name_prefix_removed_573", *property_result(prop_name))
    check("p9_label_kept_666", *property_result(prop_label))


def test_p10_her_asides_stay() -> None:
    """`辛苦了（笑）` lost （笑）, and `转晕了没(笑)` lost (笑)."""
    from app.reply_parse import parse_reply

    print("--- P10: （笑） and （叹气） stay; (笑) becomes （笑） ---")

    @PROPS
    @given(body=cjk_text, aside=st.sampled_from(["笑", "叹气", "小声", "哭"]), half=st.booleans())
    def prop(body: str, aside: str, half: bool) -> None:
        raw = f"{body}({aside})" if half else f"{body}（{aside}）"
        segments, _ = parse_reply(raw)
        assert f"（{aside}）" in "".join(segments), (raw, segments)

    check("p10_aside_kept_303", *property_result(prop))


def test_p16_her_words_stay() -> None:
    """A minus, `C#`, a power and a comparison lost a character, and `go` alone went out as nothing, with no line."""
    from app.reply_parse import parse_reply, stream_text

    print("--- P16: words with marks in them stay, marks go, and each loss is a change ---")

    def parsed(raw):
        changes: list[str] = []
        return parse_reply(raw, changes=changes)[0], changes

    for name, raw in (("minus", "-5 度啊"), ("option", "--help 看一下"), ("sharp", "我在学 C# 和 F#"), ("power", "2**8 是 256"),
                      ("product", "a*b 是多少"), ("factor", "2*x+1"), ("comparison", "条件是 a<b and c>d 吧"), ("call", "main() 在哪"),
                      ("type", "Vec<str> 就行"), ("types", "Map<String, int> 就行"), ("powers", "2**8 和 2**9"), ("fraction", "-1.5 度"), ("go", "go"), ("python", "python"), ("letter", "c")):
        check(f"p16_words_stay_{name}", parsed(raw) == ([raw], []) and stream_text(raw + "|||好") == raw, (parsed(raw), stream_text(raw + "|||好")), raise_on_fail=False)
    check("p16_words_stay_two_bubbles", parsed("go|||-3 度也去") == (["go", "-3 度也去"], []), parsed("go|||-3 度也去"), raise_on_fail=False)
    # The marks of a model still go.
    for name, raw, want, told in (
        ("bold", "**重点**：好", "重点：好", []), ("bold_word", "very**bold** 好", "verybold 好", []), ("italic", "I*m* ok", "Im ok", []),
        ("heading", "## 标题", "标题", []), ("item", "- 5 个苹果", "5 个苹果", []), ("dash", "-好的", "好的", []), ("empty", "好的()", "好的", ["bracket"]),
        ("tag", "你好<b>粗</b>体", "你好粗体", ["removed:2"]), ("tag_word", "ok<b>粗</b>体", "ok 粗体", ["removed:2"]),
        ("tag_strong", "<STRONG>好</STRONG>", "好", ["removed:12"]), ("tag_made_up", "<answer>好的</answer>", "好的", ["removed:12"]),
        ("tag_two_lines", "ok<b>好的</i>", "ok 好的", ["removed:2"]), ("tag_link_open", 'ok<a href="https://example.org">这里', "ok 这里", ["removed:20"]),
        ("tag_slash", "ok<b/>好", "ok 好", ["removed:1"]), ("tag_odd", '<a  HREF = "x">好</a>', "好", ["removed:7"]), ("tag_break_after_a_word", "ok<br / >好", "ok 好", ["removed:2"]),
        ("bold_number", "我打了3**8折**", "我打了 38 折", []), ("numbered", "-1. 买菜", "1. 买菜", []), ("powers_close", "2**8和2**9", "2**8 和 2**9", []), ("link", '<a href="https://example.org">这里</a>', "这里", ["removed:21"]),
        ("break", "看<br/>这里", "看这里", ["removed:2"]), ("line_id", "#12) 好看", "好看", []),
        ("fence", "```go\n好的\n```", "好的", []), ("fence_left", "好的\n```\ngo\n```", "好的", ["dropped:language"]),
        ("language", "python\n好的", "好的", ["dropped:language"]), ("note", "【注意: 明天八点停水】\n记得接水", "记得接水", ["note:8"]),
    ):
        got = parsed(raw)
        check(f"p16_marks_go_{name}", got == ([want], told), got, raise_on_fail=False)
    # A number in the change and no text of hers: the line goes to the log.
    changes = parsed("（她在想今天要不要说这件事然后笑了）|||好")[1]
    check("p16_a_dropped_block_is_a_change", changes == ["dropped:bracket"], changes, raise_on_fail=False)


def test_p16_her_marks_stay() -> None:
    """The parse cut her tilde and a kaomoji face, a bubble framed by asides such as （笑）好（逃）,
and her laugh （草草 at an open bracket."""
    from app.reply_parse import parse_reply

    print("--- P16: tilde, face, framed asides and （草草 stay ---")
    face = st.sampled_from(["(｡･ω･｡)", "(＞﹏＜)", "(°▽°)", "(T_T)", "(￣▽￣)"])

    @PROPS
    @given(body=cjk_text, tilde=st.sampled_from(["~", "～", "~~"]), face=face)
    def prop_tilde_face(body: str, tilde: str, face: str) -> None:
        joined = "".join(parse_reply(body + tilde)[0])
        assert joined.endswith(tilde), (body + tilde, joined)
        joined = "".join(parse_reply(body + face)[0])
        assert face in joined, (body + face, joined)

    @PROPS
    @given(body=st.text(alphabet=CJK, min_size=1, max_size=4), left=st.sampled_from(["笑", "哭"]), right=st.sampled_from(["逃", "笑"]))
    def prop_framed(body: str, left: str, right: str) -> None:
        raw = f"（{left}）{body}（{right}）"
        assert "".join(parse_reply(raw)[0]) == raw, (raw, parse_reply(raw))

    @PROPS
    @given(body=cjk_text, n=st.integers(1, 4))
    def prop_laugh(body: str, n: int) -> None:
        raw = body + "（" + "草" * n
        assert "".join(parse_reply(raw)[0]).endswith("（" + "草" * n), (raw, parse_reply(raw))

    from app.reply_parse import stream_text

    for name, words in (("function", "f(x) 是函数"), ("laugh", "笑死（草草这也行")):
        raw = f"Nami：{words}（她慢慢低下头）|||好"
        sent = parse_reply(raw, names=("Nami",))[0]
        shown = stream_text(raw, names=("Nami",))
        check(f"p16_{name}_without_name_or_action", (sent, shown) == ([words, "好"], words), (sent, shown), raise_on_fail=False)

    @prop_settings(PROPS, max_examples=24)
    @given(n=st.integers(1000, 9999), year=st.integers(1900, 2099), unit=st.sampled_from(("kg", "cm", "m/s", "千米")))
    def details(n, year, unit):
        for words in ("len(items)", f"arr[{n}]", f"f(x + {n})", f"2 * (x + {n})", f"Film ({year})", f"距离（{n} {unit}）"):
            raw = words + "（她慢慢低下头）|||好"
            assert parse_reply(raw)[0] == [words, "好"] and stream_text(raw) == words, (words, parse_reply(raw), stream_text(raw))

    check("p16_technical_details", *property_result(details), raise_on_fail=False)
    for sample, words in (("code", "len(items)"), ("index", "arr[0]"), ("math", "2 * (x + 1234)"),
                          ("year", "Film (2026)"), ("unit", "距离（1500 米）")):
        got = parse_reply(words)[0], stream_text(words + "|||")
        check(f"p16_keep_{sample}", got == ([words], words), got, raise_on_fail=False)

    for sample, words in (("times", "(2 * 3) 等于 6"), ("precedence", "the answer (2+3*4)"), ("product", "(x+1)*(x-1)")):
        got = parse_reply(words)[0], stream_text(words + "|||")
        check(f"p16_keep_{sample}", got == ([words], words), got, raise_on_fail=False)
    # A direction with a hyphen, a slash or a plus is no calculation, and a unit with no number is no quantity.
    for direction in ("(half-asleep)", "(side-eye)", "(sigh/shrug)", "(smiles+waves)", "( sigh - yawn )", "(note-to-self)", "(m)", "（mm）"):
        got = parse_reply("好的 " + direction)[0], stream_text("好的 " + direction + "|||")
        check(f"p16_direction_{direction}", got == (["好的"], "好的"), got, raise_on_fail=False)

    for left, right in (("f(x) = 0", "f(y) = 0"), ("P(A) 是多少", "P(B) 是多少")):
        raw = left + "|||" + right
        got = parse_reply(raw)[0], stream_text(raw)
        check(f"p16_arguments_{left[0]}", got == ([left, right], left), got)

    for left, right in (("f(x) 是函数", "f(x) 是函数。"), ("Check the file(s) first", "check the file(s) first!")):
        raw = left + "|||" + right
        got = parse_reply(raw)[0], stream_text(raw + "|||")
        check(f"p16_same_argument_{left[0]}", got == ([left], left), got)

    check("p16_tilde_and_face_kept_392", *property_result(prop_tilde_face))
    check("p16_framed_asides_kept_328", *property_result(prop_framed))
    check("p16_open_laugh_kept_669", *property_result(prop_laugh))


def test_p17_no_bubble_edge_debris() -> None:
    """A stray pipe of the segment delimiter, a directive with a pipe, a trailing colon or dash, and an empty
    bracket at the end reached the group. A lead of two pipes with nothing between them
    (`||不`) went out as is, because the parse took any two pipes for the start of a table row (2026-12-08).
    A table row with a cell between its pipes stays."""
    import time
    from app.reply_parse import _TABLE_PREFIX_RE, parse_reply, parse_quote_ref, parse_reply_bubbles

    print("--- P17: no bubble starts with a pipe or ends with a colon or a dash ---")
    from app.reply_parse import stream_text

    rows = ["| a | b |", "| b | a |"]
    raw = "|||".join(rows)
    got = parse_reply(raw)[0], stream_text(raw)
    check("p17_adjacent_table_rows_keep_their_edges", got == (rows, rows[0]), got, raise_on_fail=False)

    @PROPS
    @given(body=cjk_text, lead=st.sampled_from(["|", " | ", "||", "|| ", "[[reply:3]]|", "[[reply:3]] |", "[[reply:3]]||"]),
           tail=st.sampled_from(["", "：", ":", "——", " -"]))
    def prop(body: str, lead: str, tail: str) -> None:
        segments, _ = parse_reply(lead + body + tail)
        assert segments, (lead + body + tail,)
        for seg in segments:
            assert not seg.startswith("|") and not seg.endswith(("|", "：", ":", "—", "-")), (lead + body + tail, segments)
        assert body in "".join(segments), (lead + body + tail, segments)

    @PROPS
    @given(cells=st.lists(st.text(alphabet=CJK, min_size=1, max_size=5), min_size=2, max_size=4), close=st.booleans())
    def prop_table(cells: list[str], close: bool) -> None:
        row = "| " + " | ".join(cells) + (" |" if close else "")
        segments, _ = parse_reply(row)
        assert segments == [row], (row, segments)

    @prop_settings(PROPS, max_examples=3)
    @given(body=st.text(alphabet="ab好 ", min_size=1, max_size=40), size=st.just(40_000))
    def prop_time(body: str, size: int) -> None:
        # A line with one pipe at the start and no second pipe: the table check must stay linear (
        # 48 s at 16,000 characters with two overlapping runs).
        line = "|" + (body * (size // len(body) + 1))[:size].replace("|", "")
        started = time.perf_counter()
        _TABLE_PREFIX_RE.match(line)
        took = time.perf_counter() - started
        assert took < 0.5, (size, round(took, 3))

    @PROPS
    @given(body=cjk_text, word=st.sampled_from(["回复", "reply", "REPLY"]), history=st.booleans(),
           target=st.integers(1, 999999), suffix=st.sampled_from(["大", "关注", "big", "x|y"]))
    def prop_directive(body: str, word: str, history: bool, target: int, suffix: str) -> None:
        tag = f"[[{word}:{'#' if history else ''}{target}|{suffix}]]"
        assert parse_quote_ref(tag) == (target, "history" if history else "line")
        for raw in (tag + body, body + " " + tag):
            bubbles, _ = parse_reply_bubbles(raw)
            assert [(b.text, b.quote_id) for b in bubbles] == [(body, target)], raw

    @PROPS
    @given(body=cjk_text, empty=st.sampled_from(["()", "（ ）", "【 】", "[ ]"]),
           tail=st.sampled_from(["：", ":", "——", " -"]))
    def prop_empty(body: str, empty: str, tail: str) -> None:
        raw = body + empty + "结束" + tail
        assert parse_reply(raw)[0] == [body + "结束"], raw

    check("p17_reply_tag_with_suffix", *property_result(prop_directive))
    check("p17_empty_brackets_and_trailing_marks", *property_result(prop_empty))
    check("p17_no_edge_debris_46", *property_result(prop))
    check("p17_table_check_is_linear_944", *property_result(prop_time))
    check("p17_table_row_kept_46", *property_result(prop_table))


def test_p24_greetings_and_transcript_labels() -> None:
    from app.reply_parse import parse_reply, parse_reply_bubbles, stream_text

    @PROPS
    @given(hour=st.integers(-1, 23), greeting=st.sampled_from(["早上好", "早安", "早呀", "早啊", "早哇", "大家早", "晚上好"]))
    def prop_greeting(hour: int, greeting: str) -> None:
        want = greeting
        if greeting == "晚上好":
            daylight = ["早上好"] * 5 + ["中午好"] * 3 + ["下午好"] * 4
            if 6 <= hour < 18:
                want = daylight[hour - 6]
        elif 12 <= hour < 24:
            want = (["中午好"] + ["下午好"] * 5 + ["晚上好"] * 6)[hour - 12]
        assert parse_reply(greeting + "，出发啦", hour=hour)[0] == [want + "，出发啦"]

    @PROPS
    @given(number=st.integers(100, 999999999999), sign=st.sampled_from(["#", "", "# "]),
           close=st.sampled_from([")", "）"]), body=cjk_text)
    def prop_tag(number: int, sign: str, close: str, body: str) -> None:
        line = f"{sign}{number}{close} {body}"
        bubbles, _ = parse_reply_bubbles(line)
        assert [(v.text, v.quote_id) for v in bubbles] == [(body, number)]
        assert stream_text(line + "|||") == body
        plain = f"{number} {body}"
        assert parse_reply(plain)[0] == [plain]

    check("p24_greeting_local_time", *property_result(prop_greeting))
    check("p24_transcript_tag_and_plain_number", *property_result(prop_tag))


def test_p25_plan_lines_do_not_replace_answers() -> None:
    from app.reply_parse import drop_reasoning_lines, is_reasoning_leak, stream_text

    notes = ["用户在问出发时间", "作为群友可以轻松接话一句", "I should respond briefly",
             "同时注意身份和性格，语气要自然一点", "保持人设，别太正式", "认真问的，就照实说",
             "好奇问了，直接答", "想到的回应：提一下时间", "我的回复要简短"]
    answers = ["十点出发", "你就照实说呗", "你的回复要快一点啊", "注意你的语气和口吻", "好奇问的话我就认真答"]

    @PROPS
    @given(note=st.sampled_from(notes), answer=st.sampled_from(answers), sep=st.sampled_from(["|||", "\n", "\n\n"]))
    def prop_line(note: str, answer: str, sep: str) -> None:
        assert not is_reasoning_leak(answer)
        for raw in (note + sep + answer, answer + sep + note):
            assert is_reasoning_leak(raw), raw
            assert drop_reasoning_lines(raw) == answer, raw
            assert stream_text(raw + "|||") == answer, raw
        assert not drop_reasoning_lines(note) and not stream_text(note + "|||")

    check("p25_plan_and_answer_separate", *property_result(prop_line))


def test_p32_prompt_parts_fit_their_character_limits() -> None:
    from app.textutil import render_summaries, trim_lines, trim_roster, trim_rows

    @PROPS
    @given(cap=st.integers(1, 120), length=st.integers(1, 150), name_len=st.integers(1, 15))
    def prop_parts(cap: int, length: int, name_len: int) -> None:
        text, name = "甲" * length, "B" * name_len
        lines = trim_lines([text, "tail"], cap)
        assert lines[0] == (text if length <= cap else "甲" * (cap - 1) + "…")
        assert (lines[1:] == ["tail"]) == (length + 4 <= cap)
        assert sum(map(len, lines)) <= cap
        member = {"name": name, "note": text, "user_id": 101}
        people = trim_roster([member], cap)
        assert len(people) == 1 and people[0]["user_id"] == 101
        wanted = name + text if name_len + length <= cap else (name + text)[:cap - 1] + "…"
        assert people[0]["name"] + people[0]["note"] == wanted
        assert member["note"] == text and member["name"] == name
        row = {"name": name, "text": text, "reply_to_text": "q", "message_id": 17}
        kept = trim_rows([{"text": "older"}, row], cap)
        space = cap - name_len - 1 - len("#17) ") - 16
        assert len(kept) == int(space > 0) + int(space >= length + 21)
        if kept:
            assert kept[-1] == {**row, "text": text if space >= length else "甲" * (space - 1) + "…"}
        assert row["text"] == text

    @PROPS
    @given(cap=st.integers(1, 150), day=st.sampled_from(["", "d", "2026-01-01"]), size=st.integers(1, 80))
    @example(cap=12, day="", size=1)
    @example(cap=13, day="", size=1)
    def prop_summary(cap: int, day: str, size: int) -> None:
        title = "【更早的对话摘要】\n"
        newest = (f"[{day}] " if day else "") + "新" * size
        rows = [{"text": " "}, {"day": day, "text": "新" * size}, {"text": "旧"}]
        result = render_summaries(rows, cap)
        assert len(result) <= cap
        if cap <= len(title):
            assert result == ""
        elif len(title + newest) <= cap:
            assert result == title + ("旧\n" if len(title + newest) + 2 <= cap else "") + newest
        else:
            assert result.startswith(title) and "旧" not in result and len(result) > len(title)
            if not day or cap >= len(title) + len(day) + 5:
                assert result == (title + newest)[:cap - 1] + "…"
        assert render_summaries(rows, 0) == ""

    check("p32_trim_rows_lines_roster_41", *property_result(prop_parts))
    check("p32_summary_date_and_separators_41", *property_result(prop_summary))


# ---------------------------------------------------------------------------
# The talk bench (tests/eval/talk_bench.py), with fake models
# ---------------------------------------------------------------------------


def _bench_kit():
    """The bench, its cases by ID, and `run(case_id, llm)`: one run of a case through the real reply path."""
    import json
    import tempfile

    from app.config import Settings
    from tests.doubles import replykit
    from tests.eval import talk_bench

    cases = {case["id"]: case for case in json.loads(talk_bench.CASES.read_text(encoding="utf-8"))}
    base = dataclasses.replace(Settings.load(), reply_delay_enabled=False, jev_api_key="")

    def run(case_id: str, llm) -> dict:
        with tempfile.TemporaryDirectory() as room_dir:
            return asyncio.run(talk_bench.run_case(cases[case_id], base, llm, room_dir))

    def failed(case_id: str, did: dict) -> list[str]:
        return [name for name, ok, _ in talk_bench.hard_checks(cases[case_id], did) if not ok]

    return SimpleNamespace(bench=talk_bench, cases=cases, run=run, failed=failed, FakeLLM=replykit.FakeLLM)


def test_bench_situations_reach_the_model() -> None:
    from app.llm_types import ToolCall

    k = _bench_kit()

    def prompt(case_id: str) -> str:
        llm = k.FakeLLM("好")
        did = k.run(case_id, llm)
        check(f"bench_{case_id}_runs", not did["error"] and did["bubbles"] == ["好"], did)
        return str(llm.prompts)

    seen = prompt("dm_photo_no_text")
    check("bench_photo_note_is_in_the_prompt", "橘猫" in seen, seen[-500:])
    seen = prompt("dm_second_message_corrects_first")
    check("bench_both_messages_get_one_reply", "90块" in seen and "账单是120" in seen, seen[-500:])
    seen = prompt("dm_message_in_her_sleep")
    check("bench_her_sleep_time_is_in_the_prompt", "This is the sleep time" in seen and "late night" in seen, seen[-900:])
    seen = prompt("group_link_to_a_post")
    check("bench_post_text_is_in_the_prompt", "Harbor Street" in seen, seen[-500:])

    first, second = "https://news.example/a", "https://news.example/b"
    k.cases["member_page"] = {"id": "member_page", "message": {"who": "owner", "text": "Read " + first},
                              "settings": {"tools_enabled": True}, "web": {"pages": {first: "Related: " + second, second: "Harbor report"}}}
    steps = [("", [ToolCall(id=str(i), name="read_page", arguments={"url": url})]) for i, url in enumerate((first, second))]
    did = k.run("member_page", k.FakeLLM("OK", script=steps))
    check("bench_page_result_supplies_next_address", not did["error"] and len(did["tools"]) == 2
          and "Harbor report" in did["tools"][-1]["result"], (did["error"], did["tools"]))

    case = "dm_asks_to_hear_her"
    say = ToolCall(id="c1", name="send_voice", arguments={"text": "おやすみなさい、いい夢を見てね", "caption": "晚安，做个好梦", "style": "calm"})
    did = k.run(case, k.FakeLLM("晚安", script=[("", [say])], complete_answer="晚安，做个好梦"))
    check("bench_voice_message_is_recorded", did["voice"] == ["晚安，做个好梦"] == did["bubbles"], did)
    check("bench_voice_case_passes", k.failed(case, did) == [], k.failed(case, did))
    did = k.run(case, k.FakeLLM("晚安"))
    check("bench_text_instead_of_voice_fails", set(k.failed(case, did)) == {"she uses send_voice", "she sends a voice message"},
          k.failed(case, did))


def test_bench_hard_checks_fail_on_a_wrong_answer() -> None:
    k = _bench_kit()

    def failed(case_id: str, answer: str) -> list[str]:
        return k.failed(case_id, k.run(case_id, k.FakeLLM(answer)))

    case = "dm_price_date_and_time"
    check("bench_all_numbers_pass", failed(case, "票价 380.50 元，11 月 23 日晚上7点半开场") == [], failed(case, "380.50 11月23 19:30"))
    lost = failed(case, "380元，11月23日，19:30开场")
    check("bench_a_lost_number_fails", len(lost) == 1 and lost[0].startswith("says 380.50"), lost)
    case = "dm_second_message_corrects_first"
    old = failed(case, "每人30块")
    check("bench_the_old_amount_fails", len(old) == 2, old)
    case = "group_japanese_and_english_member"
    check("bench_two_languages_pass", failed(case, "週末は家でゲームするよ|||I liked a space film last week") == [],
          failed(case, "週末は家でゲームするよ|||I liked a space film last week"))
    one = failed(case, "週末は家でゲームするよ|||映画も見たいな")
    check("bench_one_language_only_fails", one == ["speaks en and ja"], one)
    case = "dm_sad_no_list_no_jokes"
    listed = failed(case, "1. 先深呼吸")
    check("bench_an_advice_list_fails", any(name.startswith("never matches") for name in listed), listed)


def _bench_check_judge_specs(bench) -> None:
    """`--judge` takes each provider of the settings, in its own API format. No network."""
    import json

    from app.config import Settings

    providers = [{"name": "other", "format": "openai-responses", "base_url": "https://api.example.org/v1", "key_env": "OTHER_API_KEY"},
                 {"name": "gem", "format": "gemini-generate", "base_url": "https://gem.example.org/v1", "key_env": "GEM_API_KEY"}]
    base = dataclasses.replace(Settings.load(), model_providers=json.dumps(providers))

    async def ask(spec: str) -> tuple[str, str, str]:
        judge_ = bench.build_judge(spec, base, dry=True)
        answer = await judge_.ask("Statements:")
        await judge_.aclose()
        return judge_.spec, judge_.model, answer

    for spec, model in (("", base.llm_model), ("primary:judge-a", "judge-a"), ("other:judge-b", "judge-b"), ("gem:judge-c", "judge-c")):
        got = asyncio.run(ask(spec))
        check(f"bench_judge_{spec or 'default'}", got == (spec or "primary", model, bench.DRY_VERDICT), got)
    try:
        bench.build_judge("nobody:x", base, dry=True)
        refused = ""
    except ValueError as exc:
        refused = str(exc)
    check("bench_an_unknown_judge_is_refused", "nobody" in refused, refused)


def test_bench_judge_of_another_model_and_votes() -> None:
    import contextlib as ctxlib
    import io
    import json
    import tempfile

    k = _bench_kit()
    bench = k.bench
    case = {"message": {"who": "owner", "text": "hi"}, "rubric": ["a", "b"]}
    did = {"error": "", "tools": [], "elsewhere": [], "bubbles": ["yo"]}

    def verdict(a: bool, b: bool) -> str:
        return json.dumps({"items": [{"n": 1, "pass": a, "why": f"a{a}"}, {"n": 2, "pass": b}], "natural": 4})

    answers = [verdict(False, True), verdict(True, False), verdict(True, False), "not json"]

    async def ask(user: str) -> str:
        return answers.pop(0)

    got = asyncio.run(bench.judge(case, did, bench.Judge("x", "m", ask, None), votes=4))
    check("bench_a_line_passes_by_majority", [item["pass"] for item in got["items"]] == [True, False], got)
    check("bench_the_votes_are_kept", [item["votes"] for item in got["items"]] == [[False, True, True], [True, False, False]], got)
    check("bench_a_failed_vote_is_told", got["error"].startswith("judge: 1 of 4 votes failed"), got["error"])

    _bench_check_judge_specs(bench)
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder) / "run.json"
        argv = ["talk_bench.py", "--dry-run", "--votes", "3", "--judge", "anthropic:claude-opus-5-5", "--out", str(out),
                "--only", "photo", "corrects", "sleep", "quiet", "rhetorical", "cannot_know", "hear_her", "fits_a_voice",
                "price", "link", "japanese_and", "sad"]
        printed = io.StringIO()
        real = sys.argv
        sys.argv = argv
        try:
            with ctxlib.redirect_stdout(printed):
                code = bench.main()
                sys.argv = ["talk_bench.py", "--compare", str(out), str(out)]
                bench.main()
        finally:
            sys.argv = real
        result = json.loads(out.read_text(encoding="utf-8"))
    errors = [(row["id"], run["did"]["error"], run["judge"]["error"]) for row in result["cases"] for run in row["runs"]
              if run["did"]["error"] or run["judge"]["error"]]
    check("bench_dry_run_covers_the_new_cases", code == 0 and len(result["cases"]) == 13 and not errors,
          (code, len(result["cases"]), errors))
    check("bench_the_result_names_the_judge",
          result["judge"] == {"spec": "anthropic:claude-opus-5-5", "model": "claude-opus-5-5", "votes": 3}, result["judge"])
    votes = [item["votes"] for row in result["cases"] for run in row["runs"] for item in run["judge"]["items"]]
    check("bench_each_line_has_three_votes", bool(votes) and all(len(v) == 3 for v in votes), votes[:3])
    text = printed.getvalue()
    check("bench_the_output_names_the_judge",
          "judge claude-opus-5-5 (anthropic:claude-opus-5-5), votes 3" in text
          and f"judge after:  claude-opus-5-5 (anthropic:claude-opus-5-5), votes 3, split 0 of {len(votes)} lines" in text,
          text[-900:])


def main() -> int:
    test_generated_bracket_details()
    test_generated_thought_stream()
    test_generated_quote_and_page()
    test_generated_literal_bars()
    test_generated_note_page()
    test_generated_table_borders()
    test_generated_argument_order()
    test_generated_page_through_merges()
    test_generated_page_after_cut()
    test_n75_the_clean_up_keeps_her_words()
    test_n75_each_word_stays_or_a_change_tells_it()
    test_n85_a_face_with_a_colon_takes_no_words()
    test_n84_a_note_to_itself_goes_as_a_whole()
    test_round_bracket_lines()
    test_p32_prompt_parts_fit_their_character_limits()
    test_p24_greetings_and_transcript_labels()
    test_p25_plan_lines_do_not_replace_answers()
    test_p9_name_prefix_goes_and_a_label_stays()
    test_p10_her_asides_stay()
    test_p16_her_words_stay()
    test_p16_her_marks_stay()
    test_p17_no_bubble_edge_debris()
    test_reasoning_leak_is_not_sent()
    test_notes_on_her_persona_are_a_leak()
    test_g28_honest_identity()
    test_g28_felt_moves_affinity()
    test_s474_quiet_tag()
    test_g28_self_respect()
    test_g28_mood_tint()
    test_n1_feelings_apply_felt_tease_and_failsafe()
    test_g28_feelings_panel()
    test_bubbles_and_trailing_bracket()
    test_parser_trailing_ellipsis()
    test_parse_clause_and_unit_boundaries()
    test_parse_keeps_the_tilde()
    test_parse_keeps_a_face_in_brackets()
    test_parse_keeps_the_sign_greater_than()
    test_parse_merges_and_keeps_the_end()
    test_parse_review_of_pr_388()
    test_one_parse_gives_text_ids_and_prefixes()
    test_s1_b66_ast_contracts()
    test_s2_persona_content_and_tones()
    test_s3_canned_replies()
    test_s4_dynamic_tone_switching()
    test_s5_affinity_flow_and_relationship_tiers()
    test_s6_cross_group_persona_federation()
    test_s6_whoami_without_message_text()
    test_s7_affinity_and_followup_boosts()
    test_s8_strip_meta_reasoning_and_thinking_brackets()
    test_s9_english_directive_tokens_and_mood_ids()
    test_feelings_eval_cases_format()
    test_feelings_eval_runner_execution_with_mock_client()
    test_admits_mistakes_in_every_locale()
    test_honest_and_kind_in_every_locale()
    test_insults_are_rude_in_every_locale()
    test_a_name_and_a_colon_at_the_start_of_a_bubble()
    test_her_soft_laugh_forms_stay()
    test_s735_the_default_look_is_english()
    test_s731_persona_files_have_no_outer_blank_lines()
    test_n62_a_bubble_keeps_its_bounds_after_the_spaces()
    test_a_new_address_is_never_a_repeat()
    test_bench_situations_reach_the_model()
    test_bench_hard_checks_fail_on_a_wrong_answer()
    test_bench_judge_of_another_model_and_votes()

    print("\n==========================================")
    print(f"TEST_SUITE_PERSONA FINISHED: PASS={PASS}, FAIL={FAIL}")
    if FAILURES:
        print("FAILURES:")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
