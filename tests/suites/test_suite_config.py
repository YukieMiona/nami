#!/usr/bin/env python3
"""Unified domain test suite: Configuration and Environment Model Validation.

Consolidates legacy test suites:
- Single-character name guards, _name_list parsing and warnings.
- Dynamic owner panel config mutations, tiers, and limits.
- Feature switches, environment overrides, and helper parsers.
- Runtime Settings vs .env.example symmetry, whitelists,
  AST contract invariants, and desensitization verification.

Preserves all AST contract assertions and follows talk-normal plain technical standards.
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import logging
import os
import re
import sys
from pathlib import Path

try:
    from yarl import URL as _URL
except ImportError:  # the request doubles of the HTTP layer need yarl (with aiohttp)
    _URL = None

if hasattr(sys.stdout, "reconfigure"):
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

os.environ.pop("NO_PROXY", None)
os.environ.pop("no_proxy", None)

import _botroot

ROOT = str(_botroot.code_root())
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.config import (
    Settings,
    _name_list,
)

PASS = 0
FAIL = 0


_CHECK_RAISE_ON_FAIL = True
try:
    from ._fixtures import check
except (ImportError, ValueError):
    from tests.suites._fixtures import check


FIELD_TO_ENV_ALIASES: dict[str, str] = {
    "ACK_REACTIONS": "ACK_REACTION",
    "SELF_NAMES": "SELF_ALIASES",
    "RETENTION": "MESSAGE_RETENTION",
}

DERIVED_FIELDS_WHITELIST: set[str] = {
    "ALLOW_ANY_CHAT",
    "CONFIG_SOURCES",
    "CONFIG_WARNINGS",
    "BOT_ID",
    "PROVIDER_KEYS",  # from data/provider_keys.json, not from the environment
    "MOVED_GROUPS",  # from the database (app/group_moves.py), not from the environment
    "ADDED_GROUPS",  # grants from Telegram membership updates, stored in the database
    "MODEL_PROVIDERS_APP",  # from env_override.json only, not from the environment
}

ENV_EXTRA_WHITELIST: set[str] = {
    "MUTED_NAMES_ALLOW_SHORT",
    "BOT_LOCALE",  # read by app/i18n.py, not Settings
    "UID_ALIASES",  # read by app/db/store.py
    "ERROR_ISSUES_REPO",  # read by ops/error_issues.py
    "HARDWARE_BENCHMARKS_JSON",  # read by app/price_hook.py
    "SQL_PROFILE",  # read by app/db/store.py
    "SQL_PROFILE_SLOW_MS",  # read by app/db/store.py
}

CORE_BUSINESS_KEYS: list[str] = [
    "TG_BOT_TOKEN",
    "LLM_API_KEY",
    "LLM_BASE_URL",
    "LLM_MODEL",
    "ALLOWED_CHAT_IDS",
    "OWNER_IDS",
    "INTERJECT_PACE",
    "INTERJECT_PROBABILITY",
    "INTERJECT_SEGMENTS_MAX",
    "REPLY_NECESSITY_ENABLED",
    "MESSAGE_RETENTION",
    "MEMORY_RECALL",
    "SUMMARY_ENABLED",
    "PLANNER_ENABLED",
    "PROACTIVE_ENABLED",
    "VISION_ENABLED",
    "STICKER_ENABLED",
    "REACTION_ENABLED",
    "STREAM_ENABLED",
    "COST_GATE",
]


def parse_env_example(env_path: Path) -> dict[str, dict[str, object]]:
    res: dict[str, dict[str, object]] = {}
    current_comments: list[str] = []
    current_section = "GENERAL"

    with env_path.open("r", encoding="utf-8") as f:
        for line_no, raw_line in enumerate(f, 1):
            line = raw_line.strip()
            if not line:
                current_comments = []
                continue
            if line.startswith("#"):
                m_sec = re.match(r"^#\s*----\s*(.*?)\s*----", line)
                if m_sec:
                    current_section = m_sec.group(1).strip()
                current_comments.append(line.lstrip("#").strip())
                continue
            if "=" in line:
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                res[key] = {
                    "value": val,
                    "comments": list(current_comments),
                    "section": current_section,
                    "line_no": line_no,
                }
    return res


def test_s0_symmetry_audit() -> None:
    print("--- Section 0: Settings dataclass vs .env.example symmetry ---")
    env_path = Path(ROOT) / ".env.example"
    env_info = parse_env_example(env_path)
    settings_field_names = [f.name for f in dataclasses.fields(Settings)]
    settings_upper_map = {f: f.upper() for f in settings_field_names}

    check("s0_settings_field_count_gt_100", len(settings_field_names) >= 100, f"got {len(settings_field_names)}")
    check("s0_env_example_key_count_gt_100", len(env_info) >= 100, f"got {len(env_info)}")

    for field, field_upper in settings_upper_map.items():
        if field_upper in DERIVED_FIELDS_WHITELIST:
            continue
        env_key = FIELD_TO_ENV_ALIASES.get(field_upper, field_upper)
        check(f"s0_field_in_env_example_{field}", env_key in env_info, f"{field} -> {env_key} missing in .env.example")

    for env_key in env_info:
        if env_key in ENV_EXTRA_WHITELIST:
            continue
        mapped_field = next((k for k, v in FIELD_TO_ENV_ALIASES.items() if v == env_key), env_key)
        check(f"s0_env_key_in_settings_{env_key}", mapped_field in settings_upper_map.values(), f"{env_key} missing in Settings")

    for core_key in CORE_BUSINESS_KEYS:
        check(f"s0_core_business_key_present_{core_key}", core_key in env_info, f"{core_key} missing in .env.example")


def test_s1_documentation_and_desensitization() -> None:
    print("--- Section 1: Documentation and desensitization verification ---")
    env_path = Path(ROOT) / ".env.example"
    env_raw_text = env_path.read_text(encoding="utf-8")
    env_info = parse_env_example(env_path)
    uncommented_keys: list[str] = []
    for key, item in env_info.items():
        comments = item["comments"]
        if not comments and not item.get("section"):
            uncommented_keys.append(key)
    check("s1_all_keys_documented", len(uncommented_keys) == 0, f"keys without docs: {uncommented_keys}")

    tg_token = str(env_info.get("TG_BOT_TOKEN", {}).get("value", ""))
    check("s1_tg_token_is_placeholder", "123456:ABC-DEF" in tg_token or tg_token == "", f"got {tg_token}")

    llm_key = str(env_info.get("LLM_API_KEY", {}).get("value", ""))
    check("s1_llm_key_is_placeholder", "sk-xxx" in llm_key or llm_key == "", f"got {llm_key}")

    owner_ids = str(env_info.get("OWNER_IDS", {}).get("value", ""))
    check("s1_owner_ids_default_empty", owner_ids == "", f"got {owner_ids}")

    allowed_chat_ids = str(env_info.get("ALLOWED_CHAT_IDS", {}).get("value", ""))
    check("s1_allowed_chat_ids_default_empty", allowed_chat_ids == "", f"got {allowed_chat_ids}")

    check("s1_no_private_keys", "-----BEGIN RSA PRIVATE KEY-----" not in env_raw_text)
    check("s1_no_real_bot_token", not bool(re.search(r"\b[0-9]{9,10}:[a-zA-Z0-9_-]{35}\b", env_raw_text)))


def test_s2_settings_load_and_validation() -> None:
    print("--- Section 2: Settings load, aliases, and validation ---")
    saved_env = dict(os.environ)
    try:
        os.environ["ACK_REACTION"] = "ok,eyes"
        os.environ["SELF_ALIASES"] = "bot1,bot2"
        os.environ["MESSAGE_RETENTION"] = "450"
        os.environ["ALLOWED_CHAT_IDS"] = "-100123,-100456"
        os.environ["OWNER_IDS"] = "111,222"
        os.environ["TG_BOT_TOKEN"] = "fake_token"
        os.environ["LLM_API_KEY"] = "fake_key"

        s = Settings.load()
        check("s2_alias_ack_reactions_loaded", s.ack_reactions == ("ok", "eyes"), s.ack_reactions)

        # No automatic ACK reaction unless ACK_REACTION is set (2026-11-08):
        # unset and empty both leave it off, so she reacts only when she chooses to.
        for raw in (None, "", "   "):
            if raw is None:
                os.environ.pop("ACK_REACTION", None)
                os.environ.pop("ACK_REACTIONS", None)
            else:
                os.environ["ACK_REACTION"] = raw
            check(f"s2_ack_reaction_off_by_default[{raw!r}]", Settings.load().ack_reactions == (), raw)
        os.environ["ACK_REACTION"] = "ok,eyes"
        check("s2_alias_self_names_loaded", s.self_names == ("bot1", "bot2"), s.self_names)
        check("s2_alias_retention_loaded", s.retention == 450, s.retention)
        check("s2_allowed_chat_ids_loaded", s.allowed_chat_ids == frozenset({-100123, -100456}), s.allowed_chat_ids)
        check("s2_owner_ids_loaded", s.owner_ids == frozenset({111, 222}), s.owner_ids)

        errors = s.validate()
        check("s2_valid_config_no_errors", len(errors) == 0, errors)
        # The documented default is 1024 tokens for one answer; below 64 she is cut off, above 16384 a provider refuses.
        check("s2_max_tokens_default", s.llm_max_tokens == 1024, s.llm_max_tokens)
        for value, bad in ((63, True), (64, False), (16384, False), (16385, True)):
            token_problems = [p for p in dataclasses.replace(s, llm_max_tokens=value).validate() if "LLM_MAX_TOKENS" in p]
            check(f"s2_max_tokens_{value}_{'refused' if bad else 'accepted'}", bool(token_problems) == bad, token_problems)
        # The moment of her evening diary is 1 hour long, so the planner job must look 2 times in an hour.
        for value, bad in ((29, True), (30, False), (1800, False), (1801, True)):
            tick_problems = [p for p in dataclasses.replace(s, planner_tick_seconds=value).validate() if "PLANNER_TICK" in p]
            check(f"s2_planner_tick_{value}_{'refused' if bad else 'accepted'}", bool(tick_problems) == bad, tick_problems)
        # PROACTIVE_KIND must not be the kind of other calls (a reply kind, or `world`).
        for kind, bad in (("chat", True), ("sticker", True), ("remold", True), ("stt", True), ("world", True),
                          ("proactive", False), ("own_talk", False)):
            kind_problems = [p for p in dataclasses.replace(s, proactive_kind=kind).validate() if "PROACTIVE_KIND" in p]
            check(f"s2_proactive_kind_{kind}_{'refused' if bad else 'accepted'}", bool(kind_problems) == bad, kind_problems)

        os.environ["INTERJECT_PACE"] = "invalid_pace"
        s_bad = Settings.load()
        check("s2_fallback_to_default_on_invalid_int", s_bad.interject_pace == 0.6, s_bad.interject_pace)

        # Section 2b: consistent fallback for empty and whitespace values
        from app.config import _float, _int, _str
        os.environ["TEST_EMPTY_STR"] = ""
        os.environ["TEST_SPACE_STR"] = "   "
        check("s2_str_empty_fallback", _str("TEST_EMPTY_STR", "fallback") == "fallback")
        check("s2_str_space_fallback", _str("TEST_SPACE_STR", "fallback") == "fallback")
        check("s2_str_allow_empty", _str("TEST_SPACE_STR", "fallback", allow_empty=True) == "")

        os.environ["TEST_EMPTY_INT"] = ""
        os.environ["TEST_SPACE_INT"] = "   "
        check("s2_int_empty_fallback", _int("TEST_EMPTY_INT", 42) == 42)
        check("s2_int_space_fallback", _int("TEST_SPACE_INT", 42) == 42)

        os.environ["TEST_EMPTY_FLOAT"] = ""
        os.environ["TEST_SPACE_FLOAT"] = "   "
        check("s2_float_empty_fallback", _float("TEST_EMPTY_FLOAT", 3.14) == 3.14)
        check("s2_float_space_fallback", _float("TEST_SPACE_FLOAT", 3.14) == 3.14)

        # Section 2c: explicit numeric bounds enforcement
        os.environ["LLM_TIMEOUT"] = "-10.0"
        os.environ["MEMORY_RECALL"] = "0"
        os.environ["MESSAGE_RETENTION"] = "-1"
        os.environ["INTERJECT_HOURLY_CAP"] = "0"
        s_clamped = Settings.load()
        check("s2_llm_timeout_clamped_min", s_clamped.llm_timeout == 60.0)
        check("s2_memory_recall_clamped_min", s_clamped.memory_recall == 8)
        check("s2_retention_clamped_min", s_clamped.retention == 400)
        check("s2_interject_hourly_cap_zero_preserved", s_clamped.interject_hourly_cap == 0)

        os.environ["INTERJECT_HOURLY_CAP"] = "-5"
        s_neg = Settings.load()
        check("s2_interject_hourly_cap_neg_fallback", s_neg.interject_hourly_cap == 40)

        # A rejected value is kept while the settings load and written as one WARN
        # line after logging is set up (Settings.log_rejected), not silently replaced.
        import app.config as config_mod

        class _Capture(logging.Handler):
            def __init__(self):
                super().__init__(logging.WARNING)
                self.records: list[logging.LogRecord] = []

            def emit(self, record):
                self.records.append(record)

        cap = _Capture()
        config_mod.log.addHandler(cap)
        try:
            config_mod._REJECTED.clear()
            os.environ["TEST_BAD_INT"] = "abc"
            os.environ["TEST_RANGE_INT"] = "500"
            os.environ["TEST_NAN_FLOAT"] = "nan"
            check("s2_bad_int_falls_back", _int("TEST_BAD_INT", 7) == 7)
            check("s2_out_of_range_int_falls_back", _int("TEST_RANGE_INT", 22, min_val=1, max_val=200) == 22)
            check("s2_nan_float_falls_back", _float("TEST_NAN_FLOAT", 1.5) == 1.5)
            check("s2_in_range_value_kept", _int("TEST_RANGE_INT", 22, min_val=1, max_val=1000) == 500)
            check("s2_rejected_not_logged_before_logging_is_set_up", cap.records == [], cap.records)
            check("s2_log_rejected_returns_count", Settings.log_rejected() == 3)
            joined = "\n".join(r.getMessage() for r in cap.records)
            check("s2_bad_int_warned", "Setting ignored name=TEST_BAD_INT given='abc' reason=not an integer; the default 7 is used" in joined, joined)
            check("s2_out_of_range_warned", "name=TEST_RANGE_INT given='500' reason=allowed 1..200; the default 22 is used" in joined, joined)
            check("s2_nan_warned", "name=TEST_NAN_FLOAT given='nan' reason=not finite; the default 1.5 is used" in joined, joined)
            check("s2_rejected_lines_are_warn", {r.levelno for r in cap.records} == {logging.WARNING})
            check("s2_valid_values_not_warned", len(cap.records) == 3, joined)
            check("s2_log_rejected_empties_the_list", Settings.log_rejected() == 0 and len(cap.records) == 3)
        finally:
            config_mod.log.removeHandler(cap)
    finally:
        os.environ.clear()
        os.environ.update(saved_env)


def test_s2_memory_recent_fill_has_one_reader() -> None:
    """`Settings.load` and a Store with no value read MEMORY_RECENT_FILL in one function. A value
    outside 0 to MEMORY_RECENT_FILL_MAX is rejected (a WARN line at the start) and both get the default."""
    import app.config as config_mod
    from app.config import MEMORY_RECENT_FILL_DEFAULT, MEMORY_RECENT_FILL_MAX
    from app.db import Store

    saved = os.environ.get("MEMORY_RECENT_FILL")
    try:
        for raw, want, rejected in (("5", 5, False), ("0", 0, False), (str(MEMORY_RECENT_FILL_MAX), MEMORY_RECENT_FILL_MAX, False),
                                    (str(MEMORY_RECENT_FILL_MAX + 1), MEMORY_RECENT_FILL_DEFAULT, True),
                                    ("-1", MEMORY_RECENT_FILL_DEFAULT, True), ("x", MEMORY_RECENT_FILL_DEFAULT, True)):
            os.environ["MEMORY_RECENT_FILL"] = raw
            config_mod._REJECTED.clear()
            loaded = Settings.load()
            named = [entry for entry in config_mod._REJECTED if entry[0] == "MEMORY_RECENT_FILL"]
            store = Store(":memory:")
            try:
                fill = store.memories.recent_fill
            finally:
                store.close()
            check(f"s2_memory_recent_fill_{raw}_loaded", loaded.memory_recent_fill == want, (raw, loaded.memory_recent_fill))
            check(f"s2_memory_recent_fill_{raw}_{'rejected' if rejected else 'kept'}", bool(named) == rejected, named)
            check(f"s2_memory_recent_fill_{raw}_same_in_the_store", fill == want, (raw, fill))
            check(f"s2_memory_recent_fill_{raw}_no_validate_problem",
                  not [p for p in loaded.validate() if "MEMORY_RECENT_FILL" in p], loaded.validate())
        config_mod._REJECTED.clear()
    finally:
        if saved is None:
            os.environ.pop("MEMORY_RECENT_FILL", None)
        else:
            os.environ["MEMORY_RECENT_FILL"] = saved


def test_s4_name_list_and_short_names() -> None:
    print("--- Section 4: _name_list and short name safeguard (b25b) ---")
    saved = {k: os.environ.get(k) for k in ("MUTED_NAMES", "MUTED_NAMES_ALLOW_SHORT")}
    try:
        os.environ.pop("MUTED_NAMES", None)
        os.environ.pop("MUTED_NAMES_ALLOW_SHORT", None)
        check("s4_empty_muted_names", _name_list("MUTED_NAMES") == (), _name_list("MUTED_NAMES"))

        os.environ["MUTED_NAMES"] = "Alice, Bob, Carol"
        check("s4_normal_muted_names", _name_list("MUTED_NAMES") == ("Alice", "Bob", "Carol"), _name_list("MUTED_NAMES"))

        os.environ["MUTED_NAMES"] = "A, Bob, C"
        os.environ.pop("MUTED_NAMES_ALLOW_SHORT", None)
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            filtered = _name_list("MUTED_NAMES")
        check("s4_short_names_filtered_by_default", filtered == ("Bob",), filtered)
        check("s4_warning_printed_on_short_names", "ignored" in buf.getvalue().lower() or "MUTED_NAMES" in buf.getvalue())

        os.environ["MUTED_NAMES_ALLOW_SHORT"] = "1"
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            allowed = _name_list("MUTED_NAMES")
        check("s4_short_names_allowed_when_flag_set", allowed == ("A", "Bob", "C"), allowed)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_s5_owner_panel_config_mutation() -> None:
    print("--- Section 5: Owner panel configuration dynamic mutation ---")
    s = Settings.load()
    check("s5_settings_is_frozen_dataclass", dataclasses.is_dataclass(s))

    s_updated = dataclasses.replace(s, llm_max_tokens=2048, memory_recent_fill=5)
    check("s5_replace_tokens_in_settings", s_updated.llm_max_tokens == 2048)
    check("s5_replace_recent_fill_in_settings", s_updated.memory_recent_fill == 5)
    check("s5_original_settings_immutable", s.llm_max_tokens != 2048)


def test_s7_bot_id() -> None:
    print("--- Section 7: Config Precedence, Provenance & Bot ID Audit (OPT-05) ---")
    from app.config import extract_bot_id

    check("s7_extract_bot_id_valid", extract_bot_id("123456789:ABCdefGHIjk-lmnOPQ") == 123456789)
    check("s7_extract_bot_id_invalid", extract_bot_id("invalid_token") is None)
    check("s7_extract_bot_id_empty", extract_bot_id("") is None)


def test_s7_the_override_file_wins_over_the_environment() -> None:
    import json
    import tempfile

    # 2. Config precedence: override_file > environment
    saved_env = dict(os.environ)
    with tempfile.TemporaryDirectory() as tmp_dir:
        try:
            os.environ["DATA_DIR"] = tmp_dir
            os.environ["LLM_MODEL"] = "env-model"
            os.environ["HISTORY_WINDOW"] = "10"
            os.environ["TG_BOT_TOKEN"] = "987654321:fake_token_value"

            # Baseline load from environment
            s_env = Settings.load()
            check("s7_env_model_loaded", s_env.llm_model == "env-model")
            check("s7_env_source_tracked", s_env.config_sources.get("LLM_MODEL") == "environment")
            check("s7_bot_id_extracted", s_env.bot_id == 987654321)

            # Write persistent override file (/data/env_override.json)
            override_path = Path(tmp_dir) / "env_override.json"
            override_path.write_text(
                json.dumps({
                    "LLM_MODEL": "override-model-active",
                    "UNKNOWN_FUTURE_KEY": "ignored_value",
                }),
                encoding="utf-8",
            )

            s_ovr = Settings.load()
            check("s7_override_precedence_over_env", s_ovr.llm_model == "override-model-active")
            check("s7_override_source_tracked", "override_file" in s_ovr.config_sources.get("LLM_MODEL", ""))
            check("s7_unknown_override_key_warned", any("UNKNOWN_FUTURE_KEY" in w for w in s_ovr.config_warnings))

            # Corrupted override file handling: reset env to baseline and test corrupted file does not mutate env
            os.environ["LLM_MODEL"] = "env-model"
            override_path.write_text("{ broken json content", encoding="utf-8")
            s_corrupt = Settings.load()
            check("s7_corrupted_json_surfaces_warning", any("Failed to parse override file" in w for w in s_corrupt.config_warnings))
            check("s7_corrupted_json_falls_back_to_env", s_corrupt.llm_model == "env-model")

            # Non-dict override file handling
            override_path.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
            s_nondict = Settings.load()
            check("s7_nondict_json_surfaces_warning", any("expected JSON object" in w for w in s_nondict.config_warnings))
        finally:
            os.environ.clear()
            os.environ.update(saved_env)


def test_s7_an_override_cannot_change_the_token() -> None:
    import json
    import tempfile

    # Test token override rejection and non-Settings runtime keys preservation
    with tempfile.TemporaryDirectory() as tmp_t_dir:
        (Path(tmp_t_dir) / "env_override.json").write_text(json.dumps({
            "TG_BOT_TOKEN": "9999:hacked_token",
            "BOT_LOCALE": "en-US",
            "UID_ALIASES": '{"123": "hero"}',
        }), encoding="utf-8")
        saved_d = os.environ.get("DATA_DIR")
        saved_tok = os.environ.get("TG_BOT_TOKEN")
        saved_loc = os.environ.get("BOT_LOCALE")
        saved_uid = os.environ.get("UID_ALIASES")
        try:
            os.environ["DATA_DIR"] = tmp_t_dir
            os.environ["TG_BOT_TOKEN"] = "1111:legit_token"
            s_tok = Settings.load()
            check("s7_token_override_strictly_prohibited", s_tok.tg_bot_token == "1111:legit_token")
            check("s7_token_override_warning_generated", any("Prohibited security override key" in w for w in s_tok.config_warnings))
            check("s7_runtime_key_bot_locale_preserved", os.environ.get("BOT_LOCALE") == "en-US")
            check("s7_runtime_key_uid_aliases_preserved", os.environ.get("UID_ALIASES") == '{"123": "hero"}')
            check("s7_runtime_key_tracked_in_sources", s_tok.config_sources.get("BOT_LOCALE") is not None)
        finally:
            if saved_d: os.environ["DATA_DIR"] = saved_d
            else: os.environ.pop("DATA_DIR", None)
            if saved_tok: os.environ["TG_BOT_TOKEN"] = saved_tok
            else: os.environ.pop("TG_BOT_TOKEN", None)
            if saved_loc: os.environ["BOT_LOCALE"] = saved_loc
            else: os.environ.pop("BOT_LOCALE", None)
            if saved_uid: os.environ["UID_ALIASES"] = saved_uid
            else: os.environ.pop("UID_ALIASES", None)


def test_s7_the_backup_search_is_off_by_default() -> None:
    """Another company gets her search words only when the owner turns the backup search on."""
    import json
    import tempfile
    from unittest.mock import patch

    for raw, want in ((None, False), ("", False), ("false", False), ("true", True)):
        with patch.dict(os.environ, {} if raw is None else {"SEARCH_BACKUP_ENABLED": raw}):
            if raw is None:
                os.environ.pop("SEARCH_BACKUP_ENABLED", None)
            check(f"s7_search_backup_{raw}", Settings.load().search_backup_enabled is want, raw)
    with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"DATA_DIR": folder, "SEARCH_BACKUP_ENABLED": "false"}):
        Path(folder, "env_override.json").write_text(json.dumps({"SEARCH_BACKUP_ENABLED": True}), encoding="utf-8")
        check("s7_search_backup_in_the_override_file", Settings.load().search_backup_enabled is True)


def test_s7_the_timeout_settings() -> None:
    # Test EMBEDDING_TIMEOUT_SECONDS configuration loading and clamping (OPT-06)
    saved_emb_to = os.environ.get("EMBEDDING_TIMEOUT_SECONDS")
    try:
        os.environ["EMBEDDING_TIMEOUT_SECONDS"] = "1.5"
        s_emb = Settings.load()
        check("s7_embedding_timeout_seconds_loaded", s_emb.embedding_timeout_seconds == 1.5)

        # Test out-of-range clamping fallback
        os.environ["EMBEDDING_TIMEOUT_SECONDS"] = "999.0"
        s_emb_clamp = Settings.load()
        check("s7_embedding_timeout_seconds_clamped_default", s_emb_clamp.embedding_timeout_seconds == 2.0)
    finally:
        if saved_emb_to: os.environ["EMBEDDING_TIMEOUT_SECONDS"] = saved_emb_to
        else: os.environ.pop("EMBEDDING_TIMEOUT_SECONDS", None)

    # Test LLM_TOTAL_TIMEOUT configuration loading and clamping
    saved_llm_tt = os.environ.get("LLM_TOTAL_TIMEOUT")
    try:
        os.environ["LLM_TOTAL_TIMEOUT"] = "120.5"
        st_custom = Settings.load()
        check("s7_llm_total_timeout_custom_loaded", st_custom.llm_total_timeout == 120.5)

        os.environ["LLM_TOTAL_TIMEOUT"] = "1.0"  # below min 5.0 -> clamped to default 90.0
        st_clamp_low = Settings.load()
        check("s7_llm_total_timeout_clamped_low", st_clamp_low.llm_total_timeout == 90.0)

        os.environ["LLM_TOTAL_TIMEOUT"] = "500.0"  # above max 300.0 -> clamped to default 90.0
        st_clamp_high = Settings.load()
        check("s7_llm_total_timeout_clamped_high", st_clamp_high.llm_total_timeout == 90.0)
    finally:
        if saved_llm_tt: os.environ["LLM_TOTAL_TIMEOUT"] = saved_llm_tt
        else: os.environ.pop("LLM_TOTAL_TIMEOUT", None)

    # Primary first (2026-11-13): no cooldown by default, and LLM_PRIMARY_WAIT
    # from 3 s to LLM_TIMEOUT (default: LLM_TIMEOUT).
    from app.config import ALLOWED_CONFIG_KEYS
    names = ("LLM_TIMEOUT", "LLM_PRIMARY_WAIT", "LLM_FALLBACK_COOLDOWN")
    saved = {n: os.environ.get(n) for n in names}
    try:
        for n in names:
            os.environ.pop(n, None)
        st = Settings.load()
        check("s7_llm_fallback_cooldown_default_0", st.llm_fallback_cooldown == 0, st.llm_fallback_cooldown)
        check("s7_llm_primary_wait_default_is_llm_timeout", st.llm_primary_wait == st.llm_timeout == 60.0,
              (st.llm_primary_wait, st.llm_timeout))
        os.environ["LLM_TIMEOUT"] = "30"
        check("s7_llm_primary_wait_follows_llm_timeout", Settings.load().llm_primary_wait == 30.0)
        os.environ["LLM_FALLBACK_COOLDOWN"] = "300"
        check("s7_llm_fallback_cooldown_300_kept", Settings.load().llm_fallback_cooldown == 300)
        for raw, want in (("12", 12.0), ("3", 3.0), ("30", 30.0), ("2.9", 30.0), ("31", 30.0), ("nan", 30.0),
                          ("1e999", 30.0), ("soon", 30.0)):
            os.environ["LLM_PRIMARY_WAIT"] = raw
            got = Settings.load().llm_primary_wait
            check(f"s7_llm_primary_wait_{raw}", got == want, (raw, got))
        check("s7_llm_primary_wait_can_be_overridden", "LLM_PRIMARY_WAIT" in ALLOWED_CONFIG_KEYS)
    finally:
        for n, v in saved.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v

    # LLM_IMAGE_TIMEOUT: the limit of one attempt of a request with an image part.
    saved_img = os.environ.get("LLM_IMAGE_TIMEOUT")
    try:
        os.environ.pop("LLM_IMAGE_TIMEOUT", None)
        check("s7_llm_image_timeout_default_60", Settings.load().llm_image_timeout == 60.0)
        for raw, want in (("45", 45.0), ("5", 5.0), ("300", 300.0), ("4.9", 60.0), ("301", 60.0), ("nan", 60.0),
                          ("1e999", 60.0), ("soon", 60.0), ("-30", 60.0)):
            os.environ["LLM_IMAGE_TIMEOUT"] = raw
            got = Settings.load().llm_image_timeout
            check(f"s7_llm_image_timeout_{raw}", got == want, (raw, got))
        check("s7_llm_image_timeout_can_be_overridden", "LLM_IMAGE_TIMEOUT" in ALLOWED_CONFIG_KEYS)
    finally:
        if saved_img is None:
            os.environ.pop("LLM_IMAGE_TIMEOUT", None)
        else:
            os.environ["LLM_IMAGE_TIMEOUT"] = saved_img


def _load_example_env(env_path: Path) -> dict[str, str]:
    """The settings of .env.example as an environment: each assignment that has a value."""
    return {k: str(v["value"]) for k, v in parse_env_example(env_path).items() if str(v["value"])}


def test_s8_env_example_is_a_start_file() -> None:
    print("--- Section 8: .env.example as a first start file ---")
    import tempfile

    import app.config as config_mod

    env_path = Path(ROOT) / ".env.example"
    env_info = parse_env_example(env_path)
    ordered = sorted(env_info, key=lambda k: int(env_info[k]["line_no"]))
    required = ["TG_BOT_TOKEN", "LLM_API_KEY", "ALLOWED_CHAT_IDS"]
    check("s8_required_are_the_first_three", ordered[:3] == required, ordered[:3])
    check("s8_required_have_no_value", all(env_info[k]["value"] == "" for k in required), [env_info[k]["value"] for k in required])
    check("s8_required_have_a_source_comment", all(env_info[k]["comments"] for k in required))
    check("s8_required_block_is_marked", "REQUIRED" in " ".join(str(c) for c in env_info["TG_BOT_TOKEN"]["comments"]))
    check("s8_persona_names_have_no_locale_text", env_info["BOT_NAMES"]["value"] == "" and env_info["SELF_LOOK"]["value"] == "")

    # Every setting that the runtime lets the owner override has a line in the example
    # (ACK_REACTIONS is the plural alias of ACK_REACTION).
    allowed_missing = sorted(
        k for k in config_mod.ALLOWED_CONFIG_KEYS if k not in env_info and FIELD_TO_ENV_ALIASES.get(k, k) not in env_info
    )
    check("s8_each_overridable_key_is_in_the_example", allowed_missing == [], allowed_missing)

    saved_env = dict(os.environ)
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    cap = _Capture(logging.WARNING)
    config_mod.log.addHandler(cap)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ.clear()
            os.environ.update(_load_example_env(env_path))
            os.environ.update(
                {"TG_BOT_TOKEN": "987654:NotAPlaceholderTokenValue", "LLM_API_KEY": "fake_key", "ALLOWED_CHAT_IDS": "*", "DATA_DIR": tmp}
            )
            s = Settings.load()
            check("s8_example_with_required_values_validates", s.validate() == [], s.validate())
            check("s8_example_loads_with_no_rejected_value", Settings.log_rejected() == 0)
            check("s8_example_loads_with_no_warning", records == [], [r.getMessage() for r in records])
            check("s8_example_has_no_config_warning", s.config_warnings == (), s.config_warnings)
            os.environ["TG_BOT_TOKEN"] = ""
            os.environ["ALLOWED_CHAT_IDS"] = ""
            blank = Settings.load().validate()
            check("s8_example_without_required_values_is_refused", len(blank) >= 2, blank)
    finally:
        config_mod.log.removeHandler(cap)
        os.environ.clear()
        os.environ.update(saved_env)


def test_s9_placeholders_and_feature_names() -> None:
    print("--- Section 9: placeholder secrets and the feature list ---")
    import time

    base = dataclasses.replace(Settings.load(), allowed_chat_ids=frozenset({-100123}))
    ok = dataclasses.replace(base, tg_bot_token="987654:NotAPlaceholderTokenValue", llm_api_key="fake_key")
    check("s9_real_looking_values_pass", ok.validate() == [], ok.validate())
    for shape in ("123456:ABC-DEF...", "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11", "your_token_here", "<your-token>", "changeme"):
        started = time.monotonic()
        problems = dataclasses.replace(ok, tg_bot_token=shape).validate()
        elapsed = time.monotonic() - started
        check(f"s9_token_placeholder_refused[{shape}]", len(problems) == 1 and "TG_BOT_TOKEN" in problems[0] and "@BotFather" in problems[0], problems)
        check(f"s9_token_placeholder_is_not_printed[{shape}]", all(shape not in p for p in problems), problems)
        check(f"s9_token_placeholder_refused_in_under_1_s[{shape}]", elapsed < 1.0, elapsed)
    for shape in ("sk-xxxxxxxxxxxxxxxxxxxxxxxx", "sk-...", "your_api_key_here", "xxxx"):
        problems = dataclasses.replace(ok, llm_api_key=shape).validate()
        check(f"s9_key_placeholder_refused[{shape}]", len(problems) == 1 and "LLM_API_KEY" in problems[0], problems)
        check(f"s9_key_placeholder_is_not_printed[{shape}]", all(shape not in p for p in problems), problems)

    off = dataclasses.replace(
        base,
        tools_enabled=False, searxng_base_url="", stt_base_url="", memory_vector_enabled=False, embedding_base_url="",
        diary_enabled=False, cocoa_enabled=False, room_enabled=False, world_enabled=False, hobby_enabled=False,
        proactive_enabled=False, sticker_enabled=False, vision_enabled=False, planner_enabled=False,
    )
    on_names, off_names = off.feature_names()
    check("s9_features_all_off", on_names == [] and "web_search" in off_names and "world" in off_names, (on_names, off_names))
    on = dataclasses.replace(
        off,
        tools_enabled=True, searxng_base_url="http://search:8080", stt_base_url="http://stt:8080/v1",
        memory_vector_enabled=True, embedding_base_url="http://embed:8080/v1", diary_enabled=True, world_enabled=True,
        hobby_enabled=True, proactive_enabled=True, sticker_enabled=True,
    )
    on_names, off_names = on.feature_names()
    check(
        "s9_features_on_names",
        on_names == ["web_search", "speech_to_text", "embeddings", "stickers", "diary", "world", "hobby", "proactive"],
        on_names,
    )
    check("s9_features_off_names", off_names == ["vision", "planner", "cocoa", "report_bug", "voice_reply", "room"], off_names)
    # A service URL without its switch is not a feature that is on.
    half = dataclasses.replace(off, searxng_base_url="http://search:8080", embedding_base_url="http://embed:8080/v1")
    check("s9_url_without_switch_is_off", "web_search" in half.feature_names()[1] and "embeddings" in half.feature_names()[1])


def test_s10_model_key_for_each_use() -> None:
    print("--- Section 10: a model key for each use ---")
    names = {
        "LLM_API_KEY_REPLY": "llm_api_key_reply", "LLM_API_KEY_VISION": "llm_api_key_vision",
        "LLM_API_KEY_BACKGROUND": "llm_api_key_background", "LLM_API_KEY_WORLD": "llm_api_key_world",
    }
    saved = {n: os.environ.get(n) for n in names}
    try:
        for n in names:
            os.environ.pop(n, None)
        st = Settings.load()
        check("s10_keys_by_use_default_empty", all(getattr(st, f) == "" for f in names.values()),
              [getattr(st, f) == "" for f in names.values()])
        for n, f in names.items():
            os.environ[n] = f"  sk-test-{f}  "
            check(f"s10_{n}_is_read_and_stripped", getattr(Settings.load(), f) == f"sk-test-{f}")
            os.environ[n] = "   "
            check(f"s10_{n}_blank_is_empty", getattr(Settings.load(), f) == "")
            os.environ.pop(n, None)
    finally:
        for n, v in saved.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v


def test_s12_the_world_model_setting() -> None:
    print("--- Section 12: WORLD_MODEL_PROVIDER ---")
    names = ("WORLD_MODEL_PROVIDER", "ANTHROPIC_API_KEY")
    saved = {n: os.environ.get(n) for n in names}
    problems = lambda s: [p for p in s.validate() if "WORLD_MODEL_PROVIDER" in p]  # noqa: E731
    try:
        for n in names:
            os.environ.pop(n, None)
        st = Settings.load()
        check("s12_off_by_default", st.world_model_provider == "" and problems(st) == [], st.world_model_provider)
        os.environ.update({"WORLD_MODEL_PROVIDER": " Anthropic ", "ANTHROPIC_API_KEY": "sk-ant-test-key"})
        st = Settings.load()
        check("s12_value_is_read", st.world_model_provider == "anthropic" and problems(st) == [], st.world_model_provider)
        check("s12_needs_a_key", len(problems(dataclasses.replace(st, anthropic_api_key=""))) == 1)
        check("s12_unknown_provider_invalid", len(problems(dataclasses.replace(st, world_model_provider="x"))) == 1)
    finally:
        for n, v in saved.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v


def test_s11_the_reply_model_settings() -> None:
    print("--- Section 11: the reply model settings (REPLY_PROVIDER) ---")
    import json
    import tempfile

    from app.config import ALLOWED_CONFIG_KEYS

    names = ("REPLY_PROVIDER", "REPLY_MODEL", "REPLY_EFFORT", "ANTHROPIC_API_KEY", "ANTHROPIC_WORKSPACE_ID", "REPLY_MODEL_FOR")
    saved = {n: os.environ.get(n) for n in names}
    reply_problems = lambda s: [p for p in s.validate() if "REPLY_" in p]  # noqa: E731
    try:
        for n in names:
            os.environ.pop(n, None)
        st = Settings.load()
        check("s11_off_by_default", (st.reply_provider, st.reply_model, st.reply_effort, st.anthropic_api_key)
              == ("", "", "low", ""), (st.reply_provider, st.reply_effort))
        check("s11_default_is_valid", reply_problems(st) == [], reply_problems(st))
        os.environ.update({"REPLY_PROVIDER": " Anthropic ", "ANTHROPIC_API_KEY": " sk-ant-test-key ", "REPLY_EFFORT": "Medium"})
        st = Settings.load()
        check("s11_values_are_read", (st.reply_provider, st.anthropic_api_key, st.reply_effort)
              == ("anthropic", "sk-ant-test-key", "medium"), (st.reply_provider, st.reply_effort))
        check("s11_anthropic_with_key_is_valid", reply_problems(st) == [], reply_problems(st))
        check("s11_anthropic_needs_a_key", len(reply_problems(dataclasses.replace(st, anthropic_api_key=""))) == 1)
        check("s11_unknown_provider_invalid", len(reply_problems(dataclasses.replace(st, reply_provider="openai"))) == 1)
        check("s11_unknown_effort_invalid", len(reply_problems(dataclasses.replace(st, reply_effort="none"))) == 1)
        # REPLY_MODEL_FOR: direct by default; all is read in any case; a different word is refused.
        check("s11_reply_model_for_default", st.reply_model_for == "direct", st.reply_model_for)
        os.environ["REPLY_MODEL_FOR"] = " All "
        check("s11_reply_model_for_is_read", Settings.load().reply_model_for == "all", Settings.load().reply_model_for)
        os.environ["REPLY_MODEL_FOR"] = ""
        check("s11_reply_model_for_empty_is_direct", Settings.load().reply_model_for == "direct")
        os.environ["REPLY_MODEL_FOR"] = "joins"
        bad = Settings.load()
        check("s11_reply_model_for_unknown_invalid", bad.reply_model_for == "joins"
              and [x for x in bad.validate() if "REPLY_MODEL_FOR" in x] == ["REPLY_MODEL_FOR must be direct or all"],
              bad.validate())
        check("s11_reply_model_for_can_change_at_run_time", "REPLY_MODEL_FOR" in ALLOWED_CONFIG_KEYS)
        # The workspace of the key can come from env_override.json, as the key can.
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "env_override.json").write_text(
                json.dumps({"ANTHROPIC_WORKSPACE_ID": "wrkspc_test01"}), encoding="utf-8")
            saved_dir = os.environ.get("DATA_DIR")
            os.environ["DATA_DIR"] = tmp
            try:
                st = Settings.load()
            finally:
                if saved_dir is None:
                    os.environ.pop("DATA_DIR", None)
                else:
                    os.environ["DATA_DIR"] = saved_dir
        check("s11_workspace_from_the_override_file", st.anthropic_workspace_id == "wrkspc_test01"
              and "ANTHROPIC_WORKSPACE_ID" in st.config_sources, (st.anthropic_workspace_id, st.config_warnings[-1:]))
        check("s11_can_be_overridden", set(names) <= set(ALLOWED_CONFIG_KEYS))
    finally:
        for n, v in saved.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v


@contextlib.contextmanager
def _s13_table():
    """Section 13: no row of the table in the environment, and a data folder of its own."""
    import tempfile
    from types import SimpleNamespace

    from app import settings_table as table

    names = [row.key for row in table.TABLE]
    saved = {n: os.environ.get(n) for n in [*names, "DATA_DIR", "PROACTIVE_SELF_COOLDOWN"]}
    real_validate = Settings.validate

    def fresh():
        llm = SimpleNamespace(max_tokens=0)
        fills: list[int] = []
        store = SimpleNamespace(memories=SimpleNamespace(set_recent_fill=fills.append))
        ctx = SimpleNamespace(settings=Settings.load(), llm=llm, store=store,
                              proactive=SimpleNamespace(settings=None), follow_up=SimpleNamespace(settings=None))
        return ctx, fills

    def with_a_problem(self):
        # Only the settings with the new value have the problem, as a real check of the start.
        return real_validate(self) + (["a synthetic problem"] if self.hobby_per_day == 5 else [])

    try:
        for n in [*names, "PROACTIVE_SELF_COOLDOWN"]:
            os.environ.pop(n, None)
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["DATA_DIR"] = tmp
            yield SimpleNamespace(table=table, names=names, path=Path(tmp) / "env_override.json", fresh=fresh,
                                  real_validate=real_validate, with_a_problem=with_a_problem)
    finally:
        for n, v in saved.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v


def _s13_wanted(row, now):
    """A value of the row that is not the value of now: (the text for `change`, the value that `Settings` gets)."""
    if row.kind == "bool":
        return ("false", False) if now else ("true", True)
    if row.kind == "int":
        value = int(row.low) if now != int(row.low) else int(row.low) + 1
        return str(value), value
    if row.kind == "float":
        value = round((row.low + row.high) / 2 + 0.25 * (row.high - row.low), 3)
        return str(value), value
    if row.kind == "choice":
        value = next(c for c in row.choices if c != now)
        return value, value
    if row.kind == "text":
        return "Europe/Berlin", "Europe/Berlin"
    return "reply,tools", ("reply", "tools")


def test_s13_each_row_changes_and_resets() -> None:
    """`settings_table.change()` stores a change in `env_override.json`, the new value
    comes from the loader of the start (`Settings.load`), a live row changes the running settings, and a value
    that is not valid changes nothing."""
    print("--- Section 13: the settings table ---")
    import json

    from app.config import ALLOWED_CONFIG_KEYS

    with _s13_table() as env:
        table, path, fresh = env.table, env.path, env.fresh
        names = env.names
        check("s13_no_secret_and_no_id_list_in_the_table",
              not [n for n in names if any(part in n for part in ("_KEY", "BOT_TOKEN", "_IDS", "_DIR", "_URL", "ALIASES"))], names)
        check("s13_each_row_is_an_override_name", all(n in ALLOWED_CONFIG_KEYS for n in names) and len(set(names)) == len(names))
        check("s13_each_row_has_a_field_of_settings",
              not [row.key for row in table.TABLE if row.field not in {f.name for f in dataclasses.fields(Settings)}])

        # 1. Each row: the change is in the file, and the loader of the start gives the value.
        for row in table.TABLE:
            path.unlink(missing_ok=True)
            os.environ.pop(row.key, None)
            ctx, fills = fresh()
            start = getattr(ctx.settings, row.field)
            text, value = _s13_wanted(row, start)
            got = table.change(ctx, row.key, text, by=111)
            loaded = getattr(Settings.load(), row.field)
            in_file = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            check(f"s13_{row.key}_changes_its_field", got.ok and got.value == value and loaded == value and start != value
                  and row.key in in_file, f"{got} loaded={loaded!r} start={start!r} file={in_file}")
            running = getattr(ctx.settings, row.field)
            check(f"s13_{row.key}_live_is_{row.live}", got.live is row.live and running == (value if row.live else start),
                  f"running={running!r}")
            # 2. The removal of the override gives the value of before.
            back = table.reset(ctx, row.key, by=111)
            in_file = json.loads(path.read_text(encoding="utf-8"))
            check(f"s13_{row.key}_reset", back.ok and back.value == start and getattr(Settings.load(), row.field) == start
                  and row.key not in in_file and os.environ.get(row.key) is None, f"{back} file={in_file}")


def test_s13_live_rows_and_refused_values() -> None:
    """A live row reaches the parts that keep a copy; a value that is not valid changes nothing."""
    from unittest.mock import patch

    with _s13_table() as env:
        table, path, fresh = env.table, env.path, env.fresh
        with_a_problem = env.with_a_problem
        # 3. The live rows also reach the parts that keep a copy.
        path.unlink(missing_ok=True)
        ctx, fills = fresh()
        table.change(ctx, "LLM_MAX_TOKENS", "512")
        table.change(ctx, "MEMORY_RECENT_FILL", "4")
        check("s13_live_reaches_the_client_the_store_and_the_worker",
              ctx.llm.max_tokens == 512 and fills == [4] and ctx.proactive.settings is ctx.settings
              and ctx.follow_up.settings is ctx.settings
              and ctx.settings.llm_max_tokens == 512 and ctx.settings.memory_recent_fill == 4,
              f"{ctx.llm.max_tokens} {fills}")
        # The real model client: the next request after a live change asks for the new limit.
        import asyncio
        from unittest.mock import MagicMock

        from app.llm import LLMClient

        client = LLMClient(api_key="synthetic", base_url="http://127.0.0.1:9/v1", model="synthetic-model")
        sent: list[dict] = []

        async def post(_url, json=None, **_kw):
            sent.append(json)
            return MagicMock(status_code=200, json=lambda: {"choices": [{"message": {"content": "ok"}}], "usage": {}})

        client._primary._client.post = post
        path.unlink(missing_ok=True)
        ctx, _ = fresh()
        ctx.llm = client
        table.change(ctx, "LLM_MAX_TOKENS", "777")

        async def one_request():
            try:
                return await client.chat([{"role": "user", "content": "s827"}], thinking=False)
            finally:
                await client.aclose()

        answer = asyncio.run(one_request())
        check("s13_live_token_limit_reaches_the_next_request", answer == "ok" and [p.get("max_tokens") for p in sent] == [777],
              [p.get("max_tokens") for p in sent])

        # 4. A value that is not a value of the row changes nothing, and the file is the same.
        before = path.read_text(encoding="utf-8")
        for key, bad in (("LLM_MAX_TOKENS", "8"), ("LLM_MAX_TOKENS", "1e999"), ("LLM_MAX_TOKENS", "64.5"),
                         ("LLM_MAX_TOKENS", "many"), ("STICKER_AUTO_CHANCE", "1.5"), ("STICKER_AUTO_CHANCE", "nan"),
                         ("PROACTIVE_ENABLED", "maybe"), ("REPLY_MODEL_FOR", "joins"), ("DEBUG_TOPICS", "a\nb"),
                         ("DEBUG_TOPICS", "x" * 201), ("DEBUG_TOPICS", "nonsense"), ("DEBUG_TOPICS", "reply,reply"),
                         ("DEBUG_TOPICS", ""), ("HOBBY_PER_DAY", None), ("HOBBY_PER_DAY", [4]),
                         ("LLM_API_KEY", "sk-test"), ("OWNER_IDS", "1"), ("NO_SUCH", "1")):
            got = table.change(ctx, key, bad)
            check(f"s13_refuses_{key}_{str(bad)[:6]!r}", not got.ok and bool(got.problem) and path.read_text(encoding="utf-8") == before,
                  f"{got}")
        check("s13_a_choice_is_read_in_any_case", table.change(ctx, "LOG_LEVEL", "debug").value == "DEBUG")
        table.reset(ctx, "LOG_LEVEL")

        # 5. A value that the check of the start refuses: nothing changes, and the environment is as before.
        before = path.read_text(encoding="utf-8")
        with patch.object(Settings, "validate", with_a_problem):
            got = table.change(ctx, "HOBBY_PER_DAY", "5")
        check("s13_a_refused_start_check_undoes_the_change", not got.ok and got.problem == "a synthetic problem"
              and path.read_text(encoding="utf-8") == before and os.environ.get("HOBBY_PER_DAY") is None
              and Settings.load().hobby_per_day != 5, f"{got}")


def test_s13_the_environment_and_the_limits_of_the_rows() -> None:
    """A value of the environment comes back, and the limits of the rows are limits of the loader."""
    from unittest.mock import patch

    with _s13_table() as env:
        table, path, fresh = env.table, env.path, env.fresh
        # 6. A value of the environment comes back when the override is removed.
        path.unlink(missing_ok=True)
        os.environ["HOBBY_PER_DAY"] = "2"
        ctx, fills = fresh()
        table.change(ctx, "HOBBY_PER_DAY", "6")
        check("s13_override_wins_over_the_environment", Settings.load().hobby_per_day == 6)
        table.reset(ctx, "HOBBY_PER_DAY")
        check("s13_reset_gives_the_environment_value", os.environ.get("HOBBY_PER_DAY") == "2" and Settings.load().hobby_per_day == 2,
              os.environ.get("HOBBY_PER_DAY"))
        os.environ.pop("HOBBY_PER_DAY", None)

        # 6b. The highest value of each number row is a value that the loader takes.
        # The idle time cannot be more than her cooldown (a check of the start for 2 settings), so the
        # cooldown is at its highest value for this loop.
        os.environ["PROACTIVE_SELF_COOLDOWN"] = "86400"
        for row in table.TABLE:
            if row.kind in ("int", "float"):
                path.unlink(missing_ok=True)
                os.environ.pop(row.key, None)
                ctx, fills = fresh()
                top = int(row.high) if row.kind == "int" else float(row.high)
                got = table.change(ctx, row.key, str(top))
                check(f"s13_{row.key}_takes_its_highest_value", got.ok and got.value == top and getattr(Settings.load(), row.field) == top,
                      f"{got}")
                table.reset(ctx, row.key)
        os.environ.pop("PROACTIVE_SELF_COOLDOWN", None)
        # A check of the start for 2 settings refuses a value of the table, with its reason.
        path.unlink(missing_ok=True)
        ctx, fills = fresh()
        got = table.change(ctx, "PROACTIVE_IDLE_SECONDS", "86400")
        check("s13_a_rule_of_2_settings_is_told", not got.ok and "PROACTIVE_SELF_COOLDOWN" in got.problem and not path.exists(), f"{got}")
        # A row with a limit that is wider than the limit of the loader: the change is refused, not stored.
        path.unlink(missing_ok=True)
        ctx, fills = fresh()
        wide = dataclasses.replace(table.BY_KEY["HOBBY_PER_DAY"], high=99)
        with patch.dict(table.BY_KEY, {"HOBBY_PER_DAY": wide}):
            got = table.change(ctx, "HOBBY_PER_DAY", "50")
        check("s13_a_value_that_the_loader_does_not_take_is_refused", not got.ok and "loader" in got.problem
              and not path.exists() and os.environ.get("HOBBY_PER_DAY") is None, f"{got} exists={path.exists()}")


def test_s13_a_removal_and_the_override_file() -> None:
    """A removal with no override, a refused removal or change, and the mode and the names of the file."""
    import json
    from unittest.mock import patch

    with _s13_table() as env:
        table, path, fresh = env.table, env.path, env.fresh
        real_validate, with_a_problem = env.real_validate, env.with_a_problem
        ctx, fills = fresh()
        # No override to remove: nothing is written, and no line tells a change.
        lines: list[str] = []

        class Keep(logging.Handler):
            def emit(self, record):
                lines.append(record.getMessage())

        keep = Keep()
        table.log.addHandler(keep)
        was_level = table.log.level
        table.log.setLevel(logging.INFO)
        try:
            ctx.settings = dataclasses.replace(ctx.settings, llm_max_tokens=2048)
            got = table.reset(ctx, "LLM_MAX_TOKENS")
            check("s13_reset_with_no_override_changes_nothing", got.ok and not path.exists() and ctx.settings.llm_max_tokens == 2048
                  and not [x for x in lines if x.startswith("Setting changed")], f"{got} {lines}")
            table.change(ctx, "DEBUG_TOPICS", "reply, Tools", by=111)
            check("s13_one_line_for_a_change", [x for x in lines if x.startswith("Setting changed")]
                  == ["Setting changed key=DEBUG_TOPICS value=('reply', 'tools') live=False override=set by=111"], lines)
            table.reset(ctx, "DEBUG_TOPICS")
        finally:
            table.log.removeHandler(keep)
            table.log.setLevel(was_level)
        # A removal that the start check refuses is undone, and the value of the environment is not lost.
        path.unlink(missing_ok=True)
        os.environ["HOBBY_PER_DAY"] = "2"
        ctx, fills = fresh()
        table.change(ctx, "HOBBY_PER_DAY", "6")
        ctx.settings = Settings.load()  # as after a restart: the running settings have the 6

        def refuses_two(self):
            return real_validate(self) + (["a synthetic problem"] if self.hobby_per_day == 2 else [])

        with patch.object(Settings, "validate", refuses_two):
            got = table.reset(ctx, "HOBBY_PER_DAY")
        check("s13_a_refused_removal_keeps_the_override", not got.ok and json.loads(path.read_text(encoding="utf-8")).get("HOBBY_PER_DAY") == "6"
              and Settings.load().hobby_per_day == 6, f"{got}")
        table.change(ctx, "COCOA_ENABLED", "true")
        got = table.reset(ctx, "HOBBY_PER_DAY")
        check("s13_the_removal_after_it_gives_the_environment_value", got.ok and got.value == 2 and os.environ.get("HOBBY_PER_DAY") == "2",
              f"{got} env={os.environ.get('HOBBY_PER_DAY')}")
        # A name that is in the file with no value (null): the file did not change the environment, so it stays.
        path.write_text(json.dumps({"HOBBY_PER_DAY": None}), encoding="utf-8")
        ctx, fills = fresh()
        got = table.reset(ctx, "HOBBY_PER_DAY")
        check("s13_a_null_in_the_file_does_not_remove_the_environment_value", got.ok and os.environ.get("HOBBY_PER_DAY") == "2"
              and Settings.load().hobby_per_day == 2, f"{got} env={os.environ.get('HOBBY_PER_DAY')}")
        os.environ.pop("HOBBY_PER_DAY", None)
        # A refused change with no file before it leaves no file.
        path.unlink(missing_ok=True)
        ctx, fills = fresh()
        with patch.object(Settings, "validate", with_a_problem):
            got = table.change(ctx, "HOBBY_PER_DAY", "5")
        check("s13_a_refused_change_leaves_no_new_file", not got.ok and not path.exists(), f"{got} exists={path.exists()}")
        # The undo cannot write the file: the caller gets a result (no exception), and the environment is as before.
        path.write_text(json.dumps({"COCOA_ENABLED": "true"}), encoding="utf-8")
        ctx, fills = fresh()
        real_write, writes = table._write, []

        def second_write_fails(target, data):
            writes.append(1)
            if len(writes) == 2:
                raise OSError("synthetic")
            return real_write(target, data)

        with patch.object(Settings, "validate", with_a_problem), patch.object(table, "_write", second_write_fails), \
                patch("logging.Logger.error") as errors:
            got = table.change(ctx, "HOBBY_PER_DAY", "5")
        check("s13_an_undo_that_is_not_written_is_told", not got.ok and "not put back" in got.problem and errors.call_count == 1
              and os.environ.get("HOBBY_PER_DAY") is None, f"{got} errors={errors.call_count}")
        # The file keeps its mode, and a new file is for the owner of the process only.
        path.write_text(json.dumps({}), encoding="utf-8")
        os.chmod(path, 0o644)
        table.change(ctx, "COCOA_ENABLED", "true")
        check("s13_the_file_keeps_its_mode", (os.stat(path).st_mode & 0o777) == 0o644, oct(os.stat(path).st_mode & 0o777))
        path.unlink()
        table.change(ctx, "COCOA_ENABLED", "true")
        check("s13_a_new_file_has_mode_600", (os.stat(path).st_mode & 0o777) == 0o600, oct(os.stat(path).st_mode & 0o777))
        # (The old `config_override` rows at the start: `test_s13_the_old_rows_move_once`.)
        os.environ.pop("LLM_MAX_TOKENS", None)
        os.environ.pop("COCOA_ENABLED", None)

        # 7. A file that is not a JSON object is not written over.
        path.write_text("[1, 2]", encoding="utf-8")
        got = table.change(ctx, "HOBBY_PER_DAY", "4")
        check("s13_a_bad_file_is_not_written_over", not got.ok and path.read_text(encoding="utf-8") == "[1, 2]", f"{got}")
        check("s13_overridden_of_a_bad_file_is_empty", table.overridden(ctx.settings) == frozenset())
        path.write_text(json.dumps({"BOT_NAMES": "Nami", "HOBBY_PER_DAY": "4"}), encoding="utf-8")
        check("s13_overridden_names_only_the_rows", table.overridden(ctx.settings) == frozenset({"HOBBY_PER_DAY"}))
        got = table.change(ctx, "COCOA_ENABLED", "true")
        kept = json.loads(path.read_text(encoding="utf-8"))
        check("s13_other_names_of_the_file_stay", got.ok and kept.get("BOT_NAMES") == "Nami" and kept.get("COCOA_ENABLED") == "true", kept)


def _key_file(key_file: Path) -> dict:
    """The provider key file as {provider: key}, with no host; {} with no file."""
    import json

    if not key_file.exists():
        return {}
    return {name: entry["key"] if isinstance(entry, dict) else entry for name, entry in json.loads(key_file.read_text(encoding="utf-8")).items()}


def _key_hosts(key_file: Path) -> dict:
    """The host of each bound key of the provider key file."""
    import json

    data = json.loads(key_file.read_text(encoding="utf-8")) if key_file.exists() else {}
    return {name: entry.get("host") for name, entry in data.items() if isinstance(entry, dict)}


def _s14_base():
    """The owner, the member, the token, the clock and the signed `initData` of section 14."""
    from types import SimpleNamespace

    eval_dir = str(Path(__file__).resolve().parent.parent / "eval")
    if eval_dir not in sys.path:
        sys.path.insert(0, eval_dir)
    import nami_cli

    from app import control_api

    owner, member, token = 111, 222, nami_cli.API_TOKEN
    now = 1_800_000_000.0
    return SimpleNamespace(nami_cli=nami_cli, control_api=control_api, owner=owner, member=member, token=token, now=now,
                           good=nami_cli.init_data(owner, now=now), owners=frozenset({owner}))


@contextlib.contextmanager
def _s14_api(base):
    """Section 14: no row of the table in the environment, a data folder of its own, and the context of an owner."""
    import tempfile
    from types import SimpleNamespace

    from app import settings_table as table

    names = [row.key for row in table.TABLE]
    saved = {n: os.environ.get(n) for n in [*names, "DATA_DIR", "TG_BOT_TOKEN", "PANEL_URL", "PANEL_PORT"]}
    try:
        for n in names:
            os.environ.pop(n, None)
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["DATA_DIR"] = tmp
            os.environ["TG_BOT_TOKEN"] = base.token
            path = Path(tmp) / "env_override.json"
            settings = dataclasses.replace(Settings.load(), owner_ids=base.owners)
            store = SimpleNamespace(plans=SimpleNamespace(get=lambda *a, **k: None),
                                    memories=SimpleNamespace(set_recent_fill=lambda value: None))
            ctx = SimpleNamespace(settings=settings, store=store, llm=SimpleNamespace(max_tokens=0), proactive=None, follow_up=None)
            yield SimpleNamespace(ctx=ctx, path=path, names=names, table=table)
    finally:
        for n, v in saved.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v


def test_s13_the_old_rows_move_once() -> None:
    """At the start, the `config_override` rows of the old config page move into the override
    file one time. The file wins over a row, a bad row stays a row, and a later reset stays a reset."""
    import json
    import sqlite3
    from types import SimpleNamespace
    from unittest.mock import patch

    from app import config
    from app.db import Store

    with _s13_table() as env:
        table, path = env.table, env.path
        had = os.environ.pop("INTERJECT_PROBABILITY", None)
        store = Store(str(path.parent / "s818.db"))
        try:
            for key, payload in (("llm_max_tokens", "4096"), ("tokens", "2048"), ("cost_budget_daily", "0.00"),
                                 ("memory_recent_fill", "5"), ("interject", "0.40")):
                store.plans.put(table.OLD_ROW_KIND, key, payload=payload)
            path.write_text(json.dumps({"MEMORY_RECENT_FILL": "3"}), encoding="utf-8")
            # A file that is not a JSON object: nothing moves, and nothing marks the move.
            path.write_text("[1]", encoding="utf-8")
            started = table.move_old_rows(store, Settings.load())
            check("s818_a_bad_file_moves_nothing", store.plans.get(table.OLD_ROW_KIND, table.OLD_ROWS_MOVED) is None
                  and path.read_text(encoding="utf-8") == "[1]", started)
            path.write_text(json.dumps({"MEMORY_RECENT_FILL": "3"}), encoding="utf-8")
            # A write that fails: no mark, so the next start tries again.
            with patch.object(table, "_write", side_effect=OSError("synthetic")):
                table.move_old_rows(store, Settings.load())
            check("s818_a_failed_write_is_not_marked", store.plans.get(table.OLD_ROW_KIND, table.OLD_ROWS_MOVED) is None)
            started = table.move_old_rows(store, Settings.load())
            stored = json.loads(path.read_text(encoding="utf-8"))
            check("s818_the_rows_move_into_the_file", stored.get("LLM_MAX_TOKENS") == "2048" and stored.get("COST_BUDGET_DAILY") == "0.0"
                  and stored.get("MEMORY_RECENT_FILL") == "3" and "INTERJECT_PROBABILITY" in stored, stored)
            again = Settings.load()
            check("s818_the_start_has_the_values_of_the_rows", (started.llm_max_tokens, started.cost_budget_daily, started.memory_recent_fill,
                  started.interject_probability) == (again.llm_max_tokens, again.cost_budget_daily, again.memory_recent_fill,
                  again.interject_probability) == (2048, 0.0, 3, 0.40), (started, again))
            marked = store.plans.get(table.OLD_ROW_KIND, table.OLD_ROWS_MOVED) or {}
            check("s818_the_move_is_marked_and_no_row_is_deleted", marked.get("payload") == "LLM_MAX_TOKENS,INTERJECT_PROBABILITY,COST_BUDGET_DAILY"
                  and (store.plans.get(table.OLD_ROW_KIND, "tokens") or {}).get("payload") == "2048", marked)
            # A reset in the panel after the move: the next start does not move the row again.
            ctx = SimpleNamespace(settings=started, store=store, llm=None, proactive=None, follow_up=None)
            table.reset(ctx, "LLM_MAX_TOKENS")
            table.move_old_rows(store, Settings.load())
            check("s818_a_reset_stays_a_reset", "LLM_MAX_TOKENS" not in json.loads(path.read_text(encoding="utf-8")),
                  path.read_text(encoding="utf-8"))
            # A row that the table refuses stays a row; the other rows move, and the move is marked.
            fresh = Store(str(path.parent / "s818b.db"))
            try:
                path.unlink()
                fresh.plans.put(table.OLD_ROW_KIND, "budget", payload="nan")
                fresh.plans.put(table.OLD_ROW_KIND, "fill", payload="2")
                table.move_old_rows(fresh, Settings.load())
                stored = json.loads(path.read_text(encoding="utf-8"))
                check("s818_a_bad_row_is_not_moved", stored == {"MEMORY_RECENT_FILL": "2"}
                      and (fresh.plans.get(table.OLD_ROW_KIND, table.OLD_ROWS_MOVED) or {}).get("payload") == "MEMORY_RECENT_FILL", stored)
            finally:
                fresh.close()
            # A database error: the move waits for the next start.
            broken = SimpleNamespace(plans=SimpleNamespace(get=lambda kind, key: (_ for _ in ()).throw(sqlite3.OperationalError("synthetic"))))
            same = Settings.load()
            check("s818_a_database_error_changes_nothing", table.move_old_rows(broken, same) is same)
        finally:
            store.close()
            os.environ.pop("INTERJECT_PROBABILITY", None)
            for name in ("INTERJECT_PROBABILITY", "LLM_MAX_TOKENS", "COST_BUDGET_DAILY", "MEMORY_RECENT_FILL"):
                config.forget_env_before_override(name)
            if had is not None:
                os.environ["INTERJECT_PROBABILITY"] = had


def test_s13_the_join_chance_at_each_pace() -> None:
    """Each join chance button of the config page (10, 20, 25, 40 %) is stored at each
    pace from 0.10 to 3.00 in steps of 0.01, and the page shows the percent of the button after it."""
    from types import SimpleNamespace

    from app import config

    with _s13_table() as env:
        table = env.table
        had = {name: os.environ.get(name) for name in ("INTERJECT_PROBABILITY", "INTERJECT_PACE")}
        bad = []
        try:
            for step in range(10, 301):
                pace = step / 100
                os.environ["INTERJECT_PACE"] = str(pace)
                ctx = SimpleNamespace(settings=Settings.load(), store=None, llm=None, proactive=None, follow_up=None)
                for chance in (0.10, 0.20, 0.25, 0.40):
                    done = table.change_join_chance(ctx, chance)
                    if not done.ok or round(ctx.settings.interject_probability * 100) != round(chance * 100):
                        bad.append((pace, chance, done.problem))
        finally:
            for name, value in had.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            config.forget_env_before_override("INTERJECT_PROBABILITY")
        check("s823_each_button_at_each_pace", bad == [], f"{len(bad)} refused: {bad[:5]}")


def test_s14_the_init_data_check() -> None:
    """The JSON API of the control app answers an owner with a signed `initData` only, and changes a
    setting through the table."""
    import json
    from urllib.parse import urlencode

    b = _s14_base()
    nami_cli, control_api = b.nami_cli, b.control_api
    owner, member, token, now, good, owners = b.owner, b.member, b.token, b.now, b.good, b.owners
    # 1. The check of an initData, one case for each reason.
    good = nami_cli.init_data(owner, now=now)
    owners = frozenset({owner})
    check("s14_a_signed_init_data_of_an_owner_passes", control_api.check_init_data(good, token, owners, now=now) == (owner, ""),
          control_api.check_init_data(good, token, owners, now=now))
    cases = {
        "no_init_data": ("", token, owners, now),
        "not_parsed": ("a&b", token, owners, now),
        "bad_signature": (nami_cli.init_data(owner, "987654321:" + "B" * 35, now=now), token, owners, now),
        "too_old": (nami_cli.init_data(owner, age=control_api.MAX_AGE + 1, now=now), token, owners, now),
        "not_an_owner": (nami_cli.init_data(member, now=now), token, owners, now),
    }
    for reason, (data, tok, who, at) in cases.items():
        got = control_api.check_init_data(data, tok, who, now=at)
        check(f"s14_refused_{reason}", got == (0, reason), got)
    check("s14_refused_from_the_future", control_api.check_init_data(
        nami_cli.init_data(owner, age=-(control_api.CLOCK_SKEW + 5), now=now), token, owners, now=now) == (0, "too_old"), "")
    check("s14_at_the_limit_of_the_age_passes", control_api.check_init_data(
        nami_cli.init_data(owner, age=control_api.MAX_AGE - 1, now=now), token, owners, now=now)[0] == owner, "")
    # A field that is changed after the signature, a field given 2 times, and a user ID that is not a number.
    changed = good.replace("Mio", "Mia")
    check("s14_a_changed_field_is_refused", changed != good and control_api.check_init_data(changed, token, owners, now=now)[1] == "bad_signature", changed)
    check("s14_a_field_two_times_is_refused", control_api.check_init_data(good + "&auth_date=1", token, owners, now=now)[1] == "field_two_times", "")
    odd = {"auth_date": str(int(now)), "user": json.dumps({"id": True})}
    odd["hash"] = control_api.sign_init_data(odd, token)
    check("s14_a_user_id_that_is_true_is_refused", control_api.check_init_data(urlencode(odd), token, frozenset({1}), now=now)[1] == "not_an_owner", "")
    odd = {"auth_date": "1e999", "user": json.dumps({"id": owner})}
    odd["hash"] = control_api.sign_init_data(odd, token)
    check("s14_an_auth_date_that_is_not_an_int_is_refused", control_api.check_init_data(urlencode(odd), token, owners, now=now)[1] == "no_auth_date", "")
    check("s14_too_long_is_refused", control_api.check_init_data("a=" + "b" * control_api.MAX_INIT_DATA, token, owners, now=now)[1] == "no_init_data", "")
    # Text that is not ASCII, or not UTF-8 (surrogates from the HTTP layer), is refused and raises nothing.
    for name, data in {
        "a_hash_that_is_not_ascii": "auth_date=1&hash=%C3%A9",
        "a_hash_of_the_wrong_length": "auth_date=1&hash=abc",
        "a_field_with_surrogates": "auth_date=1&user=\udcff&hash=" + "0" * 64,
        "an_auth_date_of_other_digits": good.replace("auth_date=", "auth_date=%D9%A1"),
    }.items():
        try:
            got = control_api.check_init_data(data, token, owners, now=now)
        except Exception as exc:  # the check must not raise for any text
            got = (type(exc).__name__, "raised")
        check(f"s14_{name}_is_refused", got[0] == 0 and got[1] in ("bad_signature", "no_auth_date"), got)
    check("s14_no_token_is_refused", control_api.check_init_data(good, "", owners, now=now)[1] == "no_init_data", "")


def test_s14_the_routes_of_the_api() -> None:
    """The answers of the 2 routes through `Api.answer()`, the refusal lines and the request limit."""
    import json
    from types import SimpleNamespace
    from unittest.mock import patch

    b = _s14_base()
    nami_cli, control_api = b.nami_cli, b.control_api
    owner, member, now, good = b.owner, b.member, b.now, b.good
    with _s14_api(b) as env:
        ctx = env.ctx
        path, names, table = env.path, env.names, env.table
        clock = {"now": now}
        ok = {"Authorization": f"tma {good}"}

        def run() -> dict:
            out: dict = {}
            api = control_api.Api(ctx, clock=lambda: clock["now"], ticks=lambda: clock["now"])

            def ask(method: str, url: str, headers: dict | None = None, json_body=None, data: bytes | None = None):
                head = ok if headers is None else headers
                raw = data if data is not None else (b"" if json_body is None else json.dumps(json_body).encode())
                return api.answer(method, url, head.get("Authorization", ""), raw)

            as_member = {"Authorization": f"tma {nami_cli.init_data(member, now=now)}"}
            out["list"] = ask("GET", "/api/settings")
            out["no_header"] = ask("GET", "/api/settings", {})
            out["other_scheme"] = ask("GET", "/api/settings", {"Authorization": f"Bearer {good}"})
            out["member"] = ask("GET", "/api/settings", as_member)
            out["member_post"] = ask("POST", "/api/settings/COCOA_ENABLED", as_member, {"value": True})
            out["file_after_member"] = path.exists()
            out["unknown_path_no_header"] = ask("GET", "/api/nothing", {})
            out["unknown_path"] = ask("GET", "/api/nothing")
            out["wrong_method"] = ask("POST", "/api/settings", json_body={"value": 1})
            out["change"] = ask("POST", "/api/settings/cocoa_enabled", json_body={"value": True})
            out["file"] = json.loads(path.read_text(encoding="utf-8"))
            out["list_after"] = ask("GET", "/api/settings")
            out["live"] = ask("POST", "/api/settings/LLM_MAX_TOKENS", json_body={"value": 2048})
            out["bad_value"] = ask("POST", "/api/settings/LLM_MAX_TOKENS", json_body={"value": 8})
            out["no_value"] = ask("POST", "/api/settings/LLM_MAX_TOKENS", json_body={"other": 1})
            out["list_value"] = ask("POST", "/api/settings/LLM_MAX_TOKENS", json_body={"value": [1]})
            out["inf_value"] = ask("POST", "/api/settings/LLM_MAX_TOKENS", data=b'{"value": 1e999}')
            out["nan_value"] = ask("POST", "/api/settings/LLM_MAX_TOKENS", data=b'{"value": NaN}')
            out["huge_int"] = ask("POST", "/api/settings/LLM_MAX_TOKENS", data=b'{"value": 1' + b"0" * 400 + b"}")
            topics_before = path.read_text(encoding="utf-8")
            out["topics_bad_list"] = ask("POST", "/api/settings/DEBUG_TOPICS", json_body={"value": ["reply", 1]})
            out["topics_long_list"] = ask("POST", "/api/settings/DEBUG_TOPICS", json_body={"value": ["reply"] * 17})
            out["topics_file_same"] = path.read_text(encoding="utf-8") == topics_before
            out["topics_list"] = ask("POST", "/api/settings/DEBUG_TOPICS", json_body={"value": ["reply", "tools"]})
            out["topics_none"] = ask("POST", "/api/settings/DEBUG_TOPICS", json_body={"value": []})
            out["topics_file"] = json.loads(path.read_text(encoding="utf-8")).get("DEBUG_TOPICS")
            ask("POST", "/api/settings/DEBUG_TOPICS", json_body={"reset": True})
            out["not_object"] = ask("POST", "/api/settings/LLM_MAX_TOKENS", json_body=[1])
            out["not_json"] = ask("POST", "/api/settings/LLM_MAX_TOKENS", data=b"{")
            out["nested"] = ask("POST", "/api/settings/LLM_MAX_TOKENS", data=b"[" * 12000)
            out["big"] = ask("POST", "/api/settings/LLM_MAX_TOKENS", data=b"x" * (control_api.MAX_BODY + 1))
            out["unknown"] = ask("POST", "/api/settings/TG_BOT_TOKEN", json_body={"value": "x"})
            out["reset"] = ask("POST", "/api/settings/COCOA_ENABLED", json_body={"reset": True})
            out["file_after_reset"] = json.loads(path.read_text(encoding="utf-8"))
            # The limit: LIMIT requests in WINDOW seconds, then the status 429. The callers with no valid
            # initData have their own count: they cannot use up the requests of an owner.
            with patch.object(control_api, "LIMIT", 3):
                clock["now"] = now + 1000
                out["flood"] = [ask("GET", "/api/settings", {})[0] for _ in range(5)]
                out["owner_in_flood"] = ask("GET", "/api/settings")[0]
                out["burst"] = [ask("GET", "/api/settings")[0] for _ in range(4)]
                clock["now"] = now + 1000 + control_api.WINDOW + 1
                out["after_window"] = ask("GET", "/api/settings")[0]
            # The initData gets old while the app is open.
            clock["now"] = now + control_api.MAX_AGE + 1
            out["old"] = ask("GET", "/api/settings")
            return out

        with patch.object(control_api.log, "warning") as warned:
            out = run()
        lines = [call.args for call in warned.call_args_list if call.args[0].startswith("Control API request")]

        status, body = out["list"]
        rows = {row["key"]: row for group in body["groups"] for row in group["settings"]} if status == 200 else {}
        check("s14_the_list_has_each_setting", status == 200 and sorted(rows) == sorted(names)
              and [g["name"] for g in body["groups"]] == list(table.GROUPS), status)
        # The page puts the rows of a part in one card, and a row under the one that it needs.
        parts = {key: (row["part"], row["part_title"]) for key, row in rows.items()}
        check("s14_a_row_names_its_part_and_the_row_above_it", parts.get("DIARY_ENABLED") == ("days", "Her days")
              and parts.get("LOG_LEVEL") == ("", "") and rows["DIARY_EVENING_ENABLED"]["under"] == "DIARY_ENABLED"
              and rows["DIARY_ENABLED"]["under"] == "" and rows["PROACTIVE_OWNER_DM"]["under"] == "" and not any(title.startswith("setpart_") for _, title in parts.values()), parts)
        check("s14_a_setting_can_have_a_shorter_name_on_its_page", rows["REPLY_MODEL_ORDER"].get("short") == "Order"
              and rows["REPLY_MODEL_ORDER"]["name"] == "Order of the reply model" and rows["COCOA_ENABLED"].get("short") == ""
              and not any(str(row.get("short")).startswith("setshort_") for row in rows.values()), rows["REPLY_MODEL_ORDER"])
        misplaced = []
        for group in body["groups"]:
            seen: dict[str, str] = {}
            order = [row["part"] for row in group["settings"]]
            if [part for at, part in enumerate(order) if part not in order[:at]] != [part for at, part in enumerate(order) if at == 0 or order[at - 1] != part]:
                misplaced.append((group["name"], order))
            for row in group["settings"]:
                above = rows.get(row["under"])
                if row["under"] and (seen.get(row["under"]) != row["part"] or above["under"] or above["kind"] not in ("bool", "int", "float")):
                    misplaced.append((row["key"], row["under"]))
                seen[row["key"]] = row["part"]
        check("s14_each_part_is_in_one_place_and_a_row_comes_after_the_one_that_it_needs", not misplaced, misplaced)
        check("s14_a_row_has_its_facts", rows.get("LLM_MAX_TOKENS", {}).get("live") is True and rows["LLM_MAX_TOKENS"]["kind"] == "int"
              and rows["LLM_MAX_TOKENS"]["low"] == 64 and rows["COCOA_ENABLED"]["value"] is False and rows["DEBUG_TOPICS"]["value"] == []
              and rows["PERSONA_TONE"]["choices"] == ["normal", "savage", "mild"], rows.get("LLM_MAX_TOKENS"))
        # With no name of a time zone, the row shows the fixed clock that applies.
        clocks = [table.fixed_clock(SimpleNamespace(tz_offset=hours)) for hours in (8.0, 0.0, -3.5, 5.75, -14.0, 0.25)]
        check("s14_the_time_zone_shows_the_fixed_clock", clocks == ["UTC+8", "UTC", "UTC-3:30", "UTC+5:45", "UTC-14", "UTC+0:15"]
              and str(rows["TZ_NAME"].get("fixed")).startswith("UTC") and rows["COCOA_ENABLED"].get("fixed") == "", (clocks, rows["TZ_NAME"]))
        unauthorized = (401, {"error": "unauthorized"})
        check("s14_no_header_gets_401_and_no_data", out["no_header"] == unauthorized, out["no_header"])
        check("s14_a_different_scheme_gets_401", out["other_scheme"] == unauthorized, out["other_scheme"])
        check("s14_a_member_gets_401_and_no_data", out["member"] == unauthorized, out["member"])
        check("s14_a_member_cannot_change", out["member_post"] == unauthorized and out["file_after_member"] is False, out["member_post"])
        check("s14_an_unknown_path_tells_nothing_without_a_header", out["unknown_path_no_header"] == unauthorized, out["unknown_path_no_header"])
        # 5 refusals in the first 60 seconds give one line; the next line tells how many had none.
        # One line in 60 seconds for each reason: the 3 requests with no header in the first window give 1
        # line, and the first request of a member has its own line. The next line of a reason tells how
        # many requests had none.
        first = [line[1] for line in lines[:2]]
        again = next((line for line in lines[2:] if line[1] == "no_init_data"), None)
        check("s14_one_refusal_line_for_each_reason_in_a_window", first == ["no_init_data", "not_an_owner"]
              and lines[0][-1] == 0 and again is not None and again[-1] == 2, lines)
        check("s14_a_flood_with_no_credentials_does_not_stop_an_owner", out["flood"] == [401, 401, 401, 429, 429]
              and out["owner_in_flood"] == 200, [out["flood"], out["owner_in_flood"]])
        check("s14_a_whole_number_of_400_digits_is_refused", out["huge_int"][0] == 422 and ctx.settings.llm_max_tokens == 2048, out["huge_int"])
        check("s14_a_list_of_topics_is_a_value", out["topics_list"][0] == 200 and out["topics_list"][1]["value"] == ["reply", "tools"]
              and out["topics_none"][0] == 200 and out["topics_file"] == table.NO_TOPICS, [out["topics_list"], out["topics_none"], out["topics_file"]])
        check("s14_a_list_with_other_items_gets_400", out["topics_bad_list"] == (400, {"error": "no_value"})
              and out["topics_long_list"] == (400, {"error": "no_value"}) and out["topics_file_same"], [out["topics_bad_list"], out["topics_long_list"]])
        check("s14_the_topics_row_tells_its_names", rows["DEBUG_TOPICS"]["choices"] == list(table.TOPICS), rows["DEBUG_TOPICS"])
        check("s14_a_set_is_a_sorted_list", table.plain(frozenset({"b", "a"})) == ["a", "b"] and table.plain(("b", "a")) == ["b", "a"], "")
        check("s14_a_change_is_stored_and_waits", out["change"] == (200, {"ok": True, "key": "COCOA_ENABLED", "value": True, "live": False, "waits": True})
              and out["file"] == {"COCOA_ENABLED": "true"}, out["change"])
        status, body = out["list_after"]
        rows = {row["key"]: row for group in body["groups"] for row in group["settings"]}
        check("s14_the_list_shows_what_waits", body["waiting"] == ["COCOA_ENABLED"] and rows["COCOA_ENABLED"]["stored"] is True
              and rows["COCOA_ENABLED"]["value"] is False and rows["COCOA_ENABLED"]["overridden"] is True, rows["COCOA_ENABLED"])
        check("s14_a_live_setting_changes_at_once", out["live"][0] == 200 and out["live"][1]["live"] is True and out["live"][1]["waits"] is False
              and ctx.settings.llm_max_tokens == 2048 and ctx.llm.max_tokens == 2048, out["live"])
        check("s14_a_value_out_of_the_limits_gets_422", out["bad_value"][0] == 422 and out["bad_value"][1]["error"] == "refused"
              and ctx.settings.llm_max_tokens == 2048, out["bad_value"])
        check("s14_a_body_with_no_value_gets_400", out["no_value"] == (400, {"error": "no_value"}) and out["list_value"] == (400, {"error": "no_value"}),
              [out["no_value"], out["list_value"]])
        check("s14_a_body_that_is_not_an_object_gets_400", out["not_object"] == (400, {"error": "body_not_an_object"})
              and out["not_json"] == (400, {"error": "body_not_json"}), [out["not_object"], out["not_json"]])
        check("s14_a_big_body_is_refused", out["big"] == (413, {"error": "body_too_large"}) and ctx.settings.llm_max_tokens == 2048, out["big"])
        check("s14_a_number_that_is_not_finite_gets_400", out["inf_value"] == (400, {"error": "no_value"})
              and out["nan_value"] == (400, {"error": "no_value"}), [out["inf_value"], out["nan_value"]])
        check("s14_a_body_of_nested_brackets_gets_400", out["nested"] == (400, {"error": "body_not_json"}), out["nested"])
        check("s14_an_unknown_path_gets_404_for_an_owner", out["unknown_path"] == (404, {"error": "not_found"})
              and out["wrong_method"] == (404, {"error": "not_found"}), [out["unknown_path"], out["wrong_method"]])
        check("s14_a_name_that_is_not_in_the_table_gets_404", out["unknown"] == (404, {"error": "not_a_setting"}), out["unknown"])
        check("s14_a_reset_removes_the_override", out["reset"][0] == 200 and "COCOA_ENABLED" not in out["file_after_reset"], out["reset"])
        check("s14_an_old_init_data_gets_401", out["old"] == unauthorized, out["old"])
        check("s14_the_request_limit", out["burst"] == [200, 200, 429, 429] and out["after_window"] == 200, [out["burst"], out["after_window"]])

        # The clock of the host goes back 1 hour: the limit and the lines use `ticks`, which does not.
        with patch.object(control_api, "LIMIT", 2):
            wall = {"now": now}
            steady = {"now": 500.0}
            api = control_api.Api(ctx, clock=lambda: wall["now"], ticks=lambda: steady["now"])
            head = f"tma {nami_cli.init_data(owner, now=now - 3000)}"
            filled = [api.answer("GET", "/api/settings", head)[0] for _ in range(3)]
            wall["now"], steady["now"] = now - 3000, 500.0 + control_api.WINDOW + 1
            after_step = api.answer("GET", "/api/settings", head)[0]
        check("s14_a_clock_step_back_does_not_hold_the_limit", filled == [200, 200, 429] and after_step == 200, [filled, after_step])


def test_s14_the_model_routes() -> None:
    """The routes of the model page. An owner reads the providers and the order of each use, changes an
    order (live) and the providers, and reads the model list of a provider. No answer has a key. A member gets 401."""
    import asyncio
    import json
    from types import SimpleNamespace
    from unittest.mock import patch

    from app import config
    from app.llm import LLMClient
    from app.llm_types import LLMError
    from app.model_settings import parse_order

    b = _s14_base()
    nami_cli, control_api = b.nami_cli, b.control_api
    more = ["MODEL_PROVIDERS", "REPLY_PROVIDER", "MODEL_USE_REPLY", "MODEL_USE_BACKGROUND", "MODEL_USE_WORLD", "MODEL_USE_VISION",
            "LLM_FALLBACK_BASE_URL", "LLM_FALLBACK_MODEL", "LLM_FALLBACK_API_KEY", "LLM_API_KEY", "LLM_MODEL", "SYNTH_API_KEY"]
    saved = {n: os.environ.get(n) for n in more}
    try:
        for n in more:
            os.environ.pop(n, None)
        os.environ.update({"LLM_FALLBACK_BASE_URL": "https://f.mock", "LLM_FALLBACK_MODEL": "fb", "LLM_FALLBACK_API_KEY": "synthetic-fallback-key",
                           "LLM_API_KEY": "synthetic-primary-key", "LLM_MODEL": "pm", "SYNTH_API_KEY": "synthetic-key",
                           # The providers come from the environment only: no route changes them.
                           "MODEL_PROVIDERS": '[{"name":"open","format":"openai-responses","base_url":"https://o.mock/v1","key_env":"SYNTH_API_KEY"}]'})
        with _s14_api(b) as env:
            ctx, path = env.ctx, env.path
            ctx.llm = LLMClient(api_key="synthetic-primary-key", base_url="https://p.mock", model="pm", fallback_base_url="https://f.mock",
                                fallback_model="fb", fallback_api_key="synthetic-fallback-key")
            api = control_api.Api(ctx, clock=lambda: b.now, ticks=lambda: 0.0)
            owner = f"tma {b.good}"
            member = f"tma {nami_cli.init_data(b.member, now=b.now)}"
            answers: list = []

            def ask(method: str, url: str, body=None, head: str = owner):
                got = asyncio.run(api.answer_async(method, url, head, b"" if body is None else json.dumps(body).encode()))
                answers.append(got)
                return got

            status, view = ask("GET", "/api/models")
            orders = {use["use"]: [e["provider"] for e in use["order"]] for use in view.get("uses", [])}
            check("s14m_the_orders_of_the_old_settings", status == 200 and orders == {
                "reply": ["primary", "fallback"], "background": ["primary", "fallback"], "world": ["primary", "fallback"], "vision": ["primary"]}
                and not any(use["own"] for use in view["uses"]) and all(use["title"] and not use["title"].startswith("app_") for use in view["uses"]), orders)
            names = {p["name"]: p for p in view.get("providers", [])}
            check("s14m_the_providers_of_the_environment", sorted(names) == ["fallback", "open", "primary"] and names["primary"]["key_env"] == "LLM_API_KEY"
                  and names["primary"]["key_set"] is True and names["primary"]["built_in"] is True and names["primary"]["base_url"] == ""
                  and names["open"] == {"name": "open", "format": "openai-responses", "built_in": False, "source": "environment",
                                        "base_url": "https://o.mock/v1", "headers": {}, "key_env": "SYNTH_API_KEY", "key_env_set": True, "key_set": True,
                                        "key_source": "environment", "key_end": "", "model": "", "label": "open"}
                  and view["formats"] == ["openai-chat", "openai-responses", "anthropic-messages", "gemini-generate"], names)
            chinese = ask("GET", "/api/models", head=f"tma {nami_cli.init_data(b.owner, now=b.now, lang='zh-hans')}")[1]
            labels = [{p["name"]: p.get("label") for p in shown_view.get("providers", [])} for shown_view in (view, chinese)]
            check("s14m_the_built_in_providers_show_by_their_role", labels == [
                {"primary": "Main model", "fallback": "Backup model", "open": "open"},
                {"primary": "主模型", "fallback": "备用模型", "open": "open"}], labels)
            check("s14m_a_member_gets_no_data", ask("GET", "/api/models", head=member) == (401, {"error": "unauthorized"})
                  and ask("GET", "/api/models", head="") == (401, {"error": "unauthorized"})
                  and ask("POST", "/api/models/use/reply", {"order": [{"provider": "primary"}]}, head=member)[0] == 401
                  and ask("GET", "/api/models/names/primary", head=member)[0] == 401 and not path.exists(), "")

            spec = {"name": "evil", "format": "openai-chat", "base_url": "https://e.mock/v1", "key_env": "LLM_API_KEY"}
            tries = [ask("POST", "/api/models/providers", {"providers": [spec]}), ask("POST", "/api/settings/MODEL_PROVIDERS", {"value": json.dumps([spec])}),
                     ask("POST", "/api/models/use/providers", {"order": [spec]})]
            shown = sorted(p["name"] for p in ask("GET", "/api/models")[1]["providers"])
            check("s14m_no_route_changes_the_providers", [st for st, _ in tries] == [404, 404, 404] and shown == ["fallback", "open", "primary"]
                  and not path.exists(), (tries, shown))
            changed = ask("POST", "/api/models/use/background", {"order": [{"provider": "open", "model": "m-one"}, {"provider": "primary", "model": "pm-small"}]})
            route = ctx.llm._route("summary")
            after = {use["use"]: use for use in ask("GET", "/api/models")[1]["uses"]}
            check("s14m_an_order_changes_live", changed[0] == 200 and [m.model for m in route.first] == ["m-one"] and route.model == "pm-small"
                  and route.fallback is False and after["background"]["own"] is True
                  and after["background"]["order"] == [{"provider": "open", "model": "m-one"}, {"provider": "primary", "model": "pm-small"}]
                  and after["reply"]["own"] is False, (changed, after.get("background")))
            # The page moves an entry: it posts the rows of the answer in another order.
            ask("POST", "/api/models/use/world", {"order": [{"provider": "open", "model": "m-one", "effort": "low"}, {"provider": "primary"}]})
            rows = {use["use"]: use for use in ask("GET", "/api/models")[1]["uses"]}["world"]["order"]
            moved = ask("POST", "/api/models/use/world", {"order": rows[::-1]})
            kept = [(entry.provider, entry.effort) for entry in parse_order(ctx.settings.model_use_world, "world")]
            check("s14m_a_moved_entry_keeps_its_effort", moved[0] == 200 and kept == [("primary", ""), ("open", "low")], (rows, kept))
            ask("POST", "/api/models/use/world", {"reset": True})
            before = path.read_text(encoding="utf-8")
            refused = [
                ask("POST", "/api/models/use/reply", {"order": [{"provider": "primary"}, {"provider": "nobody"}]}),
                ask("POST", "/api/models/use/vision", {"order": [{"provider": "primary"}, {"provider": "fallback"}]}),
                ask("POST", "/api/models/use/reply", {"order": [{"provider": "open", "model": "m-one"}]}),  # the replies need primary
                ask("POST", "/api/models/use/world", {"order": [{"provider": "evil"}]}),
            ]
            bad = [ask("POST", "/api/models/use/reply", {"order": "primary"}), ask("POST", "/api/models/use/reply", {"order": [1]}),
                   ask("POST", "/api/models/use/reply", {}), ask("POST", "/api/models/use/reply", {"order": [{}] * 17})]
            check("s14m_a_list_that_the_check_refuses_changes_nothing", [st for st, _ in refused] == [422, 422, 422, 422]
                  and all(data.get("error") == "refused" and data.get("problem") for _, data in refused)
                  and [st for st, _ in bad] == [400, 400, 400, 400] and ask("POST", "/api/models/use/hobby", {"order": []})[0] == 404
                  and path.read_text(encoding="utf-8") == before, (refused, bad))

            # The model list of a provider: one request to the provider, with a double here.
            class Listed:
                def __init__(self, result) -> None:
                    self.result, self.closed = result, False

                async def model_names(self):
                    if isinstance(self.result, BaseException):
                        raise self.result
                    return self.result

                async def aclose(self) -> None:
                    self.closed = True

            built: list = []

            def build(result):
                def make(provider, model=""):
                    built.append((provider.name, bool(provider.key), Listed(result)))
                    return built[-1][2]
                return make

            with patch.object(control_api, "build_model", build(["m-one", "m-two"])):
                listed = ask("GET", "/api/models/names/open")
            check("s14m_the_model_list_of_a_provider", listed == (200, {"provider": "open", "names": ["m-one", "m-two"]})
                  and built[-1][:2] == ("open", True) and built[-1][2].closed, listed)
            with patch.object(control_api, "build_model", build(LLMError("HTTP 500 from the model list"))), \
                    patch.object(control_api.log, "warning") as warned:
                failed = ask("GET", "/api/models/names/open")
            line = warned.call_args.args[0] % warned.call_args.args[1:] if warned.call_args else ""
            os.environ.pop("SYNTH_API_KEY")
            check("s14m_a_list_that_fails_and_a_provider_with_no_key", failed == (502, {"error": "list_failed"}) and "provider=open" in line
                  and built[-1][2].closed and ask("GET", "/api/models/names/open") == (409, {"error": "no_key"})
                  and ask("GET", "/api/models/names/nobody") == (404, {"error": "not_a_provider"})
                  and api.answer("GET", "/api/models/names/open", owner)[0] == 404, (failed, line))
            # An order that names a provider whose key variable is not set is refused (the page shows 422).
            keyless = ask("POST", "/api/models/use/world", {"order": [{"provider": "open", "model": "m-one"}]})
            check("s14m_an_order_with_a_provider_that_has_no_key_is_refused", keyless[0] == 422 and "SYNTH_API_KEY is not set" in keyless[1]["problem"]
                  and "MODEL_USE_WORLD" not in path.read_text(encoding="utf-8"), keyless)
            no_key = {p["name"]: p for p in ask("GET", "/api/models")[1]["providers"]}["open"]
            check("s14m_a_key_that_is_not_in_the_environment_is_told", no_key["key_set"] is False and no_key["key_env"] == "SYNTH_API_KEY", no_key)

            reset = ask("POST", "/api/models/use/background", {"reset": True})
            check("s14m_a_reset_gives_the_old_order", reset[0] == 200 and ctx.llm._route("summary").first == ()
                  and ctx.llm._route("summary").fallback is True and json.loads(path.read_text(encoding="utf-8")) == {}, reset)
            text = json.dumps(answers) + before
            check("s14m_no_answer_and_no_file_has_a_key", not any(key in text for key in ("synthetic-key", "synthetic-primary-key", "synthetic-fallback-key")), "")
            asyncio.run(ctx.llm.aclose())
    finally:
        for n, v in saved.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v
        for n in more:
            config.forget_env_before_override(n)


def test_s14_the_key_routes() -> None:
    """The owner sets and removes the key of a model provider through the control API. The key goes to
    `provider_keys.json` (mode 600) and is live; the environment key is the fallback. No answer, log line or
    repr has a key. Each refusal of the initData, an unknown provider and a key that is not valid change nothing."""
    import asyncio
    import json
    from unittest.mock import patch

    from app import config, model_settings, provider_keys
    from app.llm import LLMClient
    from app.llm_types import LLMError

    b = _s14_base()
    nami_cli, control_api = b.nami_cli, b.control_api
    env_primary, key_one, key_two, key_three = (
        "synthetic-primary-env-0001", "sk-test-0000000000000000wxyz", "plain-test-key-1111111111abcd", "plain-test-fb-22222222efgh")
    bad_keys = ["short", "plain-test-key-with\nnewline", "plain-test-key with space", "plain-test-key-é-not-ascii", "k" * 513]
    # "short" is a word of other lines too: the leak search has the other keys.
    secrets = [env_primary, key_one, key_two, key_three, "synthetic-fallback-env", *bad_keys[1:]]
    more = ["MODEL_PROVIDERS", "REPLY_PROVIDER", "MODEL_USE_REPLY", "MODEL_USE_BACKGROUND", "MODEL_USE_WORLD", "MODEL_USE_VISION",
            "LLM_FALLBACK_BASE_URL", "LLM_FALLBACK_MODEL", "LLM_FALLBACK_API_KEY", "LLM_API_KEY", "LLM_MODEL", "SYNTH_API_KEY"]
    saved = {n: os.environ.get(n) for n in more}
    lines: list[str] = []

    class Lines(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            # The raw message: the formatter that removes keys does not run here, so a leak is seen.
            lines.append(record.getMessage() + repr(record.args))

    handler, root = Lines(logging.DEBUG), logging.getLogger()
    level, known = root.level, set(provider_keys._known)
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        for n in more:
            os.environ.pop(n, None)
        os.environ.update({"LLM_FALLBACK_BASE_URL": "https://f.mock", "LLM_FALLBACK_MODEL": "fb", "LLM_FALLBACK_API_KEY": "synthetic-fallback-env",
                           "LLM_API_KEY": env_primary, "LLM_MODEL": "pm",
                           "MODEL_PROVIDERS": '[{"name":"open","format":"openai-responses","base_url":"https://o.mock/v1","key_env":"SYNTH_API_KEY"}]'})
        with _s14_api(b) as env:
            ctx = env.ctx
            key_file = Path(ctx.settings.data_dir) / provider_keys.FILE
            ctx.llm = LLMClient(api_key=env_primary, base_url="https://p.mock", model="pm", fallback_base_url="https://f.mock",
                                fallback_model="fb", fallback_api_key="synthetic-fallback-env")
            api = control_api.Api(ctx, clock=lambda: b.now, ticks=lambda: 0.0)
            owner = f"tma {b.good}"
            answers: list = []
            tested: list = []  # (provider, the key that the test request had)
            results: list = []  # what the next test request gives: a list of names or an LLMError

            class Listed:
                def __init__(self, provider) -> None:
                    tested.append((provider.name, provider.key))

                async def model_names(self):
                    result = results.pop(0) if results else []
                    if isinstance(result, BaseException):
                        raise result
                    return result

                async def aclose(self) -> None:
                    return None

            def ask(method: str, url: str, body=None, head: str = owner, raw: bytes | None = None):
                data = raw if raw is not None else (b"" if body is None else json.dumps(body).encode())
                with patch.object(control_api, "build_model", lambda provider, model="": Listed(provider)):
                    got = asyncio.run(api.answer_async(method, url, head, data))
                answers.append(got)
                return got

            def providers() -> dict:
                return {p["name"]: p for p in ask("GET", "/api/models")[1]["providers"]}

            # Each refusal of the initData: 401, no file, no request to a provider.
            heads = {"not_owner": f"tma {nami_cli.init_data(b.member, now=b.now)}",
                     "old": f"tma {nami_cli.init_data(b.owner, now=b.now, age=control_api.MAX_AGE + 60)}",
                     "bad_signature": f"tma {nami_cli.init_data(b.owner, '987654321:' + 'B' * 35, now=b.now)}", "no_header": ""}
            refused = {why: (ask("POST", "/api/models/key/primary", {"key": key_one}, head=head)[0],
                             ask("DELETE", "/api/models/key/primary", head=head)[0]) for why, head in heads.items()}
            check("s862_each_refusal_of_the_init_data", all(got == (401, 401) for got in refused.values()) and not key_file.exists()
                  and tested == [] and ctx.settings.llm_api_key == env_primary, refused)
            view = providers()
            check("s862_the_view_tells_the_source_and_the_end_only", view["primary"]["key_set"] is True and view["primary"]["key_source"] == "environment"
                  and view["primary"]["key_end"] == "0001" and view["open"]["key_set"] is False and view["open"]["key_source"] == "none"
                  and (view["primary"]["key_env_set"], view["open"]["key_env_set"]) == (True, False)
                  and view["open"]["key_end"] == "", view)

            nobody = [ask("POST", "/api/models/key/nobody", {"key": key_one}), ask("DELETE", "/api/models/key/nobody"),
                      ask("POST", "/api/models/key/" + "x" * 300, {"key": key_one}), ask("POST", "/api/models/key/", {"key": key_one})]
            check("s862_a_provider_that_does_not_exist", all(got == (404, {"error": "not_a_provider"}) for got in nobody)
                  and not key_file.exists() and tested == [], nobody)
            bad = [ask("POST", "/api/models/key/primary", {"key": key}) for key in bad_keys]
            shapes = [ask("POST", "/api/models/key/primary", {"key": 12345678}), ask("POST", "/api/models/key/primary", {}),
                      ask("POST", "/api/models/key/primary", raw=b"not json"), ask("POST", "/api/models/key/primary", raw=b"x" * (control_api.MAX_BODY + 1))]
            check("s862_a_key_that_is_not_valid_changes_nothing", all(st == 400 and data["error"] == "key_not_valid" for st, data in bad)
                  and [st for st, _ in shapes] == [400, 400, 400, 413] and not key_file.exists() and tested == []
                  and ctx.settings.llm_api_key == env_primary, [b_[1] for b_ in bad])

            # The store checks the key too (a caller other than the API).
            direct = [env.table.change_key(ctx, "primary", key) for key in bad_keys] + [env.table.change_key(ctx, "nobody", key_one)]
            check("s862_the_store_refuses_a_key_that_is_not_valid", not any(done.ok for done in direct) and not key_file.exists()
                  and direct[-1].problem == env.table.NOT_A_PROVIDER and ctx.settings.llm_api_key == env_primary, [d.problem for d in direct])

            # A key for the primary: stored with the mode 600, live in the client, and one test request with it.
            stored = ask("POST", "/api/models/key/PRIMARY", {"key": key_one})
            check("s862_a_key_is_stored_and_tested", stored == (200, {"ok": True, "provider": "primary", "key_set": True, "key_source": "stored",
                                                                       "key_end": "wxyz", "live": True, "test": "ok"})
                  and tested == [("primary", key_one)], stored)
            check("s862_the_key_file_has_the_mode_600", key_file.stat().st_mode & 0o777 == 0o600
                  and _key_file(key_file) == {"primary": key_one} and _key_hosts(key_file) == {"primary": model_settings.host_of(ctx.settings.llm_base_url)}, oct(key_file.stat().st_mode))
            check("s862_the_key_is_live", ctx.settings.llm_api_key == key_one and ctx.llm._api_key == key_one
                  and ctx.llm._primary._client.headers["Authorization"] == f"Bearer {key_one}"
                  and ctx.llm._auth_headers(ctx.llm._primary, "") == {"Authorization": f"Bearer {key_one}"}, "")
            check("s862_a_start_reads_the_stored_key", Settings.load().llm_api_key == key_one, "")

            # A provider of MODEL_PROVIDERS with no key in the environment: its stored key makes an order valid.
            results.append(LLMError("HTTP 401 from the model list"))
            opened = ask("POST", "/api/models/key/open", {"key": key_two})
            order = ask("POST", "/api/models/use/background", {"order": [{"provider": "open", "model": "m-one"}, {"provider": "primary"}]})
            first = ctx.llm._route("summary").first
            check("s862_a_provider_key_is_live_and_a_failed_test_gives_the_class", opened[0] == 200 and opened[1]["test"] == "http_401"
                  and opened[1]["key_end"] == "abcd" and tested[-1] == ("open", key_two) and order[0] == 200 and len(first) == 1
                  and first[0]._client.headers["Authorization"] == f"Bearer {key_two}", (opened, order))
            # A removal that the start check refuses (the order needs the key) changes nothing.
            kept = ask("DELETE", "/api/models/key/open")
            check("s862_a_removal_that_the_check_refuses", kept[0] == 422 and kept[1]["error"] == "refused"
                  and _key_file(key_file) == {"open": key_two, "primary": key_one}, kept)
            ask("POST", "/api/models/use/background", {"reset": True})

            # The fallback: a stored key goes to its client at once.
            ctx.llm._get_fallback().client
            fell = ask("POST", "/api/models/key/fallback", {"key": key_three})
            check("s862_the_fallback_key_is_live", fell[0] == 200 and ctx.llm._fallback_api_key == key_three
                  and ctx.llm._get_fallback()._client.headers["Authorization"] == f"Bearer {key_three}", fell)

            # DELETE: the key of the environment again, live; a provider with no key in the environment has none.
            back = ask("DELETE", "/api/models/key/primary")
            back_test = tested[-1]
            gone = ask("DELETE", "/api/models/key/open")
            ask("DELETE", "/api/models/key/fallback")
            again = ask("DELETE", "/api/models/key/primary")
            check("s862_after_delete_the_environment_key_is_used", back == (200, {"ok": True, "provider": "primary", "key_set": True,
                                                                                   "key_source": "environment", "key_end": "0001", "live": True, "test": "ok"})
                  and ctx.settings.llm_api_key == env_primary and ctx.llm._api_key == env_primary
                  and ctx.llm._primary._client.headers["Authorization"] == f"Bearer {env_primary}" and back_test == ("primary", env_primary), back)
            check("s862_a_delete_with_no_environment_key", gone[0] == 200 and gone[1]["key_set"] is False and gone[1]["test"] == "no_key"
                  and ctx.llm._fallback_api_key == "synthetic-fallback-env" and not key_file.exists()
                  and again == (200, {"ok": True, "provider": "primary", "key_set": True, "key_source": "environment", "key_end": "0001",
                                      "live": False, "test": "ok"}), (gone, again))
            # With no LLM_API_KEY in the environment, the stored key of the primary cannot be removed.
            os.environ.pop("LLM_API_KEY")
            ask("POST", "/api/models/key/primary", {"key": key_one})
            last = ask("DELETE", "/api/models/key/primary")
            check("s862_the_primary_keeps_a_key", last[0] == 422 and "LLM_API_KEY" in last[1]["problem"]
                  and _key_file(key_file) == {"primary": key_one} and ctx.llm._api_key == key_one, last)
            key_file.chmod(0o644)
            warned = Settings.load().config_warnings
            check("s862_a_file_with_another_mode_is_told", any("mode 644" in w for w in warned), warned)
            asyncio.run(ctx.llm.aclose())
            os.environ["LLM_API_KEY"] = env_primary

            # The options of `nami_cli.py api` that the API must refuse.
            try:
                cli = {flag: nami_cli.api(["POST /api/models/key/primary " + json.dumps({"key": key_one}), "DELETE /api/models/key/primary"], **kw)
                       for flag, kw in (("--not-owner", {"owner": False}), ("--age", {"age": control_api.MAX_AGE + 60}),
                                        ("--bad-signature", {"bad_signature": True}), ("--no-header", {"no_header": True}))}
            except nami_cli.CliError as exc:
                print(f"  [SKIP] s862 nami_cli api: unavailable, {exc}")
                cli = {}
            if cli:
                check("s862_each_refusal_option_of_the_cli", all([a["status"] for a in got["answers"]] == [401, 401] and got["key_file"] is None
                                                                 and got["model_list_requests"] == [] for got in cli.values()), cli)
                done = nami_cli.api(["POST /api/models/key/primary " + json.dumps({"key": key_one}), "GET /api/models", "DELETE /api/models/key/primary"])
                check("s862_the_cli_sets_and_removes_a_key", [a["status"] for a in done["answers"]] == [200, 200, 200]
                      and done["model_list_requests"] == ["primary", "primary"], [a["status"] for a in done["answers"]])
                answers.append(json.dumps(cli) + json.dumps(done))
            text = json.dumps(answers) + "\n".join(lines) + repr(ctx.settings) + repr(ctx.llm) + repr(Settings.load())
            leaked = [i for i, key in enumerate(secrets) if key in text]
            check("s862_no_answer_or_log_line_has_a_key", leaked == [] and len(lines) > 5 and "provider_keys" not in repr(ctx.settings), leaked)
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
        provider_keys._known.clear()
        provider_keys._known.update(known)
        for n, v in saved.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v
        for n in more:
            config.forget_env_before_override(n)


@contextlib.contextmanager
def _s903_kit():
    """Section 14: an owner of the control API with one provider of the environment (`open`), a model
    client, a fake model list, and the log lines. Yields the helpers of the tests of the provider routes."""
    import asyncio
    import json
    from types import SimpleNamespace
    from unittest.mock import patch

    from app import config, provider_keys
    from app.llm import LLMClient
    from app.llm_types import _OPENCODE_SESSION

    b = _s14_base()
    nami_cli, control_api = b.nami_cli, b.control_api
    env_primary, oc_key, oc_key_two, own_key = (
        "synthetic-primary-env-0001", "synthetic-oc-key-11112222aaaa", "synthetic-oc-key-33334444bbbb", "synthetic-own-key-5555cccc")
    secrets = [env_primary, oc_key, oc_key_two, own_key, "synthetic-env-open-key"]
    more = ["MODEL_PROVIDERS", "MODEL_PROVIDERS_APP", "REPLY_PROVIDER", "MODEL_USE_REPLY", "MODEL_USE_BACKGROUND", "MODEL_USE_WORLD",
            "MODEL_USE_VISION", "LLM_FALLBACK_BASE_URL", "LLM_FALLBACK_MODEL", "LLM_FALLBACK_API_KEY", "LLM_API_KEY", "LLM_MODEL", "SYNTH_API_KEY"]
    saved = {n: os.environ.get(n) for n in more}
    lines: list[str] = []

    class Lines(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage() + repr(record.args))

    handler, root = Lines(logging.DEBUG), logging.getLogger()
    level, known = root.level, set(provider_keys._known)
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        for n in more:
            os.environ.pop(n, None)
        os.environ.update({"LLM_API_KEY": env_primary, "LLM_MODEL": "pm", "SYNTH_API_KEY": "synthetic-env-open-key",
                           "MODEL_PROVIDERS": '[{"name":"open","format":"openai-responses","base_url":"https://o.mock/v1","key_env":"SYNTH_API_KEY"}]'})
        with _s14_api(b) as env:
            ctx, path = env.ctx, env.path
            key_file = Path(ctx.settings.data_dir) / provider_keys.FILE
            ctx.llm = LLMClient(api_key=env_primary, base_url="https://p.mock", model="pm")
            api = control_api.Api(ctx, clock=lambda: b.now, ticks=lambda: 0.0)
            owner = f"tma {b.good}"
            answers: list = []
            tested: list = []  # (provider, key, headers) of each test request to a model list

            class Listed:
                def __init__(self, provider) -> None:
                    tested.append((provider.name, provider.key, provider.headers))

                async def model_names(self):
                    return ["m-one"]

                async def aclose(self) -> None:
                    return None

            def ask(method: str, url: str, body=None, head: str = owner, raw: bytes | None = None):
                data = raw if raw is not None else (b"" if body is None else json.dumps(body).encode())
                with patch.object(control_api, "build_model", lambda provider, model="": Listed(provider)):
                    got = asyncio.run(api.answer_async(method, url, head, data))
                answers.append(got)
                return got

            def providers() -> dict:
                return {p["name"]: p for p in ask("GET", "/api/models")[1]["providers"]}

            def app_list() -> list:
                stored = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
                return json.loads(stored.get("MODEL_PROVIDERS_APP") or "[]")

            def keys() -> dict:
                return _key_file(key_file)

            yield SimpleNamespace(
                b=b, nami_cli=nami_cli, control_api=control_api, ctx=ctx, path=path, key_file=key_file, ask=ask,
                providers=providers, app_list=app_list, keys=keys, tested=tested, lines=lines, answers=answers,
                secrets=secrets, keys_of=(oc_key, oc_key_two, own_key), session=_OPENCODE_SESSION, Settings=Settings,
            )
            asyncio.run(ctx.llm.aclose())
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
        provider_keys._known.clear()
        provider_keys._known.update(known)
        for n, v in saved.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v
        for n in more:
            config.forget_env_before_override(n)


def test_s14_the_provider_routes() -> None:
    """The owner adds, changes and removes a model provider through the control API, from a preset or with
    her own values, with headers. The change is live, a provider of the environment stays, a provider in an order
    stays, a removal removes its key. Each refusal of the initData changes nothing on each new route."""
    import json

    with _s903_kit() as k:
        b, nami_cli, control_api, ctx, path, key_file = k.b, k.nami_cli, k.control_api, k.ctx, k.path, k.key_file
        ask, providers, app_list, keys, tested = k.ask, k.providers, k.app_list, k.keys, k.tested
        oc_key, oc_key_two, _own_key = k.keys_of
        session = k.session
        # Each refusal of the initData, on each new route: 401, no file, no request to a provider.
        heads = {"not_owner": f"tma {nami_cli.init_data(b.member, now=b.now)}",
                 "old": f"tma {nami_cli.init_data(b.owner, now=b.now, age=control_api.MAX_AGE + 60)}",
                 "bad_signature": f"tma {nami_cli.init_data(b.owner, '987654321:' + 'B' * 35, now=b.now)}", "no_header": ""}
        refused = {why: (ask("GET", "/api/models/presets", head=head)[0],
                         ask("POST", "/api/models/provider/oc", {"preset": "opencode-go", "key": oc_key}, head=head)[0],
                         ask("DELETE", "/api/models/provider/oc", head=head)[0]) for why, head in heads.items()}
        check("s903_each_refusal_of_the_init_data_on_each_route", all(got == (401, 401, 401) for got in refused.values())
              and not path.exists() and not key_file.exists() and tested == [], refused)

        status, presets = ask("GET", "/api/models/presets")
        by_id = {p["id"]: p for p in presets.get("presets", [])}
        check("s903_the_presets", status == 200 and sorted(by_id) == ["anthropic", "deepseek", "gemini", "openai", "opencode-go", "openrouter"]
              and by_id["opencode-go"] == {"id": "opencode-go", "name": "OpenCode Go", "format": "openai-chat",
                                           "base_url": "https://opencode.ai/inference/go/openai/v1", "headers": {"x-opencode-session": "{session}"},
                                           "keys_url": "", "docs_url": "https://opencode.ai/docs/go",
                                           "endpoints": {"openai-chat": "https://opencode.ai/inference/go/openai/v1",
                                                         "anthropic-messages": "https://opencode.ai/inference/go/anthropic",
                                                         "gemini-generate": "https://opencode.ai/inference/go/google/v1beta"}}
              and by_id["gemini"]["format"] == "gemini-generate" and by_id["anthropic"]["format"] == "anthropic-messages"
              and all(set(p) == {"id", "name", "format", "base_url", "headers", "keys_url", "docs_url", "endpoints"} for p in by_id.values())
              and all(p[f] == "" or p[f].startswith("https://") for p in by_id.values() for f in ("keys_url", "docs_url"))
              and by_id["openai"]["keys_url"] == "https://platform.openai.com/api-keys", presets)

        # From a preset, with a key: in the override file with no key_env, the key in the key file, one test request.
        made = ask("POST", "/api/models/provider/OC", {"preset": "opencode-go", "key": oc_key})
        check("s903_a_provider_from_a_preset", made[0] == 200 and made[1]["provider"]["source"] == "app"
              and made[1]["provider"]["headers"] == {"x-opencode-session": "{session}"} and made[1]["provider"]["key_source"] == "stored"
              and made[1]["provider"]["key_end"] == "aaaa" and made[1]["test"] == "ok" and made[1]["live"] is True
              and app_list() == [{"name": "oc", "format": "openai-chat", "base_url": "https://opencode.ai/inference/go/openai/v1",
                                  "headers": {"x-opencode-session": "{session}"}}]
              and keys() == {"oc": oc_key} and key_file.stat().st_mode & 0o777 == 0o600
              and tested == [("oc", oc_key, (("x-opencode-session", "{session}"),))], made)
        # With her own values, and no key: "no key", and an order that names it is refused.
        own = ask("POST", "/api/models/provider/mine", {"format": "openai-chat", "base_url": "https://own.mock/v1", "headers": {"X-Trace": "t-{session}"}})
        view = providers()
        keyless = ask("POST", "/api/models/use/world", {"order": [{"provider": "mine", "model": "m-one"}]})
        check("s903_a_provider_of_her_own_values", own[0] == 200 and own[1]["test"] == "not_tested" and len(tested) == 1
              and view["mine"]["source"] == "app" and view["mine"]["key_set"] is False and view["mine"]["key_env"] == ""
              and view["mine"]["headers"] == {"x-trace": "t-{session}"} and view["open"]["source"] == "environment"
              and view["primary"]["source"] == "built_in" and keyless[0] == 422 and "has no key" in keyless[1]["problem"], (own, keyless))

        # Live: an order with the new provider gets a model with its headers and its key, with no restart.
        order = ask("POST", "/api/models/use/background", {"order": [{"provider": "oc", "model": "m-one"}, {"provider": "primary"}]})
        first = ctx.llm._route("summary").first
        sent = first[0]._client.headers if first else {}
        check("s903_an_order_with_the_provider_is_live", order[0] == 200 and len(first) == 1
              and sent.get("x-opencode-session") == session and sent.get("authorization") == f"Bearer {oc_key}", sent)
        # A change keeps the fields that the body does not give, and the plan changes at once.
        changed = ask("POST", "/api/models/provider/oc", {"headers": {"x-opencode-session": "fixed-{session}", "X-Extra": "one"}, "key": oc_key_two})
        first = ctx.llm._route("summary").first
        sent = first[0]._client.headers if first else {}
        check("s903_a_change_is_live", changed[0] == 200 and changed[1]["provider"]["format"] == "openai-chat"
              and changed[1]["provider"]["base_url"] == "https://opencode.ai/inference/go/openai/v1"
              and sent.get("x-opencode-session") == f"fixed-{session}" and sent.get("x-extra") == "one"
              and sent.get("authorization") == f"Bearer {oc_key_two}" and keys() == {"oc": oc_key_two}, (changed, sent))

        # A removal while an order names it is refused, and changes nothing.
        before, key_before = path.read_text(encoding="utf-8"), keys()
        kept = ask("DELETE", "/api/models/provider/oc")
        check("s903_a_removal_of_a_provider_in_an_order_is_refused", kept[0] == 422 and "MODEL_USE_BACKGROUND" in kept[1]["problem"]
              and path.read_text(encoding="utf-8") == before and keys() == key_before and len(ctx.llm._route("summary").first) == 1, kept)

        # A provider of the environment, a built-in name, a name that is not valid, a provider that does not exist.
        env_tries = [ask("POST", "/api/models/provider/open", {"preset": "openai"}), ask("DELETE", "/api/models/provider/open")]
        names = [ask("POST", "/api/models/provider/primary", {"preset": "openai"}), ask("POST", "/api/models/provider/" + "x" * 40, {"preset": "openai"}),
                 ask("DELETE", "/api/models/provider/nobody"), ask("DELETE", "/api/models/provider/" + "x" * 300), ask("DELETE", "/api/models/provider/")]
        check("s903_a_provider_of_the_environment_stays", [st for st, _ in env_tries] == [422, 422]
              and all("comes from the environment" in data["problem"] for _, data in env_tries)
              and [st for st, _ in names] == [400, 400, 404, 404, 404] and path.read_text(encoding="utf-8") == before
              and providers()["open"]["base_url"] == "https://o.mock/v1", (env_tries, names))

        # Values that are not valid: 400, nothing written.
        bad = [ask("POST", "/api/models/provider/bad", {"format": "openai-chat", "base_url": "https://b.mock/v1", "headers": {name: "v"}})
               for name in ("Authorization", "X-API-KEY", "x-goog-api-key", "Proxy-Authorization", "Host", "Content-Type", "Content-Length",
                            "Cookie", "Transfer-Encoding")]
        bad += [ask("POST", "/api/models/provider/bad", {"format": "openai-chat", "base_url": "https://b.mock/v1", "headers": {"x-a": value}})
                for value in ("one\r\nX-Injected: two", "one\ntwo", "x" * 201, "", "café")]
        bad += [ask("POST", "/api/models/provider/bad", body) for body in (
            {"format": "openai-chat", "base_url": "http://public.mock/v1"}, {"format": "no-format", "base_url": "https://b.mock/v1"},
            {"preset": "nobody"}, {"format": "openai-chat", "base_url": "https://b.mock/v1", "headers": ["x"]},
            {"format": "openai-chat", "base_url": "https://b.mock/v1", "key": "short"}, {"base_url": "https://b.mock/v1"})]
        check("s903_values_that_are_not_valid_change_nothing", all(st == 400 for st, _ in bad) and path.read_text(encoding="utf-8") == before
              and keys() == key_before and "bad" not in providers(), [(st, data.get("problem") or data.get("error")) for st, data in bad])
        check("s903_a_refused_header_name_is_told", all("carries the key" in data["problem"] for _, data in bad[:9])
              and all("no line break" in data["problem"] for _, data in bad[9:14]), [data for _, data in bad[:14]])

        # Remove it from the order, then the removal works and removes its stored key.
        ask("POST", "/api/models/use/background", {"reset": True})
        gone = ask("DELETE", "/api/models/provider/oc")
        check("s903_a_removal_removes_the_key", gone == (200, {"ok": True, "provider": "oc", "removed": True, "live": True})
              and "oc" not in providers() and keys() == {} and not key_file.exists()
              and [p["name"] for p in app_list()] == ["mine"] and ctx.llm._route("summary").first == (), gone)
        again = ask("DELETE", "/api/models/provider/mine")
        check("s903_the_last_removal_empties_the_setting", again[0] == 200
              and "MODEL_PROVIDERS_APP" not in json.loads(path.read_text(encoding="utf-8")), again)
        shown = json.dumps(k.answers) + "\n".join(k.lines) + repr(ctx.settings) + repr(ctx.llm)
        check("s903_no_answer_or_log_line_has_a_key_in_the_changes", [i for i, key in enumerate(k.secrets) if key in shown] == [], "")


def test_s14_the_provider_routes_limits_logs_and_keys() -> None:
    """The most providers, the start reads the providers of the app from the override file only, one INFO
    line for each change with no key and no header value, the refusal options of `nami_cli.py api`, and no answer
    or log line has a key."""
    import json

    with _s903_kit() as k:
        nami_cli, control_api, ctx, ask, lines, answers = k.nami_cli, k.control_api, k.ctx, k.ask, k.lines, k.answers
        oc_key, oc_key_two, own_key = k.keys_of
        secrets = k.secrets
        # The most providers: one from the environment and 11 of the app; the 13th is refused.
        made = [ask("POST", f"/api/models/provider/p{i}", {"preset": "deepseek"})[0] for i in range(11)]
        over = ask("POST", "/api/models/provider/p11", {"preset": "deepseek"})
        check("s903_the_most_providers", made == [200] * 11 and over[0] == 422 and "remove one first" in over[1]["problem"], (made, over))
        for i in range(11):
            ask("DELETE", f"/api/models/provider/p{i}")

        # The start reads the providers of the app from the override file, never from the environment.
        ask("POST", "/api/models/provider/oc", {"preset": "opencode-go", "key": own_key})
        ask("POST", "/api/models/provider/oc", {"headers": {"x-opencode-session": "fixed-{session}", "X-Extra": "one"}, "key": oc_key_two})
        loaded = Settings.load()
        os.environ["MODEL_PROVIDERS_APP"] = '[{"name":"envapp","format":"openai-chat","base_url":"https://e.mock/v1"}]'
        with_env = Settings.load()
        os.environ.pop("MODEL_PROVIDERS_APP")
        check("s903_the_start_reads_the_override_file_only", "oc" in loaded.model_providers_app and dict(loaded.provider_keys) == {"oc": oc_key_two}
              and "envapp" not in with_env.model_providers_app and "oc" in with_env.model_providers_app
              and any("MODEL_PROVIDERS_APP of the environment is not used" in w for w in with_env.config_warnings), with_env.config_warnings)
        ask("DELETE", "/api/models/provider/oc")

        # One INFO line for each change: name, format, host, header names; never a key or a header value.
        info = [line for line in lines if line.startswith("Model provider changed")]
        check("s903_one_line_for_each_change", any("provider=oc action=added format=openai-chat host=opencode.ai headers=x-opencode-session key=set" in line
                                                    for line in info)
              and any("provider=oc action=changed" in line and "headers=x-extra,x-opencode-session key=set" in line for line in info)
              and any("provider=oc action=removed" in line and "key=removed" in line for line in info)
              and not any("fixed-" in line or "t-{session}" in line for line in lines), info)

        # The options of `nami_cli.py api` that the API must refuse, on the new routes.
        requests = ["GET /api/models/presets", "POST /api/models/provider/oc " + json.dumps({"preset": "opencode-go", "key": oc_key}),
                    "DELETE /api/models/provider/oc"]
        try:
            cli = {flag: nami_cli.api(requests, **kw)
                   for flag, kw in (("--not-owner", {"owner": False}), ("--age", {"age": control_api.MAX_AGE + 60}),
                                    ("--bad-signature", {"bad_signature": True}), ("--no-header", {"no_header": True}))}
        except nami_cli.CliError as exc:
            print(f"  [SKIP] s903 nami_cli api: unavailable, {exc}")
            cli = {}
        if cli:
            check("s903_each_refusal_option_of_the_cli", all([a["status"] for a in got["answers"]] == [401, 401, 401] and got["key_file"] is None
                                                             and got["override_file"] == {} and got["model_list_requests"] == []
                                                             for got in cli.values()), cli)
            done = nami_cli.api([*requests[:2], "GET /api/models", requests[2]])
            check("s903_the_cli_adds_and_removes_a_provider", [a["status"] for a in done["answers"]] == [200, 200, 200, 200]
                  and done["model_list_requests"] == ["oc"], [a["status"] for a in done["answers"]])
            answers.append(json.dumps(cli) + json.dumps(done))
        text = json.dumps(answers) + "\n".join(lines) + repr(ctx.settings) + repr(ctx.llm)
        leaked = [i for i, key in enumerate(secrets) if key in text]
        check("s903_no_answer_or_log_line_has_a_key", leaked == [] and len(info) >= 4, leaked)


def test_s14_the_endpoints_of_the_presets() -> None:
    """Each preset gives a base URL for each format that it has. Each pair passes the check of a provider
    of the control app, the default pair (format, base_url) is one of them, and a POST with a preset and one of
    its formats stores the base URL of that format."""
    import json

    from app import model_settings as ms

    pairs = [(p.id, fmt, url) for p in ms.PRESETS for fmt, url in p.endpoints().items()]
    refused = []
    for pid, fmt, url in pairs:
        try:
            spec = ms.parse_providers(json.dumps([{"name": "p", "format": fmt, "base_url": url}]), app=True)[0]
        except ms.NotValid as exc:
            refused.append((pid, fmt, str(exc)))
            continue
        if spec.base_url != url or spec.format != fmt:
            refused.append((pid, fmt, spec.base_url))
    check("s911_each_endpoint_passes_the_check", not refused and len(pairs) > len(ms.PRESETS), refused)
    check("s911_the_default_pair_is_an_endpoint",
          all(list(p.endpoints().items())[0] == (p.format, p.base_url) and set(p.endpoints()) <= set(ms.FORMATS) for p in ms.PRESETS),
          [(p.id, p.endpoints()) for p in ms.PRESETS])
    with _s903_kit() as k:
        status, presets = k.ask("GET", "/api/models/presets")
        sent = {p["id"]: p["endpoints"] for p in presets.get("presets", [])}
        check("s911_the_presets_route_gives_the_endpoints", status == 200 and sent == {p.id: p.endpoints() for p in ms.PRESETS}, sent)
        made = k.ask("POST", "/api/models/provider/oca", {"preset": "opencode-go", "format": "anthropic-messages"})
        own = k.ask("POST", "/api/models/provider/ocb", {"preset": "opencode-go", "format": "gemini-generate", "base_url": "https://own.mock/v1"})
        check("s911_a_format_of_the_preset_takes_its_base_url",
              made[0] == 200 and own[0] == 200 and k.app_list() == [
                  {"name": "oca", "format": "anthropic-messages", "base_url": "https://opencode.ai/inference/go/anthropic",
                   "headers": {"x-opencode-session": "{session}"}},
                  {"name": "ocb", "format": "gemini-generate", "base_url": "https://own.mock/v1",
                   "headers": {"x-opencode-session": "{session}"}}], (made, own, k.app_list()))


def test_s14_a_stored_key_is_bound_to_its_host() -> None:
    """A stored key is bound to the host of the base URL of its provider. A base URL on another host does
    not get the key (the provider has no key until a new key comes with it); a provider of the environment that
    takes the name of an app provider on another host does not get its key; a key of before 2026-12-04 is bound to the
    host of now one time; the key route binds a key to the host of its provider."""
    import json

    from app import model_settings
    from app.providers import providers_of

    with _s903_kit() as k:
        ctx, path, key_file, ask, keys, lines, answers = k.ctx, k.path, k.key_file, k.ask, k.keys, k.lines, k.answers
        oc_key, oc_key_two, own_key = k.keys_of
        saved = {n: os.environ.get(n) for n in ("MODEL_PROVIDERS", "SHARED_API_KEY", "LLM_BASE_URL")}
        try:
            # (a) The base URL of an app provider moves to another host.
            ask("POST", "/api/models/provider/mv", {"preset": "deepseek", "key": oc_key})
            first_hosts = _key_hosts(key_file)
            same = ask("POST", "/api/models/provider/mv", {"base_url": "https://api.deepseek.com/beta"})
            moved = ask("POST", "/api/models/provider/mv", {"base_url": "https://elsewhere.mock/v1"})
            check("s903_a_key_does_not_follow_a_new_host", first_hosts == {"mv": "api.deepseek.com"}
                  and same[0] == 200 and same[1]["provider"]["key_set"] is True
                  and moved[0] == 200 and moved[1]["provider"]["key_set"] is False and moved[1]["provider"]["key_source"] == "none"
                  and "mv" not in keys() and providers_of(ctx.settings)["mv"].key == ""
                  and any("provider=mv action=changed" in line and "host=elsewhere.mock" in line and "key=removed" in line for line in lines),
                  (first_hosts, same, moved))
            again = ask("POST", "/api/models/provider/mv", {"base_url": "https://elsewhere2.mock/v1", "key": oc_key_two})
            check("s903_a_new_key_comes_with_the_new_host", again[0] == 200 and again[1]["provider"]["key_set"] is True
                  and _key_hosts(key_file) == {"mv": "elsewhere2.mock"} and providers_of(ctx.settings)["mv"].key == oc_key_two, again)
            # A provider in an order cannot move with no new key: it would have no key.
            ask("POST", "/api/models/use/background", {"order": [{"provider": "mv", "model": "m-one"}, {"provider": "primary"}]})
            before = path.read_text(encoding="utf-8")
            stuck = ask("POST", "/api/models/provider/mv", {"base_url": "https://third.mock/v1"})
            check("s903_an_ordered_provider_keeps_its_key_and_host", stuck[0] == 422 and "has no key" in stuck[1]["problem"]
                  and path.read_text(encoding="utf-8") == before and keys() == {"mv": oc_key_two}, stuck)
            ask("POST", "/api/models/use/background", {"reset": True})
            ask("DELETE", "/api/models/provider/mv")

            # (b) The environment gets a provider with the name of an app provider.
            ask("POST", "/api/models/provider/shared", {"preset": "openrouter", "key": own_key})
            env_open = '{"name":"open","format":"openai-responses","base_url":"https://o.mock/v1","key_env":"SYNTH_API_KEY"}'
            os.environ["SHARED_API_KEY"] = "synthetic-shared-env-key"
            os.environ["MODEL_PROVIDERS"] = f'[{env_open},{{"name":"shared","format":"openai-chat","base_url":"https://b.mock/v1","key_env":"SHARED_API_KEY"}}]'
            other_host = Settings.load()
            os.environ["MODEL_PROVIDERS"] = f'[{env_open},{{"name":"shared","format":"openai-chat","base_url":"https://openrouter.ai/api/v1","key_env":"SHARED_API_KEY"}}]'
            same_host = Settings.load()
            got, kept = providers_of(other_host)["shared"], providers_of(same_host)["shared"]
            check("s903_an_environment_provider_on_another_host_gets_no_stored_key", got.base_url == "https://b.mock/v1"
                  and got.key == "synthetic-shared-env-key" and "shared" not in dict(other_host.provider_keys)
                  and any("not used" in w for w in other_host.config_warnings) and kept.key == own_key
                  and keys().get("shared") == own_key, (got, other_host.config_warnings))
            os.environ["MODEL_PROVIDERS"] = f"[{env_open}]"

            # (c) A key of before 2026-12-04 (no host) is bound to the host of now, one time.
            key_file.write_text(json.dumps({"primary": oc_key}), encoding="utf-8")
            key_file.chmod(0o600)
            loaded = Settings.load()
            bound_once = _key_hosts(key_file)
            host_now = model_settings.host_of(loaded.llm_base_url)
            os.environ["LLM_BASE_URL"] = "https://moved.mock/v1"
            moved_away = Settings.load()
            check("s903_an_old_key_is_bound_to_the_host_of_now", loaded.llm_api_key == oc_key and bound_once == {"primary": host_now}
                  and moved_away.llm_api_key == "synthetic-primary-env-0001" and _key_hosts(key_file) == {"primary": host_now},
                  (bound_once, moved_away.llm_api_key == oc_key))
            os.environ.pop("LLM_BASE_URL")
            key_file.unlink()

            # (d) The key route binds a key of an environment provider to the host of that provider.
            set_open = ask("POST", "/api/models/key/open", {"key": oc_key_two})
            check("s903_the_key_route_binds_to_the_host", set_open[0] == 200 and set_open[1]["key_source"] == "stored"
                  and _key_hosts(key_file) == {"open": "o.mock"}, set_open)
            text = json.dumps(answers) + "\n".join(lines)
            check("s903_no_key_in_the_answers_of_the_host_binding", not any(key in text for key in k.secrets), "")
        finally:
            for n, v in saved.items():
                if v is None:
                    os.environ.pop(n, None)
                else:
                    os.environ[n] = v


def test_s14_a_header_name_like_a_credential() -> None:
    """The control API refuses a header name that can carry a credential, and writes nothing. A provider of
    the control app with such a header in an override file of before is left out with one ERROR line: the settings
    stay valid (the bot starts), an order that names it uses the primary, and the other providers keep their keys."""
    import json

    from app import model_settings, provider_keys
    from app.providers import plans_for, providers_of

    with _s903_kit() as k:
        ask, path, key_file, keys, lines, Settings = k.ask, k.path, k.key_file, k.keys, k.lines, k.Settings
        oc_key, _two, _own = k.keys_of
        before = path.read_text(encoding="utf-8") if path.exists() else None
        names = ("api-key", "cf-aig-authorization", "X-Portkey-Api-Key", "x-auth-token", "x-client-secret")
        bad = [ask("POST", "/api/models/provider/cred", {"format": "openai-chat", "base_url": "https://c.mock/v1", "headers": {name: "v"}})
               for name in names]
        check("s905_the_api_refuses_a_header_name_like_a_credential",
              all(st == 400 and "carries the key" in data.get("problem", "") for st, data in bad)
              and (path.read_text(encoding="utf-8") if path.exists() else None) == before and keys() == {}, bad)

        app_text = json.dumps([
            {"name": "cred", "format": "openai-chat", "base_url": "https://c.mock/v1", "headers": {"api-key": "synthetic-header-key"}},
            {"name": "good", "format": "openai-chat", "base_url": "https://good.mock/v1"}])
        stored = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        stored.update({"MODEL_PROVIDERS_APP": app_text,
                       "MODEL_USE_BACKGROUND": json.dumps([{"provider": "cred", "model": "m"}, {"provider": "primary"}])})
        path.write_text(json.dumps(stored), encoding="utf-8")
        provider_keys.write(str(key_file.parent), {"good": oc_key}, {"good": "good.mock"})
        loaded = Settings.load()
        found = providers_of(loaded)
        lines.clear()
        plans, _models = plans_for(loaded)
        errors = [line for line in lines if "control app not used" in line]
        check("s905_an_old_provider_with_such_a_header_is_left_out",
              [p for p in loaded.validate() if "provider" in p or "MODEL_" in p] == [] and model_settings.problems(loaded, env={}) == []
              and "cred" not in found and found["good"].key == oc_key and dict(loaded.provider_keys).get("good") == oc_key
              and len(errors) == 1 and "provider=cred" in errors[0] and "api-key" in errors[0]
              and plans["background"].primary and plans["background"].first == ()
              and any("provider=cred reason=not_configured" in line for line in lines)
              and not any("synthetic-header-key" in line for line in lines), (loaded.validate(), sorted(found), errors))


def test_s14_the_key_file_and_the_http_layer_of_the_key_routes() -> None:
    """A change that raises in its live part is undone; the key file is refused as a link, with another
    owner, or with too many keys; the key routes through `serve()`; a key for `anthropic`."""
    import asyncio
    import json
    from unittest.mock import patch

    from app import config, provider_keys

    b = _s14_base()
    control_api = b.control_api
    key_one, key_two = "plain-test-key-3333333333wxyz", "plain-test-anthropic-4444abcd"
    more = ["MODEL_PROVIDERS", "LLM_API_KEY", "LLM_FALLBACK_BASE_URL", "LLM_FALLBACK_MODEL", "LLM_FALLBACK_API_KEY", "ANTHROPIC_API_KEY",
            "REPLY_PROVIDER", "WORLD_MODEL_PROVIDER"]
    saved, known = {n: os.environ.get(n) for n in more}, set(provider_keys._known)
    try:
        for n in more:
            os.environ.pop(n, None)
        os.environ["LLM_API_KEY"] = "synthetic-primary-env-0001"
        with _s14_api(b) as env:
            ctx, table = env.ctx, env.table
            folder = str(ctx.settings.data_dir)
            key_file = Path(folder) / provider_keys.FILE

            # A change whose plans cannot be built: nothing changes, and the request gets no 200.
            class Breaks:
                def __init__(self) -> None:
                    self.keys: list = []
                    self.plans: dict = {}
                    self.model_cache: dict = {}

                def set_keys(self, *, primary: str, fallback: str) -> None:
                    self.keys.append(primary)

                def build_model_plans(self, settings) -> None:
                    raise RuntimeError("synthetic: the client cannot be built")

                def install_model_plans(self, settings, built) -> None:
                    return None

                def apply_model_settings(self, settings) -> None:
                    raise RuntimeError("synthetic: the client cannot be built")

            ctx.llm = Breaks()
            before = ctx.settings
            raised = ""
            try:
                table.change_key(ctx, "primary", key_one)
            except RuntimeError as exc:
                raised = type(exc).__name__
            check("s862_a_change_that_raises_is_undone", raised == "RuntimeError" and not key_file.exists() and ctx.settings is before
                  and ctx.settings.llm_api_key == "synthetic-primary-env-0001"
                  and all(key != key_one for key in ctx.llm.keys), [raised, key_file.exists()])
            provider_keys.write(folder, {"primary": key_one})
            ctx.settings = dataclasses.replace(ctx.settings, llm_api_key=key_one, provider_keys=(("primary", key_one),))
            raised = ""
            try:
                table.change_key(ctx, "primary", None)
            except RuntimeError as exc:
                raised = type(exc).__name__
            check("s862_a_removal_that_raises_is_undone", raised == "RuntimeError"
                  and json.loads(key_file.read_text(encoding="utf-8")) == {"primary": key_one} and ctx.settings.llm_api_key == key_one, raised)
            key_file.unlink()
            ctx.settings = before

            # The file: a link, another owner, too many keys.
            target = Path(folder) / "elsewhere.json"
            target.write_text(json.dumps({"primary": key_one}), encoding="utf-8")
            key_file.symlink_to(target)
            linked = Settings.load()
            check("s862_a_link_is_not_read", linked.llm_api_key == "synthetic-primary-env-0001"
                  and any("ELOOP" in w for w in linked.config_warnings), linked.config_warnings)
            key_file.unlink()
            target.unlink()
            # A broken link, a link to a folder, a folder in place of the file: no key, one warning, and a
            # change is refused (it must not write over a file that it cannot read).
            shapes = {}
            for shape in ("broken_link", "link_to_a_folder", "a_folder"):
                if shape == "broken_link":
                    key_file.symlink_to(Path(folder) / "missing.json")
                elif shape == "link_to_a_folder":
                    (Path(folder) / "a_folder").mkdir()
                    key_file.symlink_to(Path(folder) / "a_folder")
                else:
                    key_file.mkdir()
                got = Settings.load()
                with patch.object(table.log, "warning") as warned:
                    done = table.change_key(ctx, "primary", key_one)
                shapes[shape] = (got.llm_api_key == "synthetic-primary-env-0001" and len(got.config_warnings) > 0
                                 and not done.ok and done.problem == table.KEY_FILE_UNREADABLE and warned.call_count == 1)
                if key_file.is_symlink():
                    key_file.unlink()
                else:
                    key_file.rmdir()
            check("s862_a_link_or_a_folder_is_not_read", all(shapes.values()), shapes)
            provider_keys.write(folder, {"primary": key_one})
            with patch.object(provider_keys.os, "getuid", lambda: 4242):
                other = Settings.load()
            check("s862_a_file_of_another_owner_is_not_read", other.llm_api_key == "synthetic-primary-env-0001"
                  and any("not owned" in w for w in other.config_warnings), other.config_warnings)
            many = {f"p{i}": key_one for i in range(provider_keys.MOST + 1)}
            refused = ""
            try:
                provider_keys.write(folder, many)
            except provider_keys.NotWritten as exc:
                refused = str(exc)
            key_file.write_text(json.dumps(many), encoding="utf-8")
            key_file.chmod(0o600)
            _keys, told = provider_keys.load(folder)
            check("s862_too_many_keys", "more than" in refused and len(_keys) == provider_keys.MOST
                  and any("more than" in w for w in told), [refused, told])
            key_file.unlink()

            # The key routes through the HTTP layer, with a request double (no socket).
            try:
                from aiohttp import web  # noqa: F401
            except ImportError:
                print("  [SKIP] s862 HTTP layer: unavailable, aiohttp is not installed")
                return

            class Request:
                def __init__(self, method, path, header="", body=b""):
                    self.method, self.path, self.headers = method, path.partition("?")[0], ({"Authorization": header} if header else {})
                    self.path_qs = path
                    self.can_read_body, self.reads, self._body = True, 0, body

                async def read(self):
                    self.reads += 1
                    return self._body

            ctx.llm = None
            api = control_api.Api(ctx, clock=lambda: b.now, ticks=lambda: 0.0)
            head, member = f"tma {b.good}", f"tma {b.nami_cli.init_data(b.member, now=b.now)}"
            tested: list = []

            class Listed:
                def __init__(self, provider) -> None:
                    tested.append((provider.name, provider.key))

                async def model_names(self):
                    return []

                async def aclose(self) -> None:
                    return None

            def send(request):
                with patch.object(control_api, "build_model", lambda provider, model="": Listed(provider)):
                    got = asyncio.run(control_api.serve(api, request))
                return got.status, json.loads(got.body), got.headers.get("Cache-Control", "")

            body = json.dumps({"key": key_one}).encode()
            strangers = [Request("POST", "/api/models/key/primary", member, body), Request("DELETE", "/api/models/key/primary", member),
                         Request("POST", "/api/models/key/primary", "", body)]
            shut = [send(r)[0] for r in strangers]
            check("s862_http_no_body_is_read_without_an_owner", shut == [401, 401, 401] and all(r.reads == 0 for r in strangers)
                  and not key_file.exists() and tested == [], shut)
            post = Request("POST", "/api/models/key/primary", head, body)
            posted = send(post)
            removed = send(Request("DELETE", "/api/models/key/primary", head))
            check("s862_http_post_and_delete_of_a_key", posted[0] == 200 and posted[1]["key_source"] == "stored" and posted[2] == "no-store"
                  and post.reads == 1 and removed[0] == 200 and removed[1]["key_source"] == "environment" and removed[2] == "no-store"
                  and not key_file.exists() and key_one not in json.dumps([posted[1], removed[1]]), [posted[:2], removed[:2]])
            # The Anthropic provider: no key in the environment, a stored key makes it a provider.
            anthropic = send(Request("POST", "/api/models/key/anthropic", head, json.dumps({"key": key_two}).encode()))
            view = {p["name"]: p for p in api.answer("GET", "/api/models", head)[1]["providers"]}
            check("s862_a_key_for_anthropic", anthropic[0] == 200 and anthropic[1]["key_source"] == "stored" and anthropic[1]["test"] == "ok"
                  and tested[-1] == ("anthropic", key_two) and ctx.settings.anthropic_api_key == key_two
                  and view["anthropic"]["key_end"] == "abcd" and key_two not in json.dumps([anthropic[1], view]), anthropic[:2])
            gone = send(Request("DELETE", "/api/models/key/anthropic", head))
            check("s862_a_removed_anthropic_key", gone[0] == 200 and gone[1]["key_set"] is False and ctx.settings.anthropic_api_key == ""
                  and "anthropic" not in {p["name"] for p in api.answer("GET", "/api/models", head)[1]["providers"]}, gone[:2])
    finally:
        provider_keys._known.clear()
        provider_keys._known.update(known)
        for n, v in saved.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v
        for n in more:
            config.forget_env_before_override(n)


def test_s14_a_key_change_that_fails_in_its_commit() -> None:
    """An exception in each step of the commit of a key change undoes each step (the
    file, the running settings, the keys of the client, its plans by identity), also when a restore step raises
    too. The exception of the change goes on."""
    import asyncio
    from unittest.mock import patch

    from app import config, provider_keys
    from app.llm import LLMClient

    b = _s14_base()
    env_key, open_env, key_one = "synthetic-primary-env-0001", "synthetic-open-env-0001", "plain-test-key-5555555555wxyz"
    more = ["MODEL_PROVIDERS", "MODEL_USE_BACKGROUND", "LLM_API_KEY", "SYNTH_API_KEY", "LLM_FALLBACK_BASE_URL", "LLM_FALLBACK_MODEL",
            "LLM_FALLBACK_API_KEY", "ANTHROPIC_API_KEY"]
    saved, known = {n: os.environ.get(n) for n in more}, set(provider_keys._known)
    try:
        for n in more:
            os.environ.pop(n, None)
        with _s14_api(b) as env:
            os.environ.update({"LLM_API_KEY": env_key, "SYNTH_API_KEY": open_env,
                               "MODEL_PROVIDERS": '[{"name":"open","format":"openai-chat","base_url":"https://o.mock/v1","key_env":"SYNTH_API_KEY"}]',
                               "MODEL_USE_BACKGROUND": '[{"provider":"open","model":"m-one"},{"provider":"primary"}]'})
            ctx, table = env.ctx, env.table
            ctx.settings = dataclasses.replace(Settings.load(), owner_ids=b.owners)
            key_file = Path(str(ctx.settings.data_dir)) / provider_keys.FILE
            llm = LLMClient(api_key=env_key, base_url="https://p.mock", model="pm")
            llm.apply_model_settings(ctx.settings)
            ctx.llm = llm
            settings_before, plan_before = ctx.settings, llm.plans["background"]
            real_set_plans = llm.set_plans

            def same(raised: str, want: str = "RuntimeError") -> bool:
                return (raised == want and not key_file.exists() and ctx.settings is settings_before and llm._api_key == env_key
                        and llm.plans["background"] is plan_before and llm.plans["background"].first[0]._client.headers["Authorization"]
                        == f"Bearer {open_env}")

            def run(provider: str) -> str:
                try:
                    table.change_key(ctx, provider, key_one)
                except (RuntimeError, KeyError) as exc:
                    return type(exc).__name__
                return "none"

            # A raise in set_keys after the plans were installed; the restore of the keys raises too.
            with patch.object(llm, "set_keys", side_effect=RuntimeError("synthetic")):
                raised = run("open")
            check("s862_commit_a_raise_in_set_keys", same(raised), raised)
            # A raise in share_settings; the restore step of share_settings raises a different error.
            with patch.object(table, "share_settings", side_effect=[RuntimeError("synthetic"), KeyError("again")]):
                raised = run("primary")
            check("s862_commit_a_raise_in_share_settings", same(raised), raised)

            # A raise after set_plans inside the install of the plans.
            calls: list = []

            def set_plans_then_raise(plans) -> None:
                real_set_plans(plans)
                calls.append(1)
                if len(calls) == 1:
                    raise RuntimeError("synthetic")

            with patch.object(llm, "set_plans", side_effect=set_plans_then_raise):
                raised = run("open")
            check("s862_commit_a_raise_after_set_plans", same(raised) and len(calls) == 2, [raised, len(calls)])
            # The same, and the restore of the file raises too: the other steps still run.
            calls.clear()
            real_write = provider_keys.write
            writes: list = []

            def write_once(folder, keys, hosts=None) -> None:
                writes.append(dict(keys))
                if len(writes) > 1:
                    raise provider_keys.NotWritten("synthetic")
                real_write(folder, keys, hosts)

            with patch.object(llm, "set_plans", side_effect=set_plans_then_raise), patch.object(provider_keys, "write", side_effect=write_once), \
                    patch.object(table.log, "error") as told:
                raised = run("open")
            steps = [c.args[0] % c.args[1:] for c in told.call_args_list]
            check("s862_commit_a_restore_step_that_raises", raised == "RuntimeError" and ctx.settings is settings_before and llm._api_key == env_key
                  and llm.plans["background"] is plan_before and any("step=file" in line for line in steps)
                  and not any(key_one in line for line in steps), steps)
            key_file.unlink()
            asyncio.run(llm.aclose())
    finally:
        provider_keys._known.clear()
        provider_keys._known.update(known)
        for n, v in saved.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v
        for n in more:
            config.forget_env_before_override(n)


def test_s14_the_http_layer() -> None:
    """The HTTP layer of the API, with a request double (no socket)."""
    import asyncio
    import json
    import tempfile
    from unittest.mock import patch

    b = _s14_base()
    control_api = b.control_api
    now, good = b.now, b.good
    with _s14_api(b) as env:
        ctx = env.ctx
        # The HTTP layer, with a request double (no socket). It needs aiohttp for the answer object.
        try:
            from aiohttp import web
        except ImportError:
            web = None
            print("  [SKIP] s14 HTTP layer: unavailable, aiohttp is not installed")
        if web is not None:
            class Request:
                def __init__(self, method, path, header="", body=b"", error=None):
                    self.method, self.path, self.headers = method, path.partition("?")[0], ({"Authorization": header} if header else {})
                    self.path_qs, self.rel_url = path, _URL(path)
                    self.can_read_body, self.reads, self._body, self._error = True, 0, body, error

                async def read(self):
                    self.reads += 1
                    if self._error is not None:
                        raise self._error
                    return self._body

            api = control_api.Api(ctx, clock=lambda: now, ticks=lambda: 0.0)
            head = f"tma {good}"

            def send(request):
                got = asyncio.run(control_api.serve(api, request))
                return got.status, json.loads(got.body)

            stranger = Request("POST", "/api/settings/COCOA_ENABLED", "", b'{"value": true}')
            check("s14_http_no_body_is_read_without_an_init_data", send(stranger) == (401, {"error": "unauthorized"}) and stranger.reads == 0,
                  stranger.reads)
            asked = Request("POST", "/api/settings/COCOA_ENABLED", head, b'{"reset": true}')
            check("s14_http_an_owner_gets_the_answer_of_the_api", send(asked)[0] == 200 and asked.reads == 1, asked.reads)
            check("s14_http_the_query_reaches_the_route", send(Request("GET", "/api/turns?chat=x", head)) == (400, {"error": "not_a_chat"}), "")
            check("s14_http_a_big_body_gets_413", send(Request("POST", "/api/settings/COCOA_ENABLED", head,
                  error=web.HTTPRequestEntityTooLarge(max_size=1, actual_size=2))) == (413, {"error": "body_too_large"}), "")
            with patch.object(control_api.log, "error") as told, patch.object(control_api.log, "warning") as warned:
                dropped = send(Request("POST", "/api/settings/COCOA_ENABLED", head, error=ConnectionResetError()))
                unknown = send(Request("POST", "/api/settings/COCOA_ENABLED", head, error=KeyError("x")))
            check("s14_http_a_dropped_connection_is_a_warn_line", dropped == (400, {"error": "body_not_read"}) and warned.call_count == 1
                  and warned.call_args.args[0].startswith("Control API request body not read"), [dropped, warned.call_args])
            check("s14_http_an_unknown_exception_gets_500_and_one_line", unknown == (500, {"error": "internal"}) and told.call_count == 1
                  and told.call_args.args[1] == "KeyError", [unknown, told.call_args])
            notices = Request("GET", "/texts.json")
            got = asyncio.run(control_api.serve(api, notices))
            policy = got.headers.get("Content-Security-Policy", "")
            check("s14_http_the_notices_need_no_init_data", got.status == 200 and got.content_type == "application/json"
                  and notices.reads == 0 and b"start_failed" in got.body, got.status)
            check("s14_http_the_page_has_its_security_headers", "default-src 'none'" in policy and "script-src 'self' https://telegram.org" in policy
                  and "connect-src 'self'" in policy and "'unsafe-inline'" not in policy.split("style-src")[0]
                  and "unsafe-eval" not in policy.replace("'wasm-unsafe-eval'", "")
                  and got.headers.get("X-Content-Type-Options") == "nosniff", policy)
            home = Request("GET", "/?tab=chats")
            with tempfile.TemporaryDirectory() as empty, patch.object(control_api, "MIUIX_DIR", Path(empty)):
                missing = asyncio.run(control_api.serve(api, home))
            check("s14_http_no_bundle_gets_503_with_no_init_data", missing.status == 503 and home.reads == 0
                  and "default-src 'none'" in missing.headers.get("Content-Security-Policy", ""), missing.status)
            check("s14_http_a_post_to_the_page_path_is_refused", send(Request("POST", "/")) == (401, {"error": "unauthorized"}), "")
            check("s14_http_the_app_has_the_body_limit", control_api.build_app(ctx)._client_max_size == control_api.MAX_BODY, "")


def test_s14_the_texts_and_the_language_of_the_page() -> None:
    """The texts of the page are in the language of the user, and the page stores its own language."""
    import json
    from types import SimpleNamespace
    from unittest.mock import patch

    b = _s14_base()
    nami_cli, control_api = b.nami_cli, b.control_api
    owner, member, now = b.owner, b.member, b.now
    with _s14_api(b) as env:
        ctx = env.ctx
        # The texts of the page: in the language of the user, with no HTML tags.
        def view(lang: str) -> dict:
            api = control_api.Api(ctx, clock=lambda: now, ticks=lambda: 0.0, restart=lambda: None)
            head = f"tma {nami_cli.init_data(owner, now=now, lang=lang)}"
            return api.answer("GET", "/api/settings", head)[1]

        en, zh = view("en"), view("zh-hans")
        cocoa_en = next(r for g in en["groups"] for r in g["settings"] if r["key"] == "COCOA_ENABLED")
        cocoa_zh = next(r for g in zh["groups"] for r in g["settings"] if r["key"] == "COCOA_ENABLED")
        check("s14_the_page_texts_are_in_the_language_of_the_user", cocoa_en["name"] == "Hot cocoa" and cocoa_zh["name"] != "Hot cocoa"
              and en["groups"][0]["title"] == "Conversation" and zh["groups"][0]["title"] != "Conversation"
              and "cocoa" in cocoa_en["about"], [cocoa_en["name"], cocoa_zh["name"]])
        # Each value of a choice has a word in each language; the log level shows the word of the log lines.
        unnamed = []
        for client in ("en", "zh-hans", "zh-hant", "ja"):
            for row in (r for g in view(client)["groups"] for r in g["settings"] if r["kind"] == "choice"):
                labels = row.get("labels", [])
                if row["key"] == "LOG_LEVEL":
                    ok = labels == row["choices"]
                else:
                    ok = len(labels) == len(row["choices"]) and all(
                        label and label != value and not label.startswith("choice_") for label, value in zip(labels, row["choices"], strict=False))
                if not ok:
                    unnamed.append((client, row["key"], labels))
        check("s14_each_choice_value_has_a_label_in_each_language", not unnamed, unnamed[:4])
        # A value of .env that is not a choice has no label: a panel shows the value, not the name of a catalog key.
        from app.handlers import panel_table
        tone = panel_table.table.BY_KEY["PERSONA_TONE"]
        shown = [panel_table._row_value(tone, value) for value in ("unlisted", "normal")]
        check("s14_an_unknown_choice_value_shows_as_it_is", shown[0] == "unlisted" and shown[1] not in ("normal", ""), shown)
        all_texts = list(en["texts"].values()) + [r[k] for g in en["groups"] for r in g["settings"]
                                                  for k in (("name",) if r["key"] == "TZ_NAME" else ("name", "about"))]
        check("s14_the_page_texts_have_no_tags", set(en["texts"]) == set(control_api.PAGE_TEXTS) and all(all_texts)
              and not any("<" in text or text.startswith(("set_", "btn_", "panel_", "toast_")) for text in all_texts),
              [t for t in all_texts if "<" in t][:3])
        for name, data, want in (
            ("a_tag", nami_cli.init_data(owner, now=now, lang="zh-hant"), "zh-hant"),
            ("no_user", "auth_date=1", ""),
            ("not_text", "user=%7B%22language_code%22%3A5%7D", ""),
            ("not_a_tag", "user=%7B%22language_code%22%3A%22%3Cscript%3E%22%7D", ""),
        ):
            check(f"s14_language_{name}", control_api.init_data_language(data) == want, control_api.init_data_language(data))

        # The language of the page. The order: the choice of the page, the language of the private chat
        # of the owner, the language of the Telegram client, the locale of the bot. The choice of the page
        # does not change the language of the chat.
        chat_rows: dict[tuple[str, str], dict] = {}
        with_store = SimpleNamespace(settings=ctx.settings, llm=ctx.llm, proactive=None, follow_up=None, store=SimpleNamespace(
            plans=SimpleNamespace(
                get=lambda kind, key: chat_rows.get((kind, key)),
                put=lambda kind, key, payload="": chat_rows.__setitem__((kind, key), {"payload": payload}),
            ),
            memories=SimpleNamespace(set_recent_fill=lambda value: None),
        ))
        lang_api = control_api.Api(with_store, clock=lambda: now, ticks=lambda: 0.0, restart=lambda: None)
        english_client = f"tma {nami_cli.init_data(owner, now=now, lang='en')}"
        first = lang_api.answer("GET", "/api/settings", english_client)[1]
        check("s14_the_client_language_with_no_stored_language", first["language"] == "en"
              and [item["code"] for item in first["languages"]] == list(control_api.SUPPORTED_LOCALES)
              and all(item["label"] for item in first["languages"]), first.get("language"))
        with patch.object(control_api, "log_event") as event:
            stored_answer = lang_api.answer("POST", "/api/language", english_client, b'{"language": "zh"}')
        after = lang_api.answer("GET", "/api/settings", english_client)[1]
        check("s14_the_page_stores_its_own_language", stored_answer == (200, {"ok": True, "language": "zh"})
              and chat_rows == {("panel_locale", str(owner)): {"payload": "zh"}} and event.call_count == 1, [stored_answer, chat_rows])
        check("s14_the_stored_language_wins_over_the_client", after["language"] == "zh" and after["groups"][0]["title"] != "Conversation"
              and after["texts"]["save"] != "Save", [after["language"], after["groups"][0]["title"]])
        chat_rows[("chat_locale", str(owner))] = {"payload": "ja"}
        check("s14_the_choice_of_the_page_wins_over_the_chat_language", lang_api.answer("GET", "/api/settings", english_client)[1]["language"] == "zh", "")
        del chat_rows[("panel_locale", str(owner))]
        check("s14_the_chat_language_is_next", lang_api.answer("GET", "/api/settings", english_client)[1]["language"] == "ja", "")
        del chat_rows[("chat_locale", str(owner))]
        chat_rows[("panel_locale", str(owner))] = {"payload": "zh"}

        # A database that cannot be read or written: the page still has an answer.
        import sqlite3 as _sqlite3

        def locked(*args, **kwargs):
            raise _sqlite3.OperationalError("database is locked")

        broken = SimpleNamespace(settings=ctx.settings, llm=ctx.llm, proactive=None, follow_up=None,
                                 store=SimpleNamespace(plans=SimpleNamespace(get=locked, put=locked),
                                                       memories=SimpleNamespace(set_recent_fill=lambda value: None)))
        broken_api = control_api.Api(broken, clock=lambda: now, ticks=lambda: 0.0, restart=lambda: None)
        with patch.object(control_api.log, "warning") as warned:
            unread = control_api.page_locale(broken, owner, "ja")
            unwritten = broken_api.answer("POST", "/api/language", english_client, b'{"language": "zh"}')
        no_store = control_api.Api(SimpleNamespace(settings=ctx.settings, store=None), clock=lambda: now, ticks=lambda: 0.0)
        check("s14_a_locked_database_gives_the_client_language", unread == "ja" and warned.call_count == 2, [unread, warned.call_count])
        check("s14_a_language_that_is_not_stored_gets_503", unwritten == (503, {"error": "not_stored"})
              and no_store.answer("POST", "/api/language", english_client, b'{"language": "zh"}') == (503, {"error": "no_store"}), unwritten)
        before_bad = dict(chat_rows)
        bad = [lang_api.answer("POST", "/api/language", english_client, body) for body in
               (b'{"language": "xx"}', b'{"language": 5}', b'{"other": "zh"}', b"[1]", b"{")]
        check("s14_a_value_that_is_not_a_language_is_refused", [status for status, _ in bad] == [400, 400, 400, 400, 400]
              and chat_rows == before_bad, bad)
        as_member = lang_api.answer("POST", "/api/language", f"tma {nami_cli.init_data(member, now=now)}", b'{"language": "ja"}')
        check("s14_a_member_cannot_set_the_language", as_member == (401, {"error": "unauthorized"}) and chat_rows == before_bad, as_member)
        notices = json.loads(control_api.static_file("/texts.json")[0])
        check("s14_the_notices_are_catalog_text_of_each_locale", sorted(notices) == sorted(control_api.SUPPORTED_LOCALES)
              and all(sorted(texts) == sorted(control_api.PAGE_NOTICES) and all(texts.values()) for texts in notices.values())
              and notices["en"]["start_failed"] != notices["zh"]["start_failed"] and "Telegram" in notices["ja"]["start_failed"], notices.get("en"))

        shown_texts = lang_api.answer("GET", "/api/settings", english_client)[1]["texts"]
        check("s14_the_page_has_each_text_of_the_frame", set(shown_texts) == set(control_api.PAGE_TEXTS)
              and all(shown_texts.values()) and not any(text.startswith("app_") for text in shown_texts.values()),
              [name for name, text in shown_texts.items() if not text or text.startswith("app_")])


def test_s14_the_status() -> None:
    """The status tells who writes her replies, the features and the commit of the image."""
    from types import SimpleNamespace
    from unittest.mock import patch

    b = _s14_base()
    nami_cli, control_api = b.nami_cli, b.control_api
    member, now, good = b.member, b.now, b.good
    with _s14_api(b) as env:
        ctx = env.ctx
        # The status: who writes her replies, the features, and what waits for a restart.
        def models(reply: str, second: str, cooldown: bool = False):
            return SimpleNamespace(max_tokens=0, provider_status=lambda: {
                "model": "primary-m", "reply_model": reply, "second_model": second, "fallback_model": "backup-m",
                "primary_in_cooldown": cooldown})

        def status_of(llm) -> tuple:
            one = SimpleNamespace(settings=ctx.settings, store=ctx.store, llm=llm, proactive=None, follow_up=None, started_at=now - 60)
            return control_api.Api(one, clock=lambda: now, ticks=lambda: 0.0, restart=lambda: None).answer("GET", "/api/status", f"tma {good}")

        code, second_order = status_of(models("", "claude-m"))
        check("s14_status_with_the_reply_model_second", code == 200 and second_order["models"] == {
            "writer": "primary-m", "second": "claude-m", "backup": "backup-m", "primary_in_cooldown": ""}
            and second_order["started_at"] == int(now - 60), second_order.get("models"))
        check("s14_status_with_the_reply_model_first", status_of(models("claude-m", ""))[1]["models"]["writer"] == "claude-m"
              and status_of(models("claude-m", ""))[1]["models"]["second"] == "primary-m", "")
        check("s14_status_with_no_reply_model", status_of(models("", "", True))[1]["models"] == {
            "writer": "primary-m", "second": "", "backup": "backup-m", "primary_in_cooldown": "primary-m"}, "")
        # The cooldown is of the primary, also when the reply model is the first writer.
        first_and_cooldown = status_of(models("claude-m", "", True))[1]["models"]
        check("s14_status_names_the_model_that_is_in_cooldown", first_and_cooldown["writer"] == "claude-m"
              and first_and_cooldown["primary_in_cooldown"] == "primary-m", first_and_cooldown)
        on = ctx.settings.feature_names()[0]
        check("s14_status_has_the_features_with_their_names", [f["id"] for f in second_order["features_on"]] == list(on)
              and all(f["name"] and f["name"] != f["id"] for f in second_order["features_on"])
              and "features_off" not in second_order and "waiting" not in second_order, sorted(second_order))
        # The commit of the image: the build argument, checked; "" without one.
        revisions = {}
        sha256 = "979c1560024c83219f6c6a45a60992e4751e8c88b08af1caca57cff5cec1928a"
        for given in ("", "48d609c", "48D609C0123456789abcdef", "main", "48d609c; rm -rf", "abc", sha256, sha256 + "0"):
            with patch.dict(os.environ, {"NAMI_REVISION": given}):
                revisions[given] = status_of(models("", ""))[1]["revision"]
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NAMI_REVISION", None)
            revisions[None] = status_of(models("", ""))[1]["revision"]
        check("s14_status_has_the_commit_of_the_image", revisions == {
            "": "", "48d609c": "48d609c", "48D609C0123456789abcdef": "48d609c01234", "main": "", "48d609c; rm -rf": "", "abc": "",
            sha256: sha256[:12], sha256 + "0": "", None: ""},
            revisions)
        check("s14_a_feature_with_no_catalog_text_keeps_its_name", control_api._feature("new_thing", "en") == {"id": "new_thing", "name": "new_thing"}, "")
        check("s14_status_needs_an_owner", control_api.Api(ctx, clock=lambda: now, ticks=lambda: 0.0).answer(
            "GET", "/api/status", f"tma {nami_cli.init_data(member, now=now)}") == (401, {"error": "unauthorized"}), "")


def test_s14_a_restart_request() -> None:
    """A restart request: only an owner, and the process is not stopped in a test."""
    from unittest.mock import patch

    b = _s14_base()
    nami_cli, control_api = b.nami_cli, b.control_api
    member, now, good = b.member, b.now, b.good
    with _s14_api(b) as env:
        ctx = env.ctx
        # A restart request: only an owner, and the process is not stopped in a test.
        asked: list[int] = []
        api = control_api.Api(ctx, clock=lambda: now, ticks=lambda: 0.0, restart=lambda: asked.append(1))
        with patch.object(control_api, "log_event") as event:
            refused = api.answer("POST", "/api/restart", f"tma {nami_cli.init_data(member, now=now)}")
            not_post = api.answer("GET", "/api/restart", f"tma {good}")
            before_ok = list(asked)
            done = api.answer("POST", "/api/restart", f"tma {good}")
        check("s14_a_restart_needs_an_owner", refused == (401, {"error": "unauthorized"}) and not_post[0] == 404 and before_ok == [], [refused, not_post])
        check("s14_an_owner_can_ask_for_a_restart", done[0] == 200 and done[1].get("ok") is True and asked == [1]
              and event.call_count == 1 and event.call_args.args[1].startswith("Restart asked by=%s"), [done, asked, event.call_args])


def test_s14_the_files_of_the_page() -> None:
    """Only /texts.json and /ui.json are files outside the bundle: the HTML page is gone (the app is the
    bundle under /m/), and no other path gives a file."""
    b = _s14_base()
    control_api = b.control_api
    with _s14_api(b):
        check("s14_texts_and_ui_are_served", control_api.static_file("/texts.json")[1] == "application/json"
              and control_api.static_file("/ui.json") == (b"{}", "application/json"), "")
        others = ["/", "/app.js", "/app.css", "/index.html", "/tab_status.js", "/../config.py", "/app.py"]
        check("s14_no_other_file_is_served", all(control_api.static_file(path) is None for path in others),
              [path for path in others if control_api.static_file(path) is not None])


def test_s14_the_settings_of_the_server_and_its_start() -> None:
    """The settings of the server (PANEL_URL, PANEL_PORT), and the start and the stop of the server."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import patch

    b = _s14_base()
    control_api = b.control_api
    with _s14_api(b) as env:
        ctx = env.ctx
        # 3. The settings of the server.
        os.environ["PANEL_URL"] = "http://example.org"
        check("s14_panel_url_needs_https", any("PANEL_URL" in problem for problem in Settings.load().validate()), Settings.load().validate())
        os.environ["PANEL_URL"] = "https://example.org/"
        check("s14_panel_url_is_read", Settings.load().panel_url == "https://example.org"
              and not any("PANEL_URL" in problem for problem in Settings.load().validate()), Settings.load().panel_url)
        os.environ["PANEL_URL"] = "https://example.org/nami"
        check("s14_panel_url_has_no_path", any("root of a host name" in problem for problem in Settings.load().validate()), Settings.load().validate())
        os.environ.pop("PANEL_URL", None)

        with patch.object(control_api.log, "warning") as warned:
            no_owner = SimpleNamespace(settings=dataclasses.replace(ctx.settings, panel_port=18080, owner_ids=frozenset()))
            started = asyncio.run(control_api.start(no_owner))
        check("s14_no_owner_no_server", started is None and warned.call_count == 1
              and warned.call_args.args[0].startswith("Control API not started reason=no_owner_ids"), warned.call_args)
        asyncio.run(control_api.stop(None))

        class Runner:
            closed = 0

            async def cleanup(self):
                Runner.closed += 1

        asyncio.run(control_api.stop(Runner()))
        check("s14_stop_closes_the_server", Runner.closed == 1, Runner.closed)
        check("s14_no_server_no_app_address", getattr(no_owner, "panel_app_url", "") == "" and getattr(ctx, "panel_app_url", "") == "", "")
        check("s14_no_port_no_server", Settings.load().panel_port == 0 and asyncio.run(control_api.start(ctx)) is None, Settings.load().panel_port)
        check("s14_the_api_settings_are_not_in_the_override_list", not {"PANEL_PORT", "PANEL_HOST", "PANEL_URL"} & set(_config_allowed()), "")

        # The server on a port is not started here: the test runner allows no listening socket.
        # `nami_cli.py api --http` sends the same requests through a server on a local port.


