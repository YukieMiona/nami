"""Standalone test runner: executes manifest test suites without pytest and summarizes results.

Evaluation criteria:
Default strict mode:
1. Subprocess exit code != 0 is evaluated as FAIL;
2. Exit code == 0, but output contains unexempted printed FAIL/ERROR/Unhandled Exception/AssertionError is FAIL;
3. Output containing "0 tests" or "0 asserts" is evaluated as pseudo-green FAIL;
4. Safety compound words (e.g. FAILOVER, FAIL_SAFE) exempt only themselves; real failure on the same line is FAIL;
5. When filter condition (-k) matches 0 suites, exits with non-zero code (rc=2), allowed only with --allow-empty;
6. Missing dependencies or skipped suites in strict mode evaluate as FAIL (rc!=0);
   --allow-skips allows non-critical suites to report real SKIP without faking PASS;
   Critical suites (critical=True) are non-skippable;
7. Each suite runs in an isolated temporary sandbox directory following container specifications;
8. Strips host credentials (PRIVATE_KEY, API keys, tokens) and network proxies, injecting synthetic mocks.

Passing --lenient (or -l) restores legacy behavior: evaluates status solely based on exit code.
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from tests.manifest import BOT_DIR, SUITES
from tests.runner_policy import (
    UNHANDLED_EXC_PATTERN,
    check_suite_dependencies,
    clean_suite_sandbox,
    create_suite_sandbox,
    evaluate_suite_result,
    find_skip_markers,
    generate_run_id,
    get_suite_timeout,
    quarantine_systemdrive,
    record_failure_log,
    sanitize_environment,
)

# Automatically install offline security guard (fail-closed)
try:
    from tests import offline_guard
    offline_guard.install_guard()
except BaseException as exc:
    sys.stderr.write(f"OFFLINE_GUARD_INSTALL_FAILURE: {exc}\n")
    sys.stderr.flush()
    sys.exit(1)

HAS_AIOGRAM = importlib.util.find_spec("aiogram") is not None
IN_CONTAINER = os.path.exists("/.dockerenv")
DEFAULT_MAX_WORKERS = 1 if IN_CONTAINER else min(8, max(2, os.cpu_count() or 4))


def _failure_report(stdout: str, stderr: str, fallback: list[str]) -> list[str]:
    """Collect named checks before logs can displace them. Some suites repeat checks on stderr."""
    checks: dict[str, str] = {}
    traceback: list[str] = []

    listed: list[str] = []

    def remember(item: str) -> None:
        key = item[:300]
        name, sep, detail = key.partition(": ")
        checks[key] = name + sep + detail[:200]

    for stream in (stdout, stderr):
        in_trace = False
        pending = ""
        for raw in stream.splitlines():
            line = raw.strip()
            if pending and line:
                remember(pending + line)
                pending = ""
            if line == "Traceback (most recent call last):":
                traceback = [line]
                in_trace = True
            elif in_trace:
                traceback.append(raw[:240])
                in_trace = not raw or raw[0].isspace()
            elif line.startswith(("FAILED: [", "FAIL ITEMS: [")):
                try:
                    items = ast.literal_eval(line.partition(": ")[2])
                except (SyntaxError, ValueError, RecursionError):
                    continue
                if isinstance(items, list):
                    listed.extend(" ".join(item.splitlines())[:300] for item in items if isinstance(item, str))
            elif line.startswith(("[FAIL] ", "FAIL ")):
                item = raw.split(maxsplit=1)[1]
                if item.endswith(": "):
                    pending = item
                else:
                    remember(item)
        if pending:
            remember(pending.rstrip())

    # A summary can repeat the name without its detail. Names can contain colons too.
    prefixes = {key[:i] for key in checks for i in range(len(key)) if key.startswith(": ", i)}
    for item in listed:
        if item not in checks and item not in prefixes:
            remember(item)
    if not checks and not traceback:
        return [line[:240] for line in fallback]
    lines = [f"{len(checks)} failed checks (first 40):"] if len(checks) > 40 else []
    lines.extend(f"[FAIL] {item}" for item in list(checks.values())[:40])
    return lines + traceback


def _tail(stdout: str, stderr: str) -> str:
    lines = (stdout.splitlines() + stderr.splitlines())[-20:]
    return "--- Output tail ---\n" + "\n".join("    " + line[:300] for line in lines) + "\n-------------------"


def _run_one_suite(
    suite: dict[str, Any],
    run_id: str,
    base_env: dict[str, str],
    strict: bool,
    allow_skips: bool,
    *,
    control: bool = False,
) -> dict[str, Any]:
    """Run a single test suite in an isolated temporary sandbox and return structured result."""
    name = suite["name"]
    script_path = suite["script"]
    note = suite["note"]
    is_critical = bool(suite.get("critical", False))

    # 1. Dependency check
    action, dep_reason = check_suite_dependencies(
        suite, allow_noncritical_skips=allow_skips
    )
    if action == "skip":
        return {
            "status": "skip",
            "lines": [f"[SKIP] {name:<30} ({dep_reason}: {note})"],
            "report": None,
        }
    elif action == "fail":
        return {
            "status": "fail",
            "lines": [f"[FAIL] {name:<30} ({dep_reason}: {note})"],
            "report": {
                "name": name,
                "reason": dep_reason,
                "note": note,
                "highlights": [dep_reason],
            },
        }

    # 2. Physical script presence check
    if not os.path.isfile(script_path):
        return {
            "status": "fail",
            "lines": [f"[FAIL] {name:<30} (file not found: {script_path})"],
            "report": {
                "name": name,
                "reason": "file not found",
                "note": note,
                "highlights": [f"File not found: {script_path}"],
            },
        }

    # 3. Allocate isolated sandbox for each suite
    sandbox = create_suite_sandbox(run_id, name, repo_root=BOT_DIR)
    suite_env = sanitize_environment(base_env, sandbox, repo_root=BOT_DIR)
    timeout = get_suite_timeout(name)

    # Prefer direct virtualenv executable over platform shims in sanitized environments
    py_exec = sys.executable
    if sys.platform == "win32":
        venv_py = os.path.join(BOT_DIR, ".venv", "Scripts", "python.exe")
        if os.path.isfile(venv_py):
            py_exec = venv_py
    else:
        venv_py = os.path.join(BOT_DIR, ".venv", "bin", "python")
        if os.path.isfile(venv_py):
            py_exec = venv_py

    try:
        command = [py_exec, "-u", script_path]  # Preserve printed checks on timeout.
        if control:
            report = Path(sandbox["root"]) / "checks.json"
            command = [py_exec, "-u", "-c", "from tests.suites._fixtures import measure; measure()", script_path, str(report)]
        res = subprocess.run(
            command,
            cwd=BOT_DIR,
            env=suite_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

        passed, reason_str, highlights = evaluate_suite_result(
            res.returncode,
            res.stdout or "",
            res.stderr or "",
            strict=strict,
            allow_skips=allow_skips,
            is_critical=is_critical,
        )

        if control:
            if res.returncode < 0:
                return {"end": f"signal {-res.returncode}"}
            if not report.is_file():
                return {"end": f"crash (exit={res.returncode}): {res.stderr[-400:]}"}
            output = res.stdout + "\n" + res.stderr
            if UNHANDLED_EXC_PATTERN.search(output) or "Exception in thread " in output:
                return {"end": "crash: exception in suite output"}
            report_data = json.loads(report.read_text(encoding="utf-8"))
            checks = report_data["checks"]
            failed = [name for name, ok in checks if not ok]
            if not passed and not failed:
                return {"end": reason_str}
            return {"end": "normal", "ran": [name for name, _ in checks], "failed": failed,
                    "skipped": find_skip_markers(output), "exit": res.returncode,
                    "first_failure": report_data["first_failure"]}
        if passed:
            if reason_str.startswith("skip (permitted)"):
                return {
                    "status": "skip",
                    "lines": [f"[SKIP] {name:<30} ({reason_str}: {note})"],
                    "report": None,
                }
            return {
                "status": "pass",
                "lines": [f"[PASS] {name:<30} ({note})"],
                "report": None,
            }

        # Failure handling: retain full logs
        record_failure_log(run_id, name, res.stdout or "", res.stderr or "", repo_root=BOT_DIR)
        return {
            "status": "fail",
            "lines": [f"[FAIL] {name:<30} ({reason_str}: {note})", _tail(res.stdout, res.stderr)],
            "report": {
                "name": name,
                "reason": reason_str,
                "note": note,
                "highlights": _failure_report(res.stdout, res.stderr, highlights),
            },
        }
    except subprocess.TimeoutExpired as exc:
        if control:
            return {"end": f"timeout > {timeout}s"}
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        record_failure_log(run_id, name, stdout, stderr, repo_root=BOT_DIR)
        return {
            "status": "fail",
            "lines": [f"[FAIL] {name:<30} (timeout > {timeout}s: {note})", _tail(stdout, stderr)],
            "report": {
                "name": name,
                "reason": f"timeout > {timeout}s",
                "note": note,
                "highlights": _failure_report(stdout, stderr, [f"Timed out after {timeout} seconds"]),
            },
        }
    except Exception as e:
        return {
            "status": "fail",
            "lines": [f"[FAIL] {name:<30} (exception {e}: {note})"],
            "report": {
                "name": name,
                "reason": f"exception: {e}",
                "note": note,
                "highlights": [str(e)],
            },
        }
    finally:
        clean_suite_sandbox(sandbox, repo_root=BOT_DIR)
        quarantine_systemdrive(repo_root=BOT_DIR)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Execute test suites registered in tests/manifest.py")
    parser.add_argument(
        "--lenient",
        "-l",
        action="store_true",
        help="Evaluate suite status solely based on exit code, ignoring printed failure markers",
    )
    parser.add_argument(
        "--jobs",
        "-j",
        type=int,
        default=int(os.environ.get("TEST_RUNNER_JOBS", str(DEFAULT_MAX_WORKERS))),
        help="Concurrent subprocess worker count (defaults to 2-8 based on CPU cores; 1 runs sequentially)",
    )
    parser.add_argument(
        "--filter",
        "-k",
        type=str,
        default="",
        help="Run only test suites matching this substring in name or description",
    )
    parser.add_argument(
        "--allow-empty",
        action="store_true",
        default=False,
        help="Allow exit code 0 when filter matches zero suites (defaults to error exit code 2)",
    )
    parser.add_argument(
        "--allow-skips",
        action="store_true",
        default=False,
        help="Allow non-critical suites to report real SKIP on missing dependencies (default strict fails on skips)",
    )
    parser.add_argument("--control", metavar="NAME", help="one exact suite, with a JSON result for controls.py")
    args = parser.parse_args(argv)
    if args.control is not None:
        matches = [s for s in SUITES if s["name"] == args.control]
        if len(matches) != 1:
            parser.error("expected one exact suite name")
        suite = matches[0]
        if not Path(suite["script"]).resolve().is_relative_to(Path(__file__).resolve().parents[1]):
            parser.error("suite outside the copy")
        result = _run_one_suite(suite, generate_run_id(), dict(os.environ), True, False, control=True)
        if "end" not in result:  # Missing dependencies, a missing file or a runner error.
            result = {"end": result["report"]["reason"]}
        print(json.dumps(result))
        return result.get("exit", 1)
    strict = not args.lenient
    jobs = max(1, args.jobs)
    run_id = generate_run_id()

    quarantine_systemdrive(repo_root=BOT_DIR)
    target_suites = list(SUITES)
    if args.filter:
        kw = args.filter.lower()
        target_suites = [
            s for s in target_suites
            if kw in s["name"].lower() or kw in s["note"].lower()
        ]

    # Filter validation gate
    if len(target_suites) == 0:
        if args.allow_empty:
            print(f"[INFO] No suites matched filter '{args.filter}' (allowed by --allow-empty).")
            print("\nSUMMARY pass=0 fail=0 skip=0", flush=True)
            return 0
        else:
            print(f"[ERROR] No suites matched filter '{args.filter}' (exit code 2; use --allow-empty to allow).")
            return 2

    pass_count = 0
    fail_count = 0
    skip_count = 0
    failed_reports: list[dict[str, Any]] = []

    print(f"Starting test run [{run_id}] for {len(target_suites)} suites (jobs={jobs})...", flush=True)
    print(f"Environment: BOT_ROOT={BOT_DIR}, aiogram_present={HAS_AIOGRAM}", flush=True)
    print(f"Mode: {'lenient (exit code only)' if args.lenient else 'strict (exit code + printed FAIL/ERROR markers + skip gate)'}\n", flush=True)

    def _consume_outcome(outcome: dict[str, Any]) -> None:
        nonlocal pass_count, fail_count, skip_count
        for line in outcome["lines"]:
            print(line, flush=True)
        status = outcome["status"]
        if status == "pass":
            pass_count += 1
        elif status == "skip":
            skip_count += 1
        else:
            fail_count += 1
            if outcome["report"]:
                failed_reports.append(outcome["report"])

    base_env = dict(os.environ)

    if len(target_suites) <= 1 or jobs <= 1:
        for s in target_suites:
            _consume_outcome(_run_one_suite(s, run_id, base_env, strict, args.allow_skips))
    else:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = [
                pool.submit(_run_one_suite, s, run_id, base_env, strict, args.allow_skips)
                for s in target_suites
            ]
            for f in futures:
                _consume_outcome(f.result())

    print(f"\nSUMMARY pass={pass_count} fail={fail_count} skip={skip_count}", flush=True)

    if failed_reports:
        print("\n" + "=" * 60)
        print("FAILED SUITES DIRECT REPORT:")
        print("=" * 60)
        for rep in failed_reports:
            print(f"• [{rep['name']}] ({rep['reason']}): {rep['note']}")
            if rep.get("highlights"):
                print("  Root cause failure:")
                for h in rep["highlights"]:
                    print(f"    {h}")
        print("=" * 60 + "\n")

    quarantine_systemdrive(repo_root=BOT_DIR)
    # In default strict mode, unauthorized skips are evaluated as failure
    if fail_count > 0:
        return 1
    if not args.allow_skips and skip_count > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
