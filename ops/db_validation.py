#!/usr/bin/env python3
"""TG Bot database schema and integrity validation module.

Consolidates SQLite database validation logic across backup and recovery pipelines:
1. Integrity check: executes PRAGMA integrity_check.
2. Base table verification: ensures core tables (messages, memories, etc.) exist, blocking empty or foreign databases.
3. Required columns verification: verifies presence of non-forward-migratable columns:
   - messages: id, chat_id, user_id, name, text, kind, ts
   - memories: id, chat_id, content, weight, ts
4. FTS and bigram synchronization: verifies memories_fts trigger and index synchronization via in-memory native check.
5. Missing table comparison: uses explicit error states preventing pseudo-pass arithmetic on missing tables (-1 minus -1).

Architecture role boundaries:
- Store (app/db/store.py): handles application runtime forward migration.
- db_validation (ops/db_validation.py): handles disaster recovery and offline verification in read-only mode.
"""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import stat
import time
import uuid
from pathlib import Path
from typing import Any

try:
    from ops import sandbox_paths  # type: ignore
except ImportError:
    import sandbox_paths  # type: ignore


class QuarantineError(RuntimeError):
    """An owned artifact could not be atomically retired; retain it and stop."""

def quarantine_root(owner_file: str | Path) -> Path:
    """Locate the project temporary container for source or deployed ops."""
    owner = Path(owner_file).resolve()
    if owner.parent.name != "ops":
        raise QuarantineError("quarantine owner must be an ops module")
    repo = owner.parent.parent
    if repo == Path(repo.anchor):
        raise QuarantineError("refuse a filesystem-root project")
    override = os.environ.get("TEST_TMPDIR") or os.environ.get("BOT_TEST_TMP_ROOT")
    if override:
        try:
            sandbox_paths.verify_sandbox_ownership(override, source_root=repo)
            return Path(override).resolve() / "trashbin"
        except sandbox_paths.SandboxError as exc:
            raise QuarantineError(
                f"test temporary root is outside project temporary container: {exc}"
            ) from exc
    containers = [p for p in (repo, *repo.parents) if p.name == "000 temp"]
    if containers:
        container = containers[0]
    elif repo.parent.name == "05 output":
        container = repo.parent.parent / "000 temp"
    else:
        container = repo / "000 temp"
    container = container.resolve()
    return container / "trashbin"

def quarantine_file(p: str | Path, prefix: str = "failed", *, owner_file: str | Path = __file__) -> Path | None:
    """Move one owned regular artifact once; never retry, overwrite or delete."""
    source = Path(p)
    try:
        info = source.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise QuarantineError("refuse a non-regular quarantine source")
    source = source.resolve(strict=True)
    root = quarantine_root(owner_file)
    try:
        root.mkdir(parents=True, exist_ok=True)
        root = root.resolve(strict=True)
        if prefix not in TRASH_PREFIXES:
            # purge_trash deletes by these prefixes: a file with another one would stay with no limit.
            raise QuarantineError("invalid quarantine prefix")
        destination = root / (source.name + "." + prefix + "-" + uuid.uuid4().hex)
        if destination.exists() or destination.is_symlink():
            raise QuarantineError("quarantine destination already exists")
        os.rename(source, destination)
    except OSError as exc:
        raise QuarantineError("atomic quarantine failed; source retained: " + str(source)) from exc
    # The time of the move: purge_trash counts the days in the trash folder from it.
    with contextlib.suppress(OSError):
        os.utime(destination, None)
    return destination

# A quarantined file stays in the trash folder for this many days.
TRASH_KEEP_DAYS = 7
# The prefixes that the backup and restore programs give to quarantine_file.
TRASH_PREFIXES = ("failed", "leftover", "pruned", "quarantined", "retired", "verify")
# The name that quarantine_file gives: <name>.<prefix>-<32 hex digits>.
_TRASH_NAME_RE = re.compile(r".+\.(?:" + "|".join(TRASH_PREFIXES) + r")-[0-9a-f]{32}")


def purge_trash(
    owner_file: str | Path = __file__,
    *,
    now: float | None = None,
    keep_days: float = TRASH_KEEP_DAYS,
    dry_run: bool = False,
) -> tuple[list[str], list[str]]:
    """Delete the quarantined files that have been in the trash folder for more than `keep_days`.

    A retired backup is a full copy of the database, so it keeps data that /forgetme
    deleted. The trash folder holds evidence for a short time; it is not a second archive.

    Only regular files directly in the trash folder with a quarantine name are deleted.
    The age is the mtime, which quarantine_file sets to the time of the move; a change
    of owner or mode does not reset it. With `dry_run` nothing is deleted.

    Returns (the deleted names, the names that are over the limit and cannot be deleted).
    """
    root = quarantine_root(owner_file)
    limit = (time.time() if now is None else float(now)) - float(keep_days) * 86400
    try:
        if not root.is_dir():
            return [], []
        entries = sorted(root.iterdir())
    except OSError as exc:
        raise QuarantineError("the trash folder cannot be read: " + str(root)) from exc
    removed: list[str] = []
    stuck: list[str] = []
    for entry in entries:
        try:
            info = entry.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode) or not _TRASH_NAME_RE.fullmatch(entry.name) or info.st_mtime > limit:
            continue
        if not dry_run:
            try:
                entry.unlink()
            except OSError:
                stuck.append(entry.name)
                continue
        removed.append(entry.name)
    return removed, stuck


