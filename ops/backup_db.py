#!/usr/bin/env python3
"""TG Bot database online backup and retention policy maintenance script.

Implements online consistent hot backups and retention policy rotation for SQLite:
1. Backup mechanism: invokes sqlite3.Connection.backup() for hot online consistency.
2. Integrity check: runs PRAGMA integrity_check immediately on the backup copy.
3. Self-contained conversion: executes PRAGMA journal_mode=DELETE so copies run without WAL sidecars.
4. Sidecar governance: isolates backup sidecars and orphan sidecar files.
5. Atomic publishing: writes to .part temporary files, renaming atomically upon validation.
6. Fault tolerance: cleans up .part files and sidecars on failure without touching published backups.
7. Single-instance locking: leverages fcntl locking to prevent overlapping backup executions.
8. Retention policy: retains the 7 most recent backups, plus up to 4 weekly Sunday backups.
9. Alert integration: invokes ops.watchdog.send_owner_alerts upon backup failure.
10. Verification: supports --verify to inspect integrity, self-containment, and table row counts.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    if __package__:
        from . import backup_user
    else:
        import backup_user
except ImportError:
    backup_user = None

try:
    from ops import db_validation  # type: ignore
except ImportError:
    try:
        import db_validation  # type: ignore
    except ImportError:
        db_validation = None


try:  # Fallback to unlocked on non-POSIX platforms lacking fcntl.
    import fcntl
except ImportError:  # pragma: no cover - 仅非 POSIX 平台走到
    fcntl = None  # type: ignore[assignment]

# Module-level constants
BACKUP_KEEP_DAILY = 7
BACKUP_KEEP_WEEKLY = 4
SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
JOURNAL_MODE_SELF_CONTAINED = "delete"
DEFAULT_DEST = "/opt/nami/backups"
DEFAULT_SRC = "/opt/nami/data/bot.db"
NAME_RE = re.compile(r"^bot-(\d{8})-(\d{4})\.db$")
PART_SUFFIX = ".part"                       # Incomplete part suffix: bot-YYYYMMDD-HHMM.db.part
DEFAULT_LOCK = "/opt/nami/run/backup.lock"  # Single-instance lock file
EXIT_BUSY = 3                               # Another backup runs, so this run made none (deploy.sh waits and tries again)
PART_MAX_AGE_SECONDS = 7200.0               # Only parts older than this threshold are purged
DEFAULT_MIN_HEADROOM_BYTES = 50 * 1024 * 1024  # Minimum safety headroom before backup (50MB)
# A retired backup is a full database, and one comes each day. If the trash folder is on another disk, the copies must not
# fill that disk: this much stays free.
TRASH_FREE_BYTES = 200 * 1024 * 1024

__all__ = [
    "BACKUP_KEEP_DAILY",
    "BACKUP_KEEP_WEEKLY",
    "DEFAULT_DEST",
    "DEFAULT_LOCK",
    "DEFAULT_MIN_HEADROOM_BYTES",
    "DEFAULT_SRC",
    "JOURNAL_MODE_SELF_CONTAINED",
    "NAME_RE",
    "PART_MAX_AGE_SECONDS",
    "PART_SUFFIX",
    "SIDECAR_SUFFIXES",
    "acquire_lock",
    "backup_database",
    "check_disk_capacity",
    "cleanup_parts",
    "list_backups",
    "list_parts",
    "main",
    "pending_copy_path",
    "prune_backups",
    "prune_sidecars",
    "release_lock",
    "remove_sidecars",
    "run",
    "verify_backup",
]

# Try importing watchdog module from same directory with graceful fallback
try:
    from ops import watchdog  # type: ignore
except ImportError:
    try:
        import watchdog  # type: ignore
    except ImportError:
        watchdog = None


def _parse_env_file_fallback(path: str | Path) -> dict[str, str]:
    """Parse .env file to extract environment variables (fallback when watchdog is missing)."""
    res: dict[str, str] = {}
    p = Path(path)
    if not p.is_file():
        return res
    with contextlib.suppress(Exception):
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and (
                (v.startswith('"') and v.endswith('"'))
                or (v.startswith("'") and v.endswith("'"))
            ):
                v = v[1:-1]
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
                res[k] = v
    return res


QuarantineError = db_validation.QuarantineError if db_validation is not None else RuntimeError

def _quarantine_file(p: str | Path, prefix: str = "failed", *, keep_free: int = 0) -> None:
    """Delegate owned artifacts to the single fail-closed quarantine owner."""
    if db_validation is None:
        raise QuarantineError("db_validation is required for quarantine")
    db_validation.quarantine_file(p, prefix=prefix, owner_file=__file__, keep_free=keep_free)


# getattr: the copy of ops/ in a deploy root is put there by hand, so an older db_validation.py can be next to this file.
TRASH_KEEP_DAYS = getattr(db_validation, "TRASH_KEEP_DAYS", 7)


def purge_trash(now: float | None = None, *, dry_run: bool = False) -> tuple[list[str], list[str], str]:
    """Delete the quarantined files that are older than TRASH_KEEP_DAYS.

    Returns (the deleted names, the old names that stay, a problem text or ""). It never
    raises: a trash folder that cannot be cleaned must not stop a backup.
    """
    purge = getattr(db_validation, "purge_trash", None)
    if purge is None:
        return [], [], "ops/db_validation.py has no purge_trash; copy the full ops/ folder"
    try:
        removed, stuck = purge(__file__, now=now, dry_run=dry_run)
    except Exception as exc:
        return [], [], f"{type(exc).__name__}: {exc}"
    return removed, stuck, ""


def _send_alert(env_file: str, alert_text: str) -> None:
    """Send one alert to the owners; to stderr when it cannot be sent."""
    alert_sent = False
    if watchdog is not None and hasattr(watchdog, "send_owner_alerts"):
        try:
            if hasattr(watchdog, "parse_env_file"):
                env = watchdog.parse_env_file(env_file)
            else:
                env = _parse_env_file_fallback(env_file)
            watchdog.send_owner_alerts(env, alert_text)
            alert_sent = True
        except Exception as e:
            sys.stderr.write(f"Alert dispatch exception: {e}\n")
    if not alert_sent:
        sys.stderr.write(f"Alert: {alert_text}\n")


def remove_sidecars(db_path: str | Path) -> list[str]:
    """Safely isolate potential sidecar files (-wal, -shm, -journal) into trashbin."""
    deleted: list[str] = []
    base_str = str(db_path)
    for suffix in SIDECAR_SUFFIXES:
        p = Path(base_str + suffix)
        if p.is_file() and os.access(p, os.R_OK):
            _quarantine_file(p, prefix="quarantined")
            deleted.append(p.name)
    deleted.sort()
    return deleted


def prune_sidecars(dest_dir: str | Path) -> list[str]:
    """Scan backup directory and safely isolate orphan sidecars whose main .db is missing."""
    dest_path = Path(dest_dir)
    if not dest_path.is_dir():
        return []

    deleted: list[str] = []
    try:
        for entry in dest_path.iterdir():
            if not entry.is_file():
                continue
            name = entry.name
            for suffix in SIDECAR_SUFFIXES:
                if name.endswith(suffix):
                    base_name = name[:-len(suffix)]
                    if NAME_RE.match(base_name):
                        main_db = dest_path / base_name
                        if not main_db.is_file() and os.access(entry, os.R_OK):
                            _quarantine_file(entry, prefix="pruned")
                            deleted.append(name)
    except QuarantineError:
        raise
    except Exception:
        pass

    deleted.sort()
    return deleted


def pending_copy_path(dest_path: str | Path) -> Path:
    """Return pending copy path for database (appends PART_SUFFIX)."""
    p = Path(dest_path)
    return p.with_name(p.name + PART_SUFFIX)


def list_parts(dest_dir: str | Path) -> list[Path]:
    """List all *.part pending files under dest_dir sorted by filename."""
    p = Path(dest_dir)
    if not p.is_dir():
        return []
    parts: list[Path] = []
    try:
        for entry in p.iterdir():
            if entry.is_file() and entry.name.endswith(PART_SUFFIX):
                parts.append(entry)
    except Exception:
        return []
    parts.sort(key=lambda item: item.name)
    return parts


def cleanup_parts(
    dest_dir: str | Path,
    *,
    now: datetime | float | None = None,
    max_age_seconds: float = PART_MAX_AGE_SECONDS,
) -> list[str]:
    """Purge *.part pending files and sidecars older than max_age_seconds in dest_dir."""
    dest_path = Path(dest_dir)
    if not dest_path.is_dir():
        return []

    if now is None:
        now_ts = datetime.now().timestamp()
    elif isinstance(now, datetime):
        now_ts = now.timestamp()
    else:
        now_ts = float(now)

    deleted: list[str] = []
    try:
        parts = list_parts(dest_path)
        for part in parts:
            try:
                st = part.stat()
                if (now_ts - float(st.st_mtime)) > max_age_seconds and os.access(part, os.R_OK):
                    _quarantine_file(part, prefix="retired")
                    remove_sidecars(part)
                    deleted.append(part.name)
            except QuarantineError:
                raise
            except Exception:
                continue
    except QuarantineError:
        raise
    except Exception:
        pass

    deleted.sort()
    return deleted


def check_disk_capacity(
    dest_dir: str | Path,
    required_bytes: int,
    *,
    min_headroom_bytes: int = DEFAULT_MIN_HEADROOM_BYTES,
) -> bool:
    """Verify whether the backup destination filesystem has sufficient free disk space.

    Requires free disk space to exceed required_bytes plus min_headroom_bytes.
    Returns True when disk capacity is sufficient; returns False otherwise.
    """
    dest_path = Path(dest_dir).resolve()
    target = dest_path
    while not target.exists() and target.parent != target:
        target = target.parent
    try:
        usage = shutil.disk_usage(str(target))
        req = max(0, int(required_bytes))
        headroom = max(0, int(min_headroom_bytes))
        needed = req + headroom
        if usage.free < needed:
            sys.stderr.write(
                f"Insufficient disk space: {usage.free} bytes available, need at least {needed} bytes\n"
            )
            return False
        return True
    except OSError as exc:
        sys.stderr.write(f"Failed to query disk capacity: {exc}\n")
        return False


def acquire_lock(path: str | Path) -> Any:
    """尝试获取备份单实例锁。

    返回持有的文件对象；锁已被其它备份进程占用时返回 None；
    平台不支持加锁（无 fcntl）或无法创建锁文件时返回 False，表示不加锁继续执行。
    无论是否支持 fcntl，均确保锁文件所在父目录被安全创建。
    """
    try:
        parent_dir = os.path.dirname(str(path))
        if parent_dir and not os.path.isdir(parent_dir):
            os.makedirs(parent_dir, exist_ok=True)
    except OSError:
        pass

    if fcntl is None:
        return False
    try:
        # 锁句柄保持打开直至备份结束，不使用 with 语句自动关闭
        handle = open(path, "a+", encoding="utf-8")  # noqa: SIM115
    except OSError:
        return False
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        with contextlib.suppress(Exception):
            handle.close()
        return None
    return handle


def release_lock(lock: Any) -> None:
    """Release backup lock returned by acquire_lock."""
    if lock:
        with contextlib.suppress(Exception):
            lock.close()


def backup_database(
    src: str | Path,
    dest_dir: str | Path,
    *,
    now: datetime | None = None,
    min_headroom_bytes: int = DEFAULT_MIN_HEADROOM_BYTES,
) -> Path | None:
    """Perform consistent online hot backup using sqlite3.Connection.backup() with atomic publishing."""
    src_path = Path(src)
    dest_dir_path = Path(dest_dir)
    if not src_path.is_file():
        return None

    # Pre-flight backup checks: ensure destination exists, prune orphan sidecars, verify disk headroom
    with contextlib.suppress(OSError):
        dest_dir_path.mkdir(parents=True, exist_ok=True)

    prune_sidecars(dest_dir_path)

    try:
        src_size = src_path.stat().st_size
        wal_path = src_path.with_name(src_path.name + "-wal")
        if wal_path.is_file():
            src_size += wal_path.stat().st_size
    except OSError:
        src_size = 0

    if not check_disk_capacity(dest_dir_path, src_size, min_headroom_bytes=min_headroom_bytes):
        return None

    if now is None:
        now = datetime.now()

    filename = now.strftime("bot-%Y%m%d-%H%M.db")
    dest_path = dest_dir_path / filename
    part_path = pending_copy_path(dest_path)

    src_con: sqlite3.Connection | None = None
    dest_con: sqlite3.Connection | None = None

    def _cleanup_failed_part() -> None:
        """Safely isolate pending part file and sidecars to trashbin on failure."""
        if part_path.is_file():
            _quarantine_file(part_path, prefix="leftover")
            remove_sidecars(part_path)

    try:
        dest_dir_path.mkdir(parents=True, exist_ok=True)
        # Isolate stale part file if present from prior crash
        if part_path.is_file():
            _quarantine_file(part_path, prefix="leftover")
            remove_sidecars(part_path)

        # Open source database in read-only mode
        src_uri = f"file:{src_path.resolve().as_posix()}?mode=ro"
        src_con = sqlite3.connect(src_uri, uri=True)
        # All writes occur on part_path
        dest_con = sqlite3.connect(str(part_path))
        src_con.backup(dest_con)
        dest_con.commit()

        # Check copy integrity (must return ok)
        cur = dest_con.cursor()
        rows = cur.execute("PRAGMA integrity_check;").fetchall()
        if len(rows) != 1 or str(rows[0][0]).strip().lower() != "ok":
            cur.close()
            dest_con.close()
            dest_con = None
            src_con.close()
            src_con = None
            _cleanup_failed_part()
            return None

        # Switch journal_mode to DELETE for self-containment (non-WAL)
        jm_row = cur.execute("PRAGMA journal_mode=DELETE;").fetchone()
        cur.close()
        jm_actual = str(jm_row[0]).strip().lower() if jm_row else ""
        if jm_actual != JOURNAL_MODE_SELF_CONTAINED:
            dest_con.close()
            dest_con = None
            src_con.close()
            src_con = None
            _cleanup_failed_part()
            return None

        # Close connections to release file handles before atomic replace
        dest_con.close()
        dest_con = None
        src_con.close()
        src_con = None

        # Remove any transient sidecars from pending copy
        remove_sidecars(part_path)

        # Atomic publishing: rename pending part to formal backup file
        os.replace(part_path, dest_path)
        return dest_path
    except QuarantineError:
        if dest_con is not None:
            with contextlib.suppress(Exception):
                dest_con.close()
        if src_con is not None:
            with contextlib.suppress(Exception):
                src_con.close()
        raise
    except Exception:
        if dest_con is not None:
            with contextlib.suppress(Exception):
                dest_con.close()
        if src_con is not None:
            with contextlib.suppress(Exception):
                src_con.close()
        _cleanup_failed_part()
        return None


def list_backups(dest_dir: str | Path) -> list[tuple[str, datetime]]:
    """List valid backup files in dest_dir matching NAME_RE, sorted by timestamp ascending."""
    p = Path(dest_dir)
    if not p.is_dir():
        return []
    results: list[tuple[str, datetime]] = []
    try:
        for entry in p.iterdir():
            if not entry.is_file():
                continue
            m = NAME_RE.match(entry.name)
            if not m:
                continue
            d8, d4 = m.group(1), m.group(2)
            try:
                dt = datetime.strptime(f"{d8}{d4}", "%Y%m%d%H%M")
                results.append((entry.name, dt))
            except ValueError:
                continue
    except Exception:
        return []
    results.sort(key=lambda item: item[1])
    return results


def prune_backups(
    dest_dir: str | Path,
    *,
    keep_daily: int = BACKUP_KEEP_DAILY,
    keep_weekly: int = BACKUP_KEEP_WEEKLY,
    now: datetime | None = None,
) -> list[str]:
    """执行备份修剪与保留策略。

    保留策略：
    1. 最近的 keep_daily 份全留。
    2. 其余更老的备份中，挑选 datetime.weekday() == 6（周日）的备份作为周备份，最新优先最多留 keep_weekly 份。
    3. 两者之外的文件全部物理删除，并连带清理其边车文件。
    返回已删除的 .db 文件名列表（按字典序稳定排序，边车删除不计入）。
    """
    dest_path = Path(dest_dir)
    backups = list_backups(dest_path)
    if not backups:
        return []

    if len(backups) <= keep_daily:
        return []

    # Retain recent keep_daily backups
    kept_daily = backups[-keep_daily:]
    older = backups[:-keep_daily]

    # Select Sunday weekly backups (weekday == 6)
    sundays = [b for b in older if b[1].weekday() == 6]
    kept_weekly = sundays[-keep_weekly:] if keep_weekly > 0 else []

    to_keep_names = {b[0] for b in kept_daily} | {b[0] for b in kept_weekly}
    to_delete = [b[0] for b in backups if b[0] not in to_keep_names]
    to_delete.sort()

    deleted: list[str] = []
    for fname in to_delete:
        target = dest_path / fname
        if target.is_file():
            if not os.access(target, os.R_OK):
                continue  # Keep an unreadable copy in place and report it after rotation.
            _quarantine_file(target, prefix="retired", keep_free=TRASH_FREE_BYTES)
        remove_sidecars(target)
        deleted.append(fname)

    return deleted


def verify_backup(path: str | Path) -> dict[str, Any]:
    """验证备份数据库的完整性与自包含性。

    在打开数据库连接前先扫描并记录已存在的边车文件。
    使用只读 URI 模式打开，执行 integrity_check、读取 journal_mode、
    统计数据表总数以及 memories 和 messages 表的行数。

    判定规则：
      ok = integrity_ok and journal_mode.lower() == "delete" and not sidecars
    捕获所有异常并返回 ok=False 与 reason 错误说明。

    验证本身不改动副本目录：只读打开历史 WAL 副本时 sqlite 会自行创建空的
    -wal/-shm 文件，关闭连接后会被清理，返回的 sidecars 只包含验证前就已存在的边车。
    """
    p = Path(path)
    path_str = str(p)

    # 1. Record existing sidecars before opening connection
    sidecars: list[str] = []
    for suffix in SIDECAR_SUFFIXES:
        sidecar_p = Path(path_str + suffix)
        if sidecar_p.is_file():
            sidecars.append(sidecar_p.name)
    sidecars.sort()

    def _drop_verification_sidecars() -> None:
        """Clean transient sidecars created by read-only open, preserving verification side effects."""
        for suffix in SIDECAR_SUFFIXES:
            sidecar_p = Path(path_str + suffix)
            if sidecar_p.name in sidecars:
                continue
            if sidecar_p.is_file():
                _quarantine_file(sidecar_p, prefix="verify")

    size_bytes = 0
    if p.is_file():
        with contextlib.suppress(OSError):
            size_bytes = p.stat().st_size
    else:
        return {
            "path": path_str,
            "ok": False,
            "reason": f"FileNotFoundError: File does not exist '{path_str}'",
            "journal_mode": "",
            "integrity_ok": False,
            "size_bytes": 0,
            "sidecars": sidecars,
            "tables": None,
            "memories": None,
            "messages": None,
        }

    con: sqlite3.Connection | None = None
    try:
        # Open in read-only mode
        uri = f"file:{p.resolve().as_posix()}?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        cur = con.cursor()

        # Check integrity
        integ_rows = cur.execute("PRAGMA integrity_check;").fetchall()
        integrity_ok = len(integ_rows) == 1 and str(integ_rows[0][0]).strip().lower() == "ok"

        # Check journal_mode
        jm_row = cur.execute("PRAGMA journal_mode;").fetchone()
        journal_mode = str(jm_row[0]).strip().lower() if jm_row else ""

        # Count tables
        t_row = cur.execute("SELECT count(*) FROM sqlite_master WHERE type='table';").fetchone()
        tables: int | None = int(t_row[0]) if t_row else 0

        # Count memories rows
        memories: int | None = None
        try:
            m_row = cur.execute("SELECT count(*) FROM memories;").fetchone()
            if m_row is not None:
                memories = int(m_row[0])
        except sqlite3.OperationalError:
            memories = None

        # Count messages rows
        messages: int | None = None
        try:
            msg_row = cur.execute("SELECT count(*) FROM messages;").fetchone()
            if msg_row is not None:
                messages = int(msg_row[0])
        except sqlite3.OperationalError:
            messages = None

        # Schema structure verification (blocks empty/foreign/partial databases)
        schema_ok = True
        schema_reasons: list[str] = []
        if tables is None or tables <= 0:
            schema_ok = False
            schema_reasons.append("Database has no tables")
        elif memories is None or messages is None:
            schema_ok = False
            schema_reasons.append("Missing core tables (messages/memories)")
        elif db_validation is not None:
            s_val = db_validation.validate_tg_bot_schema(con)
            if not s_val.get("ok"):
                schema_ok = False
                schema_reasons.extend(s_val.get("reasons", []))

        cur.close()
        con.close()
        con = None
        _drop_verification_sidecars()

        ok = bool(
            integrity_ok
            and journal_mode == JOURNAL_MODE_SELF_CONTAINED
            and not sidecars
            and schema_ok
        )
        reasons: list[str] = []
        if not integrity_ok:
            reasons.append("Integrity check failed")
        if journal_mode != JOURNAL_MODE_SELF_CONTAINED:
            reasons.append(f"journal_mode is {journal_mode} (expected {JOURNAL_MODE_SELF_CONTAINED})")
        if sidecars:
            reasons.append(f"Sidecars present: {sidecars}")
        if not schema_ok:
            reasons.extend(schema_reasons)
        reason = "; ".join(reasons) if reasons else ""

        return {
            "path": path_str,
            "ok": ok,
            "reason": reason,
            "journal_mode": journal_mode,
            "integrity_ok": integrity_ok,
            "size_bytes": size_bytes,
            "sidecars": sidecars,
            "tables": tables,
            "memories": memories,
            "messages": messages,
        }
    except Exception as exc:
        if con is not None:
            with contextlib.suppress(Exception):
                con.close()
        _drop_verification_sidecars()
        return {
            "path": path_str,
            "ok": False,
            "reason": f"{type(exc).__name__}: {exc}",
            "journal_mode": "",
            "integrity_ok": False,
            "size_bytes": size_bytes,
            "sidecars": sidecars,
            "tables": None,
            "memories": None,
            "messages": None,
        }


class _UsageError(Exception):
    """CLI argument parsing or usage error."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


