#!/usr/bin/env python3
"""Open-source release readiness and credential sanitization audit guard.

Capabilities:
1. Default mode: scans repository directory tree to block database files (.db/.sqlite/.sqlite3/.snapshot),
   private key archives (.pem/.key/.7z), and real .env files;
2. Staged mode (--staged): scans staged git index blobs without walking the working tree;
3. Scans source text to detect API key leaks (sk-...) or Telegram Bot Token patterns;
4. Outputs structured compliance reports without disclosing credential values.

Usage:
    python ops/verify_open_source_clean.py           # Full repository scan
    python ops/verify_open_source_clean.py --staged  # Staged index scan only
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Any

FORBIDDEN_EXTENSIONS = frozenset({
    ".db",
    ".sqlite",
    ".sqlite3",
    ".snapshot",
    ".pem",
    ".key",
    ".7z",
})

SKIP_DIRS = frozenset({
    ".git",
    "__pycache__",
    ".ruff_cache",
    ".pytest_cache",
    ".test-tmp",
    "data",
    "%SystemDrive%",
})

# Pass salted HMAC keys and digest blacklists via CI environment to avoid exposing keys in public repo
_HMAC_SALT_ENV = os.environ.get("OPEN_SOURCE_HMAC_SALT", "").strip()
_HMAC_SALT: bytes | None = _HMAC_SALT_ENV.encode("utf-8") if _HMAC_SALT_ENV else None

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _load_active_denylist_hmacs(raw_hashes: str | None = None) -> frozenset[str]:
    """Parse and validate blacklist hash set, requiring 64-character hex SHA-256 strings.

    Raises ValueError for invalid formats to ensure admission checks execute reliably.
    """
    if raw_hashes is None:
        raw_hashes = os.environ.get("OPEN_SOURCE_DENYLIST_HASHES", "")
    raw = raw_hashes.strip()
    if not raw:
        return frozenset()

    entries: list[str] = []
    invalid_details: list[str] = []
    for idx, item in enumerate(raw.split(","), start=1):
        cleaned = item.strip().lower()
        if not cleaned:
            continue
        if not _SHA256_HEX_RE.fullmatch(cleaned):
            char_count = len(cleaned)
            has_non_hex = any(c not in "0123456789abcdef" for c in cleaned)
            reason = f"non_hex_len_{char_count}" if has_non_hex else f"invalid_len_{char_count}"
            invalid_details.append(f"item_{idx}({reason})")
        else:
            entries.append(cleaned)

    if invalid_details:
        raise ValueError(
            f"Found {len(invalid_details)} invalid digest entries in OPEN_SOURCE_DENYLIST_HASHES: "
            f"[{', '.join(invalid_details)}]. "
            "All denylist digests must be 64-character lowercase hexadecimal SHA-256 strings."
        )
    return frozenset(entries)


def _safe_init_denylist_hmacs() -> frozenset[str]:
    """Safely initialize default blacklist digest set, preventing import-time exceptions."""
    try:
        return _load_active_denylist_hmacs()
    except ValueError:
        return frozenset()


_ACTIVE_DENYLIST_HMACS: frozenset[str] = _safe_init_denylist_hmacs()


def _resolve_scan_context(
    denylist_hmacs: frozenset[str] | None = None,
    hmac_salt: bytes | None = None,
) -> tuple[frozenset[str], bytes | None]:
    """Parse scan blacklist and salt key, prioritizing explicit parameters with environment fallbacks."""
    active_salt = hmac_salt
    if active_salt is None:
        salt_env = os.environ.get("OPEN_SOURCE_HMAC_SALT", "").strip()
        active_salt = salt_env.encode("utf-8") if salt_env else _HMAC_SALT

    active_denylist = denylist_hmacs
    if active_denylist is None:
        raw_env = os.environ.get("OPEN_SOURCE_DENYLIST_HASHES")
        if raw_env is not None and raw_env.strip():
            try:
                active_denylist = _load_active_denylist_hmacs(raw_env)
            except ValueError:
                active_denylist = _ACTIVE_DENYLIST_HMACS
        else:
            active_denylist = _ACTIVE_DENYLIST_HMACS

    return active_denylist, active_salt


# Match live OpenAI/DeepSeek 32+ char alphanumeric keys (excluding mock placeholders like sk-mock-key)
_REAL_API_KEY_RE = re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{32,}\b")
# Match live Telegram Bot Tokens (9-10 digits + 35 base64url characters)
_REAL_TG_TOKEN_RE = re.compile(r"\b\d{9,10}:[A-Za-z0-9_-]{35}\b")
# Other common key forms. A PGP or SSH signature block is not a private key. A header that a quote closes at once is
# a mention: a key has a line break or `\n` after it.
_KEY_FORMS = (
    ("leaked_private_key", re.compile(r"""-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----(?!["'`])""")),
    ("leaked_github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})")),
    ("leaked_aws_key_id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("leaked_google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("leaked_slack_token", re.compile(r"\bxox[abeoprs]-[A-Za-z0-9-]{10,}")),
    ("leaked_tailscale_key", re.compile(r"\btskey-[A-Za-z0-9]+-[A-Za-z0-9_-]{10,}")),
)
_IPV4_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")