# Core required tables present in all compatible TG Bot databases
REQUIRED_CORE_TABLES: tuple[str, ...] = ("messages", "memories")

# Core non-forward-migratable required columns that cannot be added automatically by migrations
CORE_TABLE_REQUIRED_COLUMNS: dict[str, set[str]] = {
    "messages": {"id", "chat_id", "user_id", "name", "text", "kind", "ts"},
    "memories": {"id", "chat_id", "content", "weight", "ts"},
}

# Comprehensive known business tables list
ALL_KNOWN_TABLES: tuple[str, ...] = (
    "messages",
    "profiles",
    "memories",
    "memory_grams",
    "stickers",
    "counters",
    "media_cache",
    "plans",
    "moods",
    "llm_calls",
    "summaries",
    "reactions",
    "sticker_sends",
)

# Tables tracked for restore comparison
RESTORE_TABLES: tuple[str, ...] = ("messages", "memories", "memory_grams", "llm_calls")

__all__ = [
    "ALL_KNOWN_TABLES",
    "CORE_TABLE_REQUIRED_COLUMNS",
    "REQUIRED_CORE_TABLES",
    "RESTORE_TABLES",
    "check_sqlite_integrity",
    "get_table_counts",
    "safe_compare_counts",
    "validate_tg_bot_schema",
]


def check_sqlite_integrity(con: sqlite3.Connection) -> tuple[bool, str]:
    """Execute PRAGMA integrity_check to verify SQLite file integrity."""
    try:
        cur = con.cursor()
        rows = cur.execute("PRAGMA integrity_check;").fetchall()
        cur.close()
        if len(rows) == 1 and str(rows[0][0]).strip().lower() == "ok":
            return True, "ok"
        detail = "; ".join(str(r[0]) for r in rows)
        return False, detail or "Integrity check did not return ok"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def validate_tg_bot_schema(
    con: sqlite3.Connection,
    *,
    check_columns: bool = True,
    check_sync: bool = True,
) -> dict[str, Any]:
    """Strictly validate whether database connection represents a compatible TG Bot database."""
    reasons: list[str] = []

    # 1. Integrity check
    integ_ok, integ_msg = check_sqlite_integrity(con)
    if not integ_ok:
        reasons.append(f"Integrity check failed (完整性校验失败): {integ_msg}")

    # 2. Read all user data tables
    cur = con.cursor()
    cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
    )
    all_tables = [r[0] for r in cur.fetchall()]
    table_count = len(all_tables)

    if table_count == 0:
        reasons.append("数据库无表结构（空库）")

    # 3. Core required tables check
    missing_core = [t for t in REQUIRED_CORE_TABLES if t not in all_tables]
    if missing_core:
        reasons.append(f"缺少TG Bot核心表: {missing_core}")

    # 4. Core table required columns check
    missing_cols: dict[str, list[str]] = {}
    if check_columns:
        for tbl, req_cols in CORE_TABLE_REQUIRED_COLUMNS.items():
            if tbl in all_tables:
                cur.execute(f"PRAGMA table_info({tbl});")
                existing_cols = {r[1] for r in cur.fetchall()}
                diff = sorted(req_cols - existing_cols)
                if diff:
                    missing_cols[tbl] = diff
                    reasons.append(f"数据表 '{tbl}' 缺少必要列: {diff}")

    # 5. FTS / bigram synchronization check
    fts_sync_ok = True
    grams_sync_ok = True
    if check_sync and "memories" in all_tables:
        cur.execute("SELECT count(*) FROM memories;")
        m_row = cur.fetchone()
        mem_cnt = int(m_row[0]) if m_row else 0

        # If memories_fts exists, verify triggers and index
        if "memories_fts" in all_tables:
            cur.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'memories_fts%';"
            )
            triggers = {r[0] for r in cur.fetchall()}
            expected_triggers = {"memories_fts_ai", "memories_fts_ad", "memories_fts_au"}
            missing_trig = expected_triggers - triggers
            if missing_trig:
                fts_sync_ok = False
                reasons.append(f"memories_fts 缺少触发器: {sorted(missing_trig)}")

            # Verify full synchronization between FTS index and memories rows
            if mem_cnt > 0:
                # 检查 FTS5 shadow 表 memories_fts_docsize（若存在，校验行数）
                cur.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories_fts_docsize';"
                )
                has_docsize = cur.fetchone() is not None
                if has_docsize:
                    cur.execute("SELECT count(*) FROM memories_fts_docsize;")
                    doc_row = cur.fetchone()
                    doc_cnt = int(doc_row[0]) if doc_row else 0
                    if doc_cnt != mem_cnt:
                        fts_sync_ok = False
                        missing_cnt = mem_cnt - doc_cnt
                        reasons.append(
                            f"memories_fts 索引脱节: memories 共 {mem_cnt} 行，但 FTS 索引 shadow 表仅有 {doc_cnt} 行 (缺失 {missing_cnt} 行)"
                        )

                # Perform native FTS5 integrity-check on private in-memory copy (:memory:):
                # 1. Avoid writing FTS statements to live database;
                # 2. Independent of tokenizer (supports trigram, unicode61, etc.);
                # 3. Covers all records without LIMIT blind spots;
                # 4. Supports markdown, special characters, and unicode text.
                mem_con = sqlite3.connect(":memory:")
                try:
                    if getattr(con, "in_transaction", False):
                        with contextlib.suppress(Exception):
                            con.commit()
                    con.backup(mem_con)
                    mem_con.execute(
                        "INSERT INTO memories_fts(memories_fts, rank) VALUES('integrity-check', 1);"
                    )
                except sqlite3.DatabaseError as exc:
                    fts_sync_ok = False
                    reasons.append(f"memories_fts 索引完整性校验失败: {exc}")
                except Exception as exc:
                    fts_sync_ok = False
                    reasons.append(f"memories_fts 索引校验异常: {exc}")
                finally:
                    mem_con.close()

        # 若存在 memory_grams 索引表，校验其与 memories 活跃行的同步状态
        # 根据 Store 业务设计：memory_grams 仅对 live 行（superseded = 0）建立两字倒排索引
        if "memory_grams" in all_tables and mem_cnt > 0:
            cur.execute("PRAGMA table_info(memories);")
            mem_cols = {r[1] for r in cur.fetchall()}
            if "superseded" in mem_cols:
                cur.execute(
                    "SELECT count(*) FROM memories WHERE COALESCE(superseded, 0) = 0 AND length(COALESCE(content, '')) >= 2;"
                )
            else:
                cur.execute(
                    "SELECT count(*) FROM memories WHERE length(COALESCE(content, '')) >= 2;"
                )
            live_eligible_cnt = int(cur.fetchone()[0])

            cur.execute("SELECT count(*) FROM memory_grams;")
            g_row = cur.fetchone()
            gram_cnt = int(g_row[0]) if g_row else 0

            # 仅当存在活跃且长度满足条件的记忆时，memory_grams 为 0 才判定为未同步
            # 全 superseded 或记忆长度均小于 2 时，memory_grams 为 0 属于合法业务状态
            if live_eligible_cnt > 0 and gram_cnt == 0:
                grams_sync_ok = False
                reasons.append(
                    f"memory_grams 表未同步 (活跃可索引记忆={live_eligible_cnt}, memory_grams=0)"
                )

    cur.close()
    ok = len(reasons) == 0
    return {
        "ok": ok,
        "reason": "; ".join(reasons) if reasons else "ok",
        "integrity_ok": integ_ok,
        "tables": all_tables,
        "table_count": table_count,
        "missing_core_tables": missing_core,
        "missing_columns": missing_cols,
        "fts_sync_ok": fts_sync_ok,
        "grams_sync_ok": grams_sync_ok,
        "reasons": reasons,
    }


