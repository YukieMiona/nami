#!/usr/bin/env python3
"""TG Bot database backup restore and consistency verification script.

Implements SQLite backup restoration to target destination paths with consistency validation:
1. Guardrail enforcement: prohibits restore destination targets within production data directories (PROTECTED_DIRS).
2. Backup validity check: verifies backup existence, integrity, and schema structure.
3. Conflict protection: rejects existing target paths by default unless --force is explicitly provided.
4. Atomic restoration: copies to .part temporary files, verifies integrity and SHA-256 against snapshot, then renames atomically.
5. Sidecar governance: isolates transient sidecars to trashbin without side effects on read-only validation. With --force,
   the -wal, -shm and -journal of the old target are gone before the new file is in place, and an open target is refused.
6. Row count delta comparison: supports read-only count delta comparisons against online production sources.
7. Dry-run mode: validates snapshot legitimacy gates without modifying destination files.
8. Controlled error exits: returns standardized exit codes without leaking unhandled tracebacks.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import uuid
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

# Module-level constants
DEFAULT_BACKUP_DIR = "/opt/nami/backups"
DEFAULT_SOURCE_DB = "/opt/nami/data/bot.db"
PROTECTED_DIRS = ("/opt/nami/data",)          # Reject restore destination targets falling inside these directories
RESTORE_TABLES = ("messages", "memories", "memory_grams", "llm_calls")
RESTORE_PART_SUFFIX = ".part"

__all__ = [
    "DEFAULT_BACKUP_DIR",
    "DEFAULT_SOURCE_DB",
    "PROTECTED_DIRS",
    "RESTORE_PART_SUFFIX",
    "RESTORE_TABLES",
    "calc_file_sha256",
    "compare_counts",
    "is_protected_target",
    "latest_backup",
    "main",
    "restore_backup",
    "run",
    "verify_restored",
    "verify_snapshot_match",
]

# Try importing backup_db, db_validation, and watchdog from same directory
try:
    from ops import backup_db  # type: ignore
except ImportError:
    try:
        import backup_db  # type: ignore
    except ImportError:
        backup_db = None

try:
    from ops import db_validation  # type: ignore
except ImportError:
    try:
        import db_validation  # type: ignore
    except ImportError:
        db_validation = None

try:
    from ops import watchdog  # type: ignore
except ImportError:
    try:
        import watchdog  # type: ignore
    except ImportError:
        watchdog = None


def calc_file_sha256(path: str | Path) -> str:
    """Compute file SHA-256 hex digest."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


QuarantineError = db_validation.QuarantineError if db_validation is not None else RuntimeError

def _quarantine_file(p: str | Path, prefix: str = "failed") -> None:
    """Delegate owned artifacts to the single fail-closed quarantine owner."""
    if db_validation is None:
        raise QuarantineError("db_validation is required for quarantine")
    db_validation.quarantine_file(p, prefix=prefix, owner_file=__file__)


_SIDECARS = ("-wal", "-shm", "-journal")


def remove_sidecars(db_path: str | Path) -> list[str]:
    """Safely isolate potential sidecar files (-wal, -shm, -journal) into trashbin."""
    deleted: list[str] = []
    base_str = str(db_path)
    for suffix in _SIDECARS:
        p = Path(base_str + suffix)
        if p.is_file():
            _quarantine_file(p, prefix="quarantined")
            deleted.append(p.name)
    deleted.sort()
    return deleted


def _has_data(path: str) -> bool:
    return os.path.isfile(path) and os.path.getsize(path) > 0


def _has_wal(path: str | Path) -> bool:
    """Rows can be in the -wal, so the bytes of the main file alone do not prove the content.

    SQLite follows a symbolic link first: the -wal is beside the real file, and not beside the link.
    """
    return _has_data(f"{os.path.realpath(path)}-wal")


def _target_exists(target: str | Path) -> bool:
    """A lone -wal or -journal with data counts: SQLite would read it into the new main file."""
    return os.path.lexists(target) or _has_wal(target) or _has_data(f"{target}-journal")