class _ArgumentParser(argparse.ArgumentParser):
    """Custom argument parser preventing unexpected sys.exit during test evaluation."""

    def exit(self, status: int = 0, message: str | None = None) -> None:
        if message:
            sys.stderr.write(message)
        raise _UsageError(message or "", code=status if status != 2 else 1)

    def error(self, message: str) -> None:
        sys.stderr.write(f"Usage error: {message}\n")
        raise _UsageError(message, code=1)


def _build_parser() -> _ArgumentParser:
    parser = _ArgumentParser(description="TG Bot database online backup script")
    parser.add_argument("--src", default=DEFAULT_SRC, help="Source SQLite database path")
    parser.add_argument("--dest", default=DEFAULT_DEST, help="Backup target destination directory")
    parser.add_argument("--lock", default=DEFAULT_LOCK, help="Single-instance lock file path")
    parser.add_argument("--dry-run", action="store_true", help="Dry-run mode: prints actions without modifying files")
    parser.add_argument("--env-file", default="/opt/nami/.env", help="Path to .env configuration file")
    parser.add_argument("--verify", metavar="PATH", help="Verify specified backup file without performing backup")
    return parser


def run(argv: list[str] | None = None) -> int:
    """Execute backup CLI flow (returns 0 on success, 1 on usage error, 2 on failure, EXIT_BUSY when another backup runs)."""
    if argv is None:
        argv = sys.argv[1:]

    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except _UsageError as e:
        return e.code
    except Exception:
        return 1

    write = not (args.verify or args.dry_run)
    lock = acquire_lock(args.lock) if write else False
    if lock is None:
        print("Previous backup still running (lock held); skipping this round")
        return EXIT_BUSY

    def work():
        alerts: list[str] = []
        try:
            code = _job(args, alerts)
        except QuarantineError:
            alerts.append("[Database Backup] File retained. Check read access and free space in the trash directory.")
            code = 2
        return {"code": code, "alerts": alerts}

    def notice(text: str) -> None:
        # Existing cron entries discard stderr. Keep a local record even without Telegram.
        print(text, file=sys.stderr)
        if write and watchdog is not None:
            watchdog.log_line(Path(args.lock).with_name("backup.log"), text)

    try:
        if backup_user is None:
            result = {"code": 2, "alerts": ["[Database Backup] Missing backup_user.py; copy the full ops/ folder."]}
        else:
            try:
                result = backup_user.run(work, write=write, destination=args.dest, notice=notice)
            except backup_user.JobError as exc:
                result = {"code": 2, "alerts": [f"[Database Backup] {exc}"]}
        for text in result["alerts"]:
            notice(text)
            if write:
                _send_alert(args.env_file, text)
        return result["code"]
    finally:
        release_lock(lock)


