#!/usr/bin/env python3
"""Tiered testing cadence runner script.

Execution rules:
1. Every commit: execute Tier 1 locally (ruff lint and manifest critical suites);
2. Every 5 commits: execute Tier 2 locally in parallel (tests/run_all.py -j 4);
3. Every 10 commits: execute Tier 3 remote VPS container tests (or Tier 2 local fallback).
"""

from __future__ import annotations

import argparse
import contextlib
import os
import shlex
import subprocess
import sys
from pathlib import Path

for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent


def get_prospective_commit_count() -> int:
    """Calculate prospective commit count for the upcoming commit.

    During pre-commit execution, HEAD points to the previous commit; prospective count is HEAD + 1.
    Initial commit on an empty repository returns 1.
    """
    try:
        out = subprocess.check_output(
            ["git", "rev-list", "--count", "HEAD"],
            cwd=ROOT,
            text=True,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
        return int(out.strip()) + 1
    except (subprocess.CalledProcessError, FileNotFoundError, ValueError, subprocess.TimeoutExpired):
        return 1


def _kill_process_tree(pid: int) -> None:
    """Terminate process and its spawned child process tree."""
    with contextlib.suppress(Exception):
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        else:
            import signal

            os.killpg(os.getpgid(pid), signal.SIGKILL)


def run_tier_1() -> int:
    print("=== [Tier 1] Fast Local Check (Ruff Lint & Critical Suites) ===")
    manifest_path = ROOT / "tests" / "manifest.py"
    if not manifest_path.is_file():
        print("[ERROR] Missing tests/manifest.py in repository root; Tier 1 execution aborted.", file=sys.stderr)
        return 1

    targets = [d for d in ("app", "ops") if (ROOT / d).is_dir()]
    if targets:
        rc = subprocess.call([sys.executable, "-m", "ruff", "check", *targets], cwd=ROOT)
        if rc != 0:
            return rc

    sys.path.insert(0, str(ROOT))
    from tests.manifest import SUITES
    from tests.runner_policy import evaluate_suite_result, get_suite_timeout

    critical_suites = [s for s in SUITES if s.get("critical")]
    for suite in critical_suites:
        timeout = get_suite_timeout(suite["name"])
        try:
            proc = subprocess.Popen(
                [sys.executable, suite["script"]],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=(sys.platform != "win32"),
            )
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc.pid)
            with contextlib.suppress(Exception):
                proc.communicate(timeout=2)
            print(f"[FAIL] Critical suite timed out ({timeout}s): {suite['name']}", file=sys.stderr)
            return 1

        if stdout:
            sys.stdout.write(stdout)
        if stderr:
            sys.stderr.write(stderr)

        passed, reason_str, _highlights = evaluate_suite_result(
            proc.returncode,
            stdout or "",
            stderr or "",
            strict=True,
            allow_skips=False,
            is_critical=True,
        )
        if not passed:
            print(f"[FAIL] Critical suite failed: {suite['name']} ({reason_str})", file=sys.stderr)
            return 1

    print(f"[PASS] {len(critical_suites)} critical suites passed.")
    return 0


def run_tier_2() -> int:
    print("=== [Tier 2] Full Local Test (Manifest Suites Concurrent) ===")
    runner_path = ROOT / "tests" / "run_all.py"
    if not runner_path.is_file():
        print("[ERROR] Missing tests/run_all.py in repository root; Tier 2 execution aborted.", file=sys.stderr)
        return 1
    return subprocess.call([sys.executable, str(runner_path), "-j", "4"], cwd=ROOT)


def run_tier_3() -> int:
    print("=== [Tier 3] Remote VPS / Container Integration Check ===")
    vps_cmd = os.environ.get("VPS_TEST_CMD", "").strip()
    if vps_cmd:
        if sys.platform == "win32":
            return subprocess.call(vps_cmd, shell=True, cwd=ROOT)
        args = shlex.split(vps_cmd)
        return subprocess.call(args, cwd=ROOT)

    print("Executing full local verification (VPS_TEST_CMD fallback).")
    return run_tier_2()


def main() -> int:
    manifest_path = ROOT / "tests" / "manifest.py"
    if not manifest_path.is_file():
        print("[ERROR] Missing tests/manifest.py in repository root; test cadence aborted.", file=sys.stderr)
        return 1

    parser = argparse.ArgumentParser(description="Tiered Testing Cadence Runner")
    parser.add_argument("--force-full", action="store_true", help="Execute Tier 2 full local test suite")
    parser.add_argument("--force-fast", action="store_true", help="Execute Tier 1 fast test suite")
    parser.add_argument("--force-vps", action="store_true", help="Execute Tier 3 VPS test suite")
    args = parser.parse_args()

    if args.force_vps:
        return run_tier_3()
    if args.force_full:
        return run_tier_2()
    if args.force_fast:
        return run_tier_1()

    rc1 = run_tier_1()
    if rc1 != 0:
        return rc1

    count = get_prospective_commit_count()
    print(f"Current prospective commit count: {count}")

    if count > 0 and count % 10 == 0:
        print(f"Commit count {count} matches 10 interval -> executing Tier 3 (VPS)")
        return run_tier_3()

    if count > 0 and count % 5 == 0:
        print(f"Commit count {count} matches 5 interval -> executing Tier 2 (Full Local)")
        return run_tier_2()

    return 0


if __name__ == "__main__":
    sys.exit(main())