def _copy_with_wal(backup: Path, copy: Path) -> None:
    """Copy what SQLite reads, with the rows of the -wal, into one file."""
    with (contextlib.closing(sqlite3.connect(f"{backup.resolve().as_uri()}?mode=ro", uri=True)) as src,
          contextlib.closing(sqlite3.connect(copy)) as dst):
        src.backup(dst)


def _close_target(target: Path) -> str:
    """Leave no -wal, -shm or -journal beside the old target. Returns the reason to stop, or an empty text.

    SQLite first puts the rows of the -wal into the main file. So the target has all of its old rows until the new file
    replaces it in one step. The change of the journal mode needs the only connection: in WAL mode it fails while a
    program has the file open, also with no transaction. Without WAL, SQLite shows only a transaction that is open.
    """
    with contextlib.suppress(FileNotFoundError):
        with open(target, "rb") as f:
            is_database = f.read(16) == b"SQLite format 3\0"
        # SQLite deletes the -wal of a file that is not a database, so such a target is not opened.
        if is_database:
            try:
                with contextlib.closing(sqlite3.connect(f"{target.resolve().as_uri()}?mode=rw", uri=True, timeout=2,
                                                        isolation_level=None)) as con:
                    con.execute("PRAGMA journal_mode = DELETE").fetchall()
                    con.execute("BEGIN EXCLUSIVE")
                    con.execute("ROLLBACK")
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc):
                    return f"A program has the target open. Stop it first: {target}"
                return f"SQLite cannot close the target ({exc}): {target}"
            except sqlite3.DatabaseError:
                pass  # A damaged target is a usual reason for a restore.
    remove_sidecars(target)
    return ""


def is_protected_target(target: str | Path) -> bool:
    """Check whether target destination path falls inside protected production directories."""
    try:
        resolved = Path(target).resolve()
        protected_candidates = [*PROTECTED_DIRS, str(Path(__file__).resolve().parent.parent / "data"), str(Path.cwd() / "data"), "./data"]
        env_data = os.environ.get("DATA_DIR", "").strip()
        if env_data:
            protected_candidates.append(env_data)
        for p_dir in protected_candidates:
            d = Path(p_dir).resolve()
            s_res = str(resolved)
            s_d = str(d)
            if s_res == s_d or s_res.startswith(s_d + os.sep):
                return True
            d_str = str(p_dir).rstrip("/\\")
            res_posix = resolved.as_posix()
            if res_posix == d_str or res_posix.startswith(d_str + "/"):
                return True
            if s_res == d_str or s_res.startswith(d_str + os.sep):
                return True
        return False
    except Exception:
        return False


def latest_backup(dest_dir: str | Path) -> Path | None:
    """Locate newest valid backup file in directory matching naming conventions."""
    dest_path = Path(dest_dir)
    if not dest_path.is_dir():
        return None

    backups: list[tuple[str, datetime]] = []
    name_re = re.compile(r"^bot-(\d{8})-(\d{4})\.db$")
    try:
        for entry in dest_path.iterdir():
            if not entry.is_file():
                continue
            m = name_re.match(entry.name)
            if not m:
                continue
            d8, d4 = m.group(1), m.group(2)
            try:
                dt = datetime.strptime(f"{d8}{d4}", "%Y%m%d%H%M")
                backups.append((entry.name, dt))
            except ValueError:
                continue
    except Exception:
        return None
    backups.sort(key=lambda item: item[1])

    if not backups:
        return None
    latest_name = backups[-1][0]
    return dest_path / latest_name


