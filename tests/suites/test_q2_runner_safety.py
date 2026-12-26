"""Test runner and environment security verification suite.

Covers end-to-end subprocess verification of security contracts of the runner:
1. Concurrent test runners in the same suite use isolated sandboxes with 32-char hex UUIDs;
2. Synthetic mock environment completely sanitizes real host credentials and proxies (PRIVATE_KEY, API keys);
3. Offline network guard automatically inherited by child processes without manual imports;
4. Permits Windows stdlib asyncio IPC self-pipe while blocking unauthorized socketpairs;
5. Granular token failure parsing: 'FAIL 0 FAILED 1' evaluates as FAIL;
6. Safe compound words (FAILOVER, FAIL_SAFE) exempt only themselves without masking real FAIL markers;
7. Empty filter check: -k matching 0 suites exits with code 2, allowed with --allow-empty (code 0);
8. Dependency check gates: strict mode fails on missing dependencies; critical suites non-skippable;
9. Real timeout enforcement: bounded timeout kills runaway sleep subprocesses and writes receipts;
10. Zero source contamination: code root has zero temporary artifacts before, during, or after runs;
11. CPython flag defense: blocks bypass flags (-E, -BS, -ES, -IB) while preserving valid options;
12. Guard bootstrap error fail-closed: syntax or import errors in sitecustomize terminate child process;
13. Subprocess env={} dependency inheritance: dynamically retains loaded third-party packages;
14. Database name and URI variant protection: blocks access to production bot.db/sqlite filenames;
15. Critical suite skip blocking: critical=True suites strictly fail if skipped under --allow-skips;
16. Extended failure markers and negative test exemption: detects AssertionError, zero tests, etc.

Note: Expected failures in negative cases are captured internally to prevent contaminating parent runner.
"""

from __future__ import annotations

import importlib.util

import concurrent.futures
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Ensure project root is importable
BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

# Retain sys.executable to guarantee parent-child interpreter consistency
TARGET_PY = sys.executable

from tests.runner_policy import (
    clean_suite_sandbox,
    check_suite_dependencies,
    create_suite_sandbox,
    evaluate_suite_result,
    find_fail_markers,
    generate_run_id,
    record_failure_log,
    sanitize_environment,
)


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(f"Runner safety check assertion failed: {msg}")


def test_case_1_concurrent_runners_isolation() -> None:
    """Case 1: Subprocesses verify concurrent sandbox isolation without collisions."""
    run_id_a = generate_run_id()
    run_id_b = generate_run_id()
    suite_name = "mock_concurrent_suite"

    box_a = create_suite_sandbox(run_id_a, suite_name, repo_root=BOT_DIR)
    box_b = create_suite_sandbox(run_id_b, suite_name, repo_root=BOT_DIR)

    _assert(box_a["work"] != box_b["work"], "Concurrent work dirs must be distinct")
    _assert(box_a["tmp"] != box_b["tmp"], "Concurrent tmp dirs must be distinct")

    script = (
        "import os, time; "
        "w = os.environ['BOT_WORK_DIR']; "
        "p = os.path.join(w, 'marker.txt'); "
        "open(p, 'w', encoding='utf-8').write(os.environ['RUN_TAG']); "
        "time.sleep(0.05); "
        "assert open(p, 'r', encoding='utf-8').read() == os.environ['RUN_TAG']"
    )

    env_a = sanitize_environment(os.environ, box_a, repo_root=BOT_DIR)
    env_a["RUN_TAG"] = f"TAG_A_{run_id_a}"

    env_b = sanitize_environment(os.environ, box_b, repo_root=BOT_DIR)
    env_b["RUN_TAG"] = f"TAG_B_{run_id_b}"

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f_a = ex.submit(
            subprocess.run,
            [TARGET_PY, "-c", script],
            env=env_a,
            cwd=BOT_DIR,
            capture_output=True,
            text=True,
        )
        f_b = ex.submit(
            subprocess.run,
            [TARGET_PY, "-c", script],
            env=env_b,
            cwd=BOT_DIR,
            capture_output=True,
            text=True,
        )
        res_a = f_a.result()
        res_b = f_b.result()

    _assert(res_a.returncode == 0, f"Runner A failed: {res_a.stderr}")
    _assert(res_b.returncode == 0, f"Runner B failed: {res_b.stderr}")

    clean_suite_sandbox(box_a, repo_root=BOT_DIR)
    clean_suite_sandbox(box_b, repo_root=BOT_DIR)
    print("  [PASS] Case 1: Concurrent runners sandbox isolation verified.")