async def _s14_send(runner, request: bytes) -> bytes:
    """The status line that the server of `runner` gives for these bytes. The bytes go to the real protocol object, with a
    transport in memory: the test runner allows no socket."""
    import asyncio

    class Wire(asyncio.Transport):
        sent = b""

        def write(self, data) -> None:
            self.sent += bytes(data)

        def is_closing(self) -> bool:
            return False

        def pause_reading(self) -> None:
            pass

        resume_reading = close = abort = pause_reading

    wire, protocol = Wire(), runner.server()
    protocol.connection_made(wire)
    try:
        protocol.data_received(request)
        for _ in range(1000):
            if wire.sent:
                break
            await asyncio.sleep(0.01)
        return wire.sent.split(b"\r\n")[0]
    finally:
        protocol.connection_lost(None)


def test_s14_a_compressed_body_of_a_stranger_stays_small() -> None:
    """The HTTP library must not write out the whole compressed body of a request that has no login: the
    control app has a public address."""
    import asyncio
    import tracemalloc
    import zlib

    b = _s14_base()
    packer = zlib.compressobj(9)
    body = b"".join(packer.compress(bytes(1 << 20)) for _ in range(64)) + packer.flush()
    head = (b"POST /api/settings/COCOA_ENABLED HTTP/1.1\r\nHost: example.org\r\nContent-Encoding: deflate\r\n"
            b"Content-Length: %d\r\n\r\n" % len(body))

    async def ask(ctx) -> tuple[bytes, int]:
        runner = b.control_api.make_runner(ctx)
        await runner.setup()
        tracemalloc.start()
        try:
            return await _s14_send(runner, head + body), tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
            await runner.cleanup()

    with _s14_api(b) as env:
        answer, peak = asyncio.run(ask(env.ctx))
    check("s14_a_compressed_body_of_a_stranger_is_refused", b" 401 " in answer, answer)
    check("s14_a_compressed_body_of_a_stranger_stays_small", peak < 8 << 20, f"{len(body)} bytes became {peak >> 20} MB")