def _extract_scannable_text(raw_bytes: bytes, lower_name: str) -> str:
    """Extract printable text content suitable for credential scanning.

    Extracts printable ASCII sequences from media files to detect embedded tokens;
    replaces null bytes and decodes standard text files with UTF-8 replacement.
    """
    media_exts = (".png", ".jpg", ".jpeg", ".zip", ".gz", ".tar.gz", ".ico", ".webp")
    if any(lower_name.endswith(ext) for ext in media_exts):
        # Extract printable ASCII sequences (len >= 8) from media metadata containers
        printable_tokens = re.findall(rb"[\x20-\x7e]{8,}", raw_bytes)
        return "\n".join(t.decode("ascii", errors="replace") for t in printable_tokens)
    return raw_bytes.replace(b"\x00", b" ").decode("utf-8", errors="replace")


def _is_git_tracked(rel: str, root: Path) -> bool:
    """Check whether a relative file path is tracked by Git."""
    try:
        chk = subprocess.run(
            ["git", "ls-files", "--error-unmatch", rel],
            cwd=root,
            capture_output=True,
            check=False,
        )
        return chk.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def scan_text_content(
    content: str,
    rel_path: str,
    denylist_hmacs: frozenset[str] | None = None,
    hmac_salt: bytes | None = None,
) -> list[str]:
    """Scan text content for credential leaks; reports violation type, path, and line with masked secrets."""
    active_denylist, active_salt = _resolve_scan_context(denylist_hmacs, hmac_salt)
    violations: list[str] = []
    for line_no, line in enumerate(content.splitlines(), start=1):
        found_key = False
        for m in _REAL_API_KEY_RE.finditer(line):
            token = m.group(0)
            token_body = re.sub(r"^sk-(?:proj-|ant-)?", "", token)
            if set(token_body) != {"x"} and "mock" not in token.lower():
                violations.append(f"leaked_api_key:{rel_path}:{line_no}")
                found_key = True
                break
        if found_key:
            continue
        if _REAL_TG_TOKEN_RE.search(line):
            violations.append(f"leaked_tg_token:{rel_path}:{line_no}")
            continue
        key_kind = next((kind for kind, form in _KEY_FORMS if form.search(line)), None)
        if key_kind:
            violations.append(f"{key_kind}:{rel_path}:{line_no}")
            continue
        # If HMAC salt and blacklist digests are configured, verify fingerprints (UIDs, handles, names)
        if active_salt and active_denylist:
            # Candidate 1: Private chat IDs (-100...) and user numeric UIDs
            for num_m in re.finditer(r"(?:-100\d{9,12}|\b\d{8,10}\b)", line):
                cand_val = num_m.group(0)
                cand_mac = hmac.new(active_salt, cand_val.encode(), hashlib.sha256).hexdigest()
                if cand_mac in active_denylist:
                    kind = "leaked_private_chat_id" if cand_val.startswith("-100") else "leaked_private_uid"
                    violations.append(f"{kind}:{rel_path}:{line_no}")
                    break

            # IPv4 addresses
            for ip in _IPV4_RE.findall(line):
                if hmac.new(active_salt, ip.encode(), hashlib.sha256).hexdigest() in active_denylist:
                    violations.append(f"leaked_private_ip:{rel_path}:{line_no}")
                    break

            # Candidate 2: Full names, handles, and CJK text sequences
            cands: set[str] = set()
            for m in re.finditer(r"\b[A-Za-z0-9_-]{2,32}\b", line):
                cands.add(m.group(0))
            for m in re.finditer(r"\b[A-Z][a-z]+\s+[A-Z][a-z]+\b", line):
                phrase = m.group(0)
                cands.add(phrase)
                cands.update(phrase.split())

            # Extract 2-6 character sliding windows for continuous CJK sequences
            for cjk_run in re.findall(r"[\u4e00-\u9fa5]+", line):
                for length in (2, 3, 4, 5, 6):
                    for i in range(len(cjk_run) - length + 1):
                        cands.add(cjk_run[i : i + length])

            # Check candidates using both raw spelling and normalized NFKC lowercase form
            all_cands = set(cands)
            for cand in cands:
                norm = unicodedata.normalize("NFKC", cand).strip().lower()
                if norm:
                    all_cands.add(norm)

            for cand in all_cands:
                cand_mac = hmac.new(active_salt, cand.encode("utf-8"), hashlib.sha256).hexdigest()
                if cand_mac in active_denylist:
                    violations.append(f"leaked_real_name:{rel_path}:{line_no}")
                    break
    return violations