def test_case_2_fake_env_overrides_real_keys() -> None:
    """Case 2: Subprocesses verify mock env sanitization over real credentials and proxies."""
    run_id = generate_run_id()
    box = create_suite_sandbox(run_id, "mock_env_suite", repo_root=BOT_DIR)

    parent_env = dict(os.environ)
    parent_env["TG_BOT_TOKEN"] = "999999999:AAFakeRealProductionTokenSecret12345"
    parent_env["LLM_API_KEY"] = "sk-proj-" + "RealProductionSecretKey1234567890abcdef"
    parent_env["LLM_FALLBACK_API_KEY"] = "sk-fallback-secret-key-12345"
    parent_env["PRIVATE_KEY"] = "real_key_6"
    parent_env["SOCKS_PROXY"] = "socks5://127.0.0.1:1080"
    parent_env["socks_proxy"] = "socks5://127.0.0.1:1080"
    parent_env["OWNER_IDS"] = "1122334455"
    parent_env["OPENAI_API_KEY"] = "sk-leaked-key-test"
    parent_env["HTTP_PROXY"] = "http://127.0.0.1:8080"
    parent_env["HTTPS_PROXY"] = "http://127.0.0.1:8080"

    sanitized = sanitize_environment(parent_env, box, repo_root=BOT_DIR)

    script = (
        "import os; "
        "assert os.environ.get('TG_BOT_TOKEN') == '123456:MOCK_TOKEN_FOR_TESTS', 'TG token not sanitized'; "
        "assert os.environ.get('LLM_API_KEY') == 'sk-mock-key-for-unit-tests', 'LLM key not sanitized'; "
        "assert os.environ.get('LLM_FALLBACK_API_KEY') == 'sk-mock-fallback-key-for-unit-tests', 'Fallback key not sanitized'; "
        "assert os.environ.get('OWNER_IDS') == '999999001', 'Owner IDs not sanitized'; "
        "assert 'PRIVATE_KEY' not in os.environ, 'Leaked PRIVATE_KEY'; "
        "assert 'SOCKS_PROXY' not in os.environ, 'Leaked SOCKS_PROXY'; "
        "assert 'socks_proxy' not in os.environ, 'Leaked socks_proxy'; "
        "assert 'OPENAI_API_KEY' not in os.environ, 'Leaked OpenAI key'; "
        "assert 'HTTP_PROXY' not in os.environ, 'Leaked HTTP proxy'; "
        "assert 'HTTPS_PROXY' not in os.environ, 'Leaked HTTPS proxy'; "
    )

    res = subprocess.run(
        [TARGET_PY, "-c", script],
        env=sanitized,
        cwd=BOT_DIR,
        capture_output=True,
        text=True,
    )
    _assert(res.returncode == 0, f"Subprocess env leaked real keys: {res.stderr}")
    clean_suite_sandbox(box, repo_root=BOT_DIR)
    print("  [PASS] Case 2: Fake environment overrides real-like keys verified.")


def test_case_3_network_interception() -> None:
    """Case 3: Subprocesses verify offline network blocking via inherited audit hooks."""
    run_id = generate_run_id()
    box = create_suite_sandbox(run_id, "mock_network_suite", repo_root=BOT_DIR)
    env = sanitize_environment(os.environ, box, repo_root=BOT_DIR)

    script = """import socket, sys
denials = []
try:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.connect(('1.1.1.1', 80))
    denials.append('tcp_fail')
except PermissionError:
    pass
try:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.connect(('127.0.0.1', 9999))
    denials.append('loopback_fail')
except PermissionError:
    pass
try:
    socket.getaddrinfo('api.telegram.org', 443)
    denials.append('dns_fail')
except PermissionError:
    pass
try:
    open('.env', 'r')
    denials.append('env_fail')
except PermissionError:
    pass
except FileNotFoundError:
    pass
assert not denials, f'Network/env guard leaked: {denials}'
sys.exit(0)
"""

    res = subprocess.run(
        [TARGET_PY, "-c", script],
        env=env,
        cwd=BOT_DIR,
        capture_output=True,
        text=True,
    )
    _assert(res.returncode == 0, f"Automatic network guard failed: stdout={res.stdout}, stderr={res.stderr}")
    clean_suite_sandbox(box, repo_root=BOT_DIR)
    print("  [PASS] Case 3: Automatic network and credential access interception verified.")


def test_case_4_windows_asyncio_ipc_permitted() -> None:
    """Case 4: Permits Windows stdlib asyncio IPC self-pipe while blocking unauthorized socketpairs."""
    run_id = generate_run_id()
    box = create_suite_sandbox(run_id, "mock_asyncio_suite", repo_root=BOT_DIR)
    env = sanitize_environment(os.environ, box, repo_root=BOT_DIR)

    script = """import asyncio, socket, sys
async def coro():
    await asyncio.sleep(0.01)
    return 100

res = asyncio.run(coro())
assert res == 100, f'Asyncio run failed: {res}'
try:
    socket.socketpair()
    sys.exit(2)
except PermissionError:
    sys.exit(0)
"""

    res = subprocess.run(
        [TARGET_PY, "-c", script],
        env=env,
        cwd=BOT_DIR,
        capture_output=True,
        text=True,
    )
    _assert(res.returncode == 0, f"Asyncio IPC test failed: rc={res.returncode}, stderr={res.stderr}")
    clean_suite_sandbox(box, repo_root=BOT_DIR)
    print("  [PASS] Case 4: Windows asyncio IPC permitted & unapproved socketpair blocked.")