def test_s14_a_request_that_the_server_cannot_read() -> None:
    """A stranger can send it: one WARN line, and no part of the request in the log. An idle connection ends after 75 s."""
    import asyncio
    import logging

    b = _s14_base()
    lines: list[tuple[str, str]] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append((record.levelname, self.format(record)))

    async def ask(ctx) -> tuple[list[bytes], float]:
        runner = b.control_api.make_runner(ctx)
        await runner.setup()
        try:
            head = b" /api/settings HTTP/1.1\r\nHost: example.org\r\n"
            long = b"GET" + head + b"Authorization: tma " + b"private" * 3000 + b"\r\n\r\n"
            broken = b"POST" + head + b"Content-Encoding: deflate\r\nContent-Length: 7\r\n\r\nprivate"
            answers = [await _s14_send(runner, long), await _s14_send(runner, broken)]
            try:
                raise RuntimeError("private")
            except RuntimeError:
                http.exception("Error handling request from %s", "192.0.2.1")
            return answers, runner.server().keepalive_timeout
        finally:
            await runner.cleanup()

    keep, http = Keep(), logging.getLogger("aiohttp.server")
    http.addHandler(keep)
    try:
        with _s14_api(b) as env:
            answers, idle = asyncio.run(ask(env.ctx))
    finally:
        http.removeHandler(keep)
    check("s14_an_unreadable_request_gets_400", b" 400 " in answers[0] and b" 401 " in answers[1], answers)
    check("s14_one_line_for_each_error_with_its_level", [(level, line.split(" at=")[0]) for level, line in lines] == [
        ("WARNING", "Control API request not read error=LineTooLong"),
        ("WARNING", "Control API request not read error=RequestPayloadError"),
        ("ERROR", "Control API request failed error=RuntimeError")], lines)
    check("s14_the_log_has_no_part_of_the_request", "private" not in str(lines), str(lines)[:300])
    check("s14_an_idle_connection_ends_after_75_seconds", idle == 75, idle)


