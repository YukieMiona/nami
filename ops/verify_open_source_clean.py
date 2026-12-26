#!/usr/bin/env python3
"""Open-source release readiness and credential sanitization audit guard.

Capabilities:
1. Default mode: scans repository directory tree to block database files (.db/.sqlite/.sqlite3/.snapshot),
   private key archives (.pem/.key/.7z), and real .env files;
2. Staged mode (--staged): scans staged git index blobs without walking the working tree;
3. Push mode (--push REMOTE URL, the pre-push hook) and range mode (--commits RANGE, the CI): scan each commit and tag
   object, each blob and the file names of each commit, also when a later commit removes the data again;
4. Scans text for key and token forms and, with a deny list, for private names, IDs and addresses;
5. Outputs structured compliance reports without disclosing credential values.

A finding of push or range mode is `kind:<short object id>:<path or "message">:<line>`. For "message" the line is the
line in `git cat-file -p <id>`. A finding of a file name has no line. A ref name is not printed.

The deny list comes from OPEN_SOURCE_HMAC_SALT and OPEN_SOURCE_DENYLIST_HASHES. --staged and --push can also read
the two lines `NAME=value` from the file that `git config nami.denylist` names.

Usage:
    python ops/verify_open_source_clean.py                      # Full repository scan
    python ops/verify_open_source_clean.py --staged             # Staged index scan only
    python ops/verify_open_source_clean.py --push REMOTE URL    # What a push sends; reads the pre-push lines from stdin
    python ops/verify_open_source_clean.py --commits RANGE      # All objects of `git rev-list --objects RANGE`
"""

from __future__ import annotations

import argparse
import functools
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

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _load_active_denylist_hmacs(raw_hashes: str) -> frozenset[str]:
    """Parse and validate blacklist hash set, requiring 64-character hex SHA-256 strings.

    Raises ValueError for invalid formats to ensure admission checks execute reliably.
    """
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


def _git(*args: str, stdin: bytes | None = None, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[bytes]:
    """Run git in the current repository. An exit code outside `ok` raises RuntimeError: a failed git is no pass.

    Replace refs are off: a push sends the objects themselves, not their replacements.
    """
    try:
        done = subprocess.run(["git", "--no-replace-objects", *args], input=stdin, capture_output=True, check=False)
    except OSError as exc:
        raise RuntimeError(f"git did not run: {exc}") from exc
    if done.returncode not in ok:
        detail = done.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise RuntimeError(f"git {args[0]} exited {done.returncode}: {detail}")
    return done


def _read_denylist_file() -> tuple[str, str] | None:
    """(salt, digests) from the file that `git config nami.denylist` names, or None with no such setting."""
    found = _git("config", "--type=path", "--get", "nami.denylist", ok=(0, 1))
    if found.returncode == 1:
        return None
    path = os.fsdecode(found.stdout.rstrip(b"\n"))
    keys = ("OPEN_SOURCE_HMAC_SALT", "OPEN_SOURCE_DENYLIST_HASHES")
    values: dict[str, str] = {}
    for line_no, line in enumerate(Path(path).read_text(encoding="utf-8-sig").splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, _, value = line.partition("=")
        if key.strip() not in keys:
            raise ValueError(f"line {line_no} of the nami.denylist file is not {keys[0]}=... or {keys[1]}=...")
        values[key.strip()] = value.strip()
    if not all(values.get(key) for key in keys):
        raise ValueError(f"the nami.denylist file must give a value for {keys[0]} and for {keys[1]}")
    return values[keys[0]], values[keys[1]]


def _configured_denylist(use_git_setting: bool = False) -> tuple[frozenset[str], bytes | None]:
    """The one way to get the deny list: the two environment variables, else the file of the git setting.

    Raises ValueError, OSError or RuntimeError when a configured list cannot be read.
    """
    salt = os.environ.get("OPEN_SOURCE_HMAC_SALT", "").strip()
    hashes = os.environ.get("OPEN_SOURCE_DENYLIST_HASHES", "").strip()
    if use_git_setting and not (salt and hashes):
        salt, hashes = _read_denylist_file() or (salt, hashes)
    if re.search(r"[\s\"'#]", salt):  # a quoted salt matches nothing, and nobody sees it
        raise ValueError("OPEN_SOURCE_HMAC_SALT has a quote, a space or a #")
    return _load_active_denylist_hmacs(hashes), salt.encode("utf-8") if salt else None


def _resolve_scan_context(
    denylist_hmacs: frozenset[str] | None = None,
    hmac_salt: bytes | None = None,
) -> tuple[frozenset[str], bytes | None]:
    """Parse scan blacklist and salt key, prioritizing explicit parameters with environment fallbacks."""
    if denylist_hmacs is None or hmac_salt is None:
        try:
            env_denylist, env_salt = _configured_denylist()
        except ValueError:
            env_denylist, env_salt = frozenset(), None
        denylist_hmacs = env_denylist if denylist_hmacs is None else denylist_hmacs
        hmac_salt = env_salt if hmac_salt is None else hmac_salt
    return denylist_hmacs, hmac_salt


# re.ASCII: a CJK letter next to a key is a word border, as a space is. In the URL of the Bot API, the word `bot` is before
# the token.
# Match live OpenAI/DeepSeek 32+ char alphanumeric keys (excluding mock placeholders like sk-mock-key)
_REAL_API_KEY_RE = re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{32,}\b", re.ASCII)
# Match live Telegram Bot Tokens (9-10 digits + 35 base64url characters)
_REAL_TG_TOKEN_RE = re.compile(r"(?<![0-9])[0-9]{9,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_])")
# Other common key forms. A PGP or SSH signature block is not a private key. A header that a quote closes at once is
# a mention: a key has a line break or `\n` after it.
_KEY_FORMS = (
    ("leaked_private_key", re.compile(r"""-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----(?!["'`])""")),
    ("leaked_github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})", re.ASCII)),
    ("leaked_aws_key_id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b", re.ASCII)),
    ("leaked_google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}", re.ASCII)),
    ("leaked_slack_token", re.compile(r"\bxox[abeoprs]-[A-Za-z0-9-]{10,}", re.ASCII)),
    ("leaked_tailscale_key", re.compile(r"\btskey-[A-Za-z0-9]+-[A-Za-z0-9_-]{10,}", re.ASCII)),
)
_IPV4_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", re.ASCII)


