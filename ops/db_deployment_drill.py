#!/usr/bin/env python3
"""TG Bot deployment rollback database compatibility and data retention drill.

Validates:
1. Hot backup before deployment;
2. Candidate forward schema migration and incremental data writes;
3. Data directory retention during rollback to ensure post-deploy writes are preserved;
4. Prior version code compatibility against the forward-migrated database schema.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# Resolve project code root
CURRENT_DIR = Path(__file__).resolve().parent
REPO_ROOT = CURRENT_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.db import Store
from ops.backup_db import backup_database


def drill_database_compatibility_and_retention(
    db_path: str | Path,
    backup_dir: str | Path,
) -> dict[str, Any]:
    """Execute database rollback compatibility and retention drill."""
    db_p = Path(db_path)
    backup_d = Path(backup_dir)
    backup_d.mkdir(parents=True, exist_ok=True)

    # 1. Seed baseline data
    store_v1 = Store(db_p)
    store_v1.messages._add(1001, 101, "Alice", "部署前基线消息 1")  # noqa: SLF001 - a synthetic row for the drill
    store_v1.messages._add(1001, 102, "Bob", "部署前基线消息 2")  # noqa: SLF001 - a synthetic row for the drill
    store_v1.memories.add(1001, "群友 Alice 喜欢红茶", weight=1)
    store_v1.close()

    # 2. Pre-deployment hot backup
    snapshot_path = backup_database(db_p, backup_d)
    snapshot_ok = snapshot_path is not None and snapshot_path.is_file()

    # 3. Simulate candidate version startup and incremental writes (forward schema extension)
    with contextlib.closing(sqlite3.connect(db_p)) as con:
        con.execute("ALTER TABLE messages ADD COLUMN canary_metadata TEXT DEFAULT ''")
        con.execute(
            "CREATE TABLE IF NOT EXISTS candidate_audit_log (id INTEGER PRIMARY KEY, note TEXT)"
        )
        con.execute("INSERT INTO candidate_audit_log (note) VALUES ('候选版本启动审计日志')")
        con.commit()

    # Candidate version writes new messages and memories
    store_candidate = Store(db_p)
    store_candidate.messages._add(1001, 103, "Charlie", "部署期间新写入消息 3")  # noqa: SLF001 - a synthetic row for the drill
    store_candidate.messages._add(1001, 104, "David", "部署期间新写入消息 4")  # noqa: SLF001 - a synthetic row for the drill
    store_candidate.memories.add(1001, "部署期间生成的新记忆", weight=2)
    store_candidate.close()

    # 4. Simulate rollback on health check failure (retaining database file to preserve business data)
    # Verify prior version Store continues to connect and read/write cleanly
    store_rollback = Store(db_p)
    all_messages = store_rollback.messages.recent(1001, limit=50)
    all_texts = [m["text"] for m in all_messages]

    # Execute representative legacy queries and writes to verify backward compatibility
    with contextlib.closing(sqlite3.connect(db_p)) as con:
        con.row_factory = sqlite3.Row
        cur = con.cursor()
        # Legacy query 1: message retrieval (columns: id, chat_id, user_id, name, text, ts)
        rows = cur.execute("SELECT id, chat_id, user_id, name, text, ts FROM messages WHERE chat_id = ? ORDER BY id ASC", (1001,)).fetchall()
        assert len(rows) >= 4, f"旧版查询预期至少 4 条消息，实际获取 {len(rows)}"
        # Legacy query 2: memory retrieval (columns: id, chat_id, content, ts)
        mem_rows = cur.execute("SELECT id, chat_id, content, ts FROM memories WHERE chat_id = ?", (1001,)).fetchall()
        assert len(mem_rows) >= 1, "旧版记忆检索失败"
        # Legacy write: insert with legacy table schema
        cur.execute(
            "INSERT INTO messages (chat_id, user_id, name, text, ts) VALUES (?, ?, ?, ?, ?)",
            (1001, 105, "Eve", "回滚恢复后新写入消息 5", int(time.time())),
        )
        con.commit()

    all_messages_after = store_rollback.messages.recent(1001, limit=50)
    store_rollback.close()
    all_texts_after = [m["text"] for m in all_messages_after]
    store_rollback.close()

    # 5. Verify SQLite integrity
    with contextlib.closing(sqlite3.connect(db_p)) as con_check:
        integ = con_check.execute("PRAGMA integrity_check;").fetchall()
        integrity_ok = len(integ) == 1 and str(integ[0][0]).strip().lower() == "ok"

    # 6. Assert results
    baseline_preserved = (
        "部署前基线消息 1" in all_texts and "部署前基线消息 2" in all_texts
    )
    post_deploy_preserved = (
        "部署期间新写入消息 3" in all_texts and "部署期间新写入消息 4" in all_texts
    )
    post_rollback_write_ok = "回滚恢复后新写入消息 5" in all_texts_after

    drill_success = bool(
        snapshot_ok
        and integrity_ok
        and baseline_preserved
        and post_deploy_preserved
        and post_rollback_write_ok
    )

    return {
        "ok": drill_success,
        "snapshot_created": snapshot_ok,
        "snapshot_path": str(snapshot_path) if snapshot_path else None,
        "integrity_ok": integrity_ok,
        "baseline_preserved": baseline_preserved,
        "post_deploy_preserved": post_deploy_preserved,
        "post_rollback_write_ok": post_rollback_write_ok,
        "total_messages": len(all_messages_after),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="TG Bot deployment database compatibility drill")
    parser.add_argument("--db", default=None, help="Database file path (defaults to temporary path)")
    parser.add_argument("--backup-dir", default=None, help="Backup directory (defaults to temporary directory)")
    parser.add_argument("--json", action="store_true", help="Output drill results in JSON format")
    args = parser.parse_args()

    if args.db and args.backup_dir:
        result = drill_database_compatibility_and_retention(args.db, args.backup_dir)
    else:
        with tempfile.TemporaryDirectory(prefix="drill_db_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            db_target = Path(args.db) if args.db else tmp_path / "bot.db"
            backup_target = Path(args.backup_dir) if args.backup_dir else tmp_path / "backups"
            result = drill_database_compatibility_and_retention(db_target, backup_target)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status_desc = "PASS" if result["ok"] else "FAIL"
        print(f"Database compatibility and retention drill complete: status={status_desc}, total_messages={result['total_messages']}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