def get_table_counts(
    con: sqlite3.Connection,
    tables: tuple[str, ...] = RESTORE_TABLES,
) -> dict[str, int]:
    """安全统计指定数据表的行数，表不存在返回 -1。"""
    counts: dict[str, int] = {}
    cur = con.cursor()
    for tbl in tables:
        try:
            r = cur.execute(f"SELECT count(*) FROM {tbl};").fetchone()
            counts[tbl] = int(r[0]) if r is not None else -1
        except sqlite3.OperationalError:
            counts[tbl] = -1
    cur.close()
    return counts


def safe_compare_counts(
    src_counts: dict[str, int],
    res_counts: dict[str, int],
    tables: tuple[str, ...] = RESTORE_TABLES,
) -> dict[str, Any]:
    """安全比对两库表行数，缺失表记入 missing_tables 且不参与数字相减。

    避免 (-1) - (-1) == 0 伪成功问题。
    """
    delta: dict[str, int | None] = {}
    missing_tables: list[str] = []

    for tbl in tables:
        s_cnt = src_counts.get(tbl, -1)
        r_cnt = res_counts.get(tbl, -1)
        if s_cnt < 0 or r_cnt < 0:
            missing_tables.append(tbl)
            delta[tbl] = None
        else:
            delta[tbl] = r_cnt - s_cnt

    matched = bool(not missing_tables and all(delta.get(t) == 0 for t in tables))
    result: dict[str, Any] = {
        "source": src_counts,
        "restored": res_counts,
        "delta": delta,
        "missing_tables": missing_tables,
        "restored_ok": matched,
    }
    if missing_tables:
        result["reason"] = f"比对失败：缺少必需表 {missing_tables}，不参与行数相减"
    elif not matched:
        result["reason"] = f"表行数比对不一致: delta={delta}"
    else:
        result["reason"] = ""
    return result