# A word of a name, with - and _ inside it. The border is a CJK letter or a sign, but not an accented letter (Jos\u00e9).
_NAME_START, _NAME_END = r"(?<![A-Za-z0-9_\u00c0-\u024f])(?=[A-Za-z0-9_])", r"(?<=[A-Za-z0-9_])(?![A-Za-z0-9_\u00c0-\u024f])"
_WORD_RE = re.compile(_NAME_START + r"[A-Za-z0-9_-]{2,32}" + _NAME_END)
_FULL_NAME_RE = re.compile(_NAME_START + r"[A-Z][a-z]+\s+[A-Z][a-z]+" + _NAME_END)
_READABLE_RE = re.compile("[\\t\\n\\r -~\\u4e00-\\u9fff]{8,}")


def _text_of(raw_bytes: bytes) -> str:
    """The text of a file. Of a file with a zero byte, only the readable runs: random bytes hold each short word."""
    text = raw_bytes.decode("utf-8", errors="replace")
    return "\n".join(_READABLE_RE.findall(text)) if "\0" in text else text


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


def _name_violation(rel: str) -> str | None:
    """The kind of violation that the name of a file is, or None. All modes use these rules."""
    fname = Path(rel).name
    if fname == ".env" or (fname.startswith(".env.") and fname != ".env.example"):
        return "forbidden_env_file"
    lower_name = fname.lower()
    if any(lower_name.endswith(ext) or f"{ext}-" in lower_name for ext in FORBIDDEN_EXTENSIONS):
        return "forbidden_artifact"
    return None


@functools.lru_cache(maxsize=200_000)
def _digest(salt: bytes, value: str) -> str:
    """The deny list digest of a value. The same words come back in each version of a file, so the cache saves most of a scan."""
    return hmac.new(salt, value.encode("utf-8"), hashlib.sha256).hexdigest()


