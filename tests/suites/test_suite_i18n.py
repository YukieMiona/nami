#!/usr/bin/env python3
"""Unified domain test suite: Internationalization (i18n) and Localization Engine.

Consolidates legacy test suites:
- Adaptive language mirroring prompt instructions.
- Bilingual translation dictionaries and template interpolation.
- Bilingual technical concept clusters and ASCII exact matching.

Preserves all AST contract assertions and follows talk-normal plain technical standards.
"""

from __future__ import annotations

import contextlib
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

from app import canned, i18n
from app.i18n import _BILINGUAL_CONCEPT_CLUSTERS, calculate_text_relevance

PASS = 0
FAIL = 0


_CHECK_RAISE_ON_FAIL = True
try:
    from ._fixtures import check
except (ImportError, ValueError):
    from tests.suites._fixtures import check


def test_s1_i18n_dictionary_and_formatting() -> None:
    print("--- Section 1: Bilingual UI translation dictionary ---")
    zh_panel = i18n.t("panel_title", locale="zh")
    en_panel = i18n.t("panel_title", locale="en")
    check("s1_zh_panel_has_chinese", "智能体控制面板" in zh_panel)
    check("s1_en_panel_is_english", "Agent Control Panel" in en_panel)


def test_s2_canned_i18n_compatibility() -> None:
    print("--- Section 2: Canned cross-language picking ---")
    zh_canned = canned.pick("ping_awake", tone="normal", locale="zh")
    en_canned = canned.pick("ping_awake", locale="en")
    check("s2_zh_canned_traditional_intact", any(ch in zh_canned for ch in "在活着人"))
    check("s2_en_canned_is_english", any(w in en_canned for w in ["here", "alive", "listening"]))


def test_s3_bilingual_concept_clusters_and_relevance() -> None:
    print("--- Section 3: Bilingual concept clusters and term relevance ---")
    check("s3_clusters_present", isinstance(_BILINGUAL_CONCEPT_CLUSTERS, (tuple, list)) and len(_BILINGUAL_CONCEPT_CLUSTERS) > 0)

    # 1. Unrelated English words sharing common suffix -tion do not produce false high score
    false_score = calculate_text_relevance("check network connection", "arrive at train station")
    check("s3_unrelated_english_suffix_zero", false_score == 0.0, f"got {false_score}")

    # 2. Exact English technical word match receives high score
    exact_en = calculate_text_relevance("拿不准就别硬挂 reply", "这个 reply 的逻辑怎么调")
    check("s3_exact_english_word_high_score", exact_en >= 40.0, f"got {exact_en}")

    # 3. Bilingual concept cluster resonance: CS map name de_cache <-> map / iron gate
    cs_score = calculate_text_relevance("那张地图上确实只有铁门敲不烂", "de_cache")
    check("s3_bilingual_cs_map_resonance", cs_score >= 22.0, f"got {cs_score}")

    # 4. Bilingual concept cluster resonance: root login <-> auth log brute force
    ssh_score = calculate_text_relevance("关掉之前 auth log 全是爆破记录", "把服务器 root 登录关了")
    check("s3_bilingual_ssh_security_resonance", ssh_score >= 22.0, f"got {ssh_score}")



def test_english_catalog_has_no_chinese() -> None:
    print("--- English catalog contains no Chinese text (except bilingual language pickers) ---")
    import json
    import re

    cjk = re.compile(r"[\u4e00-\u9fff]")
    bilingual = {"lang_choose_prompt", "btn_lang_zh", "btn_language", "btn_switch_language"}
    en = json.loads((Path(ROOT) / "locales" / "en.json").read_text(encoding="utf-8"))
    leaks = [k for k, v in en["strings"].items() if k not in bilingual and isinstance(v, str) and cjk.search(v)]
    check("en_strings_free_of_chinese", not leaks, leaks)
    zh = json.loads((Path(ROOT) / "locales" / "zh.json").read_text(encoding="utf-8"))
    check("catalog_keys_symmetric", set(zh["strings"]) == set(en["strings"]), set(zh["strings"]) ^ set(en["strings"]))