def verify_restored(path: str | Path) -> dict[str, Any]:
    """验证恢复副本的完整性、表结构与行数统计。

    以只读 URI（file:...?mode=ro）打开，执行 integrity_check、读取 journal_mode、
    统计数据表总数以及 RESTORE_TABLES 四表行数。
    同时执行 db_validation schema 结构验证（空库、异应用库、缺核心表均判定为失败）。
    判定规则：ok = integrity_ok and tables > 0 and schema_ok。
    捕获所有异常并返回 ok=False，在 reason 中记录异常信息。
    遵循安全只读契约：只读验证完整保留现有边车文件。
    """
    p = Path(path)
    path_str = str(p)

    size_bytes = 0
    if p.is_file():
        with contextlib.suppress(OSError):
            size_bytes = p.stat().st_size
    else:
        return {
            "path": path_str,
            "ok": False,
            "reason": f"文件不存在: '{path_str}'",
            "integrity_ok": False,
            "journal_mode": "",
            "tables": 0,
            "user_version": 0,
            "size_bytes": 0,
            "counts": dict.fromkeys(RESTORE_TABLES, -1),
        }

    con: sqlite3.Connection | None = None
    try:
        uri = f"file:{p.resolve().as_posix()}?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        cur = con.cursor()

        integ_rows = cur.execute("PRAGMA integrity_check;").fetchall()
        integrity_ok = len(integ_rows) == 1 and str(integ_rows[0][0]).strip().lower() == "ok"

        jm_row = cur.execute("PRAGMA journal_mode;").fetchone()
        journal_mode = str(jm_row[0]).strip().lower() if jm_row else ""

        t_row = cur.execute("SELECT count(*) FROM sqlite_master WHERE type='table';").fetchone()
        tables = int(t_row[0]) if t_row else 0

        uv_row = cur.execute("PRAGMA user_version;").fetchone()
        user_version = int(uv_row[0]) if uv_row else 0

        counts: dict[str, int] = {}
        for tbl in RESTORE_TABLES:
            try:
                r = cur.execute(f"SELECT count(*) FROM {tbl};").fetchone()
                counts[tbl] = int(r[0]) if r is not None else -1
            except sqlite3.OperationalError:
                counts[tbl] = -1

        # 执行严格 schema 结构校验
        schema_ok = True
        schema_reasons: list[str] = []
        if db_validation is not None:
            s_val = db_validation.validate_tg_bot_schema(con)
            if not s_val.get("ok"):
                schema_ok = False
                schema_reasons.extend(s_val.get("reasons", []))
        else:
            # 最小就地兜底：必须包含 messages 与 memories 表
            cur.execute("SELECT name FROM sqlite_master WHERE type='table';")
            tbl_names = {r[0] for r in cur.fetchall()}
            if "messages" not in tbl_names or "memories" not in tbl_names:
                schema_ok = False
                schema_reasons.append("缺少TG Bot核心表: ['messages', 'memories']")

        cur.close()
        con.close()
        con = None

        reasons: list[str] = []
        if not integrity_ok:
            reasons.append("完整性校验失败")
        if tables <= 0:
            reasons.append("数据库无表结构")
        if not schema_ok:
            reasons.extend(schema_reasons)
        reason = "; ".join(reasons) if reasons else ""

        ok = bool(integrity_ok and tables > 0 and schema_ok)

        return {
            "path": path_str,
            "ok": ok,
            "reason": reason,
            "integrity_ok": integrity_ok,
            "journal_mode": journal_mode,
            "tables": tables,
            "user_version": user_version,
            "size_bytes": size_bytes,
            "counts": counts,
            "schema_ok": schema_ok,
        }
    except Exception as exc:
        if con is not None:
            with contextlib.suppress(Exception):
                con.close()
        return {
            "path": path_str,
            "ok": False,
            "reason": f"{type(exc).__name__}: {exc}",
            "integrity_ok": False,
            "journal_mode": "",
            "tables": 0,
            "user_version": 0,
            "size_bytes": size_bytes,
            "counts": dict.fromkeys(RESTORE_TABLES, -1),
        }