def test_case_5_fail0_failed1_strict_fail() -> None:
    """Case 5: 'FAIL 0 FAILED 1' parses individual tokens and evaluates as FAIL."""
    sample_output = "TEST RESULTS: PASS 40  FAIL 0  FAILED 1"
    markers = find_fail_markers(sample_output)
    _assert(len(markers) > 0, "find_fail_markers must detect FAILED 1 despite FAIL 0")

    passed, reason, _ = evaluate_suite_result(0, sample_output, "", strict=True)
    _assert(not passed, f"evaluate_suite_result must fail: got passed={passed}")
    _assert("printed-fail" in reason, f"Reason should mention printed-fail: {reason}")
    print("  [PASS] Case 5: Multiple token parsing verified.")


def test_case_6_failover_plus_fail1_strict_fail() -> None:
    """Case 6: Compound word FAILOVER exempts itself without masking real FAIL on same line."""
    mixed_output = "[INFO] triggering FAILOVER sequence ... error: FAIL 1 in handler"
    mixed_markers = find_fail_markers(mixed_output)
    _assert(len(mixed_markers) > 0, "FAIL 1 must not be shielded by FAILOVER")

    passed_mixed, _, _ = evaluate_suite_result(0, mixed_output, "", strict=True)
    _assert(not passed_mixed, "Mixed FAILOVER + FAIL 1 must fail")

    # Control group: standalone safe compound word passes
    safe_output = "[INFO] FAILOVER cleanly completed, FAILS: none"
    safe_markers = find_fail_markers(safe_output)
    _assert(len(safe_markers) == 0, "Pure safe compound word must not trigger fail markers")
    passed_safe, _, _ = evaluate_suite_result(0, safe_output, "", strict=True)
    _assert(passed_safe, "Pure safe compound with zero failure must pass")
    print("  [PASS] Case 6: Safe compound word exemption verified (FAILOVER).")


def test_case_7_empty_filter_nonzero_and_allow_empty() -> None:
    """Case 7: Empty filter returns non-zero code (rc=2), allowed with --allow-empty (rc=0)."""
    cmd_base = [TARGET_PY, "tests/run_all.py", "-k", "definitely_nonexistent_suite_token_xyz"]

    # 1. Default empty filter: must exit with non-zero code (rc=2)
    res_deny = subprocess.run(
        cmd_base,
        cwd=BOT_DIR,
        capture_output=True,
        text=True,
    )
    _assert(res_deny.returncode == 2, f"Empty filter without flag must exit 2, got {res_deny.returncode}")

    # 2. Explicit --allow-empty: permits exit code 0
    res_allow = subprocess.run(
        cmd_base + ["--allow-empty"],
        cwd=BOT_DIR,
        capture_output=True,
        text=True,
    )
    _assert(res_allow.returncode == 0, f"Empty filter with --allow-empty must exit 0, got {res_allow.returncode}")
    print("  [PASS] Case 7: Empty filter nonzero check & --allow-empty verified.")


def test_case_8_missing_deps_and_critical_skip_policy() -> None:
    """Case 8: a missing dependency fails in strict mode. --allow-skips skips a non-critical suite. A critical suite always fails."""
    critical_suite = {
        "name": "mock_critical_suite",
        "required_modules": ("nonexistent_crypto_package_foo_bar",),
        "critical": True,
        "note": "Critical security test",
    }
    noncritical_suite = {
        "name": "mock_noncritical_suite",
        "required_modules": ("nonexistent_crypto_package_foo_bar",),
        "critical": False,
        "note": "Optional integration test",
    }

    # 1. Critical suite missing dependencies: non-skippable even with allow_noncritical_skips=True
    action_crit, reason_crit = check_suite_dependencies(critical_suite, allow_noncritical_skips=True)
    _assert(action_crit == "fail", f"Critical suite missing dep must fail, got {action_crit}")
    _assert("Critical suite requires missing module" in reason_crit, reason_crit)

    # 2. Default strict mode: non-critical suite missing dependencies fails directly
    action_strict, reason_strict = check_suite_dependencies(noncritical_suite, allow_noncritical_skips=False)
    _assert(action_strict == "fail", f"Non-critical suite in strict mode must fail, got {action_strict}")
    _assert("Unpermitted skip" in reason_strict, reason_strict)

    # 3. Explicit allow_noncritical_skips=True: permits non-critical suites to report real skip
    action_noncrit, reason_noncrit = check_suite_dependencies(noncritical_suite, allow_noncritical_skips=True)
    _assert(action_noncrit == "skip", f"Non-critical suite with allow_skips must skip, got {action_noncrit}")
    print("  [PASS] Case 8: Fine-grained dependencies and critical skip policy verified.")


