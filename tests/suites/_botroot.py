# -*- coding: utf-8 -*-
"""Test suite common path resolution.

Consolidates path derivation across local workstations and production containers:
- code_root(): resolves code root directory containing app/
- work_dir(): resolves guaranteed writable test temporary directory
- snapshot_path(): resolves read-only fixture snapshot database path
- open_ro(): opens read-only SQLite databases even under read-only directory paths

Depends strictly on standard library without importing app or aiogram.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

#: Code root environment variables, ordered by priority (containers inject BOT_ROOT).
ROOT_ENV_KEYS = ("NAMI_ROOT", "BOT_ROOT", "BOT_APP", "TG_BOT_ROOT")
#: Work directory environment variable.
WORK_DIR_ENV = "BOT_WORK_DIR"
#: Anchor files identifying the code root directory.
CODE_ANCHORS = ("app/persona.py", "app/handlers/__init__.py", "app/db/__init__.py")
#: Work directory name.
WORK_DIR_NAME = ".test-tmp"
#: Default fixture snapshot database filename.
SNAPSHOT_NAME = "bot.db.near_dup_eval.snapshot"

_root_cache: Path | None = None
_work_cache: Path | None = None


def _is_code_root(cand: Path) -> bool:
    try:
        return any((cand / anchor).is_file() for anchor in CODE_ANCHORS)
    except OSError:
        return False


def code_root() -> Path:
    """Return code root directory containing app/."""
    global _root_cache
    if _root_cache is not None:
        return _root_cache

    rejected: list[str] = []
    for key in ROOT_ENV_KEYS:
        raw = (os.environ.get(key) or "").strip()
        if not raw:
            continue
        cand = Path(raw)
        if _is_code_root(cand):
            _root_cache = cand.resolve()
            return _root_cache
        rejected.append("%s=%s" % (key, raw))

    here = Path(__file__).resolve()
    for parent in here.parents:
        for cand in (parent, parent / "nami", parent / "tg-bot"):
            if _is_code_root(cand):
                _root_cache = cand.resolve()
                return _root_cache

    raise SystemExit(
        "Cannot locate tg-bot code root (directory containing app/persona.py).\n"
        "  Environment variables: %s\n"
        "  Searched upwards from %s\n"
        "  Please run within repository or set BOT_ROOT=<code_root>."
        % (", ".join(rejected) if rejected else "(none set or pointing to code root)", here)
    )


def app_dir() -> Path:
    """Return app/ directory path."""
    return code_root() / "app"


def env_example_path() -> Path:
    """Return .env.example path (may or may not exist)."""
    return code_root() / ".env.example"


def readme_path() -> Path:
    """Return README.md path (may or may not exist)."""
    return code_root() / "README.md"


def fixtures_dir() -> Path:
    """Return read-only fixtures directory (tests/suites)."""
    return Path(__file__).resolve().parent


def work_dir() -> Path:
    """Return writable temporary directory guaranteed to exist with verified ownership."""
    global _work_cache
    if _work_cache is not None:
        return _work_cache

    root = code_root()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        from ops import sandbox_paths  # type: ignore
    except ImportError:
        import sandbox_paths  # type: ignore

    raw = (os.environ.get(WORK_DIR_ENV) or "").strip()
    if raw:
        cand = Path(raw).resolve()
        # Explicitly validate that override sandbox has legal ownership
        if not sandbox_paths.is_owned_sandbox(cand, source_root=root):
            raise RuntimeError(f"BOT_WORK_DIR override is not an owned sandbox: {raw}")
        cand.mkdir(parents=True, exist_ok=True)
        _work_cache = cand
        return _work_cache

    # Standalone Bootstrap: create sandbox and align environment when not injected by runner
    sandbox = sandbox_paths.create_test_sandbox("standalone_work", source_root=root)
    work_path = sandbox / "work"
    tmp_path = sandbox / "tmp"
    work_path.mkdir(parents=True, exist_ok=True)
    tmp_path.mkdir(parents=True, exist_ok=True)

    os.environ["BOT_WORK_DIR"] = str(work_path)
    os.environ["TEST_TMPDIR"] = str(tmp_path)

    _work_cache = work_path
    return _work_cache


def snapshot_path(name: str = SNAPSHOT_NAME) -> Path:
    """Return fixture snapshot database path (caller must check is_file())."""
    return fixtures_dir() / name


def open_ro(path) -> sqlite3.Connection:
    """Open read-only SQLite database (row_factory = Row) supporting read-only WAL paths.

    When the directory is read-only, SQLite cannot create -shm files and raises
    'attempt to write a readonly database'. Opens with immutable=1 as fallback
    for static fixtures where -wal is empty.
    """
    p = Path(path)
    query = "mode=ro"
    if not os.access(str(p.parent), os.W_OK):
        query += "&immutable=1"
    con = sqlite3.connect("file:%s?%s" % (p.as_posix(), query), uri=True)
    con.row_factory = sqlite3.Row
    return con


# Track and clean temporary directories created via tempfile.mkdtemp()
import atexit as _atexit
import gc as _gc
import shutil as _shutil
import tempfile as _tempfile

_ORIG_MKDTEMP = _tempfile.mkdtemp
_TRACKED_MKDTEMP: list[str] = []


def _tracked_mkdtemp(*args, **kwargs) -> str:
    d = _ORIG_MKDTEMP(*args, **kwargs)
    _TRACKED_MKDTEMP.append(d)
    return d


_tempfile.mkdtemp = _tracked_mkdtemp


def _cleanup_tracked_mkdtemp() -> None:
    if "--keep-work" in sys.argv:
        return
    for obj in list(_gc.get_objects()):
        try:
            if isinstance(obj, sqlite3.Connection):
                obj.close()
        except Exception:
            pass
    _gc.collect()
    for d in reversed(_TRACKED_MKDTEMP):
        try:
            _shutil.rmtree(d, ignore_errors=True)
        except Exception:
            pass


_atexit.register(_cleanup_tracked_mkdtemp)