def audit_repository(
    repo_root: str | Path,
    denylist_hmacs: frozenset[str] | None = None,
    hmac_salt: bytes | None = None,
) -> dict[str, Any]:
    """Execute open-source release readiness scan on repository root (full tree mode)."""
    root = Path(repo_root).resolve()
    resolved_denylist, resolved_salt = _resolve_scan_context(denylist_hmacs, hmac_salt)
    violations: list[str] = []
    checked_files = 0

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if d not in SKIP_DIRS and not d.startswith(".test-tmp")
        ]
        for fname in filenames:
            fpath = Path(dirpath) / fname
            rel_path = fpath.relative_to(root)
            rel = rel_path.as_posix()

            # Check tracking status under .local: audit tracked files, skip untracked local files
            if ".local" in rel_path.parts and not _is_git_tracked(rel, root):
                continue

            # 1. Block real .env files
            if fname == ".env" or (fname.startswith(".env.") and fname != ".env.example"):
                violations.append(f"forbidden_env_file:{rel}")
                continue

            # 2. Block database snapshots and private key extensions
            lower_name = fname.lower()
            if any(lower_name.endswith(ext) or f"{ext}-" in lower_name for ext in FORBIDDEN_EXTENSIONS):
                # Skip empty untracked local placeholders, block tracked files
                try:
                    if fpath.stat().st_size == 0 and not _is_git_tracked(rel, root):
                        continue
                except OSError:
                    pass
                violations.append(f"forbidden_artifact:{rel}")
                continue

            # 3. Scan text files: check binary magic numbers, sanitize isolated null bytes
            try:
                raw_bytes = fpath.read_bytes()
            except OSError:
                continue
            # Extract printable strings across all files for credential and blacklist audit
            content = _extract_scannable_text(raw_bytes, lower_name)

            checked_files += 1
            violations.extend(
                scan_text_content(
                    content,
                    rel,
                    denylist_hmacs=resolved_denylist,
                    hmac_salt=resolved_salt,
                )
            )

    return {
        "ok": len(violations) == 0,
        "checked_files": checked_files,
        "violations": violations,
    }


