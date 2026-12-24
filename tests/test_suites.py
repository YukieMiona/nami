"""pytest suite driver: parameterizes and executes all test suites registered in manifest.

Adheres to tests/runner_policy.py unified evaluation and isolation contracts:
1. Shares evaluate_suite_result evaluation logic across all suites;
2. Granular dependency checks: strict mode treats missing dependencies as failure;
   Only explicit --allow-skips permits non-critical suites to report real SKIP;
   Critical suites (critical=True) are non-skippable;
3. Each suite allocates an isolated temporary sandbox directory;
4. Environment variable sanitization and synthetic mock credentials;
5. Retains timeout enforcement and full failure output logs.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from tests.manifest import BOT_DIR, SUITES
from tests.runner_policy import (
    check_suite_dependencies,
    clean_suite_sandbox,
    create_suite_sandbox,
    evaluate_suite_result,
    generate_run_id,
    get_suite_timeout,
    record_failure_log,
    sanitize_environment,
)

PYTEST_RUN_ID = generate_run_id()


@pytest.mark.parametrize("suite", SUITES, ids=[s["name"] for s in SUITES])
def test_suite_runner(suite: dict, request: pytest.FixtureRequest) -> None:
    allow_skips = bool(request.config.getoption("--allow-skips", False))
    is_critical = bool(suite.get("critical", False))

    # 1. Granular dependency checks
    action, reason = check_suite_dependencies(suite, allow_noncritical_skips=allow_skips)
    if action == "fail":
        pytest.fail(reason)
    elif action == "skip":
        pytest.skip(reason)

    script_path = suite["script"]
    if not os.path.isfile(script_path):
        pytest.fail(f"Test script not found: {script_path}")

    # 2. Isolated sandbox and sanitized environment
    sandbox = create_suite_sandbox(PYTEST_RUN_ID, suite["name"], repo_root=BOT_DIR)
    env = sanitize_environment(os.environ, sandbox, repo_root=BOT_DIR)
    timeout = get_suite_timeout(suite["name"])

    try:
        res = subprocess.run(
            [sys.executable, script_path],
            cwd=BOT_DIR,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

        passed, reason_str, _highlights = evaluate_suite_result(
            res.returncode,
            res.stdout or "",
            res.stderr or "",
            strict=True,
            allow_skips=allow_skips,
            is_critical=is_critical,
        )

        if not passed:
            record_failure_log(PYTEST_RUN_ID, suite["name"], res.stdout or "", res.stderr or "", repo_root=BOT_DIR)
            combined = (res.stdout or "") + ("\n" + res.stderr if res.stderr else "")
            tail = "\n".join(combined.splitlines()[-40:])
            assert passed, (
                f"Suite {suite['name']} failed ({reason_str}).\n"
                f"Last 40 lines of output:\n{tail}"
            )

        if reason_str.startswith("skip (permitted)"):
            pytest.skip(f"Suite {suite['name']} skipped: {reason_str}")

    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        record_failure_log(PYTEST_RUN_ID, suite["name"], stdout, stderr, repo_root=BOT_DIR)
        pytest.fail(f"Suite {suite['name']} timed out after {timeout} seconds")
    finally:
        clean_suite_sandbox(sandbox, repo_root=BOT_DIR)
