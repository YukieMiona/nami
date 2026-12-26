#!/usr/bin/env python3
"""Offline feelings evaluation script.

Runs the real persona prompt against an LLM endpoint for the 11 evaluation cases,
verifying that emotional reactions (warm, tease, rude, hurt, neutral) match expectations.

Requires an API key in the environment (e.g. LLM_API_KEY, OPENAI_API_KEY, DEEPSEEK_API_KEY).
This script must NOT run in automated test suites (nami-test) to avoid paid token usage.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sys
from pathlib import Path

# Add project root to sys.path
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings, local_zone
from app.llm import LLMClient
from app.persona import build_system_prompt
from app.reply_parse import parse_felt, parse_reply


async def run_evaluation() -> int:
    settings = Settings.load()
    api_key = settings.llm_api_key or os.getenv("OPENAI_API_KEY") or os.getenv("DEEPSEEK_API_KEY") or ""
    if not api_key:
        print("Error: No API key found. Set LLM_API_KEY or OPENAI_API_KEY to run feelings eval.", file=sys.stderr)
        return 1

    cases_path = Path(__file__).parent / "feelings_cases.json"
    if not cases_path.is_file():
        print(f"Error: cases file missing at {cases_path}", file=sys.stderr)
        return 1

    cases = json.loads(cases_path.read_text(encoding="utf-8"))

    base_url = settings.llm_base_url
    if not base_url and os.getenv("DEEPSEEK_API_KEY") and not settings.llm_api_key and not os.getenv("OPENAI_API_KEY"):
        base_url = "https://api.deepseek.com/v1"

    settings = dataclasses.replace(settings, llm_api_key=api_key, llm_base_url=base_url)

    client = LLMClient(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        model=settings.llm_model,
        effort=settings.llm_effort,
        timeout=settings.llm_timeout,
        total_timeout=settings.llm_total_timeout,
        max_tokens=settings.llm_max_tokens,
        penalty=settings.llm_penalty,
        thinking_cooldown=settings.llm_thinking_cooldown,
        fallback_base_url=settings.llm_fallback_base_url,
        fallback_model=settings.llm_fallback_model,
        fallback_api_key=settings.llm_fallback_api_key,
        fallback_cooldown=settings.llm_fallback_cooldown,
    )

    system_prompt = build_system_prompt(
        bot_name=getattr(settings, "bot_name", "Nami"),
        chat_title="",
        roster=[],
        memories=[],
        tone=settings.persona_tone,
        tz=local_zone(settings),
        muted_names=settings.muted_names,
        locale="zh",
    )

    print(f"Loaded {len(cases)} feelings evaluation cases from {cases_path.name}")
    print(f"Using endpoint: {settings.llm_base_url or 'default'} (model: {settings.llm_model})\n")

    passed = 0
    failed = 0

    for idx, case in enumerate(cases, start=1):
        cid = case["id"]
        text = case["text"]
        exp_raw = case.get("expected", "")
        allowed = [exp_raw] if isinstance(exp_raw, str) else list(exp_raw)

        user_prompt = f"#{idx}) [Member] {text}"
        try:
            raw = await client.complete(system_prompt, user_prompt, max_tokens=180, temperature=0.7)
            segments, _ = parse_reply(raw)
            if not raw or not raw.strip() or not segments:
                failed += 1
                print(f"[FAIL] {cid:24s} empty model reply received")
                continue
            felt = parse_felt(raw) or ""
            ok = (felt in allowed) if allowed != [""] else (felt == "")

            status = "PASS" if ok else "FAIL"
            if ok:
                passed += 1
            else:
                failed += 1

            short_text = text if len(text) <= 24 else f"{text[:22]}..."
            exp_display = "|".join(allowed) if allowed != [""] else "none"
            print(f"[{status}] {cid:24s} expected={exp_display:10s} got={felt or 'none':6s} text='{short_text}'")
        except Exception as exc:
            failed += 1
            print(f"[ERROR] {cid:24s} exception: {exc}")

    print(f"\nEvaluation complete: {passed}/{len(cases)} passed, {failed} failed ({(passed / len(cases)) * 100:.1f}%)")
    return 0 if failed == 0 else 1


def main() -> int:
    return asyncio.run(run_evaluation())


if __name__ == "__main__":
    sys.exit(main())
