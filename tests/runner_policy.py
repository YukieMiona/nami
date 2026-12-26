"""Test runner policy and evaluation engine.

Provides unified evaluation rules shared across pytest and run_all.py:
1. Strict failure evaluation: non-zero exit code or unexempted failure/error tokens/unhandled exceptions.
2. Fine-grained token inspection: compound words (FAILOVER, etc.) exempt only themselves.
3. Empty filter guard: non-zero exit when zero suites match filter unless --allow-empty is set.
4. Dependency checks: missing dependencies cause failure; skips permitted only for non-critical suites.
5. Isolated temporary sandboxes: 32-character hexadecimal UUID directory isolation.
6. Sanitized environments: strips real host credentials and network proxies, injecting mock tokens.
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from tests.offline_guard import collect_dependency_paths, inject_mock_credentials

try:
    from ops import sandbox_paths  # type: ignore
except ImportError:
    import sandbox_paths

# Compound keywords: exempt only themselves, without exempting concurrent FAIL/ERROR tokens
SAFE_COMPOUND_TOKENS = frozenset({
    "FAILOVER",
    "FAIL_SAFE",
    "FAILSAFE",
    "FAILED_ATTEMPT_HANDLED",
    "FAIL_RETRY",
})

# Zero-count indicator pattern
ZERO_TOKENS = frozenset({"0", "0.0", "none", "None", "NONE", "null", "false", "no", "zero"})

# Regex matching FAIL, FAILS, FAILED, FAILURES and trailing numbers or statuses
FAIL_TOKEN_PATTERN = re.compile(
    r"\b(FAIL(?:S|ED|URES)?)(?:([0-9]+)|(?:[ \t]*[:：=]?[ \t]*([^\s,;:，；]+)))?",
    re.IGNORECASE,
)

# Regex matching ERROR, ERRORS and trailing numbers or statuses
ERROR_TOKEN_PATTERN = re.compile(
    r"\b(ERROR(?:S)?)(?:([0-9]+)|(?:[ \t]*[:：=]?[ \t]*([^\s,;:，；]+)))?",
    re.IGNORECASE,
)

# Regex matching SKIP, SKIPS, SKIPPED tokens
SKIP_TOKEN_PATTERN = re.compile(
    r"\b(SKIP(?:S|PED)?)\b(?:[ \t]*[:：=]?[ \t]*([^\s,;:，；]+)|\s+(\d+))?",
    re.IGNORECASE,
)

# Regex matching 0 tests / 0 asserts false-green patterns
ZERO_TESTS_PATTERN = re.compile(
    r"\b(?:ran|run)\s*0\s*tests\b|"
    r"\b0\s*tests\s*(?:run|ran|collected|verified)\b|"
    r"\bcollected\s*0\s*(?:tests|items)\b|"
    r"\b0\s*asserts?\b|\basserts?:?\s*0\b",
    re.IGNORECASE,
)

# Regex matching unhandled exceptions and tracebacks
UNHANDLED_EXC_PATTERN = re.compile(
    r"(?:^|(?<=\n))(?:\s*(?:Exception (?:occurred|caught):\s*)?(?:[A-Za-z0-9_.]+\.)?(?:[A-Z][a-zA-Z0-9_]*(?:Error|Exception)):\s+\S|Traceback \(most recent call last\):)",
    re.MULTILINE,
)

# Default timeout and per-suite overrides
DEFAULT_TEST_TIMEOUT = 90
SUITE_TIMEOUT_OVERRIDES: dict[str, int] = {
    "test_q2_hooks_and_expiry": 180,
    "test_q2_hooks_and_expiry.py": 180,
    "test_b151_githooks_and_commit_template": 180,
    "test_b151_githooks_and_commit_template.py": 180,
    "test_b24_dup.py": 180,
    "test_b24_dup": 180,
}

# Controlled cleanup whitelists and system blacklists
ALLOWED_SANDBOX_NAMES = frozenset({
    "%SystemDrive%",
    "%systemdrive%",
    "000 temp",
    "01_probes",
    "runner_runs",
    "test_runner_runs",
    "temp",
    "tmp",
    ".test-tmp",
    "tg_bot_runner_runs",
    "pytest_cache",
    ".pytest_cache",
})

BLACK_ROOT_NAMES = frozenset({
    "windows",
    "program files",
    "program files (x86)",
    "users",
    "system volume information",
    "$recycle.bin",
    "bin",
    "sbin",
    "usr",
    "etc",
    "var",
    "lib",
    "boot",
    "root",
    "home",
})


def get_suite_timeout(name_or_script: str) -> int:
    """Compute suite timeout in seconds."""
    raw_env = os.environ.get("TEST_RUNNER_TIMEOUT")
    if raw_env:
        try:
            val = int(raw_env.strip())
            if val > 0:
                return val
        except ValueError:
            pass

    basename = os.path.basename(name_or_script)
    if basename in SUITE_TIMEOUT_OVERRIDES:
        return SUITE_TIMEOUT_OVERRIDES[basename]
    name_py = f"{basename}.py" if not basename.endswith(".py") else basename
    if name_py in SUITE_TIMEOUT_OVERRIDES:
        return SUITE_TIMEOUT_OVERRIDES[name_py]
    name_no_py = basename[:-3] if basename.endswith(".py") else basename
    if name_no_py in SUITE_TIMEOUT_OVERRIDES:
        return SUITE_TIMEOUT_OVERRIDES[name_no_py]

    return DEFAULT_TEST_TIMEOUT


def _is_preceding_zero(prefix: str) -> bool:
    """Check if prefix modifiers indicate zero count (e.g. 'zero errors', '0 errors')."""
    words = re.sub(r"[:：=]", " ", prefix).split()
    if not words:
        return False
    last = words[-1].lower().strip("()[]{},;.:：=")
    prev = words[-2].lower().strip("()[]{},;.:：=") if len(words) > 1 else ""
    return last in ("0", "zero", "no") and prev not in (
        "fail", "fails", "failed", "pass", "passed", "skip", "skipped", "error", "errors"
    )


def find_fail_markers(output: str) -> list[str]:
    """Return all lines in output indicating unexempted failures or errors."""
    hits: list[str] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if (
            line.startswith("[PASS]")
            or line.startswith("PASSED:")
            or line.startswith("[OK]")
        ) and not (
            re.search(r"(?<![\w])(?:FAIL(?:S|ED)?|ERRORS?)[ \t]*[:：=]?[ \t]*[1-9]\d*(?![\w])", line, re.I)
            or "AssertionError" in line
            or "Traceback (most recent call last):" in line
            or ZERO_TESTS_PATTERN.search(line)
        ):
            continue

        has_real_failure = False

        # The token scanner can mistake a closing bracket or a list for a count.
        if line.startswith("[FAIL]") or re.match(r"(?:FAILED|FAIL ITEMS): \[\s*[^\s\]]", line):
            hits.append(line)
            continue

        # 1. Scan for tracebacks and 0 tests / 0 asserts false greens
        if "Traceback (most recent call last):" in line or ZERO_TESTS_PATTERN.search(line):
            hits.append(line)
            continue

        # 2. Scan for AssertionError tokens
        for m in re.finditer(r"\bAssertionError\b", line):
            prefix = line[:m.start()].rstrip()
            if re.search(r"\b(?:expect|expecting|expected)\s*$", prefix, re.IGNORECASE):
                continue
            has_real_failure = True
            break

        # 3. Scan for FAIL tokens
        if not has_real_failure:
            for match in FAIL_TOKEN_PATTERN.finditer(line):
                start = match.start(1)
                full_word_m = re.match(r"[A-Za-z0-9_-]+", line[start:])
                full_word = full_word_m.group(0).upper().replace("-", "_") if full_word_m else ""

                if full_word in SAFE_COMPOUND_TOKENS:
                    continue
                if re.match(r"^(?:FAIL|FAILS|FAILED|FAILURES)_[a-zA-Z]", full_word, re.IGNORECASE):
                    continue

                prefix = line[:start].rstrip()
                if _is_preceding_zero(prefix):
                    continue

                val = match.group(2) or match.group(3)
                if val is not None:
                    clean_val = val.strip("()[]{},;.").lower()
                    if clean_val in ZERO_TOKENS:
                        continue
                    try:
                        if float(clean_val) == 0.0:
                            continue
                        if float(clean_val) > 0.0:
                            has_real_failure = True
                            break
                    except ValueError:
                        pass
                    if clean_val in ("yes", "true", "detected", "critical"):
                        has_real_failure = True
                        break
                    continue

                has_real_failure = True
                break

        # 4. Scan for ERROR tokens
        if not has_real_failure:
            for match in ERROR_TOKEN_PATTERN.finditer(line):
                start = match.start(1)
                full_word_m = re.match(r"[A-Za-z0-9_-]+", line[start:])
                full_word = full_word_m.group(0).upper().replace("-", "_") if full_word_m else ""

                if re.match(r"^(?:ERROR|ERRORS)_[a-zA-Z]", full_word, re.IGNORECASE):
                    continue

                prefix = line[:start].rstrip()
                # Exempt descriptive phrase without suppressing other failures on same line
                if re.search(r"\b(?:expect|expecting|expected)\s*$", prefix, re.IGNORECASE):
                    continue
                if _is_preceding_zero(prefix):
                    continue

                val = match.group(2) or match.group(3)
                if val is not None:
                    clean_val = val.strip("()[]{},;.").lower()
                    if clean_val in ZERO_TOKENS:
                        continue
                    try:
                        if float(clean_val) == 0.0:
                            continue
                        if float(clean_val) > 0.0:
                            has_real_failure = True
                            break
                    except ValueError:
                        pass
                    if clean_val in ("yes", "true", "detected", "critical"):
                        has_real_failure = True
                        break
                    continue

                if "handled" in line.lower() and "caught" in line.lower():
                    continue

                has_real_failure = True
                break

        if has_real_failure:
            hits.append(line)

    return hits


def find_skip_markers(output: str) -> list[str]:
    """Return lines declaring skipped tests, preserving legitimate zero-skip lines."""
    hits: list[str] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # 1. Capture lines with explicit leading SKIP marker
        if line.startswith(("[SKIP]", "SKIPPED:", "SKIPPED (", "SKIP:", "SKIP ")):
            suffix = re.sub(r"^(?:\[SKIP\]|SKIPPED[:(]?|SKIP[:\s])\s*", "", line).strip()
            first_token = suffix.split()[0].lower().strip("()[]{},;.:") if suffix else ""
            if first_token in ZERO_TOKENS:
                continue
            hits.append(line)
            continue

        # 2. Scan for inline SKIP/SKIPPED statistics while preserving 0 skipped
        for match in SKIP_TOKEN_PATTERN.finditer(line):
            start = match.start(1)
            prefix = line[:start].rstrip()
            if _is_preceding_zero(prefix):
                continue
            val = match.group(2) or match.group(3)
            if val is not None:
                clean_val = val.strip("()[]{},;.").lower()
                if clean_val in ZERO_TOKENS:
                    continue
                try:
                    if float(clean_val) == 0.0:
                        continue
                except ValueError:
                    pass
                if clean_val.isdigit() or clean_val in ("yes", "true"):
                    hits.append(line)
                    break
    return hits


def evaluate_suite_result(
    returncode: int,
    stdout: str,
    stderr: str,
    strict: bool = True,
    allow_skips: bool = False,
    is_critical: bool = False,
) -> tuple[bool, str, list[str]]:
    """Evaluate suite execution result returning (passed, reason_str, highlights)."""
    combined = (stdout or "") + ("\n" + stderr if stderr else "")

    if returncode != 0:
        err_lines = [
            line.strip()
            for line in combined.splitlines()
            if any(kw in line for kw in ("FAIL", "Error", "Exception", "Traceback", "assert"))
        ]
        highlights = err_lines[-10:] if err_lines else combined.splitlines()[-5:]
        return False, f"rc={returncode}", highlights

    if not strict:
        return True, "pass", []

    # 1. Check for 0 tests / 0 asserts false green
    if ZERO_TESTS_PATTERN.search(combined):
        return False, "zero-tests-or-asserts", ["0 tests or 0 asserts verified"]

    # 2. Check unexempted FAIL/ERROR tokens
    fail_markers = find_fail_markers(combined)
    if fail_markers:
        return False, f"printed-fail x{len(fail_markers)}", fail_markers[:10]

    # 3. Check unhandled exceptions and tracebacks
    if UNHANDLED_EXC_PATTERN.search(combined):
        err_lines = [
            line.strip()
            for line in combined.splitlines()
            if any(kw in line for kw in ("Traceback", "Error:", "Exception:"))
        ]
        return False, "unhandled-exception", err_lines[-10:] if err_lines else ["Traceback or unhandled exception detected"]

    # 4. Check skip gate (critical suites are non-skippable)
    skip_markers = find_skip_markers(combined)
    if skip_markers:
        if is_critical or not allow_skips:
            reason_prefix = "critical-suite-skipped" if is_critical else "unpermitted-skip"
            return False, f"{reason_prefix} x{len(skip_markers)}", skip_markers[:5]
        else:
            return True, f"skip (permitted) x{len(skip_markers)}", skip_markers[:5]

    return True, "pass", []


def check_suite_dependencies(
    suite: dict[str, Any],
    allow_noncritical_skips: bool = False,
) -> tuple[str, str]:
    """Fine-grained dependency checks and critical suite non-skippable policy."""
    required_mods = tuple(suite.get("required_modules") or ())
    if suite.get("needs_aiogram") and "aiogram" not in required_mods:
        required_mods = (*required_mods, "aiogram")

    missing: list[str] = []
    for mod in required_mods:
        if importlib.util.find_spec(mod) is None:
            missing.append(mod)

    if not missing:
        return "run", ""

    missing_str = ", ".join(missing)
    is_critical = bool(suite.get("critical", False))

    if is_critical:
        return "fail", f"Critical suite requires missing module(s): {missing_str}"

    if allow_noncritical_skips:
        return "skip", f"Non-critical suite skipped (missing: {missing_str})"
    else:
        return "fail", f"Unpermitted skip: non-critical suite requires missing module(s): {missing_str} (use --allow-skips to allow)"


def generate_run_id() -> str:
    """Generate global 32-character hexadecimal run UUID for concurrent isolation."""
    return f"run-{uuid.uuid4().hex}"


def get_default_tmp_root(repo_root: Path | str | None = None) -> Path:
    """Resolve test runner temporary sandbox root directory."""
    for env_key in ("TEST_TMPDIR", "BOT_TEST_TMP_ROOT"):
        val = os.environ.get(env_key)
        if val:
            p = Path(val).resolve()
            if not p.exists() or not sandbox_paths.is_owned_sandbox(p, source_root=repo_root):
                raise sandbox_paths.SandboxError(
                    f"unregistered or unverified {env_key} override: {p} "
                    f"(must be an existing verified owned sandbox root or descendant)"
                )
            return p

    return sandbox_paths.get_default_sandbox_base(repo_root)


def create_suite_sandbox(
    run_id: str,
    suite_name: str,
    repo_root: Path | str | None = None,
    base_tmp_root: Path | str | None = None,
) -> dict[str, str]:
    """Create exclusive temporary workspace sandbox for suite."""
    base_dir = Path(base_tmp_root).resolve() if base_tmp_root else get_default_tmp_root(repo_root)
    suite_root = sandbox_paths.create_test_sandbox(
        name=suite_name,
        base_dir=base_dir,
        source_root=repo_root,
        run_id=run_id,
    )
    tmp_dir = suite_root / "tmp"
    work_dir = suite_root / "work"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    return {
        "root": str(suite_root.resolve()),
        "tmp": str(tmp_dir.resolve()),
        "work": str(work_dir.resolve()),
        "run_id": str(run_id),
        "suite_name": str(suite_name),
        "suite_uuid": suite_root.name,
    }


def safe_clean_dir(target_dir: str | Path, repo_root: Path | str | None = None) -> bool:
    """Controlled directory cleanup adhering to safe_clean boundary invariants."""
    clean_str = str(target_dir).strip()
    if not clean_str or clean_str in (".", "..", "/", "\\"):
        raise PermissionError(f"[SafeClean Guard] Rejected degraded path: {clean_str!r}")

    p = Path(clean_str).resolve()
    parts = [part.lower() for part in p.parts]

    if len(parts) < 4:
        raise PermissionError(f"[SafeClean Guard] Path depth too shallow ({len(parts)} < 4): {p}")

    if len(parts) <= 3 and any(b in parts for b in BLACK_ROOT_NAMES):
        raise PermissionError(f"[SafeClean Guard] Hit system blacklist directory: {p}")

    if repo_root:
        rr = Path(repo_root).resolve()
        if p == rr or p in rr.parents:
            raise PermissionError(f"[SafeClean Guard] Target path is repo root or ancestor: {p}")
        if rr in p.parents and not any(sb in parts for sb in ALLOWED_SANDBOX_NAMES):
            raise PermissionError(f"[SafeClean Guard] Target path is outside sandbox root: {p}")

    matched_sandbox = any(sb.lower() in parts for sb in ALLOWED_SANDBOX_NAMES)
    if not matched_sandbox:
        raise PermissionError(f"[SafeClean Guard] Target ancestor chain does not match sandbox whitelist: {p}")

    if not p.exists():
        return True

    try:
        if p.is_file() or p.is_symlink():
            p.unlink()
        elif p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        return True
    except Exception as exc:
        sys.stderr.write(f"[SafeClean Warning] Cleanup failed: {exc}\n")
        return False


def quarantine_systemdrive(repo_root: Path | str | None = None) -> Path | None:
    """Quarantine spurious %SystemDrive% directory if present in workspace root."""
    if os.name != "nt":
        return None
    root = Path(repo_root or os.getcwd()).resolve()
    sd = root / "%SystemDrive%"
    if not sd.exists():
        return None

    # Locate 000 temp/trashbin or fallback to temporary directory
    containers = [p for p in (root, *root.parents) if p.name == "000 temp"]
    if containers:
        trashbin = (containers[0] / "trashbin").resolve()
    elif root.parent.name == "05 output":
        trashbin = (root.parent.parent / "000 temp" / "trashbin").resolve()
    else:
        trashbin = (Path(tempfile.gettempdir()) / "dsh_quarantine_trashbin").resolve()
    trashbin.mkdir(parents=True, exist_ok=True)

    dest_name = f"%SystemDrive%_retired_{uuid.uuid4().hex[:8]}_{int(time.time() * 1000)}"
    dest = trashbin / dest_name
    try:
        os.rename(sd, dest)
        return dest
    except Exception:
        with contextlib.suppress(Exception):
            shutil.move(str(sd), str(dest))
            return dest
    return None


def clean_suite_sandbox(sandbox: dict[str, str], repo_root: Path | str | None = None) -> None:
    """Clean temporary sandbox directory for suite."""
    root_path = sandbox.get("root")
    if root_path:
        safe_clean_dir(root_path, repo_root=repo_root)


def record_failure_log(
    run_id: str,
    suite_name: str,
    stdout: str,
    stderr: str,
    repo_root: Path | str | None = None,
    base_tmp_root: Path | str | None = None,
) -> str:
    """Record failure log artifact for failing suite."""
    tmp_root = Path(base_tmp_root).resolve() if base_tmp_root else get_default_tmp_root(repo_root)
    failure_dir = tmp_root / run_id / "failures"
    failure_dir.mkdir(parents=True, exist_ok=True)

    log_path = failure_dir / f"{suite_name}.log"
    combined = (stdout or "") + ("\n=== STDERR ===\n" + stderr if stderr else "")
    with contextlib.suppress(Exception):
        log_path.write_text(combined, encoding="utf-8", errors="replace")
    return str(log_path)


def sanitize_environment(
    base_env: dict[str, str] | None,
    sandbox: dict[str, str],
    repo_root: Path | str | None = None,
    extra_pythonpath: list[str] | None = None,
) -> dict[str, str]:
    """Build sanitized environment dict with exclusive sandbox bindings."""
    env = dict(base_env or os.environ)

    # 1. Strip real host credentials and network proxy variables
    for k in list(env.keys()):
        uk = k.upper()
        if uk in {
            "LLM_FALLBACK_API_KEY",
            "STT_BASE_URL",
            "STT_API_KEY",
            "STT_FALLBACK_BASE_URL",
            "STT_FALLBACK_API_KEY",
            "STT_FALLBACK_MODEL",
            "TTS_BASE_URL",
            "TTS_API_KEY",
            "SOCKS_PROXY",
            "OWNER_IDS",
            "TG_BOT_TOKEN",
            "BOT_TOKEN",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_TOKEN",
            "LLM_API_KEY",
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "GEMINI_API_KEY",
            "DEEPSEEK_API_KEY",
            "DATABASE_URL",
            "PRIVATE_KEY",
        } or any(pat in uk for pat in (
            "TOKEN", "SECRET", "PASSWORD", "PASSWD", "PROXY", "AUTH",
            "CREDENTIAL", "KEY", "FALLBACK", "OWNER_ID", "ADMIN_ID"
        )):
            env.pop(k, None)

    # 2. Inject synthetic mock credentials
    inject_mock_credentials(env)

    # 3. Test acceleration flags
    env["REPLY_DELAY_ENABLED"] = "false"
    env["REPLY_DELAY_MIN"] = "0"
    env["REPLY_DELAY_MAX"] = "0"
    env["SEGMENT_DELAY_MIN"] = "0"
    env["SEGMENT_DELAY_MAX"] = "0"
    # No BOT_LOCALE here: each suite that reads a catalog sets the locale that it
    # needs, so a direct run of the suite gets the same locale.

    # 4. Exclusive sandbox temporary directory redirects
    tmp_dir = sandbox["tmp"]
    work_dir = sandbox["work"]
    env["TMP"] = tmp_dir
    env["TEMP"] = tmp_dir
    env["TMPDIR"] = tmp_dir
    env["TEST_TMPDIR"] = tmp_dir
    env["BOT_WORK_DIR"] = work_dir

    if repo_root:
        rr = str(Path(repo_root).resolve())
        env["BOT_ROOT"] = rr
        env["BOT_APP"] = rr
        env["TG_BOT_ROOT"] = rr

    # 5. Assemble PYTHONPATH with offline dependency paths
    existing_pp = env.get("PYTHONPATH", "")
    all_extra = []
    if extra_pythonpath:
        all_extra.extend(extra_pythonpath)
    if existing_pp:
        all_extra.extend([p for p in existing_pp.split(os.pathsep) if p])

    py_paths = collect_dependency_paths(repo_root=repo_root, extra_paths=all_extra)

    env["PYTHONPATH"] = os.pathsep.join(py_paths)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    if os.name == "nt":
        sys_drive = os.environ.get("SYSTEMDRIVE") or "C:"
        sys_root = os.environ.get("SYSTEMROOT") or r"C:\Windows"
        user_prof = os.environ.get("USERPROFILE") or os.environ.get("HOME")
        if not user_prof:
            for cand in [Path(sys.executable).resolve(), Path(repo_root or os.getcwd()).resolve()]:
                parts = cand.parts
                for i, part in enumerate(parts):
                    if part.lower() == "users" and i + 1 < len(parts):
                        user_prof = str(Path(*parts[: i + 2]))
                        break
                if user_prof:
                    break
            if not user_prof:
                user_prof = str(Path(sandbox["tmp"]) / "user")

        env["SYSTEMDRIVE"] = sys_drive
        env["SYSTEMROOT"] = sys_root
        env["SystemDrive"] = sys_drive
        env["SystemRoot"] = sys_root
        env["WINDIR"] = sys_root
        env["USERPROFILE"] = user_prof
        env["LOCALAPPDATA"] = os.environ.get("LOCALAPPDATA") or rf"{user_prof}\AppData\Local"
        env["LocalAppData"] = env["LOCALAPPDATA"]
        env["APPDATA"] = os.environ.get("APPDATA") or rf"{user_prof}\AppData\Roaming"
        env["AppData"] = env["APPDATA"]
        env["PROGRAMDATA"] = os.environ.get("PROGRAMDATA") or rf"{sys_drive}\ProgramData"
        env["ProgramData"] = env["PROGRAMDATA"]
        env["ALLUSERSPROFILE"] = env["PROGRAMDATA"]
        env["PUBLIC"] = os.environ.get("PUBLIC") or rf"{sys_drive}\Users\Public"
        env["HOMEDRIVE"] = sys_drive
        env["HOMEPATH"] = user_prof[len(sys_drive):] if user_prof.startswith(sys_drive) else user_prof
    return env