# ---- catalog contract (every supported locale against the zh reference) -------
import json as _json  # noqa: E402
import re as _re  # noqa: E402
import string as _string  # noqa: E402


FIELD = _string.Formatter()
# Telegram's HTML subset; anything else in angle brackets is plain text.
HTML_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code", "pre", "a",
             "tg-spoiler", "tg-emoji", "span", "blockquote", "br"}
TAG_RE = _re.compile(r"</?([a-zA-Z][a-zA-Z0-9-]*)(?:\s[^>]*)?>")
# 道 is written the same in Traditional Chinese (知道), so it is not listed.
SIMPLIFIED_ONLY = set("这们个说时会对发么还经里后现过动问题样种实头间应开关见观东车长门马鱼鸟书买卖钱价语话谁请认让给觉记读写听讲选择响边远进运钟铁银")
# Keys whose value may legitimately equal English in every locale (codes, names, symbols).
SAME_AS_EN_OK = {"lang_choose_prompt", "panel_feelings_event", "app_chat_feeling_line", "btn_lang_zh", "btn_lang_en", "quote_animation", "tag_animation",
                 "tag_animation_tags", "tag_label_animation", "panel_cfg_budget_val", "bot_name_fallback", "btn_language", "btn_switch_language", "stats_list_sep",
                 "persona_roster_line", "panel_table_group_title",
                 # Names of an API and of a product: the same in each locale.
                 "app_models_type_openai_responses", "app_models_type_gemini_generate"}


def fields(s):
    try:
        return sorted({f for _, f, _, _ in FIELD.parse(s) if f is not None})
    except ValueError:
        return ["<unbalanced braces>"]


def tags(s):
    return sorted({m.group(1).lower() for m in TAG_RE.finditer(s) if m.group(1).lower() in HTML_TAGS})


def raw_lt(s):
    """A '<' that is not part of a Telegram HTML tag."""
    stripped = TAG_RE.sub(lambda m: "" if m.group(1).lower() in HTML_TAGS else m.group(0), s)
    return "<" in stripped


def load(root, loc):
    return _json.loads((Path(root) / "locales" / f"{loc}.json").read_text(encoding="utf-8"))


def problems(root, loc, ref="zh"):
    cat, base, en = load(root, loc), load(root, ref), load(root, "en")
    out = []
    bs, cs, es = base["strings"], cat.get("strings", {}), en["strings"]
    for k in sorted(set(bs) - set(cs)):
        out.append(("missing", k, ""))
    for k in sorted(set(cs) - set(bs)):
        out.append(("extra", k, ""))
    for k, v in cs.items():
        if k not in bs:
            continue
        if fields(v) != fields(bs[k]):
            out.append(("fields", k, f"{fields(v)} != {fields(bs[k])}"))
        if tags(v) != tags(bs[k]):
            out.append(("html", k, f"{tags(v)} != {tags(bs[k])}"))
        if raw_lt(v) and "&lt;" in bs[k]:
            out.append(("raw<", k, v[:60]))
        if loc in ("ja", "zh-tw") and k not in SAME_AS_EN_OK and v == es.get(k) and _re.search(r"[A-Za-z]{3}", v):
            out.append(("untranslated", k, v[:60]))
        if loc == "zh-tw" and SIMPLIFIED_ONLY & set(v):
            out.append(("simplified", k, "".join(sorted(SIMPLIFIED_ONLY & set(v)))))
    for sec in ("canned", "canned_tone"):
        b, c = base.get(sec, {}), cat.get(sec, {})
        if set(b) != set(c):
            out.append((sec, "keys", f"{sorted(set(b) ^ set(c))}"))
    if loc in ("ja", "zh-tw"):
        def flat(d):
            return [x for v in d.values() for x in (v if isinstance(v, list) else [y for w in v.values() for y in w])]
        en_canned = set(flat(en.get("canned", {}))) | set(flat(en.get("canned_tone", {})))
        copied = [x for x in flat(cat.get("canned", {})) + flat(cat.get("canned_tone", {})) if x in en_canned and _re.search(r"[A-Za-z]{3}", x)]
        if copied:
            out.append(("untranslated_canned", f"{len(copied)} phrases", copied[0][:50]))
    return out