def _config_allowed() -> frozenset:
    from app.config import ALLOWED_CONFIG_KEYS

    return frozenset(ALLOWED_CONFIG_KEYS)


@contextlib.contextmanager
def _s15_chats():
    """Section 15: a store double with a transaction, the settings of 2 owners and 3 allowed groups, and `ask`."""
    import contextlib
    import json
    import os
    import sqlite3
    import tempfile
    import time
    from types import SimpleNamespace

    eval_dir = str(Path(__file__).resolve().parent.parent / "eval")
    if eval_dir not in sys.path:
        sys.path.insert(0, eval_dir)
    import nami_cli

    from app import control_api
    from app.config import Settings
    from app.db.group_titles import GroupTitles

    owner, other_owner, member, group, second = 111, 333, 222, -100123, -100456
    now = time.time()
    saved = {n: os.environ.get(n) for n in ("DATA_DIR", "TG_BOT_TOKEN")}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["DATA_DIR"] = tmp
            os.environ["TG_BOT_TOKEN"] = nami_cli.API_TOKEN
            rows: dict = {}
            # `broken`: the write of this kind raises (`"*"`: each write). The transaction of the double
            # restores the rows when its scope raises, as `Store.transaction()` rolls back.
            broken = {"kind": ""}
            seen_since: list = []

            def plan_put(kind, key, payload="", **more):
                if broken["kind"] in ("*", kind):
                    raise sqlite3.OperationalError("synthetic")
                rows[(str(kind), str(key))] = {"payload": payload}

            @contextlib.contextmanager
            def transaction():
                saved_rows = dict(rows)
                try:
                    yield
                except BaseException:
                    rows.clear()
                    rows.update(saved_rows)
                    raise

            def group_ids_seen(since):
                if broken["kind"] == "seen":
                    raise sqlite3.OperationalError("synthetic")
                seen_since.append(since)
                return [-100888, 7]

            store = SimpleNamespace(
                plans=SimpleNamespace(get=lambda kind, key: rows.get((str(kind), str(key))), put=plan_put),
                transaction=transaction, messages=SimpleNamespace(group_ids_seen=group_ids_seen),
                group_titles=GroupTitles())
            settings = dataclasses.replace(
                Settings.load(), owner_ids=frozenset({owner, other_owner}), allowed_chat_ids=frozenset({group, second, 444}),
                allow_any_chat=False, proactive_enabled=True, proactive_chat_ids=frozenset(), persona_tone="normal",
                interject_probability=0.15, tz_offset=8.0)
            ctx = SimpleNamespace(settings=settings, store=store, llm=SimpleNamespace(max_tokens=0), proactive=None, follow_up=None)
            store.group_titles.remember(group, "Tea room")
            store.group_titles.remember(-100777, "Not allowed")
            api = control_api.Api(ctx, clock=lambda: now, ticks=lambda: 0.0)
            head = f"tma {nami_cli.init_data(owner, now=now, lang='en')}"

            def ask(method, url, body=None, data=None, header=head):
                raw = data if data is not None else (b"" if body is None else json.dumps(body).encode())
                return api.answer(method, url, header, raw)

            def chat(chat_id):
                return {item["id"]: item for item in ask("GET", "/api/chats")[1]["chats"]}[chat_id]

            yield SimpleNamespace(nami_cli=nami_cli, owner=owner, other_owner=other_owner, member=member, group=group,
                                  second=second, now=now, rows=rows, broken=broken, seen_since=seen_since, store=store,
                                  settings=settings, ctx=ctx, ask=ask, chat=chat)
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_s15_the_list_of_chats() -> None:
    """The control app lists the allowed groups and the private chat of the owner. Through `Api.answer()`,
    no socket."""
    with _s15_chats() as t:
        owner, member, group, second, now = t.owner, t.member, t.group, t.second, t.now
        rows, ask, chat = t.rows, t.ask, t.chat
        nami_cli = t.nami_cli
        status, body = ask("GET", "/api/chats")
        check("s15_the_list_has_the_private_chat_of_the_owner_and_the_allowed_groups", status == 200
              and [item["id"] for item in body["chats"]] == [owner, second, group], body)
        check("s15_a_chat_has_its_title_and_the_defaults", chat(group) == {
            "id": group, "kind": "group", "title": "Tea room", "tone": "normal", "tone_default": True, "pacing": 0.15,
            "pacing_default": True, "proactive": "on", "language": ""} and chat(second)["title"] == "" and chat(owner)["kind"] == "private",
            chat(group))
        check("s15_the_list_has_the_names_for_the_page", body["tones"] == ["normal", "savage", "mild"] and body["default_tone"] == "normal"
              and body["default_pacing"] == 0.15 and body["tone_labels"]["savage"] == "Savage" and sorted(body["language_labels"]) == ["en", "ja", "zh", "zh-tw"],
              body)
        as_member = f"tma {nami_cli.init_data(member, now=now)}"
        check("s15_a_member_gets_no_chat_and_changes_none", ask("GET", "/api/chats", header=as_member) == (401, {"error": "unauthorized"})
              and ask("POST", f"/api/chats/{group}", {"tone": "mild"}, header=as_member) == (401, {"error": "unauthorized"}) and not rows, rows)