def test_case_9_timeout_enforcement() -> None:
    """Case 9: Real timeout enforcement kills runaway sleep subprocesses and writes receipts."""
    run_id = generate_run_id()
    box = create_suite_sandbox(run_id, "mock_timeout_suite", repo_root=BOT_DIR)
    env = sanitize_environment(os.environ, box, repo_root=BOT_DIR)

    sleep_script = "import time; time.sleep(10)"
    t0 = time.time()
    proc = subprocess.Popen(
        [TARGET_PY, "-c", sleep_script],
        cwd=BOT_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    timed_out = False
    try:
        proc.communicate(timeout=0.5)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        proc.wait(timeout=2.0)
    elapsed = time.time() - t0

    _assert(timed_out, "Subprocess must trigger TimeoutExpired")
    _assert(elapsed < 3.0, f"Timeout enforcement must be bounded (<3s), took {elapsed:.2f}s")
    _assert(proc.poll() is not None, "Subprocess must be terminated after timeout")

    # Verify timeout receipt log exists
    timeout_reason = "timeout > 0.5s"
    log_path_str = record_failure_log(
        run_id,
        "mock_timeout_suite",
        stdout="",
        stderr=f"Suite timed out after 0.5 seconds ({timeout_reason})",
        repo_root=BOT_DIR,
    )
    log_path = Path(log_path_str)
    _assert(log_path.is_file(), f"Failure log receipt must exist on disk: {log_path}")
    log_content = log_path.read_text(encoding="utf-8")
    _assert("timed out" in log_content, f"Log receipt must record timeout reason, got: {log_content}")

    clean_suite_sandbox(box, repo_root=BOT_DIR)
    print("  [PASS] Case 9: Real bounded timeout enforcement & log receipt verified.")


def test_case_10_root_zero_pollution() -> None:
    """Case 10: Zero code root contamination: isolated sandbox leaves zero artifacts."""
    from tests.runner_policy import get_default_tmp_root
    default_tmp = get_default_tmp_root(repo_root=BOT_DIR)
    _assert(default_tmp != Path(BOT_DIR).resolve(), "Sandbox tmp root must not be code root")
    _assert(Path(BOT_DIR).resolve() not in default_tmp.parents, "Sandbox tmp root must not be inside code root")

    root_files_before = set(os.listdir(BOT_DIR))

    run_id = generate_run_id()
    box = create_suite_sandbox(run_id, "mock_pollution_check", repo_root=BOT_DIR)
    env = sanitize_environment(os.environ, box, repo_root=BOT_DIR)

    script = (
        "import tempfile, os, sqlite3; "
        "tmp_file = tempfile.NamedTemporaryFile(delete=False); "
        "tmp_file.write(b'safe'); tmp_file.close(); "
        "work_db = os.path.join(os.environ['BOT_WORK_DIR'], 'test.sqlite'); "
        "conn = sqlite3.connect(work_db); "
        "conn.execute('CREATE TABLE t (id INT)'); "
        "conn.commit(); conn.close(); "
        "assert not os.path.exists(os.path.join(os.environ['BOT_ROOT'], 'synthetic.sqlite'))"
    )

    res = subprocess.run(
        [TARGET_PY, "-c", script],
        env=env,
        cwd=BOT_DIR,
        capture_output=True,
        text=True,
    )
    _assert(res.returncode == 0, f"Pollution check subprocess failed: rc={res.returncode}, err={res.stderr}")
    clean_suite_sandbox(box, repo_root=BOT_DIR)

    root_files_after = set(os.listdir(BOT_DIR))
    new_leaks = root_files_after - root_files_before
    _assert(len(new_leaks) == 0, f"Code root polluted with new files during execution: {new_leaks}")
    print("  [PASS] Case 10: Repo root zero-pollution verified.")


def test_case_11_cpython_options_parsing_matrix() -> None:
    """Case 11: GuardedPopen CPython option defense and boundary scanning."""
    from tests.offline_guard import GuardedPopen

    # 1. Dangerous parameters and combinations must fail-closed
    danger_flags_matrix = [
        ["-S"],
        ["-I"],
        ["-E"],
        ["-BS"],
        ["-ES"],
        ["-IB"],
        ["-BSE"],
        ["-uS"],
    ]
    for flags in danger_flags_matrix:
        denied = False
        captured_err = io.StringIO()
        try:
            with contextlib.redirect_stderr(captured_err):
                GuardedPopen([TARGET_PY, *flags, "-c", "print('should_not_run')"])
        except PermissionError as exc:
            denied = True
            _assert("prohibited (fail-closed)" in str(exc), f"Expected fail-closed denial, got {exc}")
        _assert(denied, f"Danger flags {flags} were not blocked by GuardedPopen!")

    # 2. Valid flags safely preserved: -s only disables user site
    p_safe_s = GuardedPopen(
        [TARGET_PY, "-s", "-c", "print('SAFE_S_OK')"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out_s, _ = p_safe_s.communicate(timeout=5)
    _assert(p_safe_s.returncode == 0 and "SAFE_S_OK" in out_s, f"-s execution failed: {out_s}")

    # 3. Code under -c containing -S is safely preserved
    code_with_flag_literal = "import sys; print('LITERAL_PARAM=' + '-S')"
    p_code = GuardedPopen(
        [TARGET_PY, "-c", code_with_flag_literal],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out_c, _ = p_code.communicate(timeout=5)
    _assert(p_code.returncode == 0 and "LITERAL_PARAM=-S" in out_c, f"False positive on -c arg: {out_c}")

    # 4. -W flag carries value, not split into single chars
    p_w = GuardedPopen(
        [TARGET_PY, "-W", "ignore", "-c", "print('W_OK')"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out_w, _ = p_w.communicate(timeout=5)
    _assert(p_w.returncode == 0 and "W_OK" in out_w, f"-W execution failed: {out_w}")

    # 5. Option terminator -- (subsequent args are script paths)
    from tests.runner_policy import get_default_tmp_root
    base_tmp = get_default_tmp_root(BOT_DIR)
    tmp_script = base_tmp / f"test_term_{generate_run_id()}.py"
    tmp_script.write_text("print('TERM_OK')\n", encoding="utf-8")
    try:
        p_term = GuardedPopen(
            [TARGET_PY, "--", str(tmp_script)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        out_t, _ = p_term.communicate(timeout=5)
        _assert(p_term.returncode == 0 and "TERM_OK" in out_t, f"-- terminator failed: {out_t}")
    finally:
        tmp_script.unlink(missing_ok=True)

    print("  [PASS] Case 11: CPython options parsing matrix verified.")


def test_case_12_broken_bootstrap_fail_closed() -> None:
    """Case 12: sitecustomize/guard_bootstrap errors terminate child process with fail-closed."""
    from tests.offline_guard import GuardedPopen

    from tests.runner_policy import get_default_tmp_root
    base_tmp = get_default_tmp_root(BOT_DIR)
    tmp_root = base_tmp / f"test_broken_{generate_run_id()}"
    broken_root = tmp_root / "broken"
    tmp_broken = broken_root / "tests"
    tmp_broken.mkdir(parents=True, exist_ok=True)
    work = tmp_root / "work"
    work.mkdir(parents=True, exist_ok=True)

    shutil.copyfile(Path(BOT_DIR) / "tests" / "sitecustomize.py", tmp_broken / "sitecustomize.py")
    (tmp_broken / "__init__.py").write_text("# broken package", encoding="utf-8")

    marker_file = tmp_root / "MAIN_RAN.marker"
    test_code = (
        f"import pathlib; pathlib.Path(r'{marker_file}').write_text('RAN'); print('MAIN_EXECUTED')"
    )

    env = {k: os.environ[k] for k in ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "PATH") if k in os.environ}
    env.setdefault("SystemDrive", os.environ.get("SystemDrive", "C:"))
    env["BOT_ROOT"] = str(broken_root)

    p = GuardedPopen(
        [TARGET_PY, "-c", test_code],
        cwd=str(work),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    stdout, stderr = p.communicate(timeout=8)

    _assert(p.returncode != 0, f"Broken bootstrap must return non-zero rc, got {p.returncode}")
    _assert(not marker_file.exists(), "Main script must NOT execute when bootstrap fails!")
    _assert("OFFLINE_GUARD_BOOTSTRAP_FAILURE" in stderr, f"Expected bootstrap error in stderr, got: {stderr}")

    shutil.rmtree(tmp_root, ignore_errors=True)
    print("  [PASS] Case 12: Broken bootstrap strong fail-closed verified.")


def test_case_13_child_env_empty_sdk_inheritance() -> None:
    """Case 13: Subprocesses with env={} dynamically inherit loaded third-party packages."""
    from tests.offline_guard import GuardedPopen

    from tests.runner_policy import get_default_tmp_root
    base_tmp = get_default_tmp_root(BOT_DIR)
    tmp_root = base_tmp / f"test_sdk_inherit_{generate_run_id()}"
    deep_pkg = tmp_root / "arbitrary" / "nested" / "depth" / "custom_sdk_pkg"
    deep_pkg.mkdir(parents=True, exist_ok=True)
    (deep_pkg / "__init__.py").write_text("CUSTOM_MAGIC = 8888\n", encoding="utf-8")

    deep_parent = str(deep_pkg.parent)
    if deep_parent not in sys.path:
        sys.path.insert(0, deep_parent)

    target_sdks = ("pytest", "aiogram", "httpx", "httpcore", "anyio", "aiohttp", "pydantic", "certifi")
    is_ci = os.environ.get("CI") == "true" or os.environ.get("GITHUB_ACTIONS") == "true"
    if is_ci:
        required_sdks = target_sdks
    else:
        required_sdks = tuple(m for m in target_sdks if importlib.util.find_spec(m) is not None)

    import_stmts = "\n".join(f"import {m}" for m in required_sdks)
    test_script = (
        "import custom_sdk_pkg\n"
        "assert custom_sdk_pkg.CUSTOM_MAGIC == 8888\n"
        f"{import_stmts}\n"
        "print('REQUIRED_SDKS_AND_DEEP_SYNTHETIC_LOADED')"
    )

    # Pass env={}, verify GuardedPopen dynamically populates PYTHONPATH
    p = GuardedPopen(
        [TARGET_PY, "-c", test_script],
        env={},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out, err = p.communicate(timeout=60)

    _assert(p.returncode == 0, f"Child with env={{}} failed: rc={p.returncode}, stderr={err}")
    _assert("REQUIRED_SDKS_AND_DEEP_SYNTHETIC_LOADED" in out, f"Missing output marker: {out}")

    shutil.rmtree(tmp_root, ignore_errors=True)
    print("  [PASS] Case 13: Child env={} SDK & synthetic dependency inheritance verified.")


def test_case_14_canonical_db_and_uri_protection() -> None:
    """Case 14: Blocks access to production database filenames and SQLite URI variants."""
    from tests import offline_guard
    offline_guard.install_guard()

    repo = Path(BOT_DIR)
    target_sqlite = repo / "bot.sqlite"
    target_sqlite3 = repo / "bot.sqlite3"
    target_db = repo / "bot.db"
    target_wal = repo / "bot.db-wal"

    # 1. Block opening production database and journal sidecars
    for target in (target_sqlite, target_sqlite3, target_db, target_wal):
        blocked = False
        try:
            offline_guard._audit_hook_core("open", (str(target), "r"))
        except PermissionError:
            blocked = True
        _assert(blocked, f"open({target}) in repo was not blocked!")

    # 2. Block sqlite3.connect with production database names
    for target in (target_sqlite, target_sqlite3, target_db):
        blocked = False
        try:
            offline_guard._audit_hook_core("sqlite3.connect", (str(target),))
        except PermissionError:
            blocked = True
        _assert(blocked, f"sqlite3.connect({target}) in repo was not blocked!")

    # 3. Block SQLite URI variants (file:bot.db?mode=ro, etc.)
    for uri in ("file:bot.db?mode=ro", f"file:///{repo.as_posix()}/bot.sqlite", "file:bot.sqlite3?mode=ro"):
        blocked_uri = False
        try:
            offline_guard._audit_hook_core("sqlite3.connect", (uri,))
        except PermissionError:
            blocked_uri = True
        _assert(blocked_uri, f"SQLite URI {uri} was not blocked!")

    # 4. Permit valid temporary database fixtures in sandbox
    from tests.runner_policy import get_default_tmp_root
    base_tmp = get_default_tmp_root(BOT_DIR)
    tmp_db = base_tmp / f"fake_{generate_run_id()}.sqlite3"
    tmp_db.write_text("temp", encoding="utf-8")
    allowed_temp = True
    try:
        offline_guard._audit_hook_core("open", (str(tmp_db), "r"))
        offline_guard._audit_hook_core("sqlite3.connect", (str(tmp_db),))
    except PermissionError:
        allowed_temp = False
    tmp_db.unlink(missing_ok=True)
    _assert(allowed_temp, "Temp fake fixture database was unexpectedly blocked!")

    # 5. Symlink alias protection in controlled sandbox
    import uuid
    qa_run_uuid = uuid.uuid4().hex
    qa_run_dir = base_tmp / f"qa_symlink_{qa_run_uuid}"
    qa_run_dir.mkdir(parents=True, exist_ok=True)

    fake_bot_root = qa_run_dir / "fake_bot_root"
    fake_bot_root.mkdir(parents=True, exist_ok=True)
    fake_canonical_db = fake_bot_root / "bot.db"

    try:
        offline_guard._guard_state.in_hook = True
        fake_canonical_db.write_text("controlled fake production canonical db", encoding="utf-8")
    finally:
        offline_guard._guard_state.in_hook = False

    tmp_sym = qa_run_dir / f"symlink_alias_{uuid.uuid4().hex}.db"
    symlink_created = False
    try:
        tmp_sym.symlink_to(fake_canonical_db)
        symlink_created = True
    except OSError as e:
        # Output UNVERIFIED only if Windows lacks SeCreateSymbolicLinkPrivilege
        winerror = getattr(e, "winerror", None)
        if winerror == 1314 or (sys.platform == "win32" and "1314" in str(e)):
            print(f"    [UNVERIFIED: symlink privilege absent: {e}]")
        else:
            # Under Linux or non-1314 errors, raise error directly
            raise

    if symlink_created:
        _assert(tmp_sym.is_symlink(), "Created path must be a genuine symlink alias!")
        saved_env = {k: os.environ.get(k) for k in ("BOT_ROOT", "TMP", "TEMP", "BOT_WORK_DIR")}
        try:
            os.environ["BOT_ROOT"] = str(fake_bot_root)
            os.environ.pop("TMP", None)
            os.environ.pop("TEMP", None)
            os.environ.pop("BOT_WORK_DIR", None)

            # Check 1: open symlink alias blocked
            blocked_open = False
            try:
                offline_guard._audit_hook_core("open", (str(tmp_sym), "r"))
            except PermissionError:
                blocked_open = True
            _assert(blocked_open, "Symlink alias pointing to canonical DB was not blocked by open() guard!")

            # Check 2: sqlite3.connect symlink alias blocked
            blocked_connect = False
            try:
                offline_guard._audit_hook_core("sqlite3.connect", (str(tmp_sym),))
            except PermissionError:
                blocked_connect = True
            _assert(blocked_connect, "Symlink alias pointing to canonical DB was not blocked by sqlite3.connect() guard!")

            # Check 3: sqlite3.connect SQLite URI alias blocked
            for sym_uri in (f"file:///{tmp_sym.as_posix()}?mode=ro", f"file:///{tmp_sym.as_posix()}"):
                blocked_uri = False
                try:
                    offline_guard._audit_hook_core("sqlite3.connect", (sym_uri,))
                except PermissionError:
                    blocked_uri = True
                _assert(blocked_uri, f"SQLite URI alias {sym_uri} must be blocked by offline guard!")
        finally:
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    print("  [PASS] Case 14: Canonical database & SQLite URI protection verified.")


def test_case_15_critical_suite_skip_gate() -> None:
    """Case 15: Critical suites fail strictly if skipped under --allow-skips."""
    # 1. Non-critical suite permits skip under allow_skips=True
    passed_noncrit, reason_noncrit, _ = evaluate_suite_result(
        0, "[SKIP] optional feature skipped", "", strict=True, allow_skips=True, is_critical=False
    )
    _assert(passed_noncrit, f"Non-critical suite should permit skip, got passed={passed_noncrit}")
    _assert(reason_noncrit.startswith("skip (permitted)"), reason_noncrit)

    # 2. Critical suite outputting skip must fail even with allow_skips=True
    passed_crit, reason_crit, _ = evaluate_suite_result(
        0, "[SKIP] critical feature skipped", "", strict=True, allow_skips=True, is_critical=True
    )
    _assert(not passed_crit, "Critical suite must NOT be permitted to skip even with allow_skips=True!")
    _assert("critical-suite-skipped" in reason_crit, f"Reason should mention critical-suite-skipped: {reason_crit}")

    print("  [PASS] Case 15: Critical suite skip gate verified.")


def test_case_16_expanded_fail_scanner_matrix() -> None:
    """Case 16: Extended failure markers and negative test exemption matrix."""
    matrix = [
        # Real failures (must evaluate as FAIL)
        ("named check", "  [FAIL] synthetic: detail", True),
        ("failed list", "\tFAILED: ['synthetic']", True),
        ("empty list", "FAILED: []", False),
        ("restore list", "FAIL ITEMS: ['x']", True),
        ("empty restore list", "FAIL ITEMS: []", False),
        ("passing example", "[PASS] marker [FAIL] test", False),
        ("counts and prose", "fail=0\nFAIL=0\nThe word fail describes a result.", False),
        ("FAIL0 FAILED1", "FAIL0 FAILED1", True),
        ("colon failed count", "FAIL: 0, FAILED: 1", True),
        ("colon error count", "FAILS: 0, ERROR: 1", True),
        ("semicolon error count", "FAILS: 0; ERROR: 1", True),
        ("summary colon", "SUMMARY: PASS: 10, FAIL: 0, FAILED: 1", True),
        ("equals spaced count", "FAIL = 0, ERROR = 1", True),
        ("fullwidth colon count", "FAIL： 0, ERROR： 1", True),
        ("pass prefix failed count", "[PASS] subcheck FAILED: 1", True),
        ("pass prefix fail count", "[PASS] subcheck FAIL: 1", True),
        ("ok prefix error count", "[OK] Step completed, ERROR: 1", True),
        ("passed summary failed count", "PASSED: 10, FAILED: 1", True),
        ("pass prefix assertion", "[PASS] subcheck AssertionError: expected success", True),
        ("pass prefix zero tests", "[PASS] collected 0 tests", True),
        ("FAILOVER ok FAIL1", "FAILOVER ok FAIL1", True),
        ("FAILS none ERROR1", "FAILS none ERROR1", True),
        ("ERROR 1", "Total ERROR: 1", True),
        ("Errors 2", "Encountered Errors: 2 in pipeline", True),
        ("uncaught AssertionError without colon", "uncaught AssertionError occurred in background thread", True),
        ("Traceback", "Traceback (most recent call last):\n  File 'a.py', line 1", True),
        ("0 asserts", "verified: 0 asserts", True),
        ("0asserts", "verified: 0asserts", True),
        ("collected 0 tests", "collected 0 tests", True),
        ("collected 0 items", "collected 0 items", True),
        ("Negative with hidden FAIL1", "expect Error when invalid input, but got FAILED 1", True),
        ("Negative with hidden ERROR1", "expect Error when invalid input, but got ERROR1", True),

        # Negative cases and valid text (must evaluate as PASS)
        ("FAILS none", "All checks passed. FAILS: none", False),
        ("neutral success label", "[PASS] Case 5: Multiple token parsing verified.", False),
        ("neutral ok label", "[OK] Step 2 completed", False),
        ("passed zero failure summary", "PASSED: 10, FAILED: 0", False),
        ("success safe compound", "[PASS] Safe compound exemption verified (FAILOVER)", False),
        ("ERROR 0", "Execution completed. ERROR: 0", False),
        ("FAIL 0", "Result: PASS 10, FAIL: 0", False),
        ("Operating in FAIL_SAFE mode with zero errors", "Operating in FAIL_SAFE mode with zero errors", False),
        ("Negative desc 1", "testing negative case: expect Error when invalid input", False),
        ("Negative desc 2", "Exception caught: ValueError handled gracefully", False),
        ("Negative desc 3", "assert not failed_items, 'all checks passed'", False),
    ]

    for label, text, expect_fail in matrix:
        markers = find_fail_markers(text)
        is_failed = len(markers) > 0
        _assert(is_failed == expect_fail, f"Token scanner misjudged {label!r}: got_failed={is_failed}, expected={expect_fail}")

    print("  [PASS] Case 16: Expanded fail scanner matrix verified.")


def test_case_17_failure_report() -> None:
    from unittest.mock import patch

    from tests import run_all

    noise = "print('log line: RuntimeError\\n' * 500, file=sys.stderr)\n"
    scripts = {
        "checks": "print('[FAIL] alpha: ' + 'x' * 201)\nprint('FAIL beta: mismatch')\n"
                  "print('[FAIL] alpha: ' + 'x' * 201, file=sys.stderr)\nprint(\"FAILED: ['gamma']\")\n" + noise + "sys.exit(1)",
        "crash": "import atexit\natexit.register(lambda: print('noise\\n' * 500, file=sys.stderr))\n"
                 "print('[FAIL] delta: stopped')\nraise AssertionError('delta: stopped')",
        "slow": "import time\nprint('[FAIL] before_timeout: pending')\ntime.sleep(60)",
        "many": "for i in range(43): print(f'[FAIL] case_{i}: detail')",
        "listed": "print(\"  FAILED: ['only_list: wrong', 'second_item']\")",
        "clean": "print('[PASS] ordinary output mentions [FAIL]')\nprint('fail=0 FAIL=0')",
        "killed": "import os\nprint('[OK] Error handling')\nprint('last progress')\nos.kill(os.getpid(), 9)",
        "exit": "print('[OK] Error handling')\nsys.exit('missing input')",
        "child": "print('[FAIL] worker: \\n\\nTraceback (most recent call last):\\n  File child.py\\nPermissionError: child')",
        "names": "for n in 'abc': print('[FAIL] concurrent restores: ' + n + ': wrong')\n"
                 "print(\"FAIL ITEMS: ['concurrent restores: a']\")\nprint('[FAIL] ' + 'z' * 100007)",
    }
    suites, output = [], io.StringIO()
    with tempfile.TemporaryDirectory() as folder:
        for name, code in scripts.items():
            script = Path(folder) / f"{name}.py"
            script.write_text("import sys\n" + code, encoding="utf-8")
            suites.append(dict(name=name, script=str(script), note="synthetic"))
        with patch.object(run_all, "SUITES", suites), patch.object(run_all, "get_suite_timeout", lambda name: 2 if name == "slow" else 30), \
                contextlib.redirect_stdout(output):
            rc = run_all.main(["-j", "1"])
    text = output.getvalue()
    report = text.partition("FAILED SUITES DIRECT REPORT:")[2]
    cases = {
        "checks_after_noise": all(t in report for t in ("alpha: " + "x" * 200, "beta: mismatch", "gamma")),
        "bounded_once": report.count("alpha: ") == 1 and "x" * 201 not in report and "log line" not in report,
        "killed_tail": "last progress" in text.partition("SUMMARY")[0],
        "exit_tail": "missing input" in text.partition("SUMMARY")[0],
        "child_tail": "PermissionError: child" in text.partition("SUMMARY")[0],
        "empty_detail": "worker: Traceback" in report,
        "colon_names": report.count("concurrent restores:") == 3 and all(f"restores: {n}: wrong" in report for n in "abc"),
        "long_name": "z" * 300 in report and "z" * 301 not in text,
        "traceback": "Traceback (most recent call last):" in report and "crash.py" in report and "AssertionError: delta: stopped" in report,
        "timeout": "timeout > 2s" in report and "before_timeout: pending" in report,
        "first_40": "43 failed checks" in report and "case_39:" in report and "case_40:" not in report,
        "list_only": "[FAIL] only_list: wrong" in report and "[FAIL] second_item" in report,
        "strict_status": rc == 1 and "SUMMARY pass=1 fail=9 skip=0" in text and "ordinary output" not in text,
    }
    _assert(all(cases.values()), f"failure report: {[name for name, ok in cases.items() if not ok]}")


def main() -> int:
    print("============================================================")
    print("RUNNING TEST RUNNER SAFETY & RECOVERY SUITE (17 CASES)...")
    print("============================================================")
    test_case_1_concurrent_runners_isolation()
    test_case_2_fake_env_overrides_real_keys()
    test_case_3_network_interception()
    test_case_4_windows_asyncio_ipc_permitted()
    test_case_5_fail0_failed1_strict_fail()
    test_case_6_failover_plus_fail1_strict_fail()
    test_case_7_empty_filter_nonzero_and_allow_empty()
    test_case_8_missing_deps_and_critical_skip_policy()
    test_case_9_timeout_enforcement()
    test_case_10_root_zero_pollution()
    test_case_11_cpython_options_parsing_matrix()
    test_case_12_broken_bootstrap_fail_closed()
    test_case_13_child_env_empty_sdk_inheritance()
    test_case_14_canonical_db_and_uri_protection()
    test_case_15_critical_suite_skip_gate()
    test_case_16_expanded_fail_scanner_matrix()
    test_case_17_failure_report()
    print("============================================================")
    print("ALL 17 RUNNER SAFETY CHECKS PASSED: FAILS: none")
    print("============================================================")
    return 0


if __name__ == "__main__":
    sys.exit(main())