def verify_snapshot_match(
    snapshot_path: str | Path,
    copy_path: str | Path,
) -> tuple[bool, str]:
    """以快照为真值基准，校验恢复副本是否与快照内容一致。

    返回 (ok, reason)。
    1. 校验全文件 SHA-256 哈希值（适合 copyfile 模式，确保字节级一致）。
    2. 若 SHA 不一致，深入诊断是表丢失、列重命名、数据行被篡改还是物理损坏。
    3. A snapshot with rows in its -wal has no file with the same bytes: then each row of each table must be equal.
    """
    snap_p = Path(snapshot_path)
    copy_p = Path(copy_path)

    details: list[str] = []
    if not _has_wal(snap_p):
        snap_sha = calc_file_sha256(snap_p)
        copy_sha = calc_file_sha256(copy_p)
        if snap_sha == copy_sha:
            return True, "ok"
        details.append(f"文件 SHA-256 不匹配 (snapshot={snap_sha[:8]}..., copy={copy_sha[:8]}...)")
    try:
        con_s = sqlite3.connect(f"file:{snap_p.resolve().as_posix()}?mode=ro", uri=True)
        con_c = sqlite3.connect(f"file:{copy_p.resolve().as_posix()}?mode=ro", uri=True)

        cur_s = con_s.cursor()
        cur_c = con_c.cursor()

        cur_s.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'memories_fts_%';"
        )
        tables_s = {r[0] for r in cur_s.fetchall()}
        cur_c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'memories_fts_%';"
        )
        tables_c = {r[0] for r in cur_c.fetchall()}

        dropped_tables = tables_s - tables_c
        if dropped_tables:
            details.append(f"副本缺失表: {sorted(dropped_tables)}")

        added_tables = tables_c - tables_s
        if added_tables:
            details.append(f"副本新增多余表: {sorted(added_tables)}")

        common_tables = tables_s & tables_c
        for tbl in sorted(common_tables):
            cur_s.execute(f"PRAGMA table_info({tbl});")
            cols_s = [r[1] for r in cur_s.fetchall()]
            cur_c.execute(f"PRAGMA table_info({tbl});")
            cols_c = [r[1] for r in cur_c.fetchall()]

            if cols_s != cols_c:
                details.append(f"表 '{tbl}' 列定义不一致: snapshot={cols_s}, copy={cols_c}")
                continue

            cnt_s = cur_s.execute(f"SELECT count(*) FROM {tbl};").fetchone()[0]
            cnt_c = cur_c.execute(f"SELECT count(*) FROM {tbl};").fetchone()[0]
            if cnt_s != cnt_c:
                details.append(f"表 '{tbl}' 行数不一致: snapshot={cnt_s}, copy={cnt_c}")
                continue

            col_list_str = ", ".join(f'"{c}"' for c in cols_s)
            rows_s = cur_s.execute(f"SELECT {col_list_str} FROM \"{tbl}\";")
            rows_c = cur_c.execute(f"SELECT {col_list_str} FROM \"{tbl}\";")
            if any(a != b for a, b in zip(rows_s, rows_c, strict=True)):
                details.append(f"表 '{tbl}' 数据内容被篡改或不匹配 (行数相同但单元格值不同)")

        cur_s.close()
        cur_c.close()
        con_s.close()
        con_c.close()
    except Exception as exc:
        # The message of a database error can quote a value of a row.
        details.append(f"深层诊断异常: {type(exc).__name__}")

    return not details, "; ".join(details) or "ok"