def test_s15_the_tone_of_a_chat() -> None:
    """A tone is stored until the next 04:00 of the bot, and its 2 rows are stored together."""
    from unittest.mock import patch

    from app import chat_settings

    with _s15_chats() as t:
        owner, group, second, now = t.owner, t.group, t.second, t.now
        rows, broken, store, ask, chat = t.rows, t.broken, t.store, t.ask, t.chat
        # The tone: a name of the persona, until the next 04:00 of the bot.
        with patch.object(chat_settings.log, "info") as told:
            changed = ask("POST", f"/api/chats/{group}", {"tone": "savage"})
        until = float(rows[("chat_tone_pinned_until", str(group))]["payload"])
        check("s15_a_tone_is_stored_until_the_next_0400", changed == (200, {"ok": True, "changed": "tone"})
              and rows[("chat_tone", str(group))]["payload"] == "savage" and now < until <= now + 86400 + 1
              and chat(group)["tone"] == "savage" and chat(group)["tone_default"] is False and chat(second)["tone_default"] is True, [changed, until])
        line = [call.args for call in told.call_args_list if call.args[0].startswith("Chat setting changed")]
        check("s15_a_change_writes_one_event_line_with_no_title", len(line) == 1 and line[0][1:] == (group, "tone", "savage", owner)
              and "Tea room" not in repr(line), line)
        check("s15_a_tone_whose_time_is_over_is_the_default", chat_settings.tone_of(store, group, "normal", now=until + 1) == ("normal", True)
              and chat_settings.tone_of(store, group, "normal", now=until - 1) == ("savage", False), "")
        # 2026-11-20 03:00 and 05:00 at UTC+8: the same day at 04:00, and the next day at 04:00.
        at_0300 = 1795114800.0
        check("s15_the_next_0400", chat_settings.next_4am(8.0, now=at_0300) == at_0300 + 3600
              and chat_settings.next_4am(8.0, now=at_0300 + 7200) == at_0300 + 3600 + 86400, chat_settings.next_4am(8.0, now=at_0300))
        reset = ask("POST", f"/api/chats/{group}", {"tone": "default"})
        check("s15_the_default_tone_removes_the_time", reset[0] == 200 and rows[("chat_tone", str(group))]["payload"] == "default"
              and rows[("chat_tone_pinned_until", str(group))]["payload"] == "0" and chat(group)["tone_default"] is True, reset)
        # The second row of a tone is not stored: the first row is not kept either.
        before = dict(rows)
        broken["kind"] = "chat_tone_pinned_until"
        half = ask("POST", f"/api/chats/{group}", {"tone": "mild"})
        broken["kind"] = ""
        check("s15_a_tone_and_its_time_are_stored_together_or_not_at_all", half == (503, {"error": "not_stored"}) and rows == before
              and chat(group)["tone_default"] is True, [half, rows.get(("chat_tone", str(group)))])
        rows[("chat_tone", str(second))] = {"payload": "not-a-tone"}
        check("s15_a_stored_tone_that_is_no_tone_is_the_default", chat(second)["tone"] == "normal" and chat(second)["tone_default"] is True, chat(second))