def _shown(path: str, denylist_hmacs: frozenset[str], hmac_salt: bytes | None) -> str:
    """A path for the report, or a placeholder when the path itself has a private value: the log of the CI is public."""
    return "<name withheld>" if scan_text_content(path, "", denylist_hmacs, hmac_salt or b"") else path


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
            for num_m in re.finditer(r"(?:-100\d{9,12}|\b\d{8,10}\b)", line, re.ASCII):
                cand_val = num_m.group(0)
                if _digest(active_salt, cand_val) in active_denylist:
                    kind = "leaked_private_chat_id" if cand_val.startswith("-100") else "leaked_private_uid"
                    violations.append(f"{kind}:{rel_path}:{line_no}")
                    break

            # IPv4 addresses
            for ip in _IPV4_RE.findall(line):
                if _digest(active_salt, ip) in active_denylist:
                    violations.append(f"leaked_private_ip:{rel_path}:{line_no}")
                    break

            # Candidate 2: Full names, handles, and CJK text sequences
            cands: set[str] = set()
            for m in _WORD_RE.finditer(line):
                cands.add(m.group(0))
            for m in _FULL_NAME_RE.finditer(line):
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
                if _digest(active_salt, cand) in active_denylist:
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

            # 1. and 2. Block real .env files, database snapshots and private key extensions
            kind = _name_violation(rel)
            shown = _shown(rel, resolved_denylist, resolved_salt)
            if kind:
                # Skip empty untracked local placeholders, block tracked files
                try:
                    if kind == "forbidden_artifact" and fpath.stat().st_size == 0 and not _is_git_tracked(rel, root):
                        continue
                except OSError:
                    pass
                violations.append(f"{kind}:{shown}")
                continue

            # 3. Scan text files: check binary magic numbers, sanitize isolated null bytes
            try:
                raw_bytes = fpath.read_bytes()
            except OSError:
                continue
            content = _text_of(raw_bytes)

            checked_files += 1
            violations.extend(scan_text_content(rel, "tree:file-name", denylist_hmacs=resolved_denylist, hmac_salt=resolved_salt))
            violations.extend(
                scan_text_content(
                    content,
                    shown,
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
        shown = _shown(rel, resolved_denylist, resolved_salt)

        # 1. and 2. Block .env files, sensitive file extensions and database artifacts
        kind = _name_violation(rel)
        if kind:
            violations.append(f"{kind}:{shown}")
            continue
        violations.extend(scan_text_content(rel, "staged:file-name", denylist_hmacs=resolved_denylist, hmac_salt=resolved_salt))

        # 3. Scan staged text blobs for credentials and null bytes
        try:
            blob_bytes = subprocess.check_output(
                ["git", "show", f":{rel}"],
                cwd=root,
                stderr=subprocess.PIPE,
            )
        except (subprocess.CalledProcessError, FileNotFoundError):
            violations.append(f"blob_read_error:{shown}")
            continue

        content = _text_of(blob_bytes)

        checked_files += 1
        violations.extend(
            scan_text_content(
                content,
                shown,
                denylist_hmacs=resolved_denylist,
                hmac_salt=resolved_salt,
            )
        )

    return {
        "ok": len(violations) == 0,
        "checked_files": checked_files,
        "violations": violations,
    }


def audit_objects(
    revisions: list[str],
    denylist_hmacs: frozenset[str],
    hmac_salt: bytes | None,
) -> dict[str, Any]:
    """Scan all objects of `git rev-list --objects <revisions>` and the file names of its commits."""
    listed: dict[bytes, str] = {}
    for row in _git("rev-list", "--objects", *revisions).stdout.split(b"\n"):
        if row:
            oid, _, path = row.partition(b" ")
            listed[oid] = path.decode("utf-8", errors="replace")
    data = _git("cat-file", "--batch", stdin=b"".join(oid + b"\n" for oid in listed)).stdout

    violations: list[str] = []
    named: set[str] = set()  # the file names of the commits; rev-list gives the commits first
    checked = at = 0
    for oid, path in listed.items():
        # `<id> <type> <size>`, the object and a line end. Another answer raises ValueError, which refuses.
        end = data.index(b"\n", at)
        _, kind, size = data[at:end].split()
        body = data[end + 1 : end + 1 + int(size)]
        at = end + 1 + int(size) + 1
        if kind == b"tree":
            continue
        checked += 1
        short = oid[:12].decode()
        if kind == b"blob":
            label, text = f"{short}:{_shown(path, denylist_hmacs, hmac_salt)}", _text_of(body)
            if path not in named:  # a tag of a tree has no commit
                found = _name_violation(path)
                if found:
                    violations.append(f"{found}:{label}")
                violations.extend(scan_text_content(path, f"{short}:file-name", denylist_hmacs=denylist_hmacs, hmac_salt=hmac_salt))
        else:
            label, text = f"{short}:message", body.decode("utf-8", errors="replace")
        violations.extend(scan_text_content(text, label, denylist_hmacs=denylist_hmacs, hmac_salt=hmac_salt))
        if kind == b"commit":
            names = _git("diff-tree", "-r", "-m", "--root", "--no-commit-id", "--name-only", "-z",
                         "--diff-filter=ACMRT", oid.decode()).stdout.decode("utf-8", errors="replace")
            for name in dict.fromkeys(filter(None, names.split("\0"))):
                named.add(name)
                found = _name_violation(name)
                if found:
                    violations.append(f"{found}:{short}:{_shown(name, denylist_hmacs, hmac_salt)}")
                # The label has no name: it can be the private value.
                violations.extend(scan_text_content(name, f"{short}:file-name", denylist_hmacs=denylist_hmacs, hmac_salt=hmac_salt))

    return {"ok": len(violations) == 0, "checked_files": checked, "violations": violations}


def _is_url_of(remote: str, url: str) -> bool:
    """True when the remote reads from the place that this push writes to. Then its tracking refs tell what is there."""
    found = _git("remote", "get-url", "--", remote, ok=(0, 2, 128))
    return found.returncode == 0 and os.fsdecode(found.stdout.rstrip(b"\n")) == url


def audit_push(
    remote: str,
    url: str,
    lines: str,
    denylist_hmacs: frozenset[str],
    hmac_salt: bytes | None,
) -> dict[str, Any]:
    """Scan what one push sends. `lines` is the stdin of the pre-push hook of git."""
    tips: list[str] = []
    violations: list[str] = []
    for line in lines.split("\n"):
        if not line:
            continue
        # From the right: the local ref can be an expression with spaces.
        fields = line.rsplit(" ", 3)
        if len(fields) != 4 or not re.fullmatch(r"[0-9a-f]+", fields[1]):
            raise RuntimeError("a line of the pre-push input has another form")
        _, local_id, remote_ref, _ = fields
        if set(local_id) == {"0"}:  # a deletion sends nothing
            continue
        tips.append(local_id)
        violations.extend(scan_text_content(remote_ref, f"{local_id[:12]}:ref", denylist_hmacs=denylist_hmacs, hmac_salt=hmac_salt))

    checked = 0
    if tips:
        # With another push URL, or a push to a URL, nothing tells what is there: scan the whole history.
        known = ["--not", f"--remotes={remote}"] if _is_url_of(remote, url) else []
        report = audit_objects([*tips, *known], denylist_hmacs, hmac_salt)
        checked = report["checked_files"]
        violations.extend(report["violations"])
    return {"ok": len(violations) == 0, "checked_files": checked, "violations": violations}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Open-Source Release Readiness Guard.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--staged", action="store_true", help="Audit only staged changes in git index.")
    mode.add_argument("--push", nargs=2, metavar=("REMOTE", "URL"), help="Audit what a push to URL sends; reads the pre-push lines from stdin.")
    mode.add_argument("--commits", metavar="RANGE", help="Audit all objects of `git rev-list --objects RANGE`.")
    parser.add_argument("--require-denylist", action="store_true", help="Fail closed if OPEN_SOURCE_HMAC_SALT or OPEN_SOURCE_DENYLIST_HASHES is missing.")
    args = parser.parse_args(argv)
    on_this_computer = args.staged or args.push is not None

    try:
        denylist_hmacs, active_salt = _configured_denylist(use_git_setting=on_this_computer)
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"[ERROR] Invalid denylist configuration: {exc}", file=sys.stderr)
        return 1

    require_dl = args.require_denylist or os.environ.get("OPEN_SOURCE_REQUIRE_DENYLIST", "").strip() in ("1", "true", "yes")
    if require_dl and (not active_salt or not denylist_hmacs):
        print("[ERROR] Release check requires OPEN_SOURCE_HMAC_SALT and OPEN_SOURCE_DENYLIST_HASHES to be set.", file=sys.stderr)
        return 1
    if on_this_computer and (not active_salt or not denylist_hmacs):
        print("No deny list (git config nami.denylist): only the base rules run.")

    repo_root = Path(__file__).resolve().parents[1]
    try:
        if args.staged:
            mode_label = "Staged Git Index"
            report = audit_staged(denylist_hmacs=denylist_hmacs, hmac_salt=active_salt)
        elif args.push is not None:
            mode_label = "Push"
            report = audit_push(*args.push, sys.stdin.buffer.read().decode("utf-8", errors="replace"), denylist_hmacs, active_salt)
        elif args.commits is not None:
            mode_label = "Commits"
            report = audit_objects(["--end-of-options", args.commits], denylist_hmacs, active_salt)
        else:
            mode_label = "Full Repository Tree"
            report = audit_repository(repo_root, denylist_hmacs=denylist_hmacs, hmac_salt=active_salt)
    except (RuntimeError, subprocess.CalledProcessError, OSError, ValueError) as exc:
        print(f"[ERROR] {mode_label} audit failed: {exc}", file=sys.stderr)
        return 1

    print(f"Open-Source Readiness Audit ({mode_label}): checked={report['checked_files']} files")
    if not report["ok"]:
        print("FAILED violations detected:")
        for v in report["violations"]:
            print(f"  - {v}")
        if args.push is not None or args.commits is not None:
            print("Remove the data from the commits, not only from the last tree. Find the commit of a file: git log --all --find-object=<id>")
        return 1

    print("PASSED: 0 forbidden artifacts, 0 leaked credentials.")
    if mode_label == "Full Repository Tree":
        print("Tip: For public release without historical commit graph, run:")
        print("  git checkout --orphan release-open-source && git add -A && git commit -m 'feat: initial open-source release'")
    return 0


if __name__ == "__main__":
    sys.exit(main())