def compare_counts(restored: str | Path, source: str | Path) -> dict[str, Any]:
    """比对恢复副本与源数据库关键表的行数。

    两边均以只读 URI（mode=ro）打开，比对 RESTORE_TABLES 中每个表的计数。
    安全比对规则：缺少表使用独立错误状态，不参与数字相减（避免 -1 - (-1) == 0）。
    返回结构：
      {"source": {...}, "restored": {...}, "delta": {...}, "restored_ok": bool, "missing_tables": [...]}
    任一侧不可读或校验未通过时 restored_ok 为 False 并在 reason 中注明。
    """
    p_src = Path(source)
    p_res = Path(restored)

    v_src = verify_restored(p_src)
    if not v_src.get("ok"):
        return {
            "source": v_src.get("counts", {}),
            "restored": {},
            "delta": {},
            "restored_ok": False,
            "reason": f"源数据库校验未通过: {v_src.get('reason')}",
        }

    v_res = verify_restored(p_res)
    if not v_res.get("ok"):
        return {
            "source": v_src.get("counts", {}),
            "restored": v_res.get("counts", {}),
            "delta": {},
            "restored_ok": False,
            "reason": f"恢复副本校验未通过: {v_res.get('reason')}",
        }

    src_counts: dict[str, int] = v_src.get("counts") or {}
    res_counts: dict[str, int] = v_res.get("counts") or {}

    delta: dict[str, int | None] = {}
    missing_tables: list[str] = []
    for tbl in RESTORE_TABLES:
        s_cnt = src_counts.get(tbl, -1)
        r_cnt = res_counts.get(tbl, -1)
        if s_cnt < 0 or r_cnt < 0:
            missing_tables.append(tbl)
            delta[tbl] = None
        else:
            delta[tbl] = r_cnt - s_cnt

    restored_ok = bool(not missing_tables and all(delta.get(t) == 0 for t in RESTORE_TABLES))
    result: dict[str, Any] = {
        "source": src_counts,
        "restored": res_counts,
        "delta": delta,
        "restored_ok": restored_ok,
    }
    if missing_tables:
        result["missing_tables"] = missing_tables
        result["reason"] = f"比对失败：缺少必需表 {missing_tables}，不参与行数相减"
    elif not restored_ok:
        result["reason"] = f"表行数比对不一致: delta={delta}"
    else:
        result["reason"] = ""
    return result


def _retire_reservation(target_p: Path, claimed: os.stat_result) -> None:
    """Remove the empty name _publish_no_overwrite claimed, if it is still ours.

    Without this, a failed fill leaves a zero-byte target behind, and every
    later restore without --force refuses it as "already exists". Only the
    exact empty file we created is removed; anything else is left alone.
    """
    with contextlib.suppress(OSError):
        now = target_p.stat()
        ours = (now.st_dev, now.st_ino) == (claimed.st_dev, claimed.st_ino)
        if ours and now.st_size == 0:
            target_p.unlink()


