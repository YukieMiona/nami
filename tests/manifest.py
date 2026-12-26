"""Test suite manifest registry.

Registers verified domain suites, critical security suites, and runner policies.
Each item contains:
- name: Suite identifier
- script: Absolute execution path to suite script
- needs_aiogram: Whether execution requires aiogram
- note: Description
"""

from __future__ import annotations

import os
from typing import Any

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SUITE_DIR = os.path.join(BOT_DIR, "tests", "suites")


def _resolve(script_name: str) -> str:
    """Resolve suite script path within tests/suites directory."""
    return os.path.join(SUITE_DIR, script_name)


SUITE_DEFS: list[tuple[str, bool, str]] = [
    # 15 Consolidated Domain Suites
    ("test_suite_db.py", False, "Domain Suite: SQLite storage, WAL truncate, defrag, and transactions"),
    ("test_suite_memory.py", True, "Domain Suite: Memory extraction, FTS recall, deduplication, and decay"),
    ("test_suite_backup.py", False, "Domain Suite: Hot backup, atomic writes, self-contained verify, and quotas"),
    ("test_suite_handlers.py", True, "Domain Suite: Message dispatch, command routing, inline panels, and callbacks"),
    ("test_suite_persona.py", True, "Domain Suite: Persona prompts, tone branches, canned replies, and AST contracts"),
    ("test_suite_game.py", True, "Domain Suite: Solitaire, number bomb, and game engine transport"),
    ("test_suite_media.py", True, "Domain Suite: Image descriptions, sticker caching, and ephemeral frame cleanup"),
    ("test_suite_planner.py", False, "Domain Suite: Circadian rhythm, schedule planning, and mood curves"),
    ("test_suite_security.py", True, "Domain Suite: Access control, SSRF defense, and sensitive data sanitization"),
    ("test_suite_ops.py", True, "Domain Suite: Telemetry metrics, heartbeat mechanics, and watchdog checks"),
    ("test_suite_config.py", True, "Domain Suite: Configuration parsing, environment variables, and validation"),
    ("test_suite_i18n.py", False, "Domain Suite: Internationalization catalogs, template decoupling, and symmetry"),
    ("test_suite_proactive.py", True, "Domain Suite: Proactive care, topic seeding, and cooling intervals"),
    ("test_suite_quotes.py", True, "Domain Suite: Quote parsing, code block folding, and nested unwrapping"),
    ("test_suite_link_digest.py", True, "Domain Suite: URL digest cards, metadata sniffing, and title extraction"),
    ("test_suite_speech.py", True, "Domain Suite: Speech-to-Text transcription and TTS speech synthesis"),

    # Specialized Optimization & Profiling Suites
    ("test_resource_optimization.py", True, "Specialized Suite: SQLite page reclamation and concurrent lock isolation"),
    ("test_issue_19_sql_profiler.py", False, "Specialized Suite: SQL query profiler and slow query tracing"),

    # Specialized Critical Security & Resilience Suites
    ("test_q2_restore_integrity.py", False, "Specialized Suite: Backup restore consistency and collision protection"),
    ("test_q2_runner_safety.py", False, "Specialized Suite: Test runner timeout enforcement and crash resilience"),

    # Non-critical regression suites (full tier only)
    ("test_i18n_and_prompt_decoupling.py", True, "Regression Suite: Locale catalogs, prompt templates, and handler decoupling"),
    ("test_prune_watermark.py", False, "Regression Suite: Ledger pruning watermark bounds"),
    ("test_suite_world.py", False, "Domain Suite: Her world of blocks: land, actions, time, file, and pictures"),
    ("test_suite_world_time.py", True, "Domain Suite: Her own time in her world: visits, notes, wishes, and limits"),
    ("test_suite_her_state.py", False, "Domain Suite: Her state for a prompt: parts, failures, privacy, and the planner gate"),
]

# 15 Consolidated Domain Suites forming authoritative baseline
DOMAIN_SUITES_15 = {
    "test_suite_db",
    "test_suite_memory",
    "test_suite_backup",
    "test_suite_handlers",
    "test_suite_persona",
    "test_suite_game",
    "test_suite_media",
    "test_suite_planner",
    "test_suite_security",
    "test_suite_ops",
    "test_suite_config",
    "test_suite_i18n",
    "test_suite_proactive",
    "test_suite_quotes",
    "test_suite_link_digest",
}

# Critical suites forming exact 19-suite authority union
CRITICAL_SUITE_NAMES = DOMAIN_SUITES_15 | {
    "test_resource_optimization",
    "test_issue_19_sql_profiler",
    "test_q2_restore_integrity",
    "test_q2_runner_safety",
}

REQ_MODULES_MAP: dict[str, tuple[str, ...]] = {
    "test_suite_db": ("hypothesis",),
    "test_suite_config": ("hypothesis",),
    "test_suite_memory": ("httpx", "hypothesis"),
    "test_suite_planner": ("httpx", "hypothesis"),
    "test_suite_proactive": ("httpx", "hypothesis"),
    "test_suite_link_digest": ("httpx", "httpcore", "hypothesis"),
    "test_suite_handlers": ("httpx", "hypothesis"),
    "test_suite_persona": ("hypothesis",),
    "test_suite_game": ("hypothesis",),
    "test_suite_media": ("hypothesis",),
    "test_suite_world_time": ("hypothesis",),
    "test_suite_quotes": ("hypothesis",),
    "test_suite_ops": ("httpx", "hypothesis"),
    "test_i18n_and_prompt_decoupling": ("httpx",),
}

SUITES: list[dict[str, Any]] = []
for script_name, needs_aiogram, note in SUITE_DEFS:
    name = script_name.removesuffix(".py")
    required = REQ_MODULES_MAP.get(name, ())
    SUITES.append({
        "name": name,
        "script": _resolve(script_name),
        "needs_aiogram": needs_aiogram,
        "note": note,
        "critical": name in CRITICAL_SUITE_NAMES,
        "timeout": 45,
        "required_modules": ("aiogram", *required) if needs_aiogram else required,
    })