def test_catalog_contracts() -> None:
    print("--- Catalog contracts: keys, format fields, HTML and translation coverage ---")
    from app.i18n import SUPPORTED_LOCALES

    for loc in SUPPORTED_LOCALES:
        if loc == "zh":
            continue
        found = problems(ROOT, loc)
        check(f"catalog_{loc}_contract", not found, found[:5])
    persona_files = {"core_persona.txt", "traits_mild.txt", "traits_normal.txt", "traits_savage.txt"}
    for loc in SUPPORTED_LOCALES:
        loc_files = set(p.name for p in (Path(ROOT) / "prompts" / loc).glob("*.txt"))
        check(f"prompts_{loc}_has_persona", persona_files.issubset(loc_files))

    machine_tasks = {
        "memory_extract.txt", "memory_profile.txt",
        "media_pick.txt", "media_tag.txt", "media_vision.txt",
        "planner_day.txt", "planner_mood.txt", "planner_week.txt",
        "summaries.txt",
    }
    en_files = set(p.name for p in (Path(ROOT) / "prompts" / "en").glob("*.txt"))
    check("prompts_en_has_all_machine_tasks", machine_tasks.issubset(en_files))


def test_catalogs_loaded_at_startup() -> None:
    print("--- Every supported catalog is hydrated on import (no reload needed) ---")
    import subprocess

    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); from app import i18n; "
        "print(min(len(i18n.STRINGS[l]) for l in i18n.SUPPORTED_LOCALES))"
    )
    out = subprocess.run([sys.executable, "-c", code, ROOT], capture_output=True, text=True, timeout=60)
    smallest = int((out.stdout or "0").strip() or 0)
    check("all_catalogs_loaded_on_import", smallest >= 500, out.stdout + out.stderr)


def test_locale_from_text() -> None:
    """11-08: the script of a private message picks the reply language."""
    print("\n--- Section 6: Locale from the message text ---")
    import os

    from app.i18n import locale_from_text

    saved = os.environ.get("BOT_LOCALE")
    try:
        os.environ["BOT_LOCALE"] = "zh"
        check("locale_text_han_gives_zh", locale_from_text("戳戳") == "zh")
        check("locale_text_kana_gives_ja", locale_from_text("こんにちは、元気？") == "ja")
        check("locale_text_latin_gives_none", locale_from_text("Love you") is None)
        check("locale_text_empty_gives_none", locale_from_text("") is None and locale_from_text(None) is None)
        # Han only can be Japanese kanji; a client that writes
        # Han keeps its own language.
        check("locale_text_kanji_keeps_ja_client", locale_from_text("了解", "ja") == "ja")
        # Half-width katakana is kana too.
        check("locale_text_half_width_kana_gives_ja", locale_from_text("ｱﾘｶﾞﾄｳ", "en") == "ja")
        check("locale_text_half_width_kana_with_kanji_gives_ja", locale_from_text("本当ﾆｱﾘｶﾞﾄｳ", "en") == "ja")
        check("locale_text_han_keeps_zh_tw_client", locale_from_text("戳戳", "zh-TW") == "zh-tw")
        check("locale_text_han_from_en_client_gives_zh", locale_from_text("戳戳", "en") == "zh")
        os.environ["BOT_LOCALE"] = "zh-tw"
        check("locale_text_han_follows_deployment_zh_tw", locale_from_text("戳戳") == "zh-tw")
        os.environ["BOT_LOCALE"] = "en"
        check("locale_text_han_on_english_deployment_gives_zh", locale_from_text("戳戳") == "zh")
    finally:
        if saved is None:
            os.environ.pop("BOT_LOCALE", None)
        else:
            os.environ["BOT_LOCALE"] = saved