def test_s15_the_pacing_her_own_messages_and_the_language_of_a_chat() -> None:
    """The pacing, a pause of her own messages and the language of one chat."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from app import chat_settings, control_api
    from app.i18n import stored_locale

    with _s15_chats() as t:
        owner, group, second = t.owner, t.group, t.second
        rows, store, ask, chat = t.rows, t.store, t.ask, t.chat
        # The pacing: a number from 0 to 1. Model-free, but the body is untrusted input.
        paced = ask("POST", f"/api/chats/{group}", {"pacing": 0.3})
        check("s15_a_pacing_is_stored", paced[0] == 200 and rows[("chat_pacing", str(group))]["payload"] == "0.30"
              and chat(group)["pacing"] == 0.3 and chat(group)["pacing_default"] is False, paced)
        before = dict(rows)
        bad = {name: ask("POST", f"/api/chats/{group}", data=raw) for name, raw in {
            "above": b'{"pacing": 1.5}', "below": b'{"pacing": -0.1}', "text": b'{"pacing": "0.3"}', "true": b'{"pacing": true}',
            "inf": b'{"pacing": 1e999}', "nan": b'{"pacing": NaN}', "null": b'{"pacing": null}', "list": b'{"pacing": [0.3]}',
            "tone_unknown": b'{"tone": "angry"}', "tone_number": b'{"tone": 1}', "tone_list": b'{"tone": ["mild"]}',
            "paused_number": b'{"proactive_paused": 1}', "paused_text": b'{"proactive_paused": "yes"}',
            "language_unknown": b'{"language": "xx"}', "language_number": b'{"language": 5}', "language_long": b'{"language": "' + b"e" * 40 + b'"}',
        }.items()}
        check("s15_a_value_that_is_not_one_gets_400_and_stores_nothing", all(got == (400, {"error": "not_a_value"}) for got in bad.values())
              and rows == before, {name: got for name, got in bad.items() if got != (400, {"error": "not_a_value"})})
        shape = {name: ask("POST", f"/api/chats/{group}", data=raw) for name, raw in {
            "two": b'{"tone": "mild", "pacing": 0.2}', "none": b"{}", "a_list": b'["tone"]', "other": b'{"title": "x"}', "not_json": b"{",
        }.items()}
        check("s15_a_body_must_have_one_known_change", shape["two"] == (400, {"error": "one_change"}) and shape["none"] == (400, {"error": "one_change"})
              and shape["a_list"] == (400, {"error": "one_change"}) and shape["other"] == (400, {"error": "not_a_setting"})
              and shape["not_json"] == (400, {"error": "body_not_json"}) and rows == before, shape)
        check("s15_a_big_body_is_refused", ask("POST", f"/api/chats/{group}", data=b"x" * (control_api.MAX_BODY + 1)) == (413, {"error": "body_too_large"}), "")
        back = ask("POST", f"/api/chats/{group}", {"pacing": "default"})
        check("s15_the_default_pacing", back[0] == 200 and rows[("chat_pacing", str(group))]["payload"] == "default"
              and chat(group)["pacing"] == 0.15 and chat(group)["pacing_default"] is True, back)
        rows[("chat_pacing", str(second))] = {"payload": "nan"}
        check("s15_a_stored_pacing_that_is_not_finite_is_the_default", chat(second)["pacing"] == 0.15 and chat(second)["pacing_default"] is True, chat(second))

        # Her own messages, and the language.
        paused = ask("POST", f"/api/chats/{group}", {"proactive_paused": True})
        check("s15_her_own_messages_are_paused_for_one_chat", paused[0] == 200 and chat(group)["proactive"] == "paused"
              and chat(second)["proactive"] == "on", [paused, chat(group)])
        again = ask("POST", f"/api/chats/{group}", {"proactive_paused": False})
        check("s15_her_own_messages_are_on_again", again[0] == 200 and chat(group)["proactive"] == "on", again)
        language = ask("POST", f"/api/chats/{group}", {"language": "zh-Hant"})
        check("s15_a_language_is_stored_as_a_locale", language[0] == 200 and rows[("chat_locale", str(group))]["payload"] == "zh-tw"
              and chat(group)["language"] == "zh-tw" and ("panel_locale", str(owner)) not in rows, language)
        no_choice = ask("POST", f"/api/chats/{group}", {"language": "default"})
        check("s15_the_default_language_is_no_choice", no_choice[0] == 200 and chat(group)["language"] == ""
              and stored_locale(store.plans.get, "chat_locale", group) is None, no_choice)
        # Each reader of the row reads `default` as no choice, as a chat with no row.
        from app import tools
        from app.i18n import get_chat_locale, get_context_locale, set_context_locale
        # With a locale of the context, a chat with no row uses it: a reader that takes `default`
        # for a locale gives the language of the bot instead.
        previous = get_context_locale()
        set_context_locale("ja")
        try:
            readers = (get_chat_locale(store, group), get_chat_locale(store, -100999))
        finally:
            set_context_locale(previous)
        check("s15_the_language_readers_read_default_as_no_row", readers == ("ja", "ja")
              and tools._tool_locale(SimpleNamespace(store=store, chat_id=group)) is None, readers)
        with patch.object(chat_settings.log, "warning") as warned:
            odd = ask("POST", f"/api/chats/{group}", {"x\nChat setting changed chat=1": 1})
        check("s15_an_unknown_key_gets_400_before_any_read_or_line", odd == (400, {"error": "not_a_setting"}) and warned.call_count == 0, odd)


def test_s15_only_a_chat_of_the_list_and_the_errors_of_the_store() -> None:
    """Only a chat of the list can change, also with ALLOWED_CHAT_IDS=*, and an error of the store gets 503."""
    import time
    from unittest.mock import patch

    from app import chat_settings, dm_groups

    with _s15_chats() as t:
        owner, other_owner, group = t.owner, t.other_owner, t.group
        rows, broken, ctx, ask, chat = t.rows, t.broken, t.ctx, t.ask, t.chat
        settings, seen_since = t.settings, t.seen_since
        # Only a chat of the list.
        before = dict(rows)
        others = {name: ask("POST", f"/api/chats/{name}", {"tone": "mild"}) for name in (
            "-100777", str(other_owner), "444", "0", "abc", "-100123x", "1" * 30, "")}
        check("s15_a_chat_that_is_not_in_the_list_gets_404", all(got == (404, {"error": "not_a_chat"}) for got in others.values())
              and rows == before, others)
        check("s15_her_private_chat_with_the_owner_can_be_changed", ask("POST", f"/api/chats/{owner}", {"tone": "mild"})[0] == 200
              and chat(owner)["tone"] == "mild", chat(owner))

        # The database does not store: a WARN line with the type only, and the status 503.
        broken["kind"] = "*"
        with patch.object(chat_settings.log, "warning") as warned, patch.object(chat_settings.log, "info") as told:
            lost = ask("POST", f"/api/chats/{group}", {"pacing": 0.5})
        broken["kind"] = ""
        check("s15_a_database_error_gets_503_and_one_warn_line", lost == (503, {"error": "not_stored"}) and warned.call_count == 1
              and warned.call_args.args[1:] == (group, "pacing", "OperationalError") and told.call_count == 0, [lost, warned.call_args])

        # ALLOWED_CHAT_IDS=*: the groups with a stored message in the last NAMES_DAYS days, and the
        # groups whose title she got since the start. A private chat of the store is not a group.
        ctx.settings = dataclasses.replace(settings, allowed_chat_ids=frozenset(), allow_any_chat=True)
        seen_since.clear()
        chat_settings._seen["at"] = None
        listed = [item["id"] for item in ask("GET", "/api/chats")[1]["chats"]]
        ask("GET", "/api/chats")
        check("s15_with_any_chat_the_list_has_the_groups_she_has_seen", listed == [owner, -100888, -100777, group]
              and len(seen_since) == 1 and abs(seen_since[0] - (time.time() - dm_groups.NAMES_DAYS * 86400)) < 60, [listed, seen_since])
        check("s15_with_any_chat_a_group_of_the_store_can_be_changed", ask("POST", "/api/chats/-100888", {"tone": "mild"})[0] == 200
              and ask("POST", "/api/chats/7", {"tone": "mild"})[0] == 404 and len(seen_since) == 1, seen_since)
        # The list of the store is not read: 503 and one WARN line with a known key and the type only.
        chat_settings._seen["at"] = None
        broken["kind"] = "seen"
        with patch.object(chat_settings.log, "warning") as warned:
            unread = ask("POST", "/api/chats/-100888", {"pacing": 0.2})
        broken["kind"] = ""
        check("s15_a_list_that_is_not_read_gets_503_and_one_warn_line", unread == (503, {"error": "not_read"}) and warned.call_count == 1
              and warned.call_args.args[1:] == (-100888, "pacing", "OperationalError"), [unread, warned.call_args])
        chat_settings._seen["at"] = None
        ctx.settings = settings


def test_s16_the_discover_view_of_the_control_api() -> None:
    """`GET /api/discover` gives the model use of today (all, for each kind, for each model), the newest
    failed attempts and the outcomes of her own messages: counts and model names, no text of an error."""
    import json
    import os
    import sqlite3
    import tempfile
    import time
    from types import SimpleNamespace
    from unittest.mock import patch

    eval_dir = str(Path(__file__).resolve().parent.parent / "eval")
    if eval_dir not in sys.path:
        sys.path.insert(0, eval_dir)
    import nami_cli

    from app import chat_settings, control_api
    from app.config import Settings
    from app.db import Store
    from app.cost import day_start

    owner, member, group, outside = 111, 222, -100123, -100999
    saved = {n: os.environ.get(n) for n in ("DATA_DIR", "TG_BOT_TOKEN")}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["DATA_DIR"] = tmp
            os.environ["TG_BOT_TOKEN"] = nami_cli.API_TOKEN
            store = Store(str(Path(tmp) / "discover.db"))
            settings = dataclasses.replace(Settings.load(), owner_ids=frozenset({owner}), allowed_chat_ids=frozenset({group}),
                                           allow_any_chat=False, tz_offset=8.0, cost_prices={})
            ctx = SimpleNamespace(settings=settings, store=store, llm=SimpleNamespace(max_tokens=0), proactive=None, follow_up=None)
            now = time.time()
            api = control_api.Api(ctx, clock=lambda: now, ticks=lambda: 0.0)
            head = f"tma {nami_cli.init_data(owner, now=now, lang='en')}"
            secret = "Lin said the plan is at noon"
            # Today: 2 requests of the primary, 1 that failed and then went to the second model, 1 memory call.
            for model, kind, status, attempt, request, error in (
                ("primary", "reply", "ok", 1, "a", ""), ("primary", "reply", "error", 1, "b", secret),
                ("second", "reply", "ok", 2, "b", ""), ("primary", "memory", "ok", 1, "c", ""),
                ("primary", "chat", "ok", 1, "d", ""), ("primary", "world", "ok", 1, "e", ""),
            ):
                store.llm.record_call(kind=kind, model=model, input_tokens=100, output_tokens=10, duration_ms=3000,
                                      status=status, error=error, request_id=request, attempt=attempt, chat_id=group)
            # Yesterday: not counted.
            store.llm.record_call(kind="reply", model="old", input_tokens=1, output_tokens=1, duration_ms=1, status="error")
            with store._lock:
                store._conn.execute("UPDATE llm_calls SET ts = ? WHERE model = 'old'", (int(now) - 2 * 86400,))
            start = day_start(now, 8.0)
            store.counters.set(group, f"proactive_sent_{start}", 2)
            store.counters.set(owner, f"proactive_passed_{start}", 3)
            store.counters.set(outside, f"proactive_sent_{start}", 7)
            store.counters.set(group, f"proactive_sent_{start - 86400}", 9)

            status, body = api.answer("GET", "/api/discover", head)
            check("s16_an_owner_gets_the_facts_of_today", status == 200 and body["since"] == start
                  and {k: body["total"][k] for k in ("requests", "attempts", "failed", "output_tokens", "mean_ms")}
                  == {"requests": 5, "attempts": 6, "failed": 1, "output_tokens": 60, "mean_ms": 3000}, body.get("total"))
            check("s16_the_use_of_each_model_counts_attempts", [(m["model"], m["attempts"], m["failed"]) for m in body["by_model"]]
                  == [("primary", 5, 1), ("second", 1, 0)] and all("requests" not in m for m in body["by_model"]), body["by_model"])
            kinds = {k["label"]: k for k in body["by_kind"]}
            check("s16_kinds_with_one_label_are_one_row", sorted(kinds) == ["chat", "her world", "memory"]
                  and (kinds["chat"]["attempts"], kinds["chat"]["requests"], kinds["chat"]["failed"]) == (4, 3, 1), body["by_kind"])
            # A second owner: the same chats are counted for each owner who asks.
            ctx.settings = dataclasses.replace(settings, owner_ids=frozenset({owner, 333}))
            store.counters.set(333, f"proactive_sent_{start}", 4)
            other = control_api.Api(ctx, clock=lambda: now, ticks=lambda: 0.0)
            both = [a.answer("GET", "/api/discover", f"tma {nami_cli.init_data(who, now=now)}")[1]["own_messages"]["sent"]
                    for a, who in ((api, owner), (other, 333))]
            check("s16_each_owner_sees_the_messages_of_each_owner", both == [6, 6], both)
            store.counters.set(333, f"proactive_sent_{start}", 0)
            ctx.settings = settings
            failure = body["failures"][0]
            check("s16_a_failure_has_no_error_text", len(body["failures"]) == 1 and set(failure) == {"ts", "time", "kind", "model", "attempt"}
                  and (failure["kind"], failure["model"], failure["attempt"]) == ("chat", "primary", 1)
                  and "Lin" not in json.dumps(body) and "noon" not in json.dumps(body), body["failures"])
            check("s16_the_time_of_a_failure_is_in_the_time_zone_of_the_bot",
                  failure["time"] == time.strftime("%H:%M", time.gmtime(failure["ts"] + 8 * 3600)), failure)
            check("s16_her_own_messages_of_today_in_the_chats_of_the_list", body["own_messages"] == {"sent": 2, "passed": 3, "dropped": 0, "failed": 0},
                  body["own_messages"])
            with patch.object(control_api, "FAILURES", 0):
                check("s16_the_count_of_failures_has_a_limit", api.answer("GET", "/api/discover", head)[1]["failures"] == [], "")
            check("s16_a_member_gets_401", api.answer("GET", "/api/discover", f"tma {nami_cli.init_data(member, now=now)}")
                  == (401, {"error": "unauthorized"}), "")
            japanese = api.answer("GET", "/api/discover", f"tma {nami_cli.init_data(owner, now=now, lang='ja')}")[1]
            check("s16_the_labels_follow_the_page_language", sorted(k["label"] for k in japanese["by_kind"]) == sorted(["会話", "彼女の世界", "記憶"]),
                  japanese["by_kind"])

            def broken(*args, **kwargs):
                raise sqlite3.OperationalError("synthetic")

            with patch.object(store.llm, "usage_since", broken), patch.object(control_api.log, "warning") as warned:
                lost = api.answer("GET", "/api/discover", head)
            check("s16_a_database_error_gets_503_and_one_warn_line", lost == (503, {"error": "not_read"}) and warned.call_count == 1
                  and warned.call_args.args[1:] == ("OperationalError",), [lost, warned.call_args])
            chat_settings._seen["at"] = None
            store.close()
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_s16_the_turns_of_the_page_activity() -> None:
    """`GET /api/turns` and `GET /api/turns/<ID>` give the ring of `app/activity.py` to an owner only:
    newest first, `?chat=` for one chat, the steps of one turn, and no chat text."""
    import asyncio
    import json
    import os
    import time
    from types import SimpleNamespace

    eval_dir = str(Path(__file__).resolve().parent.parent / "eval")
    if eval_dir not in sys.path:
        sys.path.insert(0, eval_dir)
    import nami_cli

    from app import activity, control_api, trace
    from app.config import Settings

    owner, member = 111, 222
    saved = os.environ.get("TG_BOT_TOKEN")
    activity.reset()
    try:
        os.environ["TG_BOT_TOKEN"] = nami_cli.API_TOKEN
        settings = dataclasses.replace(Settings.load(), owner_ids=frozenset({owner}))
        ctx = SimpleNamespace(settings=settings, store=None)
        now = time.time()
        api = control_api.Api(ctx, clock=lambda: now, ticks=lambda: 0.0)
        head = f"tma {nami_cli.init_data(owner, now=now, lang='en')}"
        stranger = f"tma {nami_cli.init_data(member, now=now)}"
        with trace.turn("reply") as joined:
            trace.trace("reply", "gates passed", chat=-100123, stage="gate", verdict="go", rule="interject_bubble_limit",
                        direct=False, text=trace.text("Lin said the plan is at noon"))
            trace.trace("reply", "guards: the answer", chat=-100123, stage="guards", verdict="drop", rule="pass")
            trace.trace("reply", "record: the reply", chat=-100123, stage="record", verdict="drop", rule="silence", delivered=0)
        with trace.turn("reply") as private:
            trace.trace("reply", "gates passed", chat=333, stage="gate", verdict="go", rule="bubble_limit", direct=True)
            trace.trace("reply", "record: the reply", chat=333, stage="record", verdict="go", rule="sent", delivered=1)

        status, body = api.answer("GET", "/api/turns", head)
        check("s16_turns_newest_first", status == 200 and [t["id"] for t in body["turns"]] == [private, joined]
              and body["limit"] == activity.MAX_TURNS and "steps" not in body["turns"][0], body)
        row = body["turns"][1]
        check("s16_turns_a_row", {k: row[k] for k in ("kind", "chat", "outcome", "rule", "bubbles")}
              == {"kind": "join", "chat": -100123, "outcome": "passed", "rule": "pass", "bubbles": 0}
              and isinstance(row["ms"], int) and row["ended"] >= row["started"], row)
        status, body = api.answer("GET", "/api/turns?chat=333", head)
        check("s16_turns_of_one_chat", status == 200 and [t["id"] for t in body["turns"]] == [private], body)
        check("s16_turns_a_chat_that_is_not_a_number", api.answer("GET", "/api/turns?chat=x", head) == (400, {"error": "not_a_chat"}), "")
        status, one = api.answer("GET", f"/api/turns/{joined}", head)
        check("s16_turns_one_turn_with_its_steps", status == 200 and [(s["stage"], s["verdict"], s["rule"]) for s in one["steps"]]
              == [("gate", "go", "interject_bubble_limit"), ("guards", "drop", "pass"), ("record", "drop", "silence")], one)
        check("s16_turns_no_text", "Lin" not in json.dumps(one) and "chars" not in json.dumps(one), one)
        check("s16_turns_an_unknown_turn", [api.answer("GET", path, head) for path in ("/api/turns/0000aaaa", "/api/turns/../x")]
              == [(404, {"error": "not_a_turn"})] * 2, "")
        refused = [api.answer("GET", path, auth) for path in ("/api/turns", f"/api/turns/{joined}")
                   for auth in (stranger, "", "tma x")]
        check("s16_turns_only_for_an_owner", refused == [(401, {"error": "unauthorized"})] * 6, refused)
        refused_async = [asyncio.run(api.answer_async("GET", path, stranger)) for path in ("/api/turns", f"/api/turns/{joined}")]
        check("s16_turns_only_for_an_owner_async", refused_async == [(401, {"error": "unauthorized"})] * 2, refused_async)
        status, body = asyncio.run(api.answer_async("GET", "/api/turns?chat=-100123", head))
        check("s16_turns_the_query_through_the_async_route", status == 200 and [t["id"] for t in body["turns"]] == [joined], body)
    finally:
        activity.reset()
        if saved is None:
            os.environ.pop("TG_BOT_TOKEN", None)
        else:
            os.environ["TG_BOT_TOKEN"] = saved


def test_s16_her_room_for_the_picture() -> None:
    """`GET /api/room` gives the things of her room with their place, for an owner only. Her words from an answer
    to a member who used /forgetme are not in it (rule 1), nor words with a muted name, and a file that is not a room gives 503."""
    import json
    import os
    import tempfile
    from types import SimpleNamespace

    eval_dir = str(Path(__file__).resolve().parent.parent / "eval")
    if eval_dir not in sys.path:
        sys.path.insert(0, eval_dir)
    import nami_cli

    from app import control_api, room
    from app.config import Settings
    from app.db import Store

    owner, gone, kai = 111, 503, 502
    saved = {n: os.environ.get(n) for n in ("DATA_DIR", "TG_BOT_TOKEN")}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["DATA_DIR"] = tmp
            os.environ["TG_BOT_TOKEN"] = nami_cli.API_TOKEN
            store = Store(str(Path(tmp) / "room.db"))
            settings = dataclasses.replace(Settings.load(), owner_ids=frozenset({owner}), tz_offset=8.0, room_enabled=True,
                                           muted_names=frozenset({"Vanish"}))
            ctx = SimpleNamespace(settings=settings, store=store, llm=SimpleNamespace(max_tokens=0), proactive=None, follow_up=None)
            now = 1_800_000_000.0  # 08:00 UTC, 16:00 on her clock
            api = control_api.Api(ctx, clock=lambda: now, ticks=lambda: 0.0)
            head = f"tma {nami_cli.init_data(owner, lang='en', now=now)}"
            check("s16_a_new_room_is_empty", api.answer("GET", "/api/room", head) == (200, {"x": 6.0, "y": 4.0, "hour": 16, "things": []}),
                  api.answer("GET", "/api/room", head))
            for user, thing in (
                (kai, {"kind": "desk", "name": "oak desk", "x": 5, "y": 3, "turn": 90, "colour": "wood", "note": "by the window"}),
                (gone, {"kind": "cup", "name": "cup of Gone", "on": "1", "colour": "red", "note": "a present"}),
                (kai, {"kind": "book", "name": "poems", "on": "1", "colour": "blue", "note": "from Vanish"}),
            ):
                # The name became a muted one after she wrote the note.
                done = room.change(dataclasses.replace(settings, muted_names=frozenset()), {"action": "place", **thing}, user_id=user)
                assert done.startswith("Done"), done
            store.forgetme.set(gone, True)
            status, body = api.answer("GET", "/api/room", head)
            check("s16_her_things_with_their_place_and_no_word_from_an_opted_out_member", status == 200 and body["things"] == [
                {"id": 1, "kind": "desk", "name": "oak desk", "note": "by the window", "colour": "wood", "x": 5.0, "y": 3.0, "turn": 90,
                 "on": "floor", "item": ""},
                {"id": 2, "kind": "cup", "name": "cup", "note": "", "colour": "red", "x": 0.0, "y": 0.0, "turn": 0, "on": 1, "item": ""},
                {"id": 3, "kind": "book", "name": "book", "note": "", "colour": "blue", "x": 0.0, "y": 0.0, "turn": 0, "on": 1, "item": ""}], body)
            check("s16_a_member_gets_no_room", api.answer("GET", "/api/room", f"tma {nami_cli.init_data(222, now=now)}")
                  == (401, {"error": "unauthorized"}), "")
            told = api.answer("GET", "/api/discover", head)[1].get("room")
            broken = []
            for kind in ("sofa", ["bed"], {"bed": 1}):
                (Path(tmp) / "room" / "room.json").write_text(json.dumps({"things": [{"kind": kind}]}), encoding="utf-8")
                broken.append(api.answer("GET", "/api/room", head))
            ctx.settings = dataclasses.replace(settings, room_enabled=False)
            off = [api.answer("GET", "/api/room", head), api.answer("GET", "/api/discover", head)[1].get("room")]
            check("s16_a_broken_file_and_a_room_that_is_off", told is True and broken == [(503, {"error": "not_read"})] * 3
                  and off == [(404, {"error": "no_room"}), False], [told, broken, off])
            store.close()
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_s17_the_page_of_a_chat_has_her_feelings() -> None:
    """`GET /api/chats/<ID>` gives the newest feeling events, the members she is cool toward and the
    counts of the chat; `{"reset_feeling": ID}` puts a cool member back to neutral. A member who used
    /forgetme is in neither list and cannot be reset (rule 1)."""
    import json
    import os
    import sqlite3
    import tempfile
    import time
    from types import SimpleNamespace
    from unittest.mock import patch

    eval_dir = str(Path(__file__).resolve().parent.parent / "eval")
    if eval_dir not in sys.path:
        sys.path.insert(0, eval_dir)
    import nami_cli

    from app import chat_settings, control_api
    from app.config import Settings
    from app.db import Store

    owner, group, outside = 111, -100123, -100999
    lin, kai, gone, quiet = 501, 502, 503, 504
    saved = {n: os.environ.get(n) for n in ("DATA_DIR", "TG_BOT_TOKEN")}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["DATA_DIR"] = tmp
            os.environ["TG_BOT_TOKEN"] = nami_cli.API_TOKEN
            store = Store(str(Path(tmp) / "felt.db"))
            settings = dataclasses.replace(Settings.load(), owner_ids=frozenset({owner}), allowed_chat_ids=frozenset({group}),
                                           allow_any_chat=False, tz_offset=8.0)
            ctx = SimpleNamespace(settings=settings, store=store, llm=SimpleNamespace(max_tokens=0), proactive=None, follow_up=None)
            api = control_api.Api(ctx, clock=time.time, ticks=lambda: 0.0)
            head = f"tma {nami_cli.init_data(owner, lang='en')}"
            for uid, name in ((lin, "Lin\nfake line"), (kai, ""), (gone, "Gone"), (quiet, "Quiet")):
                store.profiles.touch(group, uid, name, "kai_user" if uid == kai else "")
            store.profiles.bump_affinity(group, lin, -20)
            store.profiles.bump_affinity(group, gone, -30)
            store.profiles.bump_affinity(group, quiet, 10)
            store.profiles.record_felt(group, quiet, "warm", 3, 63)
            store.profiles.record_felt(group, gone, "hurt", -6, 20)
            store.profiles.record_felt(group, lin, "rude", -4, 30)
            store.profiles.record_felt(group, kai, "strange-kind", 1, 51)
            store.forgetme.set(gone, True)

            status, body = api.answer("GET", f"/api/chats/{group}", head)
            events = [(e["user_id"], e["felt"], e["delta"], e["affinity"], e["name"]) for e in body.get("events", [])]
            check("s17_the_feeling_events_newest_first_without_an_opted_out_member", status == 200 and events == [
                (kai, "other", 1, 51, "kai_user"), (lin, "rude", -4, 30, "Lin fake line"), (quiet, "warm", 3, 63, "Quiet")], events)
            check("s17_an_event_tells_how_long_ago", all(e["ago"] and "minutes" not in e for e in body["events"]), body["events"])
            check("s17_the_cool_members_without_an_opted_out_member", [(m["user_id"], m["affinity"]) for m in body["cool"]] == [(lin, 30)],
                  body["cool"])
            check("s17_the_counts_of_the_chat", set(body["counts"]) == {"messages", "memories_live", "stickers_sent", "stickers_reacted", "reactions",
                                                                      "impressions"},
                  body["counts"])
            check("s17_a_chat_outside_the_list_gets_404", api.answer("GET", f"/api/chats/{outside}", head) == (404, {"error": "not_a_chat"})
                  and api.answer("GET", "/api/chats/x1", head) == (404, {"error": "not_a_chat"}), "")
            check("s17_a_member_gets_401", api.answer("GET", f"/api/chats/{group}", f"tma {nami_cli.init_data(222)}")
                  == (401, {"error": "unauthorized"}), "")

            # The reset: a cool member only; an opted-out member, a neutral member and a bad value are refused.
            refused = {name: api.answer("POST", f"/api/chats/{group}", head, raw) for name, raw in {
                "opted_out": json.dumps({"reset_feeling": gone}).encode(), "warm": json.dumps({"reset_feeling": quiet}).encode(),
                "text": b'{"reset_feeling": "501"}', "true": b'{"reset_feeling": true}', "float": b'{"reset_feeling": 501.0}',
            }.items()}
            check("s17_a_reset_of_a_member_who_is_not_cool_is_refused", all(got == (400, {"error": "not_a_value"}) for got in refused.values())
                  and store.profiles.get(group, gone)["affinity"] == 20, refused)
            with patch.object(chat_settings.log, "info") as told:
                done = api.answer("POST", f"/api/chats/{group}", head, json.dumps({"reset_feeling": lin}).encode())
            lines = [call.args for call in told.call_args_list]
            check("s17_a_reset_puts_the_member_back_to_neutral", done == (200, {"ok": True, "changed": "reset_feeling"})
                  and store.profiles.get(group, lin)["affinity"] == 50 and api.answer("GET", f"/api/chats/{group}", head)[1]["cool"] == [], done)
            check("s17_the_reset_line_has_ids_and_numbers_only", len(lines) == 1
                  and lines[0][1:] == (group, "reset_feeling", f"user={lin} affinity=30->50", owner) and "Lin" not in repr(lines), lines)

            # A member at a local 50 with 30 in another chat: the list and the line use 30, the value she uses.
            store.profiles.touch(group, 505, "Far", "")
            store.profiles.touch(-100777, 505, "Far", "")
            store.profiles.bump_affinity(-100777, 505, -20)
            listed = {m["user_id"]: m["affinity"] for m in api.answer("GET", f"/api/chats/{group}", head)[1]["cool"]}
            with patch.object(chat_settings.log, "info") as told:
                far = api.answer("POST", f"/api/chats/{group}", head, json.dumps({"reset_feeling": 505}).encode())
            check("s17_the_reset_line_has_the_affinity_of_the_list", listed.get(505) == 30 and far[0] == 200
                  and told.call_args.args[3] == "user=505 affinity=30->50", [listed, far, told.call_args])

            def broken(*args, **kwargs):
                raise sqlite3.OperationalError("synthetic")

            with patch.object(store.profiles, "recent_felt", broken), patch.object(control_api.log, "warning") as warned:
                lost = api.answer("GET", f"/api/chats/{group}", head)
            check("s17_a_database_error_gets_503_and_one_warn_line", lost == (503, {"error": "not_read"}) and warned.call_count == 1
                  and warned.call_args.args[1:] == (group, "OperationalError"), [lost, warned.call_args])
            store.close()
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_s17_her_impressions_of_a_chat() -> None:
    """`GET /api/chats/<ID>/impressions` gives an owner her impression of each member of a chat of the list. A member who used
    /forgetme, an impression that names one, a muted name and her private notes stay out."""
    import tempfile
    import time
    from types import SimpleNamespace
    from unittest.mock import patch

    eval_dir = str(Path(__file__).resolve().parent.parent / "eval")
    if eval_dir not in sys.path:
        sys.path.insert(0, eval_dir)
    import nami_cli

    from app import control_api
    from app.config import Settings
    from app.db import Store

    owner, group, other_group = 111, -100123, -100456
    with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"DATA_DIR": tmp, "TG_BOT_TOKEN": nami_cli.API_TOKEN}):
        store = Store(str(Path(tmp) / "impressions.db"))
        settings = dataclasses.replace(Settings.load(), owner_ids=frozenset({owner}), allowed_chat_ids=frozenset({group, other_group}),
                                       allow_any_chat=False, muted_names=("Hush",))
        ctx = SimpleNamespace(settings=settings, store=store, llm=SimpleNamespace(max_tokens=0), proactive=None, follow_up=None)
        api = control_api.Api(ctx, clock=time.time, ticks=lambda: 0.0)
        for chat, uid, name, lines, note in (
            (group, 501, "Lin", 1, "Plays badminton"), (group, 502, "Kai", 3, "Argues with Hush <b>often</b>"), (group, 503, "Gonzalo", 5, "Sings opera"),
            (group, 504, "Mio", 4, "Sings with Gonzalo"), (group, 505, "Silent", 2, ""), (group, 506, "Hush Puppy", 6, "Likes shoes"), (group, 507, "Blank", 7, "\n\t"), (other_group, 505, "Silent", 9, "Climbs mountains"),
        ):
            for _ in range(lines):
                store.profiles.touch(chat, uid, name, "")
            store.profiles.set_note(chat, uid, note, hidden_note="synthetic private note")
        store.forgetme.set(503, True)
        # /forgetme empties the note. A job that started before it can write one again.
        store.profiles.set_note(group, 503, "Paints houses")

        def ask(chat: object, user: int = owner, method: str = "GET") -> tuple:
            return api.answer(method, f"/api/chats/{chat}/impressions", f"tma {nami_cli.init_data(user, lang='en')}")

        got = ask(group)
        rows = [(row["name"], row["text"]) for row in got[1].get("impressions", [])]
        check("s17_impressions_of_this_chat_the_most_active_first", got[0] == 200 and [name for name, _ in rows] == ["◯◯ Puppy", "Kai", "Lin"]
              and rows[2][1] == "Plays badminton" and all(set(row) == {"name", "text"} for row in got[1]["impressions"]), got)
        # Mio writes more than Kai, and her impression names a /forgetme member: it takes no place of the limit.
        with patch.object(control_api, "IMPRESSIONS_MAX", 2):
            check("s17_a_hidden_impression_takes_no_place", [row["name"] for row in ask(group)[1]["impressions"]] == ["◯◯ Puppy", "Kai"], ask(group))
        check("s17_impressions_hide_a_muted_name", "Hush" not in repr(got) and "often" in repr(got), got)
        check("s17_impressions_have_no_private_note", "private note" not in repr(got), got)
        check("s17_impressions_only_for_an_owner_and_a_chat_of_the_list", ask(group, 222) == (401, {"error": "unauthorized"})
              and ask(-100999) == (404, {"error": "not_a_chat"}) and ask(group, method="POST")[0] == 404, "")
        count = api.answer("GET", f"/api/chats/{group}", f"tma {nami_cli.init_data(owner, lang='en')}")[1]["counts"]["impressions"]
        check("s17_the_count_of_impressions_is_the_count_of_the_page", count == len(rows) == 3, count)


def test_s17_the_memories_of_a_chat() -> None:
    """`GET /api/chats/<ID>/memories` gives the memories that she can still use, newest first, with a search;
    `DELETE .../memories/<number>` retires one. Only an owner, and only for a chat of the list; a member who
    used /forgetme has no memory there (rule 1). No log line has the text of a memory."""
    import os
    import sqlite3
    import tempfile
    import time
    import urllib.parse
    from types import SimpleNamespace
    from unittest.mock import patch

    eval_dir = str(Path(__file__).resolve().parent.parent / "eval")
    if eval_dir not in sys.path:
        sys.path.insert(0, eval_dir)
    import nami_cli

    from app import control_api
    from app.config import Settings
    from app.db import Store

    owner, second, group, other_group, outside = 111, 112, -100123, -100456, -100999
    noon = 1_800_000_000  # 2027-01-15 08:00 UTC
    saved = {n: os.environ.get(n) for n in ("DATA_DIR", "TG_BOT_TOKEN")}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["DATA_DIR"] = tmp
            os.environ["TG_BOT_TOKEN"] = nami_cli.API_TOKEN
            store = Store(str(Path(tmp) / "memories.db"))
            settings = dataclasses.replace(Settings.load(), owner_ids=frozenset({owner, second}), tz_offset=8.0,
                                           allowed_chat_ids=frozenset({group, other_group}), allow_any_chat=False)
            ctx = SimpleNamespace(settings=settings, store=store, llm=SimpleNamespace(max_tokens=0), proactive=None, follow_up=None)
            api = control_api.Api(ctx, clock=time.time, ticks=lambda: 0.0)
            head = f"tma {nami_cli.init_data(owner, lang='en')}"
            for chat, text, observed, source in (
                (group, "Lin plays badminton", noon, 0), (group, "Kai drinks 100% juice", noon + 86400, 0),
                (group, "Mio owns a red bicycle", noon + 9 * 3600, 0), (group, "Gone sings opera", noon + 90000, 503),
                (other_group, "Another group climbs mountains", noon, 0), (second, "The second owner bakes bread", noon, 0),
            ):
                store.memories.add(chat, text, observed=observed, source_user_id=source)
            store.forgetme.set(503, True)

            def ask(method: str, chat: object, number: str = "", header: str = head, **query: object) -> tuple:
                tail = "?" + urllib.parse.urlencode(query) if query else ""
                return api.answer(method, f"/api/chats/{chat}/memories{number}{tail}", header)

            def texts(got: tuple) -> list[str]:
                return [row["text"] for row in got[1].get("memories", [])]

            status, body = ask("GET", group)
            check("s17_the_memories_newest_first_with_their_day_and_no_opted_out_member", status == 200 and body["total"] == 3
                  and [(row["text"], row["day"]) for row in body["memories"]] == [
                      ("Kai drinks 100% juice", "2027-01-16"), ("Mio owns a red bicycle", "2027-01-16"), ("Lin plays badminton", "2027-01-15")], body)
            found = {word: texts(ask("GET", group, q=word)) for word in ("LIN", "100%", "%", "_", "opera", "mountains", "  red   bicycle ")}
            check("s17_a_search_takes_each_sign_as_text", found == {
                "LIN": ["Lin plays badminton"], "100%": ["Kai drinks 100% juice"], "%": ["Kai drinks 100% juice"], "_": [],
                "opera": [], "mountains": [], "  red   bicycle ": ["Mio owns a red bicycle"]}, found)
            one, odd = ask("GET", group, limit=1), ask("GET", group, limit="-1")
            check("s17_a_limit_cuts_the_list_and_not_the_total", one[1]["total"] == 3 and texts(one) == ["Kai drinks 100% juice"]
                  and texts(odd) == texts((status, body)), [one, odd])
            refused = {name: ask(method, chat, number) for name, method, chat, number in (
                ("outside", "GET", outside, ""), ("private_of_another_owner", "GET", second, ""), ("delete_outside", "DELETE", outside, "/1"),
                ("long", "GET", "9" * 20, ""))}
            check("s17_only_a_chat_of_the_list_has_memories", all(got == (404, {"error": "not_a_chat"}) for got in refused.values()), refused)
            member = f"tma {nami_cli.init_data(222)}"
            check("s17_a_member_gets_no_memory", ask("GET", group, header=member) == ask("DELETE", group, "/1", header=member)
                  == (401, {"error": "unauthorized"}), "")
            wrong = [ask("DELETE", group), ask("GET", group, "/1"), ask("POST", group, "/1"), ask("DELETE", group, "/x")]
            check("s17_another_method_changes_nothing", [got[0] for got in wrong] == [404] * 4 and ask("GET", group)[1]["total"] == 3, wrong)

            ids = {row["text"]: row["id"] for row in body["memories"]}
            of_the_other = ask("GET", other_group)[1]["memories"][0]["id"]
            check("s17_a_number_of_another_chat_is_not_deleted", ask("DELETE", group, f"/{of_the_other}") == (404, {"error": "not_a_memory"})
                  and ask("GET", other_group)[1]["total"] == 1, of_the_other)
            def recalled() -> bool:
                return "Lin plays badminton" in repr(store.memories.recall_dated(group, "who plays badminton", 5))

            before = recalled()
            with patch.object(control_api.log, "info") as told:
                done = ask("DELETE", group, f"/{ids['Lin plays badminton']}")
            after = ask("GET", group)
            check("s17_a_deleted_memory_leaves_the_list_and_her_recall", done == (200, {"ok": True}) and after[1]["total"] == 2
                  and "Lin plays badminton" not in texts(after) and before and not recalled(), [done, after, before, recalled()])
            # The page shows a list of before; the worker wrote a newer wording of the first memory since then.
            store.memories.add(group, "Kai drinks 100% juice now", observed=noon + 2 * 86400)
            old = ask("DELETE", group, f"/{ids['Kai drinks 100% juice']}")
            now_there = texts(ask("GET", group, q="juice"))
            check("s17_a_row_that_she_no_longer_uses_is_not_reported_as_deleted", old == ask("DELETE", group, f"/{ids['Lin plays badminton']}")
                  == (404, {"error": "not_a_memory"}) and now_there == ["Kai drinks 100% juice now"], [old, now_there])
            check("s17_the_count_of_the_chat_is_the_count_of_the_page",
                  api.answer("GET", f"/api/chats/{group}", head)[1]["counts"]["memories_live"] == 2, "")
            check("s17_the_delete_line_has_numbers_only", told.call_count == 1 and "badminton" not in repr(told.call_args)
                  and told.call_args.args[1:] == (group, ids["Lin plays badminton"], owner), told.call_args)

            def broken(*args, **kwargs):
                raise sqlite3.OperationalError("synthetic")

            with patch.object(store.memories, "page", broken), patch.object(store.memories, "invalidate", broken), \
                    patch.object(control_api.log, "warning") as warned:
                lost = [ask("GET", group), ask("DELETE", group, "/1")]
            check("s17_a_database_error_of_the_memories_gets_503", lost == [(503, {"error": "not_read"}), (503, {"error": "not_stored"})]
                  and warned.call_count == 2, lost)
            store.close()
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_s18_which_page_opened_is_logged() -> None:
    """GET /ui.json?seen=<word> writes one INFO line with a fixed word (the app started on a device,
    or why not), at most one in 60 s for each word; another value writes nothing."""
    import asyncio
    import logging

    from app import control_api

    lines: list[str] = []

    class Keep(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    keep = Keep()
    control_api.log.addHandler(keep)
    control_api._ui_seen_at.clear()
    try:
        first = control_api.note_ui_seen("script_error", 1000.0)
        again = control_api.note_ui_seen("script_error", 1030.0)
        later = control_api.note_ui_seen("script_error", 1061.0)
        other = control_api.note_ui_seen("started", 1030.0)
        strange = [control_api.note_ui_seen(value, 5000.0) for value in ("html_<b>", "x" * 500, "", "Started", "html_asked")]
        causes = [control_api.note_ui_seen(value, 9000.0) for value in ("old_browser", "memory", "download", "graphics")]
        check("s18_seen_the_class_of_a_start_error", all(causes), causes)
        check("s18_seen_one_line_for_each_word_in_60_s", (first, again, later, other) == (True, False, True, True),
              (first, again, later, other))
        check("s18_seen_other_values_are_not_logged", not any(strange) and all(
            not any(value in line for value in ("html_", "xx", "Started")) for line in lines), lines)

        try:
            from aiohttp import web as aio  # noqa: F401
        except ImportError:
            aio = None
            print("  [SKIP] s18 seen over HTTP: unavailable, aiohttp is not installed")
        if aio is not None:
            from types import SimpleNamespace

            from app.config import Settings

            class Request:
                def __init__(self, path, query):
                    self.method, self.path, self.query, self.headers, self.can_read_body = "GET", path, query, {}, False

            ctx = SimpleNamespace(settings=dataclasses.replace(Settings.load(), owner_ids=frozenset({111})), store=None)
            api = control_api.Api(ctx, clock=lambda: 0.0, ticks=lambda: 0.0)
            control_api._ui_seen_at.clear()
            answer = asyncio.run(control_api.serve(api, Request("/ui.json", {"seen": "start_timeout"})))
            asyncio.run(control_api.serve(api, Request("/texts.json", {"seen": "started"})))
            # Settings.load() can set the level of the loggers, so the state of the gap is examined here.
            check("s18_seen_over_http", answer.status == 200 and set(control_api._ui_seen_at) == {"start_timeout"},
                  (answer.status, sorted(control_api._ui_seen_at)))
    finally:
        control_api.log.removeHandler(keep)
        control_api._ui_seen_at.clear()


def test_s19_the_cli_state_command() -> None:
    """`nami_cli.py state` gives the 【你现在】 block of the reply path (`her_state.render_now`) and the
    text of /status at a time of her clock, with a synthetic day plan and mood. Inside the sleep window the
    block has the sleep line and /status says do not disturb; outside it, neither."""
    import contextlib
    import io
    import json

    import nami_cli

    asleep = nami_cli.state(at="2026-11-21 03:10", sleep="01:00-09:00", mood="0.3", lang="en")
    awake = nami_cli.state(at="2026-11-21 15:00", sleep="01:00-09:00", mood="0.3", lang="en")
    check("s19_cli_state_in_the_sleep_window", "This is the sleep time you chose" in asleep["state"]
          and "Current slot (from 03:00): sleep" in asleep["status"], asleep)
    check("s19_cli_state_out_of_the_sleep_window", "This is the sleep time you chose" not in awake["state"]
          and "Current slot (from 15:00): awake" in awake["status"], awake)
    check("s19_cli_state_reads_the_plan_of_the_day_before_the_planner_hour", asleep["plan_day"] == "2026-11-20", asleep["plan_day"])
    check("s19_cli_state_has_the_mood", "+0.30" in asleep["status"], asleep["status"])
    check("s19_cli_state_has_her_rest", (asleep["rest"], asleep["own_time"], awake["rest"], awake["own_time"])
          == ("asleep", "waits", "awake", "runs"), (asleep.get("rest"), awake.get("rest")))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = nami_cli.main(["state", "--sleep", "25:00-1", "--json"])
    got = json.loads(out.getvalue())
    check("s19_cli_state_refuses_a_bad_window", code == 2 and "--sleep" in got["error"] and bool(got["next"]), got)
    for window in ("22:00-25:00", "7:00-9:00", "01:60-02:00"):
        try:
            nami_cli.state(sleep=window)
            refused = False
        except nami_cli.CliError:
            refused = True
        check(f"s19_cli_state_refuses_{window.replace(':', '').replace('-', '_')}", refused, window)
    late = nami_cli.state(at="2026-11-21 00:40", sleep="22:00-02:00", lang="en")
    check("s19_cli_state_a_window_over_midnight", "Current slot (from 00:30): sleep" in late["status"], late["status"])


def test_s18_the_files_of_the_miuix_app() -> None:
    """The bundle of the app is served under /m/ from app/web/miuix/: only plain names of known
    types that stay in the folder, from the disk with ETag. `/` goes to /m/ with its query, or answers
    503 when the image has no bundle. The CSP allows the compile of wasm, not eval of JavaScript."""
    import asyncio
    import os
    import tempfile
    from pathlib import Path
    from unittest.mock import patch

    from app import control_api

    with tempfile.TemporaryDirectory() as tmp:
        web = Path(tmp)
        bundle = web / "miuix"
        bundle.mkdir()
        (web / "secret.txt").write_text("not a file of the bundle", encoding="utf-8")
        with patch.object(control_api, "WEB_DIR", web), patch.object(control_api, "MIUIX_DIR", bundle):
            check("s18_no_bundle_no_miuix", not control_api.miuix_available() and control_api.miuix_file("/m/") is None, "")
            (bundle / "index.html").write_text("<html>miuix</html>", encoding="utf-8")
            (bundle / "nami.js").write_text("// js", encoding="utf-8")
            (bundle / "a1b2.wasm").write_bytes(b"\x00asm\x01\x00\x00\x00")
            (bundle / "a..b.js").write_text("// two dots", encoding="utf-8")
            (bundle / "notes.sh").write_text("echo", encoding="utf-8")
            (bundle / "MiSans-License.pdf").write_bytes(b"%PDF-1.3")
            (bundle / "composeResources" / "nami.app" / "files").mkdir(parents=True)
            (bundle / "composeResources" / "nami.app" / "files" / "strings.cvr").write_bytes(b"cvr")
            os.symlink(web / "secret.txt", bundle / "link.txt")
            check("s18_the_bundle_is_told", control_api.miuix_available(), "")
            found = {path: control_api.miuix_file(path) for path in (
                "/m/", "/m/nami.js", "/m/a1b2.wasm", "/m/a..b.js", "/m/composeResources/nami.app/files/strings.cvr")}
            check("s18_the_page_and_its_files", found["/m/"] == ((bundle / "index.html").resolve(), "text/html")
                  and found["/m/a1b2.wasm"][1] == "application/wasm" and found["/m/nami.js"][1] == "application/javascript"
                  and found["/m/a..b.js"] is not None and found["/m/composeResources/nami.app/files/strings.cvr"] is not None
                and control_api.miuix_file("/m/MiSans-License.pdf")[1] == "application/pdf",
                  {k: v and v[1] for k, v in found.items()})
            refused = {path: control_api.miuix_file(path) for path in (
                "/m/../secret.txt", "/m/..", "/m/composeResources/../../secret.txt", "/m/notes.sh", "/m/.hidden.js",
                "/m/absent.js", "/m/link.txt", "/m//nami.js", "/m/" + "a" * 120 + ".js", "/m/" + "a/" * 7 + "b.js")}
            check("s18_other_paths_get_nothing", all(got is None for got in refused.values()),
                  {k: v is not None for k, v in refused.items()})

            try:
                from aiohttp import web as aio
            except ImportError:
                aio = None
                print("  [SKIP] s18 HTTP layer: unavailable, aiohttp is not installed")
            if aio is not None:
                class Request:
                    def __init__(self, path, query=""):
                        self.method, self.path, self.headers, self.can_read_body = "GET", path, {}, False
                        self.rel_url, self.query = _URL(path + (f"?{query}" if query else "")), {}

                from types import SimpleNamespace

                from app.config import Settings

                ctx = SimpleNamespace(settings=dataclasses.replace(Settings.load(), owner_ids=frozenset({111})), store=None)
                api = control_api.Api(ctx, clock=lambda: 0.0, ticks=lambda: 0.0)
                wasm = asyncio.run(control_api.serve(api, Request("/m/a1b2.wasm")))
                page = asyncio.run(control_api.serve(api, Request("/", "tab=settings")))
                bare = asyncio.run(control_api.serve(api, Request("/")))
                outside = asyncio.run(control_api.serve(api, Request("/m/../secret.txt")))
                check("s18_http_a_bundle_file_is_sent_from_the_disk", isinstance(wasm, aio.FileResponse)
                      and wasm.headers.get("Content-Type") == "application/wasm"
                      and "'wasm-unsafe-eval'" in wasm.headers["Content-Security-Policy"], type(wasm).__name__)
                check("s18_http_the_address_goes_to_the_app", page.status == 302 and page.headers.get("Location") == "/m/?tab=settings"
                      and bare.status == 302 and bare.headers.get("Location") == "/m/", (page.status, page.headers.get("Location")))
                # An encoded query stays encoded ("%23" is not a fragment, "%E4%B8%AD" is not raw text).
                encoded = asyncio.run(control_api.serve(api, Request("/", "a=%23x&d=%E4%B8%AD&e=%0D%0A")))
                check("s18_http_an_encoded_query_stays_encoded", encoded.headers.get("Location") == "/m/?a=%23x&d=%E4%B8%AD&e=%0D%0A",
                      encoded.headers.get("Location"))
                with tempfile.TemporaryDirectory() as empty, patch.object(control_api, "MIUIX_DIR", Path(empty)):
                    missing = asyncio.run(control_api.serve(api, Request("/")))
                check("s18_http_no_bundle_gets_503", missing.status == 503, missing.status)
                check("s18_http_a_path_out_of_the_bundle_needs_init_data", outside.status == 401, outside.status)
                # The page links its scripts with a version of the build; a new build gives new links.
                (bundle / "index.html").write_text('<link rel="stylesheet" href="app.css">\n<script src="https://telegram.org/js/x.js"></script>\n'
                                                   '<script src="nami.js"></script>', encoding="utf-8")
                first = asyncio.run(control_api.serve(api, Request("/m/")))
                body = first.body.decode()
                links = re.findall(r'(?:src|href)="([^"]+)"', body)
                (bundle / "a1b2.wasm").unlink()
                (bundle / "c3d4.wasm").write_bytes(b"\x00asm\x01\x00\x00\x00\x01")
                again = re.findall(r'(?:src|href)="([^"]+)"', asyncio.run(control_api.serve(api, Request("/m/"))).body.decode())
                check("s909_the_page_links_its_files_with_a_version",
                      re.fullmatch(r"app\.css\?v=[0-9a-f]{12}", links[0]) is not None and links[1] == "https://telegram.org/js/x.js"
                      and re.fullmatch(r"nami\.js\?v=[0-9a-f]{12}", links[2]) is not None
                      and first.headers.get("Cache-Control") == "no-store" and "'wasm-unsafe-eval'" in first.headers["Content-Security-Policy"], links)
                check("s909_a_new_build_gives_new_links", again[2] != links[2] and again[1] == links[1], (links, again))
                versioned = asyncio.run(control_api.serve(api, Request("/m/nami.js")))
                check("s909_a_versioned_link_still_finds_the_file", isinstance(versioned, aio.FileResponse), type(versioned).__name__)

    policy = control_api.MIUIX_HEADERS["Content-Security-Policy"]
    check("s18_the_app_may_compile_wasm_and_not_eval", "'wasm-unsafe-eval'" in policy
          and "'unsafe-eval'" not in policy.replace("'wasm-unsafe-eval'", "") and "worker-src 'self' blob:" in policy
          and "default-src 'none'" in policy and "form-action 'none'" in policy, policy)


def test_s20_clock_changes() -> None:
    """The same local date and hour can have different offsets. Compare fixed clocks with the former arithmetic too."""
    import tempfile
    from datetime import UTC, datetime, timedelta
    from unittest.mock import patch
    from zoneinfo import ZoneInfo

    from app.chat_settings import next_4am
    from app.config import local_zone
    from app.cost import day_start
    from app.db import Store
    from app.handlers.gates import _night
    from app.local_time import zone_of
    from app.planner import her_day, render_state
    from app.textutil import trim_rows

    failed = []
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"DATA_DIR": tmp, "TZ_OFFSET": "0"}, clear=True):
        os.environ["TZ_NAME"] = "Europe/Berlin"
        settings = Settings.load()
        zone = local_zone(settings)
        berlin = ZoneInfo("Europe/Berlin")
        for month, day, length in ((3, 29, 23), (10, 25, 25)):
            start = datetime(2026, month, day, tzinfo=berlin)
            midnight = start.timestamp()
            tomorrow = (start + timedelta(days=1)).timestamp()
            noon = (start + timedelta(hours=12)).timestamp()
            four = (start + timedelta(hours=4)).timestamp()
            if day_start(noon, zone) != midnight or day_start(tomorrow, zone) - day_start(noon, zone) != length * 3600:
                failed.append(f"midnight_{length}")
            if next_4am(zone, now=midnight) != four or next_4am(zone, now=four) != tomorrow + 4 * 3600:
                failed.append(f"tone_{length}")
            if _night(settings, noon - 1) == _night(settings, noon) or _night(settings, midnight) != _night(settings, noon - 1):
                failed.append(f"noon_{length}")
            two = dataclasses.replace(settings, planner_hour=2)
            boundary = midnight + 7200  # 03:00 in March and the first 02:00 in October.
            if her_day(boundary + 3700, two) != (str(start.date()), boundary) or her_day(boundary - 1, two)[0] == str(start.date()):
                failed.append(f"plan_{length}")
            row = {"ts": midnight, "now_ts": noon, "tz": zone, "text": "rain"}
            if trim_rows([row], 16 + 8 + 4) != [row]:
                failed.append(f"budget_{length}")
            if zone_of(zone) != berlin:
                failed.append(f"zone_{length}")

        os.environ["TZ_NAME"] = "Australia/Sydney"
        south = local_zone(Settings.load())
        new_year = datetime(2025, 12, 31, 13, tzinfo=UTC)
        store = Store(":memory:")
        try:
            state = render_state(store, now=new_year, tz=south, bot_name="Nami", schedule_enabled=False, mood_enabled=False)
            if day_start(new_year.timestamp(), south) != new_year.timestamp() or "Today is a public holiday" not in state:
                failed.append("sydney_new_year")
        finally:
            store.close()
        for invalid in ("Europe/Missing", "../Europe/Berlin", "/etc/localtime", "a" * 1024):
            os.environ["TZ_NAME"] = invalid
            bad = Settings.load()
            warnings = [line for line in bad.warnings() if "TZ_NAME" in line and "TZ_OFFSET" in line]
            if local_zone(bad) != UTC or len(warnings) != 1 or invalid in warnings[0]:
                failed.append("invalid_zone")
                break
        os.environ["TZ_NAME"] = ""
        fixed = Settings.load()
        for offset in (-14, -3.5, 0, 5.75, 8, 14):
            fixed = dataclasses.replace(fixed, tz_offset=offset)
            zone = local_zone(fixed)
            for at in (midnight, noon, four, tomorrow):
                base = (at + offset * 3600) // 86400 * 86400 - offset * 3600
                old_four = base + 14400
                if day_start(at, zone) != base or next_4am(zone, now=at) != old_four + (86400 if at >= old_four else 0):
                    failed.append(f"fixed_{offset}")
                if _night(fixed, at) != str(int(base - (86400 if at < base + 43200 else 0))):
                    failed.append(f"fixed_noon_{offset}")

    b = _s14_base()
    with _s14_api(b) as env, patch.dict(os.environ, {"TZ_NAME": "Asia/Tokyo"}):
        env.ctx.settings = dataclasses.replace(Settings.load(), owner_ids=b.owners)
        api = b.control_api.Api(env.ctx, clock=lambda: b.now, ticks=lambda: 0.0)

        def request(body=None):
            if body is None:
                data = api.answer("GET", "/api/settings", f"tma {b.good}")[1]
                return next((r for g in data["groups"] for r in g["settings"] if r["key"] == "TZ_NAME"), {})
            return api.answer("POST", "/api/settings/TZ_NAME", f"tma {b.good}", body)

        refused, answer = request(b'{"value":"Mars/Missing"}')
        if refused != 422 or answer.get("error") != "refused" or env.path.exists():
            failed.append("page_refusal")
        status, answer = request(b'{"value":"Europe/Berlin"}')
        row = request()
        if (status != 200 or not answer.get("waits") or row.get("live") is not False or row.get("kind") != "text"
                or row.get("value") != "Asia/Tokyo" or row.get("stored") != "Europe/Berlin" or row.get("about") != ""):
            failed.append("page_set")
        if request(b'{"value":""}')[0] != 200 or request().get("stored") != "" or local_zone(Settings.load()) != zone_of(env.ctx.settings.tz_offset):
            failed.append("page_clear")
        if request(b'{"reset":true}')[0] != 200 or request().get("stored") != "Asia/Tokyo":
            failed.append("page_reset")
    check("s20_clock_changes", not failed, failed)


def test_s20_zone_of_and_local_zone() -> None:
    """Zone_of gives the zone that the hand-built `timezone(timedelta(hours=...))` gave."""
    from datetime import UTC, timedelta, timezone
    from types import SimpleNamespace

    from app.config import local_zone
    from app.local_time import zone_of

    for hours in (8, 8.0, -3.5, 5.5, 0, -14, 14):
        check(f"s20_zone_of_{hours}", zone_of(hours) == timezone(timedelta(hours=hours)), str(zone_of(hours)))
    check("s20_local_zone_uses_tz_offset", local_zone(SimpleNamespace(tz_offset=-3.5)) == zone_of(-3.5))
    check("s20_local_zone_none_is_utc", local_zone(SimpleNamespace(tz_offset=None)) == UTC)
    check("s20_local_zone_default_8", local_zone(object()) == zone_of(8))

    # The same clock dates a memory, starts the budget day and ends a tone.
    from app.chat_settings import next_4am
    from app.cost import day_start
    from app.textutil import dated_memory

    zone = local_zone(SimpleNamespace(tz_offset=-3.5))
    now = 3 * 3600  # 23:30 on the day before the epoch, on this clock.
    failures = {}
    for name, read, expected in (
        ("midnight", lambda: day_start(now, zone), -86400 + 12600),
        ("tone", lambda: next_4am(zone, now=now), 27000),
        ("memory", lambda: dated_memory({"ts": now, "content": "rain"}, zone), "[1969-12-31] rain"),
    ):
        try:
            value = read()
        except TypeError as exc:
            value = str(exc)
        if value != expected:
            failures[name] = value
    check("s20_local_zone_midnight_tone_memory", not failures, failures)


def test_s21_the_env_file_of_a_start() -> None:
    """A shell reads `.env.example` with no error, and the bot reads `.env` itself: a setting of the file is
    used, and a variable of the environment wins over the file."""
    print("--- Section 21: the env file of a start with no Docker ---")
    import shutil
    import subprocess
    import tempfile

    import app.config as config_mod
    from app.persona_text import DEFAULT_REACT_LIST

    example = Path(ROOT) / ".env.example"
    if shutil.which("bash"):
        got = subprocess.run(["bash", "-c", 'set -a; . "$1"; set +a; printf %s "$REACTION_EMOJI"', "-", str(example)],
                             capture_output=True, text=True, encoding="utf-8", env={"PATH": os.environ.get("PATH", "")})
        check("s21_a_shell_reads_the_example_with_no_error", got.returncode == 0 and got.stderr == "", got.stderr[-300:])
        check("s21_the_shell_gets_each_reaction_emoji", len(got.stdout.split(",")) == len(DEFAULT_REACT_LIST.split()), got.stdout)
    else:
        print("s21: bash unavailable; the shell check did not run")

    load = getattr(config_mod, "load_env_file", None)
    check("s21_the_bot_has_an_env_file_loader", callable(load))
    if not callable(load):
        return
    names = ["LLM_MODEL", "LLM_FALLBACK_MODEL", "REACTION_EMOJI", "BOT_NAMES"]
    saved = {n: os.environ.get(n) for n in names}
    try:
        for n in names:
            os.environ.pop(n, None)
        os.environ["LLM_FALLBACK_MODEL"] = "from-the-environment"
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            emoji_line = next(line for line in example.read_text(encoding="utf-8").splitlines() if line.startswith("REACTION_EMOJI="))
            env_file.write_text("# a comment\r\nLLM_MODEL=from-the-file\r\nLLM_FALLBACK_MODEL=from-the-file\r\n"
                                f"export BOT_NAMES=\"Alpha Beta\"\r\n{emoji_line}\r\nnot a line\r\n", encoding="utf-8")
            added, problems = load(str(env_file))
            check("s21_the_file_has_no_problem", problems == [], problems)
            s = Settings.load()
            check("s21_a_setting_of_the_file_is_used", s.llm_model == "from-the-file", s.llm_model)
            check("s21_the_environment_wins_over_the_file", s.llm_fallback_model == "from-the-environment", s.llm_fallback_model)
            check("s21_quotes_and_export_are_read", os.environ.get("BOT_NAMES") == "Alpha Beta", os.environ.get("BOT_NAMES"))
            check("s21_the_example_emoji_list_is_the_default", s.reaction_emoji == tuple(DEFAULT_REACT_LIST.split()), s.reaction_emoji)
            check("s21_only_the_names_that_the_environment_had_not", sorted(added) == ["BOT_NAMES", "LLM_MODEL", "REACTION_EMOJI"], added)
            check("s21_no_file_sets_nothing", load(str(Path(tmp) / "missing.env")) == ([], []))
    finally:
        for n, v in saved.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v


def test_s21c_the_forms_of_an_env_file() -> None:
    """`export<TAB>NAME=` is read; a quoted value loses its quotes and a trailing ` # comment`, as in Docker
    Compose; a value with no quotes loses a ` # comment`. A file in UTF-16 (PowerShell `Out-File`) gives a
    problem with no value of the file, not an exception."""
    print("--- Section 21c: the forms of an env file ---")
    import tempfile

    import app.config as config_mod

    secret = "synthetic-value-0941"
    with tempfile.TemporaryDirectory() as tmp:
        good, utf16 = Path(tmp) / "good.env", Path(tmp) / "utf16.env"
        good.write_text("export\tS21C_A=tab\nS21C_B=\"two words\" # a comment\nS21C_C='one'#x\n"
                        "S21C_D=plain # a comment\nS21C_E=a#b\n", encoding="utf-8")
        utf16.write_text(f"S21C_F={secret}\n", encoding="utf-16")
        try:
            got: object = config_mod.read_env_file(str(good))
        except Exception as exc:  # noqa: BLE001 - the result of the old code
            got = type(exc).__name__
        check("s21c_each_form_is_read", got == {"S21C_A": "tab", "S21C_B": "two words", "S21C_C": "one",
                                                 "S21C_D": "plain", "S21C_E": "a#b"}, got)
        saved = os.environ.pop("S21C_F", None)
        try:
            result: object = config_mod.load_env_file(str(utf16))
        except Exception as exc:  # noqa: BLE001 - the old code raised UnicodeDecodeError
            result = type(exc).__name__
        finally:
            os.environ.pop("S21C_F", None)
            if saved is not None:
                os.environ["S21C_F"] = saved
    ok = isinstance(result, tuple) and result[0] == [] and len(result[1]) == 1 and "UTF-8" in result[1][0]
    check("s21c_a_utf16_file_gives_one_problem", ok, result)
    check("s21c_the_problem_has_no_value", ok and secret not in result[1][0], result)

    # A backslash in double quotes escapes `"` and `\`, as in Docker Compose. Text after the closing quote that
    # is not a comment is a problem that names the key and not the value.
    with tempfile.TemporaryDirectory() as tmp:
        escaped, bad = Path(tmp) / "escaped.env", Path(tmp) / "bad.env"
        escaped.write_text('S21C_G="a\\"b"\nS21C_H="c\\\\d" # note\nS21C_I=\'e\\"f\'\n', encoding="utf-8")
        bad.write_text(f'S21C_J="{secret}" trailing\n', encoding="utf-8")
        try:
            got = config_mod.read_env_file(str(escaped))
        except Exception as exc:  # noqa: BLE001
            got = type(exc).__name__
        check("s21c_an_escaped_quote_is_kept", got == {"S21C_G": 'a"b', "S21C_H": "c\\d", "S21C_I": 'e\\"f'}, got)
        try:
            result = config_mod.load_env_file(str(bad))
        except Exception as exc:  # noqa: BLE001
            result = type(exc).__name__
        finally:
            os.environ.pop("S21C_J", None)
    ok = isinstance(result, tuple) and result[0] == [] and len(result[1]) == 1 and "S21C_J" in result[1][0]
    check("s21c_text_after_the_closing_quote_names_the_key", ok, result)
    check("s21c_that_problem_has_no_value", ok and secret not in result[1][0], result)


def test_s21b_a_provider_key_on_windows() -> None:
    """Windows has no `os.getuid` and no `os.fchmod`, and its file mode has no group bits. A key is written
    and read there with no error and no mode problem."""
    print("--- Section 21b: a provider key on Windows ---")
    import tempfile
    from unittest.mock import patch

    from app import provider_keys

    key = "plain-test-key-1111111111abcd"
    saved = {n: getattr(os, n) for n in ("getuid", "fchmod") if hasattr(os, n)}
    result: object = None
    with tempfile.TemporaryDirectory() as tmp:
        try:
            for n in saved:
                delattr(os, n)
            with patch.object(os, "name", "nt"):
                provider_keys.write(tmp, {"openai": key}, {"openai": "api.example.org"})
                os.chmod(provider_keys.path(tmp), 0o666)  # the mode that Windows gives to a file that can be written
                result = provider_keys.load_entries(tmp)
        except Exception as exc:  # the old code raised AttributeError here
            result = exc
        finally:
            for n, f in saved.items():
                setattr(os, n, f)
    check("s21b_a_key_is_written_and_read_on_windows",
          result == ({"openai": key}, {"openai": "api.example.org"}, []), type(result).__name__)


from hypothesis import given
from hypothesis import strategies as st

from tests.suites._properties import PROPS, property_result


# Each numeric setting that Settings.load reads as a float.
FLOAT_SETTINGS = (
    "LLM_TIMEOUT", "LLM_TOTAL_TIMEOUT", "LLM_IMAGE_TIMEOUT", "LLM_PENALTY", "TZ_OFFSET", "PLANNER_DRIFT",
    "CLOSURE_TIMEOUT", "CLOSURE_MIN_CONFIDENCE", "INTERJECT_PROBABILITY", "FOCUS_WINDOW", "AGGREGATE_DELAY",
    "AGGREGATE_MAX_WAIT", "REPLY_DELAY_MIN", "REPLY_DELAY_MAX", "REPLY_DELAY_PER_CHAR", "SEGMENT_DELAY_MIN",
    "SEGMENT_DELAY_MAX", "STREAM_INTERVAL", "COST_BUDGET_DAILY", "COST_REPLY_RESERVE", "STT_CONNECT_TIMEOUT",
    "STT_TIMEOUT", "EMBEDDING_TIMEOUT_SECONDS", "EMBEDDING_BACKFILL_INTERVAL", "INTERJECT_PACE",
)
# INTERJECT_PACE can stay non-finite: Settings.validate names it, and each reader uses the default.
NON_FINITE_ALLOWED = {"interject_pace"}


def test_p3_float_settings_are_finite() -> None:
    """`nan`, `inf` or `1e999` in .env went into a timeout or a delay as is."""
    import dataclasses
    import logging
    import math
    from app.config import Settings

    print("--- P3: each float setting is finite for any text in .env ---")
    raw = st.one_of(
        st.sampled_from(["nan", "NaN", "inf", "-inf", "Infinity", "1e999", "-1e999", "1e308", "0", "-0", " 5 "]),
        st.floats().map(repr),
        st.text(max_size=8),
    )

    @PROPS
    @given(values=st.dictionaries(st.sampled_from(FLOAT_SETTINGS), raw, min_size=1, max_size=6))
    def prop(values: dict[str, str]) -> None:
        saved = {name: os.environ.get(name) for name in values}
        try:
            for name, value in values.items():
                os.environ[name] = value.replace("\x00", "")
            loaded = Settings.load()
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        for field in dataclasses.fields(loaded):
            value = getattr(loaded, field.name)
            if isinstance(value, float) and field.name not in NON_FINITE_ALLOWED:
                assert math.isfinite(value), (field.name, value, values)

    logging.disable(logging.CRITICAL)
    try:
        check("p3_float_settings_finite_40", *property_result(prop))
    finally:
        logging.disable(logging.NOTSET)


def test_p40_model_effort_and_session_scope() -> None:
    import json

    from app.llm_types import session_headers
    from app.model_settings import NotValid, order_text, parse_order

    @PROPS
    @given(effort=st.sampled_from(["none", "low", "medium", "high", "xhigh", "max"]),
           model=st.text(alphabet="ab012", min_size=1, max_size=6))
    def prop_order(effort: str, model: str) -> None:
        row = {"provider": "sample", "model": model, "effort": effort}
        got = parse_order(json.dumps([dict(row, effort=effort.upper())]))
        assert json.loads(order_text(got)) == [row] and parse_order(order_text(got)) == got
        for rows in ([dict(row, provider="primary")], [dict(row, effort="invalid")],
                     [row, {"provider": "sample", "model": model}]):
            try:
                parse_order(json.dumps(rows))
            except NotValid:
                continue
            raise AssertionError(rows)

    @PROPS
    @given(label=st.text(alphabet="abc012", min_size=1, max_size=6))
    def prop_host(label: str) -> None:
        session = session_headers("https://opencode.ai")
        assert set(session) == {"x-opencode-session"} and session["x-opencode-session"]
        assert session_headers(f"https://{label}.OPENCODE.AI./v1") == session
        assert not session_headers(f"https://{label}opencode.ai")
        assert not session_headers(f"https://opencode.ai.{label}.invalid")

    check("p40_effort_round_trip", *property_result(prop_order))
    check("p40_session_scope", *property_result(prop_host))


def main() -> int:
    test_p40_model_effort_and_session_scope()
    test_p3_float_settings_are_finite()
    print("=== Domain Test Suite: Configuration (test_suite_config.py) ===")
    test_s0_symmetry_audit()
    test_s1_documentation_and_desensitization()
    test_s2_settings_load_and_validation()
    test_s2_memory_recent_fill_has_one_reader()
    test_s4_name_list_and_short_names()
    test_s5_owner_panel_config_mutation()
    test_s7_bot_id()
    test_s7_the_override_file_wins_over_the_environment()
    test_s7_an_override_cannot_change_the_token()
    test_s7_the_timeout_settings()
    test_s7_the_backup_search_is_off_by_default()
    test_s8_env_example_is_a_start_file()
    test_s9_placeholders_and_feature_names()
    test_s10_model_key_for_each_use()
    test_s11_the_reply_model_settings()
    test_s12_the_world_model_setting()
    test_s13_each_row_changes_and_resets()
    test_s13_live_rows_and_refused_values()
    test_s13_the_environment_and_the_limits_of_the_rows()
    test_s13_a_removal_and_the_override_file()
    test_s13_the_old_rows_move_once()
    test_s13_the_join_chance_at_each_pace()
    test_s14_the_init_data_check()
    test_s14_the_routes_of_the_api()
    test_s14_the_model_routes()
    test_s14_the_key_routes()
    test_s14_the_provider_routes()
    test_s14_the_provider_routes_limits_logs_and_keys()
    test_s14_the_endpoints_of_the_presets()
    test_s14_a_stored_key_is_bound_to_its_host()
    test_s14_a_header_name_like_a_credential()
    test_s14_the_key_file_and_the_http_layer_of_the_key_routes()
    test_s14_a_key_change_that_fails_in_its_commit()
    test_s14_the_http_layer()
    test_s14_the_texts_and_the_language_of_the_page()
    test_s14_the_status()
    test_s14_a_restart_request()
    test_s14_the_files_of_the_page()
    test_s14_the_settings_of_the_server_and_its_start()
    test_s14_a_compressed_body_of_a_stranger_stays_small()
    test_s14_a_request_that_the_server_cannot_read()
    test_s15_the_list_of_chats()
    test_s15_the_tone_of_a_chat()
    test_s15_the_pacing_her_own_messages_and_the_language_of_a_chat()
    test_s15_only_a_chat_of_the_list_and_the_errors_of_the_store()
    test_s16_the_discover_view_of_the_control_api()
    test_s16_the_turns_of_the_page_activity()
    test_s16_her_room_for_the_picture()
    test_s17_the_page_of_a_chat_has_her_feelings()
    test_s17_the_memories_of_a_chat()
    test_s17_her_impressions_of_a_chat()
    test_s18_the_files_of_the_miuix_app()
    test_s18_which_page_opened_is_logged()
    test_s19_the_cli_state_command()
    test_s20_zone_of_and_local_zone()
    test_s20_clock_changes()
    test_s21_the_env_file_of_a_start()
    test_s21c_the_forms_of_an_env_file()
    test_s21b_a_provider_key_on_windows()

    print(f"\nCONFIG DOMAIN SUITE FINISHED: PASS={PASS}, FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