def _job(args: argparse.Namespace, alerts: list[str]) -> int:
    if args.verify:
        result = verify_backup(args.verify)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result.get("ok") else 2

    src = args.src
    dest = args.dest
    if args.dry_run:
        now = datetime.now()
        target_name = now.strftime("bot-%Y%m%d-%H%M.db")
        # Dry-run pruning simulation
        existing = list_backups(dest)
        simulated = [*existing, (target_name, now)]
        simulated.sort(key=lambda x: x[1])

        if len(simulated) <= BACKUP_KEEP_DAILY:
            simulated_delete: list[str] = []
        else:
            kept_daily = simulated[-BACKUP_KEEP_DAILY:]
            older = simulated[:-BACKUP_KEEP_DAILY]
            sundays = [b for b in older if b[1].weekday() == 6]
            kept_weekly = sundays[-BACKUP_KEEP_WEEKLY:] if BACKUP_KEEP_WEEKLY > 0 else []
            to_keep = {b[0] for b in kept_daily} | {b[0] for b in kept_weekly}
            simulated_delete = sorted(
                [b[0] for b in simulated if b[0] not in to_keep and b[0] != target_name]
            )

        print(f"Will backup to {target_name}, will delete {simulated_delete}")

        # Dry-run parts cleanup
        parts_preview = list_parts(dest)
        print(f"Will cleanup parts: {parts_preview}")

        # Dry-run orphan sidecars cleanup
        dest_p = Path(dest)
        orphan_sidecars: list[str] = []
        if dest_p.is_dir():
            with contextlib.suppress(Exception):
                for entry in dest_p.iterdir():
                    if not entry.is_file():
                        continue
                    name = entry.name
                    for suffix in SIDECAR_SUFFIXES:
                        if name.endswith(suffix):
                            base_name = name[: -len(suffix)]
                            if NAME_RE.match(base_name) and not (dest_p / base_name).is_file():
                                orphan_sidecars.append(name)
                            break
        orphan_sidecars.sort()
        preview_sidecars_str = ", ".join(orphan_sidecars) if orphan_sidecars else "None"
        print(f"Will cleanup sidecars: {preview_sidecars_str}")
        # Dry-run of the trash folder: the files that a real run deletes for good.
        old_trash, _, trash_problem = purge_trash(dry_run=True)
        print(f"Will delete from the trash folder: {trash_problem or old_trash}")
        return 0

    # Purge even when the disk is too full for another copy.
    purged, stuck, problem = purge_trash()
    if problem:
        alerts.append(f"[Database Backup] The trash folder was not cleaned ({problem}); please check the host!")
    else:
        print(f"Deleted from the trash folder: {len(purged)} files older than {TRASH_KEEP_DAYS} days")
    if stuck:
        alerts.append(
            f"[Database Backup] The trash folder has {len(stuck)} files older than {TRASH_KEEP_DAYS} days "
            "that cannot be deleted; please check the host!"
        )
    target = backup_database(src, dest)
    if target is None:
        message = f"[Database Backup] No copy from {src} to {dest}. Check space and access."
        inner = backup_user.HOME / "data/backups"
        if not inner.is_symlink() and Path(dest).resolve() == inner.resolve():
            message += " If data/backups belongs to root, stop the bot and give the real directory to the data owner."
        alerts.append(message)
        return 2

    try:
        cleaned_parts = cleanup_parts(dest)
        deleted = prune_backups(dest)
    except QuarantineError as exc:
        if not isinstance(exc.__cause__, OSError) or exc.__cause__.errno != errno.ENOSPC:
            raise
        alerts.append(f"[Database Backup] Published {target.name}. Old copy retained. Free space in the trash directory.")
        return 0
    if any((NAME_RE.fullmatch(p.name) or p.name.endswith((PART_SUFFIX, *SIDECAR_SUFFIXES)))
           and p.is_file() and not os.access(p, os.R_OK) for p in Path(dest).iterdir()):
        alerts.append("[Database Backup] Old copies or sidecars are unreadable. Check them and grant the data owner read access for rotation.")
    print(f"Backup succeeded: {target.name}, pruned old backups: {deleted}, cleaned parts: {cleaned_parts}")
    pruned_sidecars = prune_sidecars(dest)
    sidecars_str = ", ".join(pruned_sidecars) if pruned_sidecars else "None"
    print(f"Cleaned sidecars: {sidecars_str}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Top-level CLI entry point catching unhandled exceptions."""
    try:
        return run(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 1
    except Exception as exc:
        with contextlib.suppress(Exception):
            sys.stderr.write(f"backup exception: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