def test_prompt_files_are_read_once() -> None:
    """Prompt loaders must not hit the disk on every call."""
    print("\n--- Section 5: Prompt files are cached ---")
    from pathlib import Path

    from app import prompt_files
    from app.media_prompts import load_media_prompt
    from app.summaries import load_summary_prompt

    prompt_files.prompt_text.cache_clear()
    reads: list[str] = []
    real_read = Path.read_text

    def counting_read(self, *args, **kwargs):
        reads.append(str(self))
        return real_read(self, *args, **kwargs)

    Path.read_text = counting_read
    try:
        first = load_media_prompt("media_vision", "en")
        for _ in range(5):
            load_media_prompt("media_vision", "en")
            load_summary_prompt("en")
    finally:
        Path.read_text = real_read
    check("prompt_cache_same_text", first == load_media_prompt("media_vision", "en") and bool(first))
    check("prompt_cache_media_read_once", sum("media_vision" in r for r in reads) == 1, str(reads))
    check("prompt_cache_summary_read_once", sum("summaries" in r for r in reads) == 1, str(reads))
    check("prompt_cache_missing_is_none", prompt_files.prompt_text("en", "no_such_prompt.txt") is None)




def test_catalog_reload_replaces_removed_phrases() -> None:
    """Cached catalogs and live lookups agree after each change of a locale."""
    import json
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    with TemporaryDirectory() as folder, patch.object(i18n, "_resolve_locales_dir", return_value=Path(folder)), \
            patch.object(i18n, "STRINGS", {}), patch.object(i18n, "CANNED_I18N", {}), \
            patch.object(i18n, "CANNED_TONE_I18N", {}), patch.object(i18n, "_OVERRIDE_LOCALE", None):
        cached = {}
        for version, keep in enumerate((True, False, True, False)):
            for lang in i18n.SUPPORTED_LOCALES:
                value = f"{lang}-{version}"
                data = {
                    "strings": {"label61": value, **({"removed61": value} if keep else {})},
                    "canned": {"base61": [value], **({"removed61": [value]} if keep else {})},
                    "canned_tone": {"test61": {"base61": ["tone-" + value], **({"removed61": [value]} if keep else {})},
                                    **({"old61": {"base61": ["old-" + value]}} if keep else {})},
                }
                (Path(folder) / f"{lang}.json").write_text(json.dumps(data), encoding="utf-8")
            i18n.reload_locales()
            for lang in i18n.SUPPORTED_LOCALES:
                value = f"{lang}-{version}"
                case = f"reload_{version}_{lang}"
                labels, base, tone = cached.setdefault(lang, (
                    i18n.STRINGS[lang], i18n.CANNED_I18N[lang], i18n.CANNED_TONE_I18N[lang]["test61"],
                ))
                check(case + "_label", labels["label61"] == i18n.t("label61", lang) == value)
                check(case + "_base", base["base61"] == (i18n.pick_canned("base61", lang),) == (value,))
                check(case + "_tone", tone["base61"] == (i18n.pick_canned("base61", lang, "test61"),) == ("tone-" + value,))
                check(case + "_old_label", i18n.t("removed61", lang) == (value if keep else "removed61"))
                check(case + "_old_base", i18n.pick_canned("removed61", lang) == (value if keep else ""))
                check(case + "_old_phrase", i18n.pick_canned("removed61", lang, "test61") == (value if keep else ""))
                check(case + "_old_tone", i18n.pick_canned("base61", lang, "old61") == ("old-" + value if keep else value))


def main() -> int:
    print("=== Domain Test Suite: Internationalization (test_suite_i18n.py) ===")
    test_catalog_reload_replaces_removed_phrases()
    test_s1_i18n_dictionary_and_formatting()
    test_s2_canned_i18n_compatibility()
    test_s3_bilingual_concept_clusters_and_relevance()
    test_english_catalog_has_no_chinese()
    test_catalog_contracts()
    test_catalogs_loaded_at_startup()
    test_prompt_files_are_read_once()
    test_locale_from_text()

    print(f"\nI18N DOMAIN SUITE FINISHED: PASS={PASS}, FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