def _publish_no_overwrite(tmp_p: Path, target_p: Path) -> bool:
    """Move tmp_p to target_p only if target_p does not exist yet.

    The exists() check in restore_backup is only a fast path: another process
    can create the target after it. os.link fails atomically with
    FileExistsError when the name is taken, so the check and the publish are
    one step. On a filesystem without hard links, an O_EXCL create claims the
    name first and os.replace then fills it.

    Returns False when the target already exists; tmp_p is left in place.
    """
    try:
        os.link(tmp_p, target_p)
    except FileExistsError:
        return False
    except OSError:
        try:
            fd = os.open(target_p, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            return False
        try:
            claimed = os.fstat(fd)
        finally:
            os.close(fd)
        try:
            os.replace(tmp_p, target_p)
        except BaseException:
            _retire_reservation(target_p, claimed)
            raise
        return True
    tmp_p.unlink()
    return True


def restore_backup(
    backup: str | Path,
    target: str | Path,
    *,
    force: bool = False,
    source: str | Path | None = None,
    require_source_match: bool = False,
) -> dict[str, Any]:
    """将备份文件安全恢复至目标路径。

    护栏执行顺序严格如下：
    1. 检查目标是否落在受保护目录内：若是则拒绝执行。
    2. 检查备份文件是否存在且通过完整性及 schema 校验：若无效则拒绝。
    3. 检查目标路径是否已存在：若存在且 force 为 False 则拒绝。
    4. 复制过程：
       - 复制到 target.<随机串> + RESTORE_PART_SUFFIX 临时路径。
       - 调用 verify_restored 校验副本完整性；未通过则删除临时文件并报错。
       - 以快照为唯一真值基准校验全文件 SHA-256 及深层内容一致性；未通过则删除并报错。
       - A backup with rows in its -wal is copied through SQLite, and compared row by row.
       - force: _close_target first. A program that has the target open stops the restore.
       - A target that is a symbolic link: the file that it names is replaced, and the link stays.
       - 校验通过后原子发布：force 时 os.replace；否则用 os.link 不覆盖发布，
         目标在检查后被他人创建时同样拒绝。
    5. 在线源库比对：
       - 若给定 source 且 source 存在，比对恢复目标与在线源行数差异。
       - 默认模式：物理恢复以快照为准，在线源增量差异如实记录，不导致恢复失败。
       - 显式传递 require_source_match=True 时，若在线源不匹配则返回 ok=False。
    6. 过程中任何异常均清理临时文件并返回 ok=False。
    """
    # 1. 拒绝恢复到生产数据目录（最高优先级护栏）
    if is_protected_target(target):
        return {"ok": False, "reason": f"拒绝恢复到生产数据目录：{target}"}

    # 2. 检查备份文件是否存在且合法
    backup_p = Path(backup)
    if not backup_p.is_file():
        return {"ok": False, "reason": f"备份文件不存在：{backup}"}

    v_bk = verify_restored(backup_p)
    if not v_bk.get("ok"):
        return {"ok": False, "reason": f"备份文件校验失败：{v_bk.get('reason')}"}

    # 3. 检查目标路径是否已存在
    if _target_exists(target) and not force:
        return {"ok": False, "reason": f"目标已存在（加 --force 覆盖）：{target}"}

    # 4. 复制与原子发布
    target_p = Path(target).resolve()
    # Each call gets its own temp name, so two restores to one target cannot
    # quarantine or overwrite each other's half-written copy.
    tmp_p = Path(f"{target_p}.{uuid.uuid4().hex[:12]}{RESTORE_PART_SUFFIX}")
    verified = False

    def _delete_sidecars() -> None:
        """The program made these files itself, and the backup still has each row."""
        for suffix in _SIDECARS:
            Path(f"{tmp_p}{suffix}").unlink(missing_ok=True)

    def _cleanup_tmp() -> None:
        """A copy that failed its check goes to the trash folder as evidence. A verified one equals the backup."""
        _delete_sidecars()
        if verified:
            tmp_p.unlink(missing_ok=True)
        elif tmp_p.is_file():
            _quarantine_file(tmp_p, prefix="failed")

    try:
        target_p.parent.mkdir(parents=True, exist_ok=True)
        _cleanup_tmp()
        if _has_wal(backup_p):
            _copy_with_wal(backup_p, tmp_p)
        else:
            shutil.copyfile(backup_p, tmp_p)

        # 校验副本自身完整性与结构
        v_res = verify_restored(tmp_p)
        if not v_res.get("ok"):
            _cleanup_tmp()
            reason = v_res.get("reason", "未知原因")
            return {"ok": False, "reason": f"副本校验失败：{reason}"}

        # 校验副本与备份快照一致性（快照为唯一真值基准：全文件 SHA-256 及深层内容校验）
        snap_match_ok, snap_reason = verify_snapshot_match(backup_p, tmp_p)
        if not snap_match_ok:
            _cleanup_tmp()
            return {"ok": False, "reason": f"恢复副本与备份快照内容不一致: {snap_reason}"}

        verified = True
        _delete_sidecars()  # The checks above leave an empty -wal and a -shm for a backup in WAL mode.
        if force:
            if reason := _close_target(target_p):
                _cleanup_tmp()
                return {"ok": False, "reason": reason}
            os.replace(tmp_p, target_p)
        elif not _publish_no_overwrite(tmp_p, target_p):
            _cleanup_tmp()
            return {"ok": False, "reason": f"目标已存在（加 --force 覆盖）：{target}"}
        # 校验是在半成品上做的，对外报告要指向真正发布的那个文件
        v_res["path"] = str(target_p)
    except QuarantineError:
        if verified:
            _cleanup_tmp()
        raise
    except Exception as exc:
        _cleanup_tmp()
        return {"ok": False, "reason": f"恢复过程异常: {type(exc).__name__}: {exc}"}

    # 5. 可选比对源数据库
    compare_res: dict[str, Any] | None = None
    if source is not None:
        src_p = Path(source)
        if src_p.is_file():
            compare_res = compare_counts(target_p, src_p)
        else:
            compare_res = {
                "source": {},
                "restored": v_res.get("counts", {}),
                "delta": {},
                "restored_ok": False,
                "reason": f"源数据库不存在或不可读: '{src_p}'",
            }

    source_match_ok = bool(compare_res and compare_res.get("restored_ok"))
    if require_source_match and not source_match_ok:
        ok = False
        reason = f"在线源数据库与恢复副本不一致 (--require-source-match): {compare_res.get('reason') if compare_res else '未指定源数据库'}"
    else:
        ok = True
        reason = ""

    result_payload: dict[str, Any] = {
        "ok": ok,
        "target": str(target),
        "verify": v_res,
        "snapshot_match": True,
        "source_match": source_match_ok,
        "compare": compare_res,
    }
    if not ok:
        result_payload["reason"] = reason
    return result_payload


class _UsageError(Exception):
    """参数解析或用法错误。"""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


class _ArgumentParser(argparse.ArgumentParser):
    """自定义参数解析器，避免测试或解析错误时直接中断进程。"""

    def exit(self, status: int = 0, message: str | None = None) -> None:
        if message:
            sys.stderr.write(message)
        raise _UsageError(message or "", code=status if status != 2 else 1)

    def error(self, message: str) -> None:
        sys.stderr.write(f"用法错误: {message}\n")
        raise _UsageError(message, code=1)


def _build_parser() -> _ArgumentParser:
    parser = _ArgumentParser(description="TG Bot 数据库备份恢复与一致性校验脚本")
    parser.add_argument("--backup", metavar="PATH", help="待恢复的备份文件路径（缺省使用 --dest-dir 中最新备份）")
    parser.add_argument("--dest-dir", default=DEFAULT_BACKUP_DIR, metavar="PATH", help="备份文件所在目录")
    parser.add_argument("--target", metavar="PATH", help="恢复目标数据库路径（必填）")
    parser.add_argument("--source", default=DEFAULT_SOURCE_DB, metavar="PATH", help="用于比对行数的原数据库路径")
    parser.add_argument("--no-compare", action="store_true", help="跳过与源数据库的行数比对")
    parser.add_argument("--require-source-match", action="store_true", help="强制要求恢复副本与在线源数据库行数完全一致（源有增量或不匹配时退出码非0）")
    parser.add_argument("--force", action="store_true", help="允许覆盖已存在的目标文件")
    parser.add_argument("--dry-run", action="store_true", help="预演模式：只打印恢复计划，不执行写操作")
    parser.add_argument("--json", action="store_true", help="Output result in JSON format")
    return parser


def run(argv: list[str] | None = None) -> int:
    """执行恢复 CLI 主流程。

    退出码契约：
      0: 成功（物理恢复成功，包括 dry-run 成功）
      1: 用法错误（包含缺少 --target）
      2: 失败（校验失败、文件不存在、目标冲突、--require-source-match 不符等）
    """
    if argv is None:
        argv = sys.argv[1:]

    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except _UsageError as e:
        return e.code
    except Exception:
        return 1

    if not args.target:
        sys.stderr.write("用法错误: 缺少必填参数 --target\n")
        return 1

    if backup_user is None:
        print("Missing backup_user.py; copy the full ops/ folder.", file=sys.stderr)
        return 2
    try:
        return backup_user.run(lambda: {"code": _restore(args)}, write=not args.dry_run)["code"]
    except backup_user.JobError as exc:
        if args.json:
            print(json.dumps({"ok": False, "reason": str(exc)}))
        else:
            print(f"Restore stopped: {exc}", file=sys.stderr)
        return 2


def _restore(args: argparse.Namespace) -> int:
    if args.backup:
        backup_file: Path | None = Path(args.backup)
    else:
        backup_file = latest_backup(args.dest_dir)

    if backup_file is None:
        err_msg = f"未在备份目录 {args.dest_dir} 中找到有效备份文件"
        if args.json:
            print(json.dumps({"ok": False, "reason": err_msg}, ensure_ascii=False, sort_keys=True))
        else:
            sys.stderr.write(f"错误: {err_msg}\n")
        return 2

    if backup_file.is_file() and not os.access(backup_file, os.R_OK):
        reason = "The backup is unreadable. Check the selected copy and give the data owner read access."
        if args.json:
            print(json.dumps({"ok": False, "reason": reason}))
        else:
            print(reason, file=sys.stderr)
        return 2

    if args.dry_run:
        # 预演模式：只打印计划，不进行任何写操作
        if is_protected_target(args.target):
            err_msg = f"拒绝恢复到生产数据目录：{args.target}"
            if args.json:
                print(json.dumps({"ok": False, "reason": err_msg}, ensure_ascii=False, sort_keys=True))
            else:
                sys.stderr.write(f"错误: {err_msg}\n")
            return 2

        if not backup_file.is_file():
            err_msg = f"备份文件不存在：{backup_file}"
            if args.json:
                print(json.dumps({"ok": False, "reason": err_msg}, ensure_ascii=False, sort_keys=True))
            else:
                sys.stderr.write(f"错误: {err_msg}\n")
            return 2

        # 严格执行快照只读合法性门禁（与物理恢复保持相同门禁：校验完整性与 schema）
        v_bk = verify_restored(backup_file)
        if not v_bk.get("ok"):
            err_msg = f"备份快照校验失败：{v_bk.get('reason')}"
            if args.json:
                print(json.dumps({"ok": False, "reason": err_msg}, ensure_ascii=False, sort_keys=True))
            else:
                sys.stderr.write(f"错误: {err_msg}\n")
            return 2

        if _target_exists(args.target) and not args.force:
            err_msg = f"目标已存在（加 --force 覆盖）：{args.target}"
            if args.json:
                print(json.dumps({"ok": False, "reason": err_msg}, ensure_ascii=False, sort_keys=True))
            else:
                sys.stderr.write(f"错误: {err_msg}\n")
            return 2

        dry_payload = {
            "ok": True,
            "dry_run": True,
            "backup": str(backup_file),
            "target": str(args.target),
            "force": bool(args.force),
            "source": str(args.source) if not args.no_compare else None,
            "require_source_match": bool(args.require_source_match),
        }
        if args.json:
            print(json.dumps(dry_payload, ensure_ascii=False, sort_keys=True))
        else:
            print(f"[dry-run] 将从备份 {backup_file} 恢复到 {args.target} (force={args.force})")
        return 0

    source_path = None if args.no_compare else args.source
    result = restore_backup(
        backup=backup_file,
        target=args.target,
        force=args.force,
        source=source_path,
        require_source_match=args.require_source_match,
    )

    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        if result.get("ok"):
            target_str = result.get("target")
            comp = result.get("compare")
            if comp:
                if comp.get("restored_ok"):
                    print(f"恢复成功: {target_str}，快照与在线源行数比对均一致 (delta={comp.get('delta')})")
                else:
                    print(f"恢复成功: {target_str} (快照一致)；在线源与备份存在增量差异 (delta={comp.get('delta')})")
            else:
                print(f"恢复成功: {target_str}")
        else:
            sys.stderr.write(f"恢复失败: {result.get('reason')}\n")

    return 0 if result.get("ok") else 2


def main(argv: list[str] | None = None) -> int:
    """顶层入口，捕获未处理异常，避免把 traceback 抛给 cron 调度器。"""
    try:
        return run(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 1
    except Exception as exc:
        with contextlib.suppress(Exception):
            sys.stderr.write(f"restore exception: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