def audit_staged(
    denylist_hmacs: frozenset[str] | None = None,
    hmac_salt: bytes | None = None,
) -> dict[str, Any]:
    """Execute open-source compliance scan on git staged index blobs.

    Reads staged filenames and object blobs via git diff --cached,
    skipping untracked and unstaged working tree assets.
    """
    try:
        top_out = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            stderr=subprocess.PIPE,
        ).decode("utf-8", errors="replace").strip()
        root = Path(top_out).resolve()
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        raise RuntimeError(f"Failed to determine git repository root: {e}") from e

    try:
        raw = subprocess.check_output(
            ["git", "diff", "--cached", "--name-only", "-z", "--diff-filter=ACMRT"],
            cwd=root,
            stderr=subprocess.PIPE,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        raise RuntimeError(f"git diff --cached failed: {e}") from e

    raw_str = raw.decode("utf-8", errors="surrogateescape")
    staged_paths = [p for p in raw_str.split("\0") if p]

    resolved_denylist, resolved_salt = _resolve_scan_context(denylist_hmacs, hmac_salt)
    violations: list[str] = []
    checked_files = 0

    for rel in staged_paths:
        fname = Path(rel).name
        lower_name = fname.lower()

        # 1. Block .env files
        if fname == ".env" or (fname.startswith(".env.") and fname != ".env.example"):
            violations.append(f"forbidden_env_file:{rel}")
            continue

        # 2. Block sensitive file extensions and database artifacts
        if any(lower_name.endswith(ext) or f"{ext}-" in lower_name for ext in FORBIDDEN_EXTENSIONS):
            violations.append(f"forbidden_artifact:{rel}")
            continue

        # 3. Scan staged text blobs for credentials and null bytes
        try:
            blob_bytes = subprocess.check_output(
                ["git", "show", f":{rel}"],
                cwd=root,
                stderr=subprocess.PIPE,
            )
        except (subprocess.CalledProcessError, FileNotFoundError):
            violations.append(f"blob_read_error:{rel}")
            continue

        # Extract printable strings across all files for credential and blacklist audit
        content = _extract_scannable_text(blob_bytes, lower_name)

        checked_files += 1
        violations.extend(
            scan_text_content(
                content,
                rel,
                denylist_hmacs=resolved_denylist,
                hmac_salt=resolved_salt,
            )
        )

    return {
        "ok": len(violations) == 0,
        "checked_files": checked_files,
        "violations": violations,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Open-Source Release Readiness Guard.")
    parser.add_argument("--staged", action="store_true", help="Audit only staged changes in git index.")
    parser.add_argument("--require-denylist", action="store_true", help="Fail closed if OPEN_SOURCE_HMAC_SALT or OPEN_SOURCE_DENYLIST_HASHES is missing.")
    args = parser.parse_args(argv)

    try:
        denylist_hmacs = _load_active_denylist_hmacs()
    except ValueError as exc:
        print(f"[ERROR] Invalid denylist configuration: {exc}", file=sys.stderr)
        return 1

    salt_env = os.environ.get("OPEN_SOURCE_HMAC_SALT", "").strip()
    active_salt = salt_env.encode("utf-8") if salt_env else _HMAC_SALT

    require_dl = args.require_denylist or os.environ.get("OPEN_SOURCE_REQUIRE_DENYLIST", "").strip() in ("1", "true", "yes")
    if require_dl and (not active_salt or not denylist_hmacs):
        print("[ERROR] Release check requires OPEN_SOURCE_HMAC_SALT and OPEN_SOURCE_DENYLIST_HASHES to be set.", file=sys.stderr)
        return 1

    repo_root = Path(__file__).resolve().parents[1]
    if args.staged:
        try:
            report = audit_staged(denylist_hmacs=denylist_hmacs, hmac_salt=active_salt)
        except (RuntimeError, subprocess.CalledProcessError, OSError) as exc:
            print(f"[ERROR] Staged audit failed: {exc}", file=sys.stderr)
            return 1
        mode_label = "Staged Git Index"
    else:
        report = audit_repository(repo_root, denylist_hmacs=denylist_hmacs, hmac_salt=active_salt)
        mode_label = "Full Repository Tree"

    print(f"Open-Source Readiness Audit ({mode_label}): checked={report['checked_files']} files")
    if not report["ok"]:
        print("FAILED violations detected:")
        for v in report["violations"]:
            print(f"  - {v}")
        return 1

    print("PASSED: 0 forbidden artifacts, 0 leaked credentials.")
    if not args.staged:
        print("Tip: For public release without historical commit graph, run:")
        print("  git checkout --orphan release-open-source && git add -A && git commit -m 'feat: initial open-source release'")
    return 0


if __name__ == "__main__":
    sys.exit(main())
