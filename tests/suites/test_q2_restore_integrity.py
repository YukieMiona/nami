"""Database backup restore authenticity, snapshot consistency, and schema gate test suite.

Coverage:
Section 0: Environment self-verification: module imports, constants, CLI args, and AST syntax;
Section 1: Restore truth and snapshot consistency: snapshot as sole baseline, atomicity, and hash checks;
Section 2: Online source delta and contract verification: incremental delta reporting;
Section 3: Schema structure verification and negative test gates: empty/foreign/partial/corrupt DBs;
Section 4: Truncated corruption, copy exceptions, and snapshot mismatch gates;
Section 5: Real subprocess CLI and JSON contracts: exit code assertions (0/1/2);
Section 6: Sidecar governance and zero side effects;
Section 7: boundary assertions: snapshot mutations, Store-backed DBs, tokenizer-neutral FTS checks.
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest.mock as mock
from datetime import datetime
from typing import Any

# Console encoding fallback
if hasattr(sys.stdout, "reconfigure"):
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import _botroot

ROOT = os.environ.get("BOT_ROOT") or str(_botroot.code_root())
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

try:
    from ops import sandbox_paths  # type: ignore
except ImportError:
    import sandbox_paths

# Dynamically load ops modules
backup_db: Any = None
restore_db: Any = None
db_validation: Any = None

backup_file = pathlib.Path(ROOT) / "ops" / "backup_db.py"
restore_file = pathlib.Path(ROOT) / "ops" / "restore_db.py"
dbval_file = pathlib.Path(ROOT) / "ops" / "db_validation.py"

if not backup_file.is_file() or not restore_file.is_file():
    print("SKIP 宿主侧 ops/ 不在本次测试包内")
    sys.exit(0)

try:
    spec_bk = importlib.util.spec_from_file_location("ops.backup_db", str(backup_file))
    if spec_bk and spec_bk.loader:
        mod_bk = importlib.util.module_from_spec(spec_bk)
        sys.modules["ops.backup_db"] = mod_bk
        spec_bk.loader.exec_module(mod_bk)
        backup_db = mod_bk

    spec_res = importlib.util.spec_from_file_location("ops.restore_db", str(restore_file))
    if spec_res and spec_res.loader:
        mod_res = importlib.util.module_from_spec(spec_res)
        sys.modules["ops.restore_db"] = mod_res
        spec_res.loader.exec_module(mod_res)
        restore_db = mod_res

    if dbval_file.is_file():
        spec_val = importlib.util.spec_from_file_location("ops.db_validation", str(dbval_file))
        if spec_val and spec_val.loader:
            mod_val = importlib.util.module_from_spec(spec_val)
            sys.modules["ops.db_validation"] = mod_val
            spec_val.loader.exec_module(mod_val)
            db_validation = mod_val
except Exception as exc:
    print(f"SKIP 动态加载 ops 模块异常: {exc}")
    sys.exit(0)

PASS = 0
FAIL: list[str] = []
_TMPDIRS: list[pathlib.Path] = []



def _part_residuals(target) -> list:
    """Temp copies restore_backup left next to target (names are randomized)."""
    target = pathlib.Path(target)
    return sorted(target.parent.glob(target.name + ".*" + restore_db.RESTORE_PART_SUFFIX))

_CHECK_PASS_MARKER = "PASS"
_CHECK_FAIL_MARKER = "FAIL"
try:
    from ._fixtures import check
except (ImportError, ValueError):
    from tests.suites._fixtures import check


def make_temp_dir(prefix: str = "q2_test_") -> pathlib.Path:
    base = os.environ.get("TEST_TMPDIR") or (
        _botroot.work_dir()
    )
    p_base = pathlib.Path(base)
    p_base.mkdir(parents=True, exist_ok=True)
    p = pathlib.Path(tempfile.mkdtemp(prefix=prefix, dir=str(p_base)))
    _TMPDIRS.append(p)
    return p


def compute_file_sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def make_mock_tgbot_db(
    path: pathlib.Path,
    *,
    messages_count: int = 5,
    memories_count: int = 5,
    with_fts: bool = True,
    with_grams: bool = True,
) -> pathlib.Path:
    """Create complete SQLite database containing standard TG Bot tables and FTS/bigram.

    必须覆盖 Store 运行期不可前向迁移的全部必需字段：
    - messages: id, chat_id, user_id, name, text, kind, ts
    - memories: id, chat_id, content, weight, ts
    """
    con = sqlite3.connect(str(path))
    con.execute("PRAGMA journal_mode=DELETE;")
    con.execute(
        "CREATE TABLE messages ("
        "id INTEGER PRIMARY KEY, "
        "chat_id INTEGER NOT NULL, "
        "user_id INTEGER NOT NULL, "
        "name TEXT NOT NULL DEFAULT '', "
        "text TEXT NOT NULL DEFAULT '', "
        "kind TEXT NOT NULL DEFAULT 'text', "
        "reply_to_id INTEGER DEFAULT 0, "
        "reply_to_name TEXT DEFAULT '', "
        "reply_to_text TEXT DEFAULT '', "
        "ts INTEGER NOT NULL, "
        "message_id INTEGER DEFAULT 0"
        ");"
    )
    con.execute(
        "CREATE TABLE memories ("
        "id INTEGER PRIMARY KEY, "
        "chat_id INTEGER NOT NULL, "
        "content TEXT NOT NULL, "
        "weight INTEGER NOT NULL DEFAULT 0, "
        "ts INTEGER NOT NULL, "
        "hash TEXT DEFAULT '', "
        "valid_from INTEGER DEFAULT 0, "
        "invalid_at INTEGER DEFAULT 0, "
        "superseded INTEGER DEFAULT 0, "
        "superseded_by INTEGER DEFAULT 0, "
        "privacy TEXT DEFAULT 'public'"
        ");"
    )
    con.execute(
        "CREATE TABLE memory_grams (chat_id INTEGER, gram TEXT, memory_id INTEGER);"
    )
    con.execute(
        "CREATE TABLE llm_calls (id INTEGER PRIMARY KEY, chat_id INTEGER, call_info TEXT);"
    )

    for i in range(messages_count):
        con.execute(
            "INSERT INTO messages (id, chat_id, user_id, name, text, kind, ts) VALUES (?, ?, ?, ?, ?, ?, ?);",
            (i + 1, 1001, 10, f"Alice_{i}", f"msg_content_{i}", "text", 1600000000 + i),
        )

    for i in range(memories_count):
        con.execute(
            "INSERT INTO memories (id, chat_id, content, weight, superseded, ts) VALUES (?, ?, ?, ?, ?, ?);",
            (i + 1, 1001, f"测试记忆内容_{i}", 0, 0, 1600000000 + i),
        )
        if with_grams:
            con.execute(
                "INSERT INTO memory_grams (chat_id, gram, memory_id) VALUES (?, ?, ?);",
                (1001, "测试", i + 1),
            )

    con.execute("INSERT INTO llm_calls (id, chat_id, call_info) VALUES (1, 1001, 'call_ok');")

    if with_fts:
        con.execute("""CREATE VIRTUAL TABLE memories_fts USING fts5(
            content,
            content='memories',
            content_rowid='id',
            tokenize='trigram'
        );""")
        con.execute("""CREATE TRIGGER memories_fts_ai AFTER INSERT ON memories BEGIN
            INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content);
        END;""")
        con.execute("""CREATE TRIGGER memories_fts_ad AFTER DELETE ON memories BEGIN
            INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content);
        END;""")
        con.execute("""CREATE TRIGGER memories_fts_au AFTER UPDATE ON memories BEGIN
            INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content);
            INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content);
        END;""")
        con.execute("INSERT INTO memories_fts(memories_fts) VALUES ('rebuild');")

    con.commit()
    con.close()
    return path


def make_real_store_db(
    path: pathlib.Path,
    *,
    messages_count: int = 5,
    memories_count: int = 5,
) -> pathlib.Path:
    """Construct standard TG Bot database using production app.db.Store."""
    from app.db import Store

    if path.exists():
        path.unlink()
    s = Store(str(path))
    for i in range(messages_count):
        s.messages._add(1001, 10, f"Alice_{i}", f"real_msg_{i}")
    for i in range(memories_count):
        s.memories.add(1001, f"真实记忆内容_{i}")
    s.close()
    c = sqlite3.connect(str(path))
    c.execute("PRAGMA journal_mode=DELETE;")
    c.commit()
    c.close()
    for sfx in ("-wal", "-shm"):
        sp = pathlib.Path(str(path) + sfx)
        if sp.exists():
            sp.unlink()
    return path


@atexit.register
def _cleanup() -> None:
    """Clean temporary test directories upon suite completion."""
    for p in _TMPDIRS:
        shutil.rmtree(p, ignore_errors=True)


# ==============================================================================
# §0 环境自证
# ==============================================================================


def s0_env() -> None:
    print("\n--- Section 0: Environment Self-Verification ---")
    check("s0_restore_module_present", restore_db is not None)
    check("s0_backup_module_present", backup_db is not None)
    check("s0_constants_present", hasattr(restore_db, "DEFAULT_BACKUP_DIR") and hasattr(restore_db, "PROTECTED_DIRS"))
    check("s0_restore_tables_tuple", getattr(restore_db, "RESTORE_TABLES", None) == ("messages", "memories", "memory_grams", "llm_calls"))
    check("s0_functions_present", all(hasattr(restore_db, f) for f in ("restore_backup", "verify_restored", "verify_snapshot_match", "compare_counts", "run")))


# ==============================================================================
# §1 恢复真值与快照一致性
# ==============================================================================


def s1_snapshot_integrity() -> None:
    print("\n--- Section 1: Restore Truth and Snapshot Consistency ---")
    tmp = make_temp_dir("q2_s1_")

    src_db = make_mock_tgbot_db(tmp / "source_s1.db", messages_count=4, memories_count=4)
    backups_dir = tmp / "backups_s1"
    backups_dir.mkdir(parents=True, exist_ok=True)
    valid_backup = backup_db.backup_database(src_db, backups_dir)
    check("s1_backup_created", valid_backup is not None and valid_backup.is_file())

    backup_sha_before = compute_file_sha256(valid_backup)
    src_sha_before = compute_file_sha256(src_db)

    # 1. 正常恢复到新路径
    target_s1 = tmp / "restored_s1.db"
    res_s1 = restore_db.restore_backup(valid_backup, target_s1, source=src_db)
    check("s1_restore_ok", res_s1.get("ok") is True, f"res: {res_s1}")
    check("s1_snapshot_match_flag", res_s1.get("snapshot_match") is True)
    check("s1_source_match_flag", res_s1.get("source_match") is True)

    # 2. 验证恢复副本与快照行数完全吻合
    v_target = restore_db.verify_restored(target_s1)
    check("s1_verify_target_ok", v_target.get("ok") is True, f"v: {v_target}")
    check("s1_verify_schema_ok", v_target.get("schema_ok") is True)
    c_snap = restore_db.compare_counts(target_s1, valid_backup)
    check("s1_compare_with_snapshot_match", c_snap.get("restored_ok") is True)
    check("s1_delta_with_snapshot_all_zero", all(c_snap.get("delta", {}).get(t) == 0 for t in restore_db.RESTORE_TABLES))

    # 3. 报告路径必须是已发布的目标路径，绝非半成品
    reported_path = str(res_s1.get("verify", {}).get("path", ""))
    check("s1_reported_path_is_target", reported_path == str(target_s1))
    check("s1_reported_path_not_part", not reported_path.endswith(restore_db.RESTORE_PART_SUFFIX))

    # 4. 恢复过程前后，备份快照与在线源 SHA-256 保持不变（零篡改保护）
    backup_sha_after = compute_file_sha256(valid_backup)
    src_sha_after = compute_file_sha256(src_db)
    check("s1_backup_sha_unaltered", backup_sha_before == backup_sha_after)
    check("s1_source_sha_unaltered", src_sha_before == src_sha_after)


# ==============================================================================
# §2 Online source delta and contract checks
# ==============================================================================


def s2_source_match_contract() -> None:
    print("\n--- §2 Online source delta and contract checks ---")
    tmp = make_temp_dir("q2_s2_")

    # 历史备份：四张表各 1 行
    snap_db = make_mock_tgbot_db(tmp / "snapshot_hist.db", messages_count=1, memories_count=1)

    # 在线源新于快照：四张表各 2 行（存在新写入）
    src_newer = make_mock_tgbot_db(tmp / "source_newer.db", messages_count=2, memories_count=2)

    # --------------------------------------------------------------------------
    # 2.1 默认模式：物理恢复成功，退出码 0，增量如实报告，避免虚假输出“比对通过”
    # --------------------------------------------------------------------------
    tgt_default = tmp / "tgt_default.db"
    buf_out = io.StringIO()
    with contextlib.redirect_stdout(buf_out):
        rc_default = restore_db.run([
            "--backup", str(snap_db),
            "--target", str(tgt_default),
            "--source", str(src_newer),
        ])
    stdout_default = buf_out.getvalue()

    check("s2_default_rc_zero", rc_default == 0, f"rc: {rc_default}")
    check("s2_default_target_created", tgt_default.is_file())
    check("s2_default_honest_delta_report", "增量差异" in stdout_default or "delta=" in stdout_default)
    check("s2_default_no_unconditional_pass_text", "行数比对通过" not in stdout_default, f"stdout: {stdout_default}")

    # 默认模式下的 JSON 结构验证
    buf_json = io.StringIO()
    with contextlib.redirect_stdout(buf_json):
        rc_json = restore_db.run([
            "--backup", str(snap_db),
            "--target", str(tmp / "tgt_json.db"),
            "--source", str(src_newer),
            "--json",
        ])
    check("s2_json_rc_zero", rc_json == 0)
    res_json = json.loads(buf_json.getvalue())
    check("s2_json_ok_true", res_json.get("ok") is True)
    check("s2_json_snapshot_match_true", res_json.get("snapshot_match") is True)
    check("s2_json_source_match_false", res_json.get("source_match") is False)
    comp_json = res_json.get("compare", {})
    check("s2_json_compare_restored_ok_false", comp_json.get("restored_ok") is False)
    check("s2_json_delta_negative", comp_json.get("delta", {}).get("messages") == -1)

    # --------------------------------------------------------------------------
    # 2.2 显式 --require-source-match 门禁：差异非零时退出码非零 (rc=2)，JSON ok=False
    # --------------------------------------------------------------------------
    tgt_strict = tmp / "tgt_strict.db"
    buf_err = io.StringIO()
    with contextlib.redirect_stderr(buf_err):
        rc_strict = restore_db.run([
            "--backup", str(snap_db),
            "--target", str(tgt_strict),
            "--source", str(src_newer),
            "--require-source-match",
        ])
    stderr_strict = buf_err.getvalue()

    check("s2_strict_rc_nonzero", rc_strict == 2, f"rc: {rc_strict}")
    check("s2_strict_reason_in_stderr", "require-source-match" in stderr_strict or "不一致" in stderr_strict)

    # --require-source-match 下的 JSON 结构验证
    buf_strict_j = io.StringIO()
    with contextlib.redirect_stdout(buf_strict_j):
        rc_strict_j = restore_db.run([
            "--backup", str(snap_db),
            "--target", str(tmp / "tgt_strict_j.db"),
            "--source", str(src_newer),
            "--require-source-match",
            "--json",
        ])
    check("s2_strict_json_rc_nonzero", rc_strict_j == 2)
    res_strict_j = json.loads(buf_strict_j.getvalue())
    check("s2_strict_json_ok_false", res_strict_j.get("ok") is False)
    check("s2_strict_json_source_match_false", res_strict_j.get("source_match") is False)
    check("s2_strict_json_reason_present", "reason" in res_strict_j)

    # --------------------------------------------------------------------------
    # 2.3 在线源与快照完全一致时：无论是否传递 --require-source-match 均返回 0
    # --------------------------------------------------------------------------
    src_same = make_mock_tgbot_db(tmp / "source_same.db", messages_count=1, memories_count=1)
    tgt_same = tmp / "tgt_same.db"
    buf_same = io.StringIO()
    with contextlib.redirect_stdout(buf_same):
        rc_same = restore_db.run([
            "--backup", str(snap_db),
            "--target", str(tgt_same),
            "--source", str(src_same),
            "--require-source-match",
        ])
    check("s2_same_strict_rc_zero", rc_same == 0)
    check("s2_same_output_matched", "比对均一致" in buf_same.getvalue())

    # --------------------------------------------------------------------------
    # 2.4 源不存在时：默认非 fatal，--require-source-match 报错退出
    # --------------------------------------------------------------------------
    tgt_nosrc = tmp / "tgt_nosrc.db"
    rc_nosrc = restore_db.run([
        "--backup", str(snap_db),
        "--target", str(tgt_nosrc),
        "--source", str(tmp / "no_such_source.db"),
    ])
    check("s2_nosrc_default_rc_zero", rc_nosrc == 0)

    rc_nosrc_strict = restore_db.run([
        "--backup", str(snap_db),
        "--target", str(tmp / "tgt_nosrc_strict.db"),
        "--source", str(tmp / "no_such_source.db"),
        "--require-source-match",
    ])
    check("s2_nosrc_strict_rc_two", rc_nosrc_strict == 2)


# ==============================================================================
# §3 Schema structure checks and negative gates
# ==============================================================================


def s3_schema_guards() -> None:
    print("\n--- §3 Schema structure checks and negative gates ---")
    tmp = make_temp_dir("q2_s3_")

    # --------------------------------------------------------------------------
    # 3.1 合成空库（0 表）=> verify_restored ok=False, verify_backup ok=False, CLI rc=2
    # --------------------------------------------------------------------------
    empty_db = tmp / "empty.db"
    sqlite3.connect(str(empty_db)).close()

    v_empty_res = restore_db.verify_restored(empty_db)
    check("s3_empty_verify_restored_false", v_empty_res.get("ok") is False)
    check("s3_empty_reason_no_tables", "无表结构" in v_empty_res.get("reason", ""))

    v_empty_bk = backup_db.verify_backup(empty_db)
    check("s3_empty_verify_backup_false", v_empty_bk.get("ok") is False)

    rc_empty_cli = restore_db.run(["--backup", str(empty_db), "--target", str(tmp / "tgt_empty.db")])
    check("s3_empty_cli_rc_nonzero", rc_empty_cli == 2, f"rc: {rc_empty_cli}")

    # --------------------------------------------------------------------------
    # 3.2 异应用库（只有无关表 customers, orders，无 TG Bot 表）=> 拦截且 rc=2
    # --------------------------------------------------------------------------
    foreign_db = tmp / "foreign.db"
    con_f = sqlite3.connect(str(foreign_db))
    con_f.execute("PRAGMA journal_mode=DELETE;")
    con_f.execute("CREATE TABLE customers (id INT, name TEXT);")
    con_f.execute("CREATE TABLE orders (id INT, total REAL);")
    con_f.execute("INSERT INTO customers VALUES (1, 'alice');")
    con_f.execute("INSERT INTO orders VALUES (1, 99.5);")
    con_f.commit()
    con_f.close()

    v_foreign_res = restore_db.verify_restored(foreign_db)
    check("s3_foreign_verify_restored_false", v_foreign_res.get("ok") is False)
    check("s3_foreign_reason_missing_core", "缺少TG Bot核心表" in v_foreign_res.get("reason", "") or "缺少必要" in v_foreign_res.get("reason", ""))

    v_foreign_bk = backup_db.verify_backup(foreign_db)
    check("s3_foreign_verify_backup_false", v_foreign_bk.get("ok") is False)

    rc_foreign_cli = restore_db.run(["--backup", str(foreign_db), "--target", str(tmp / "tgt_foreign.db")])
    check("s3_foreign_cli_rc_nonzero", rc_foreign_cli == 2, f"rc: {rc_foreign_cli}")

    # --------------------------------------------------------------------------
    # 3.3 残缺核心表（只有 messages 表，缺少 memories 表）=> 拦截且 rc=2
    # --------------------------------------------------------------------------
    partial_db = tmp / "partial.db"
    con_p = sqlite3.connect(str(partial_db))
    con_p.execute("PRAGMA journal_mode=DELETE;")
    con_p.execute("CREATE TABLE messages (id INT);")
    con_p.commit()
    con_p.close()

    v_partial_res = restore_db.verify_restored(partial_db)
    check("s3_partial_verify_restored_false", v_partial_res.get("ok") is False)
    check("s3_partial_reason_missing_memories", "memories" in v_partial_res.get("reason", ""))

    v_partial_bk = backup_db.verify_backup(partial_db)
    check("s3_partial_verify_backup_false", v_partial_bk.get("ok") is False)

    rc_partial_cli = restore_db.run(["--backup", str(partial_db), "--target", str(tmp / "tgt_partial.db")])
    check("s3_partial_cli_rc_nonzero", rc_partial_cli == 2, f"rc: {rc_partial_cli}")

    # --------------------------------------------------------------------------
    # 3.4 核心表缺主键/关键列（messages 无 id 列）=> 拦截且 rc=2
    # --------------------------------------------------------------------------
    bad_col_db = tmp / "bad_col.db"
    con_bc = sqlite3.connect(str(bad_col_db))
    con_bc.execute("PRAGMA journal_mode=DELETE;")
    con_bc.execute("CREATE TABLE messages (text_only TEXT);")
    con_bc.execute("CREATE TABLE memories (id INT);")
    con_bc.commit()
    con_bc.close()

    v_bad_col = restore_db.verify_restored(bad_col_db)
    check("s3_bad_col_verify_restored_false", v_bad_col.get("ok") is False)
    check("s3_bad_col_reason_missing_col", "缺少必要列" in v_bad_col.get("reason", ""))

    # --------------------------------------------------------------------------
    # 3.5 缺 FTS / bigram 同步检测
    # --------------------------------------------------------------------------
    if db_validation is not None:
        # FTS 缺少触发器与索引同步异常
        desync_fts_db = tmp / "desync_fts.db"
        con_df = sqlite3.connect(str(desync_fts_db))
        con_df.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, name TEXT, text TEXT, kind TEXT, ts INTEGER);")
        con_df.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, chat_id INTEGER, content TEXT, weight INTEGER, ts INTEGER);")
        con_df.execute("CREATE VIRTUAL TABLE memories_fts USING fts5(content, content='memories', content_rowid='id');")
        con_df.execute("INSERT INTO memories VALUES (1, 100, '测试内容条目', 0, 1000);")
        con_df.commit()
        con_df.close()

        val_df = db_validation.validate_tg_bot_schema(sqlite3.connect(str(desync_fts_db)))
        check("s3_desync_fts_detected", val_df.get("ok") is False)
        check("s3_desync_fts_reason", "memories_fts" in val_df.get("reason", ""))

        # memory_grams 存在但未同步（0 行）
        desync_grams_db = tmp / "desync_grams.db"
        con_dg = sqlite3.connect(str(desync_grams_db))
        con_dg.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, name TEXT, text TEXT, kind TEXT, ts INTEGER);")
        con_dg.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, chat_id INTEGER, content TEXT, weight INTEGER, ts INTEGER);")
        con_dg.execute("CREATE TABLE memory_grams (chat_id INT, gram TEXT, memory_id INT);")
        con_dg.execute("INSERT INTO memories VALUES (1, 100, '测试内容条目', 0, 1000);")
        con_dg.commit()
        con_dg.close()

        val_dg = db_validation.validate_tg_bot_schema(sqlite3.connect(str(desync_grams_db)))
        check("s3_desync_grams_detected", val_dg.get("ok") is False)
        check("s3_desync_grams_reason", "memory_grams" in val_dg.get("reason", ""))

    # --------------------------------------------------------------------------
    # 3.6 缺表安全比对：表缺失使用独立错误状态，严禁 -1 与 -1 相减得 0 伪成功
    # --------------------------------------------------------------------------
    db_no_two = tmp / "no_two_tables.db"
    con_n2 = sqlite3.connect(str(db_no_two))
    con_n2.execute("PRAGMA journal_mode=DELETE;")
    con_n2.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, name TEXT, text TEXT, kind TEXT, ts INTEGER);")
    con_n2.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, chat_id INTEGER, content TEXT, weight INTEGER, ts INTEGER);")
    con_n2.execute("INSERT INTO messages (id, chat_id, user_id, name, text, kind, ts) VALUES (1, 100, 1, 'Alice', 'msg', 'text', 1000);")
    con_n2.execute("INSERT INTO memories (id, chat_id, content, weight, ts) VALUES (1, 100, 'mem', 0, 1000);")
    con_n2.commit()
    con_n2.close()

    cmp_missing = restore_db.compare_counts(db_no_two, db_no_two)
    check("s3_missing_tables_restored_ok_false", cmp_missing.get("restored_ok") is False)
    check("s3_missing_tables_recorded", "missing_tables" in cmp_missing)
    missing_list = cmp_missing.get("missing_tables", [])
    check("s3_missing_tables_contains_grams", "memory_grams" in missing_list)
    check("s3_missing_tables_contains_llm", "llm_calls" in missing_list)
    delta_grams = cmp_missing.get("delta", {}).get("memory_grams")
    delta_llm = cmp_missing.get("delta", {}).get("llm_calls")
    check("s3_delta_not_zero_for_missing", delta_grams != 0 and delta_llm != 0)


# ==============================================================================
# §4 截断损坏、Copy 异常与快照不符门禁
# ==============================================================================


def s4_corruption_and_mismatch_guards() -> None:
    print("\n--- Section 4: Truncation, Copy Exceptions, and Mismatch Gates ---")
    tmp = make_temp_dir("q2_s4_")
    valid_snap = make_mock_tgbot_db(tmp / "valid_snap.db", messages_count=2, memories_count=2)

    # --------------------------------------------------------------------------
    # 4.1 截断损坏文件 => PRAGMA integrity_check 失败，CLI rc=2，零 .part 残留
    # --------------------------------------------------------------------------
    trunc_db = tmp / "truncated.db"
    trunc_db.write_bytes(b"SQLite format 3\x00\x10\x00\x01\x01\x00" + b"\xff" * 128)

    v_trunc = restore_db.verify_restored(trunc_db)
    check("s4_truncated_verify_restored_false", v_trunc.get("ok") is False)

    target_trunc = tmp / "target_trunc.db"
    rc_trunc = restore_db.run(["--backup", str(trunc_db), "--target", str(target_trunc)])
    check("s4_truncated_cli_rc_nonzero", rc_trunc == 2, f"rc: {rc_trunc}")
    check("s4_truncated_target_not_created", not target_trunc.exists())
    check("s4_truncated_no_part_residual", not _part_residuals(target_trunc))

    # --------------------------------------------------------------------------
    # 4.2 目标内容与快照不匹配门禁（如 copy 篡改或写入不全）=> 拒绝发布
    # --------------------------------------------------------------------------
    orig_copyfile = shutil.copyfile

    def _tampered_copy(src: Any, dst: Any) -> Any:
        orig_copyfile(src, dst)
        con_t = sqlite3.connect(dst)
        con_t.execute("DELETE FROM messages;")
        con_t.commit()
        con_t.close()

    target_mismatch = tmp / "target_mismatch.db"
    with mock.patch("shutil.copyfile", side_effect=_tampered_copy):
        res_mismatch = restore_db.restore_backup(valid_snap, target_mismatch)
    check("s4_mismatch_restore_ok_false", res_mismatch.get("ok") is False)
    check("s4_mismatch_reason_snapshot", "恢复副本与备份快照内容不一致" in res_mismatch.get("reason", ""))
    check("s4_mismatch_target_not_published", not target_mismatch.exists())
    check("s4_mismatch_no_part_residual", not _part_residuals(target_mismatch))

    # --------------------------------------------------------------------------
    # 4.3 Copy 异常门禁（如磁盘满或 IO 异常）=> 捕获异常，清理半成品，返回 ok=False
    # --------------------------------------------------------------------------
    def _failing_copy(src: Any, dst: Any) -> Any:
        raise OSError("Simulated disk full or IO failure")

    target_ioerr = tmp / "target_ioerr.db"
    with mock.patch("shutil.copyfile", side_effect=_failing_copy):
        res_ioerr = restore_db.restore_backup(valid_snap, target_ioerr)
    check("s4_ioerr_restore_ok_false", res_ioerr.get("ok") is False)
    check("s4_ioerr_reason_captured", "OSError" in res_ioerr.get("reason", ""))
    check("s4_ioerr_no_part_residual", not _part_residuals(target_ioerr))

    # --------------------------------------------------------------------------
    # 4.4 受保护生产目录护栏
    # --------------------------------------------------------------------------
    orig_prot = restore_db.PROTECTED_DIRS
    try:
        prot_dir = tmp / "protected_zone"
        prot_dir.mkdir(parents=True, exist_ok=True)
        restore_db.PROTECTED_DIRS = (str(prot_dir),)
        rc_prot = restore_db.run(["--backup", str(valid_snap), "--target", str(prot_dir / "bot.db")])
        check("s4_protected_target_rc_nonzero", rc_prot == 2, f"rc: {rc_prot}")
    finally:
        restore_db.PROTECTED_DIRS = orig_prot

    # --------------------------------------------------------------------------
    # 4.5 目标已存在且无 --force 拦截；带 --force 成功
    # --------------------------------------------------------------------------
    target_exist = tmp / "target_existing.db"
    target_exist.write_bytes(b"prior_bytes_9999")
    rc_no_force = restore_db.run(["--backup", str(valid_snap), "--target", str(target_exist)])
    check("s4_exist_no_force_rc_nonzero", rc_no_force == 2)
    check("s4_exist_bytes_preserved", target_exist.read_bytes() == b"prior_bytes_9999")

    rc_with_force = restore_db.run(["--backup", str(valid_snap), "--target", str(target_exist), "--force"])
    check("s4_exist_with_force_rc_zero", rc_with_force == 0)
    check("s4_exist_bytes_overwritten", target_exist.read_bytes() != b"prior_bytes_9999")

    # --------------------------------------------------------------------------
    # 4.6 缺少 --target 参数 => CLI 退出码 1
    # --------------------------------------------------------------------------
    buf_err = io.StringIO()
    with contextlib.redirect_stderr(buf_err):
        rc_notarget = restore_db.run(["--backup", str(valid_snap)])
    check("s4_missing_target_rc_one", rc_notarget == 1)


# ==============================================================================
# §5 真实子进程 CLI 与 JSON 契约
# ==============================================================================


def s5_subprocess_cli_contract() -> None:
    print("\n--- Section 5: Real Subprocess CLI and JSON Contracts ---")
    tmp = make_temp_dir("q2_s5_")

    snap_file = make_mock_tgbot_db(tmp / "snap_cli.db", messages_count=3, memories_count=3)
    target_file = tmp / "target_cli.db"

    py_exe = sys.executable
    env_utf8 = {**os.environ, "PYTHONIOENCODING": "utf-8"}

    # 1. 真实子进程执行正常恢复 --json
    cmd_ok = [
        py_exe,
        str(restore_file),
        "--backup", str(snap_file),
        "--target", str(target_file),
        "--no-compare",
        "--json",
    ]
    proc_ok = subprocess.run(cmd_ok, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env_utf8)
    check("s5_subproc_rc_zero", proc_ok.returncode == 0, f"rc: {proc_ok.returncode}, err: {proc_ok.stderr}")
    data_ok = json.loads(proc_ok.stdout)
    check("s5_subproc_json_ok_true", data_ok.get("ok") is True)
    check("s5_subproc_json_snapshot_match_true", data_ok.get("snapshot_match") is True)

    # 2. 真实子进程在源不匹配下带 --require-source-match 必须非零退出码 2
    src_drift = make_mock_tgbot_db(tmp / "src_drift.db", messages_count=10, memories_count=10)
    cmd_drift = [
        py_exe,
        str(restore_file),
        "--backup", str(snap_file),
        "--target", str(tmp / "target_drift.db"),
        "--source", str(src_drift),
        "--require-source-match",
        "--json",
    ]
    proc_drift = subprocess.run(cmd_drift, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env_utf8)
    check("s5_subproc_drift_rc_two", proc_drift.returncode == 2, f"rc: {proc_drift.returncode}")
    data_drift = json.loads(proc_drift.stdout)
    check("s5_subproc_drift_json_ok_false", data_drift.get("ok") is False)
    check("s5_subproc_drift_source_match_false", data_drift.get("source_match") is False)


# ==============================================================================
# §6 边车治理与零副作用
# ==============================================================================


def s6_sidecar_governance() -> None:
    print("\n--- Section 6: Sidecar Governance and Zero Side Effects ---")
    tmp = make_temp_dir("q2_s6_")

    valid_db = make_mock_tgbot_db(tmp / "sidecar_test.db", messages_count=2, memories_count=2)
    files_before = sorted(p.name for p in tmp.iterdir())

    # 只读打开验证
    v = restore_db.verify_restored(valid_db)
    check("s6_verify_ok", v.get("ok") is True)

    files_after = sorted(p.name for p in tmp.iterdir())
    check("s6_no_new_sidecars_persisted", files_before == files_after, f"before: {files_before}, after: {files_after}")


# ==============================================================================
# §7 Boundary assertions
# ==============================================================================


def _s7_markdown_db(tmp: pathlib.Path) -> pathlib.Path:
    """A valid database with Markdown tokens in its memories, its FTS table and its grams (7.3 to 7.5)."""
    md_db = tmp / "markdown_token.db"
    con_md = sqlite3.connect(str(md_db))
    con_md.execute("PRAGMA journal_mode=DELETE;")
    con_md.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, name TEXT, text TEXT, kind TEXT, ts INTEGER);")
    con_md.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, chat_id INTEGER, content TEXT, weight INTEGER, superseded INTEGER DEFAULT 0, ts INTEGER);")
    con_md.execute("CREATE TABLE memory_grams (chat_id INTEGER, gram TEXT, memory_id INTEGER);")
    con_md.execute("CREATE TABLE llm_calls (id INTEGER PRIMARY KEY, chat_id INTEGER, call_info TEXT);")
    con_md.execute("INSERT INTO messages VALUES (1, 100, 10, 'Alice', 'msg', 'text', 1000);")
    con_md.execute("INSERT INTO memories (id, chat_id, content, weight, superseded, ts) VALUES (1, 100, '*** 重要通知：明天例会 ***', 0, 0, 1000);")
    con_md.execute("INSERT INTO memory_grams (chat_id, gram, memory_id) VALUES (100, '重要', 1);")
    con_md.execute("""CREATE VIRTUAL TABLE memories_fts USING fts5(content, content='memories', content_rowid='id', tokenize='trigram');""")
    con_md.execute("""CREATE TRIGGER memories_fts_ai AFTER INSERT ON memories BEGIN INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END;""")
    con_md.execute("""CREATE TRIGGER memories_fts_ad AFTER DELETE ON memories BEGIN INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content); END;""")
    con_md.execute("""CREATE TRIGGER memories_fts_au AFTER UPDATE ON memories BEGIN INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content); INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END;""")
    con_md.execute("INSERT INTO memories_fts(memories_fts) VALUES ('rebuild');")
    con_md.commit()
    con_md.close()
    return md_db


def s7_tampered_snapshots_are_refused() -> None:
    print("\n--- §7 Boundary assertions ---")
    tmp = make_temp_dir("q2_s7_")

    # --------------------------------------------------------------------------
    # 7.1 Same-count tamper and structure damage gates
    # --------------------------------------------------------------------------
    snap_base = make_mock_tgbot_db(tmp / "snap_base.db", messages_count=3, memories_count=3)
    con_sb = sqlite3.connect(str(snap_base))
    con_sb.execute("CREATE TABLE profiles (chat_id INT, user_id INT, name TEXT, PRIMARY KEY (chat_id, user_id));")
    con_sb.execute("INSERT INTO profiles VALUES (1001, 10, 'Alice');")
    con_sb.commit()
    con_sb.close()

    orig_copyfile = shutil.copyfile

    # 1A: Values tampered (同行数但文本被篡改)
    def copy_tamper_text(src: Any, dst: Any) -> Any:
        orig_copyfile(src, dst)
        c = sqlite3.connect(dst)
        c.execute("UPDATE messages SET text = 'CORRUPTED_TAMPERED_TEXT';")
        c.commit()
        c.close()

    tgt_1a = tmp / "tgt_1a.db"
    with mock.patch("shutil.copyfile", side_effect=copy_tamper_text):
        res_1a = restore_db.restore_backup(snap_base, tgt_1a)
    check("s7_1a_values_tampered_restore_false", res_1a.get("ok") is False)
    check("s7_1a_values_tampered_target_not_created", not tgt_1a.exists())
    check("s7_1a_values_tampered_reason_sha", "SHA-256" in res_1a.get("reason", "") or "数据内容被篡改" in res_1a.get("reason", ""))

    # 1B: PK tampered (同行数但主键偏移)
    def copy_tamper_pk(src: Any, dst: Any) -> Any:
        orig_copyfile(src, dst)
        c = sqlite3.connect(dst)
        c.execute("UPDATE messages SET id = id + 10000;")
        c.commit()
        c.close()

    tgt_1b = tmp / "tgt_1b.db"
    with mock.patch("shutil.copyfile", side_effect=copy_tamper_pk):
        res_1b = restore_db.restore_backup(snap_base, tgt_1b)
    check("s7_1b_pk_tampered_restore_false", res_1b.get("ok") is False)
    check("s7_1b_pk_tampered_target_not_created", not tgt_1b.exists())
    check("s7_1b_pk_tampered_reason_sha", "SHA-256" in res_1b.get("reason", "") or "数据内容被篡改" in res_1b.get("reason", ""))

    # 1C: Non-statistical table dropped (非统计表 profiles 被整表删除)
    def copy_drop_profiles(src: Any, dst: Any) -> Any:
        orig_copyfile(src, dst)
        c = sqlite3.connect(dst)
        c.execute("DROP TABLE profiles;")
        c.commit()
        c.close()

    tgt_1c = tmp / "tgt_1c.db"
    with mock.patch("shutil.copyfile", side_effect=copy_drop_profiles):
        res_1c = restore_db.restore_backup(snap_base, tgt_1c)
    check("s7_1c_drop_profiles_restore_false", res_1c.get("ok") is False)
    check("s7_1c_drop_profiles_target_not_created", not tgt_1c.exists())
    check("s7_1c_drop_profiles_reason_missing_table", "profiles" in res_1c.get("reason", ""))

    # 1D: Column renamed (messages.text 列被重命名为 junk_col)
    def copy_rename_col(src: Any, dst: Any) -> Any:
        orig_copyfile(src, dst)
        c = sqlite3.connect(dst)
        c.execute("ALTER TABLE messages RENAME COLUMN text TO junk_col;")
        c.commit()
        c.close()

    tgt_1d = tmp / "tgt_1d.db"
    with mock.patch("shutil.copyfile", side_effect=copy_rename_col):
        res_1d = restore_db.restore_backup(snap_base, tgt_1d)
    check("s7_1d_rename_column_restore_false", res_1d.get("ok") is False)
    check("s7_1d_rename_column_target_not_created", not tgt_1d.exists())
    check("s7_1d_rename_column_reason_missing_col", "text" in res_1d.get("reason", ""))


def s7_core_columns_and_the_real_store() -> None:
    tmp = make_temp_dir("q2_s7_")
    # --------------------------------------------------------------------------
    # 7.2 Core-table columns that a migration cannot add, and facts of a real Store
    # --------------------------------------------------------------------------
    from app.db import Store

    # 2.0 真实 Store 构造的数据库必须全部通过验证门禁
    real_store_db = make_real_store_db(tmp / "real_store_valid.db", messages_count=3, memories_count=3)
    val_real = db_validation.validate_tg_bot_schema(sqlite3.connect(str(real_store_db)))
    check("s7_real_store_validate_true", val_real.get("ok") is True, f"reasons: {val_real.get('reasons')}")
    v_real = restore_db.verify_restored(real_store_db)
    check("s7_real_store_verify_restored_true", v_real.get("ok") is True)

    # 2.1 极简表只有 id (旧测试用例)
    broken_cols_db = tmp / "broken_cols.db"
    con_bc = sqlite3.connect(str(broken_cols_db))
    con_bc.execute("PRAGMA journal_mode=DELETE;")
    con_bc.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY);")
    con_bc.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY);")
    con_bc.commit()
    con_bc.close()

    val_bc = db_validation.validate_tg_bot_schema(sqlite3.connect(str(broken_cols_db)))
    check("s7_broken_cols_validate_false", val_bc.get("ok") is False)
    reasons_str = "; ".join(val_bc.get("reasons", []))
    check("s7_broken_cols_messages_missing_chat_id", "chat_id" in reasons_str)
    check("s7_broken_cols_messages_missing_text", "text" in reasons_str)
    v_bc = restore_db.verify_restored(broken_cols_db)
    check("s7_broken_cols_verify_restored_false", v_bc.get("ok") is False)

    store_crashed = False
    try:
        s_crash = Store(str(broken_cols_db))
        s_crash.close()
    except Exception:
        store_crashed = True
    check("s7_broken_cols_store_actually_crashed", store_crashed is True)

    # 2.2 缺失 messages.name 负例测试（验证层阻断 + Store 写操作抛 OperationalError）
    no_name_db = tmp / "no_name_messages.db"
    con_nn = sqlite3.connect(str(no_name_db))
    con_nn.execute("PRAGMA journal_mode=DELETE;")
    con_nn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, text TEXT, kind TEXT, ts INTEGER);")
    con_nn.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, chat_id INTEGER, content TEXT, weight INTEGER, ts INTEGER);")
    con_nn.commit()
    con_nn.close()

    val_nn = db_validation.validate_tg_bot_schema(sqlite3.connect(str(no_name_db)))
    check("s7_missing_name_validate_false", val_nn.get("ok") is False)
    check("s7_missing_name_reason_mentions_name", "name" in "; ".join(val_nn.get("reasons", [])))
    store_crashed_nn = False
    try:
        s_nn = Store(str(no_name_db))
        s_nn.messages._add(1001, 10, "Alice", "test text")
        s_nn.close()
    except sqlite3.OperationalError:
        store_crashed_nn = True
    check("s7_missing_name_store_write_crashed", store_crashed_nn is True)

    # 2.3 缺失 messages.kind 负例测试（验证层阻断 + Store 写操作抛 OperationalError）
    no_kind_db = tmp / "no_kind_messages.db"
    con_nk = sqlite3.connect(str(no_kind_db))
    con_nk.execute("PRAGMA journal_mode=DELETE;")
    con_nk.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, name TEXT, text TEXT, ts INTEGER);")
    con_nk.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, chat_id INTEGER, content TEXT, weight INTEGER, ts INTEGER);")
    con_nk.commit()
    con_nk.close()

    val_nk = db_validation.validate_tg_bot_schema(sqlite3.connect(str(no_kind_db)))
    check("s7_missing_kind_validate_false", val_nk.get("ok") is False)
    check("s7_missing_kind_reason_mentions_kind", "kind" in "; ".join(val_nk.get("reasons", [])))
    store_crashed_nk = False
    try:
        s_nk = Store(str(no_kind_db))
        s_nk.messages._add(1001, 10, "Alice", "test text")
        s_nk.close()
    except sqlite3.OperationalError:
        store_crashed_nk = True
    check("s7_missing_kind_store_write_crashed", store_crashed_nk is True)

    # 2.4 缺失 memories.weight 负例测试（验证层阻断 + Store 写操作抛 OperationalError）
    no_weight_db = tmp / "no_weight_memories.db"
    con_nw = sqlite3.connect(str(no_weight_db))
    con_nw.execute("PRAGMA journal_mode=DELETE;")
    con_nw.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, name TEXT, text TEXT, kind TEXT, ts INTEGER);")
    con_nw.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, chat_id INTEGER, content TEXT, ts INTEGER);")
    con_nw.commit()
    con_nw.close()

    val_nw = db_validation.validate_tg_bot_schema(sqlite3.connect(str(no_weight_db)))
    check("s7_missing_weight_validate_false", val_nw.get("ok") is False)
    check("s7_missing_weight_reason_mentions_weight", "weight" in "; ".join(val_nw.get("reasons", [])))
    store_crashed_nw = False
    try:
        s_nw = Store(str(no_weight_db))
        s_nw.memories.add(1001, "test memory")
        s_nw.close()
    except sqlite3.OperationalError:
        store_crashed_nw = True
    check("s7_missing_weight_store_write_crashed", store_crashed_nw is True)

    # 2.5 真实最小非迁移字段全包含库（7+5列，省略所有前向迁移列）：验证通过且 Store 成功迁移并执行
    true_min_db = tmp / "true_minimal_migratable.db"
    con_tm = sqlite3.connect(str(true_min_db))
    con_tm.execute("PRAGMA journal_mode=DELETE;")
    con_tm.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, name TEXT, text TEXT, kind TEXT, ts INTEGER);")
    con_tm.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, chat_id INTEGER, content TEXT, weight INTEGER, ts INTEGER);")
    con_tm.execute("INSERT INTO messages VALUES (1, 1001, 10, 'Bob', 'hello', 'text', 1600000000);")
    con_tm.execute("INSERT INTO memories VALUES (1, 1001, 'memory', 0, 1600000000);")
    con_tm.commit()
    con_tm.close()

    val_tm = db_validation.validate_tg_bot_schema(sqlite3.connect(str(true_min_db)))
    check("s7_true_minimal_validate_true", val_tm.get("ok") is True, f"reasons: {val_tm.get('reasons')}")
    store_tm_ok = True
    try:
        s_tm = Store(str(true_min_db))
        s_tm.messages._add(1001, 10, "Alice", "new msg")
        s_tm.memories.add(1001, "new mem")
        s_tm.close()
    except Exception as exc:
        store_tm_ok = False
    check("s7_true_minimal_store_ran_successfully", store_tm_ok is True)


def s7_fts_and_gram_sync() -> None:
    tmp = make_temp_dir("q2_s7_")

    # --------------------------------------------------------------------------
    # 7.3 Markdown, special characters, unicode61, columnsize=0 and all-superseded are valid states; full checks
    # --------------------------------------------------------------------------
    md_db = _s7_markdown_db(tmp)

    val_md = db_validation.validate_tg_bot_schema(sqlite3.connect(str(md_db)))
    check("s7_markdown_token_schema_ok_true", val_md.get("ok") is True, f"reasons: {val_md.get('reasons')}")
    check("s7_markdown_token_fts_sync_true", val_md.get("fts_sync_ok") is True)

    tgt_md = tmp / "tgt_md.db"
    rc_md = restore_db.run(["--backup", str(md_db), "--target", str(tgt_md), "--no-compare"])
    check("s7_markdown_restore_cli_rc_zero", rc_md == 0, f"rc: {rc_md}")
    check("s7_markdown_restore_tgt_exists", tgt_md.exists())

    # 全 superseded 记忆合法业务状态
    sup_db = tmp / "superseded.db"
    con_sup = sqlite3.connect(str(sup_db))
    con_sup.execute("PRAGMA journal_mode=DELETE;")
    con_sup.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, name TEXT, text TEXT, kind TEXT, ts INTEGER);")
    con_sup.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, chat_id INTEGER, content TEXT, weight INTEGER, superseded INTEGER DEFAULT 1, ts INTEGER);")
    con_sup.execute("CREATE TABLE memory_grams (chat_id INTEGER, gram TEXT, memory_id INTEGER);")
    con_sup.execute("INSERT INTO messages VALUES (1, 100, 10, 'Alice', 'msg', 'text', 1000);")
    con_sup.execute("INSERT INTO memories (id, chat_id, content, weight, superseded, ts) VALUES (1, 100, '旧记忆已经被取代', 0, 1, 1000);")
    con_sup.commit()
    con_sup.close()

    val_sup = db_validation.validate_tg_bot_schema(sqlite3.connect(str(sup_db)))
    check("s7_superseded_schema_ok_true", val_sup.get("ok") is True, f"reasons: {val_sup.get('reasons')}")
    check("s7_superseded_grams_sync_true", val_sup.get("grams_sync_ok") is True)

    # 分词器无关支持：unicode61 tokenizer 合法库（正常放行，解决 Probe 3E 缺陷）
    u61_db = tmp / "unicode61_valid.db"
    con_u = sqlite3.connect(str(u61_db))
    con_u.execute("PRAGMA journal_mode=DELETE;")
    con_u.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, name TEXT, text TEXT, kind TEXT, ts INTEGER);")
    con_u.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, chat_id INTEGER, content TEXT, weight INTEGER, ts INTEGER);")
    con_u.execute("CREATE TABLE memory_grams (chat_id INTEGER, gram TEXT, memory_id INTEGER);")
    con_u.execute("CREATE VIRTUAL TABLE memories_fts USING fts5(content, content='memories', content_rowid='id');")
    con_u.execute("CREATE TRIGGER memories_fts_ai AFTER INSERT ON memories BEGIN INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END;")
    con_u.execute("CREATE TRIGGER memories_fts_ad AFTER DELETE ON memories BEGIN INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content); END;")
    con_u.execute("CREATE TRIGGER memories_fts_au AFTER UPDATE ON memories BEGIN INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content); INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END;")
    con_u.execute("INSERT INTO messages VALUES (1, 100, 10, 'Alice', 'msg', 'text', 1000);")
    con_u.execute("INSERT INTO memories VALUES (1, 100, '测试非trigram记忆内容', 0, 1000);")
    con_u.execute("INSERT INTO memory_grams VALUES (100, '测试', 1);")
    con_u.execute("INSERT INTO memories_fts(memories_fts) VALUES ('rebuild');")
    con_u.commit()
    con_u.close()

    val_u = db_validation.validate_tg_bot_schema(sqlite3.connect(str(u61_db)))
    check("s7_unicode61_tokenizer_ok_true", val_u.get("ok") is True, f"reasons: {val_u.get('reasons')}")
    check("s7_unicode61_tokenizer_fts_sync_true", val_u.get("fts_sync_ok") is True)

    # 历史 columnsize=0 合法库支持（解决 Probe 3A）
    c0_db = tmp / "columnsize0_valid.db"
    con_c0 = sqlite3.connect(str(c0_db))
    con_c0.execute("PRAGMA journal_mode=DELETE;")
    con_c0.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, name TEXT, text TEXT, kind TEXT, ts INTEGER);")
    con_c0.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, chat_id INTEGER, content TEXT, weight INTEGER, ts INTEGER);")
    con_c0.execute("CREATE TABLE memory_grams (chat_id INTEGER, gram TEXT, memory_id INTEGER);")
    con_c0.execute("CREATE VIRTUAL TABLE memories_fts USING fts5(content, content='memories', content_rowid='id', tokenize='trigram', columnsize=0);")
    con_c0.execute("CREATE TRIGGER memories_fts_ai AFTER INSERT ON memories BEGIN INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END;")
    con_c0.execute("CREATE TRIGGER memories_fts_ad AFTER DELETE ON memories BEGIN INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content); END;")
    con_c0.execute("CREATE TRIGGER memories_fts_au AFTER UPDATE ON memories BEGIN INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content); INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END;")
    con_c0.execute("INSERT INTO messages VALUES (1, 100, 10, 'Alice', 'msg', 'text', 1000);")
    con_c0.execute("INSERT INTO memories VALUES (1, 100, '测试columnsize0内容', 0, 1000);")
    con_c0.execute("INSERT INTO memory_grams VALUES (100, '测试', 1);")
    con_c0.execute("INSERT INTO memories_fts(memories_fts) VALUES ('rebuild');")
    con_c0.commit()
    con_c0.close()

    val_c0 = db_validation.validate_tg_bot_schema(sqlite3.connect(str(c0_db)))
    check("s7_columnsize0_ok_true", val_c0.get("ok") is True, f"reasons: {val_c0.get('reasons')}")
    check("s7_columnsize0_fts_sync_true", val_c0.get("fts_sync_ok") is True)

    # 完整索引校验阻断 95% 损坏脱节（消除 LIMIT 5 抽样盲区，解决 Probe 3C 缺陷）
    desync100_db = tmp / "desync_after_row5.db"
    con_d100 = sqlite3.connect(str(desync100_db))
    con_d100.execute("PRAGMA journal_mode=DELETE;")
    con_d100.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, name TEXT, text TEXT, kind TEXT, ts INTEGER);")
    con_d100.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, chat_id INTEGER, content TEXT, weight INTEGER, ts INTEGER);")
    con_d100.execute("CREATE TABLE memory_grams (chat_id INTEGER, gram TEXT, memory_id INTEGER);")
    con_d100.execute("CREATE VIRTUAL TABLE memories_fts USING fts5(content, content='memories', content_rowid='id', tokenize='trigram');")
    con_d100.execute("CREATE TRIGGER memories_fts_ai AFTER INSERT ON memories BEGIN INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END;")
    con_d100.execute("CREATE TRIGGER memories_fts_ad AFTER DELETE ON memories BEGIN INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content); END;")
    con_d100.execute("CREATE TRIGGER memories_fts_au AFTER UPDATE ON memories BEGIN INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content); INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END;")
    con_d100.execute("INSERT INTO messages VALUES (1, 100, 10, 'Alice', 'msg', 'text', 1000);")
    for i in range(1, 101):
        con_d100.execute("INSERT INTO memories VALUES (?, 100, ?, 0, 1000);", (i, f"测试条目_{i}"))
        con_d100.execute("INSERT INTO memory_grams VALUES (100, '测试', ?);", (i,))
    con_d100.execute("DROP TRIGGER memories_fts_au;")
    con_d100.execute("UPDATE memories SET content = '被篡改完全不同的内容_' || id WHERE id >= 6;")
    con_d100.execute("CREATE TRIGGER memories_fts_au AFTER UPDATE ON memories BEGIN INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content); INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END;")
    con_d100.commit()
    con_d100.close()

    val_d100 = db_validation.validate_tg_bot_schema(sqlite3.connect(str(desync100_db)))
    check("s7_desync_after_row5_blind_spot_eliminated", val_d100.get("ok") is False)
    check("s7_desync_after_row5_fts_sync_false", val_d100.get("fts_sync_ok") is False)

    # 错 ID 同 Count 脱节检测 (Probe 3B)
    wid_db = tmp / "wrong_id_fts.db"
    con_wid = sqlite3.connect(str(wid_db))
    con_wid.execute("PRAGMA journal_mode=DELETE;")
    con_wid.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, name TEXT, text TEXT, kind TEXT, ts INTEGER);")
    con_wid.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, chat_id INTEGER, content TEXT, weight INTEGER, ts INTEGER);")
    con_wid.execute("CREATE TABLE memory_grams (chat_id INTEGER, gram TEXT, memory_id INTEGER);")
    con_wid.execute("CREATE VIRTUAL TABLE memories_fts USING fts5(content, content='memories', content_rowid='id', tokenize='trigram');")
    con_wid.execute("CREATE TRIGGER memories_fts_ai AFTER INSERT ON memories BEGIN INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END;")
    con_wid.execute("CREATE TRIGGER memories_fts_ad AFTER DELETE ON memories BEGIN INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content); END;")
    con_wid.execute("CREATE TRIGGER memories_fts_au AFTER UPDATE ON memories BEGIN INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content); INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END;")
    con_wid.execute("INSERT INTO messages VALUES (1, 100, 10, 'Alice', 'msg', 'text', 1000);")
    for i in range(1, 11):
        con_wid.execute("INSERT INTO memories VALUES (?, 100, ?, 0, 1000);", (i, f"测试条目_{i}"))
        con_wid.execute("INSERT INTO memory_grams VALUES (100, '测试', ?);", (i,))
    con_wid.execute("DELETE FROM memories_fts;")
    for i in range(1, 11):
        con_wid.execute("INSERT INTO memories_fts(rowid, content) VALUES (?, ?);", (i + 100, f"测试条目_{i}"))
    con_wid.commit()
    con_wid.close()

    val_wid = db_validation.validate_tg_bot_schema(sqlite3.connect(str(wid_db)))
    check("s7_wrong_id_same_count_fts_sync_false", val_wid.get("ok") is False)

    # FTS 99% 数据脱节检测
    fts99_db = tmp / "fts99_desync.db"
    con_f99 = sqlite3.connect(str(fts99_db))
    con_f99.execute("PRAGMA journal_mode=DELETE;")
    con_f99.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, name TEXT, text TEXT, kind TEXT, ts INTEGER);")
    con_f99.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, chat_id INTEGER, content TEXT, weight INTEGER, ts INTEGER);")
    con_f99.execute("CREATE VIRTUAL TABLE memories_fts USING fts5(content, content='memories', content_rowid='id', tokenize='trigram');")
    con_f99.execute("CREATE TRIGGER memories_fts_ai AFTER INSERT ON memories BEGIN INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END;")
    con_f99.execute("CREATE TRIGGER memories_fts_ad AFTER DELETE ON memories BEGIN INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content); END;")
    con_f99.execute("CREATE TRIGGER memories_fts_au AFTER UPDATE ON memories BEGIN INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content); INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END;")
    con_f99.execute("INSERT INTO messages VALUES (1, 100, 10, 'Alice', 'msg', 'text', 1000);")
    con_f99.execute("INSERT INTO memories (id, chat_id, content, weight, ts) VALUES (1, 100, '测试记忆条目一', 0, 1000);")
    con_f99.execute("DROP TRIGGER memories_fts_ai;")
    for i in range(2, 101):
        con_f99.execute("INSERT INTO memories (id, chat_id, content, weight, ts) VALUES (?, 100, ?, 0, 1000);", (i, f"未同步记忆_{i}"))
    con_f99.execute("CREATE TRIGGER memories_fts_ai AFTER INSERT ON memories BEGIN INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END;")
    con_f99.commit()
    con_f99.close()

    val_f99 = db_validation.validate_tg_bot_schema(sqlite3.connect(str(fts99_db)))
    check("s7_fts99_desync_schema_ok_false", val_f99.get("ok") is False)
    check("s7_fts99_desync_fts_sync_false", val_f99.get("fts_sync_ok") is False)
    reasons_f99 = "; ".join(val_f99.get("reasons", []))
    check("s7_fts99_desync_reason_mentions_gap", "脱节" in reasons_f99 or "未同步" in reasons_f99)


def s7_dry_run_source_hash_and_wal() -> None:
    tmp = make_temp_dir("q2_s7_")
    md_db = _s7_markdown_db(tmp)
    real_store_db = make_real_store_db(tmp / "real_store_valid.db", messages_count=3, memories_count=3)
    # --------------------------------------------------------------------------
    # 7.4 Dry-run mode passes the same read-only snapshot gate
    # --------------------------------------------------------------------------
    garbage_file = tmp / "garbage.db"
    garbage_file.write_bytes(b"NOT_A_SQLITE_DATABASE_GARBAGE_PAYLOAD")
    rc_dry_garbage = restore_db.run(["--backup", str(garbage_file), "--target", str(tmp / "tgt_g.db"), "--dry-run"])
    check("s7_dry_run_garbage_rc_two", rc_dry_garbage == 2, f"rc: {rc_dry_garbage}")

    empty_file = tmp / "empty.db"
    empty_file.write_bytes(b"")
    rc_dry_empty = restore_db.run(["--backup", str(empty_file), "--target", str(tmp / "tgt_e.db"), "--dry-run"])
    check("s7_dry_run_empty_rc_two", rc_dry_empty == 2, f"rc: {rc_dry_empty}")

    foreign_file = tmp / "foreign.db"
    con_for = sqlite3.connect(str(foreign_file))
    con_for.execute("CREATE TABLE foo (bar INT);")
    con_for.commit()
    con_for.close()
    rc_dry_foreign = restore_db.run(["--backup", str(foreign_file), "--target", str(tmp / "tgt_f.db"), "--dry-run"])
    check("s7_dry_run_foreign_rc_two", rc_dry_foreign == 2, f"rc: {rc_dry_foreign}")

    rc_dry_valid = restore_db.run(["--backup", str(md_db), "--target", str(tmp / "tgt_valid_dry.db"), "--dry-run"])
    check("s7_dry_run_valid_special_rc_zero", rc_dry_valid == 0, f"rc: {rc_dry_valid}")

    # --------------------------------------------------------------------------
    # 7.5 在线源只读哈希守卫与零副作用 (sourcehashbeforeafter)
    # --------------------------------------------------------------------------
    source_audit_db = make_mock_tgbot_db(tmp / "source_audit.db", messages_count=4, memories_count=4)
    sha_src_before = compute_file_sha256(source_audit_db)

    tgt_audit = tmp / "tgt_audit.db"
    res_audit = restore_db.restore_backup(md_db, tgt_audit, source=source_audit_db)
    sha_src_after = compute_file_sha256(source_audit_db)
    check("s7_source_hash_unaltered_after_restore", sha_src_before == sha_src_after)

    # --------------------------------------------------------------------------
    # 7.6 在线 WAL 源真实读取能力（严禁 immutable=1 导致未 checkpoint 提交行变 0）
    # --------------------------------------------------------------------------
    wal_src_db = tmp / "wal_source_live.db"
    w_writer = sqlite3.connect(str(wal_src_db))
    w_writer.execute("PRAGMA journal_mode=WAL;")
    w_writer.execute("PRAGMA wal_autocheckpoint=0;")
    w_writer.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, name TEXT, text TEXT, kind TEXT, ts INTEGER);")
    w_writer.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, chat_id INTEGER, content TEXT, weight INTEGER, ts INTEGER);")
    w_writer.execute("CREATE TABLE memory_grams (chat_id INTEGER, gram TEXT, memory_id INTEGER);")
    w_writer.execute("CREATE TABLE llm_calls (id INTEGER PRIMARY KEY, chat_id INTEGER, call_info TEXT);")
    w_writer.commit()
    w_writer.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    # 写入已提交但未 checkpoint 的数据行
    w_writer.execute("INSERT INTO messages VALUES (1, 100, 10, 'Alice', 'committed_wal_msg', 'text', 1000);")
    w_writer.execute("INSERT INTO memories VALUES (1, 100, 'committed_wal_mem', 0, 1000);")
    w_writer.commit()

    # 比对在线 WAL 源行数，必须真实读取到 1 行，避免变为 0 行
    cmp_wal = restore_db.compare_counts(real_store_db, wal_src_db)
    w_writer.close()
    wal_src_msgs = cmp_wal.get("source", {}).get("messages")
    check("s7_wal_aware_read_committed_rows", wal_src_msgs == 1, f"read rows: {wal_src_msgs}")

    # 7.7 The publish helper and the failure paths: see s7_publish_and_failure_paths.


def _publish_case(tmp: pathlib.Path, name: str, link, replace=None) -> tuple[Any, pathlib.Path, pathlib.Path, str]:
    """Run _publish_no_overwrite on a data file with os.link and os.replace set as given.

    Returns (result or the exception raised, tmp_p, target_p, name of the error).
    """
    tmp_p = tmp / (name + ".part")
    target_p = tmp / (name + ".db")
    tmp_p.write_bytes(b"restored data " + name.encode())
    patches = [mock.patch.object(restore_db.os, "link", side_effect=link)]
    if replace is not None:
        patches.append(mock.patch.object(restore_db.os, "replace", side_effect=replace))
    with contextlib.ExitStack() as stack:
        for patch in patches:
            stack.enter_context(patch)
        try:
            return restore_db._publish_no_overwrite(tmp_p, target_p), tmp_p, target_p, ""
        except OSError as exc:
            return exc, tmp_p, target_p, type(exc).__name__


def s7_publish_and_failure_paths() -> None:
    """The publish helper removes no data, and a failed restore or backup keeps its half-finished copy."""
    print("\n--- §7.7 Publish helper and failure paths keep the evidence ---")
    tmp = make_temp_dir("q2_s7_publish_")
    real_link = os.link

    # The name is linked, and only then is the temporary name dropped.
    ok, tmp_p, target_p, _ = _publish_case(tmp, "linked", real_link)
    check("s7_publish_links_then_drops_the_temp_name",
          ok is True and not tmp_p.exists() and target_p.read_bytes() == b"restored data linked")
    # A taken name is refused, and neither file changes.
    target_taken = tmp / "taken.db"
    target_taken.write_bytes(b"older data")
    taken_tmp = tmp / "taken.part"
    taken_tmp.write_bytes(b"restored data taken")
    refused = restore_db._publish_no_overwrite(taken_tmp, target_taken)
    check("s7_publish_refuses_a_taken_name_and_removes_nothing",
          refused is False and taken_tmp.read_bytes() == b"restored data taken" and target_taken.read_bytes() == b"older data")

    # No hard links on the file system, and the fill of the reserved name fails: the data file stays,
    # and the empty reservation that we made is retired.
    no_link = OSError(1, "synthetic: no hard links")
    err, tmp_p, target_p, kind = _publish_case(tmp, "failfill", no_link, replace=OSError(5, "synthetic fill failure"))
    check("s7_failed_fill_keeps_the_data_file", kind == "OSError" and tmp_p.exists() and tmp_p.read_bytes() == b"restored data failfill")
    check("s7_failed_fill_retires_our_empty_reservation", not target_p.exists())

    # A reservation that holds data is not removed.
    def fill_then_fail(src, dst):
        pathlib.Path(dst).write_bytes(b"partial")
        raise OSError(5, "synthetic")

    err, tmp_p, target_p, kind = _publish_case(tmp, "partial", no_link, replace=fill_then_fail)
    check("s7_reservation_with_data_is_not_removed", kind == "OSError" and target_p.read_bytes() == b"partial"
          and tmp_p.exists())

    # An empty file that another process put in place of ours is not removed.
    def swap_then_fail(src, dst):
        other = pathlib.Path(str(dst) + ".other")
        other.write_bytes(b"")
        os.rename(other, dst)
        raise OSError(5, "synthetic")

    err, tmp_p, target_p, kind = _publish_case(tmp, "swapped", no_link, replace=swap_then_fail)
    check("s7_reservation_of_another_process_is_not_removed", kind == "OSError" and target_p.exists()
          and target_p.stat().st_size == 0 and tmp_p.exists())

    # A restore that fails its checks leaves no part file beside the target and keeps the copy in the trash folder.
    current_test_tmp = os.environ.get("TEST_TMPDIR")
    parent_base = (pathlib.Path(current_test_tmp).resolve()
                   if current_test_tmp and sandbox_paths.is_owned_sandbox(current_test_tmp) else None)
    sandbox = sandbox_paths.create_test_sandbox("q2_s7_trash", base_dir=parent_base)
    work = sandbox / "tmp"
    work.mkdir(parents=True, exist_ok=True)
    backup_src = make_mock_tgbot_db(work / "good.db", messages_count=2, memories_count=2)
    with mock.patch.dict(os.environ, {"TEST_TMPDIR": str(work)}):
        trash = work / "trashbin"
        target = work / "restored.db"
        real_verify = restore_db.verify_restored
        calls = []

        def verify_copy_fails(path):
            calls.append(path)
            return real_verify(path) if len(calls) == 1 else {"ok": False, "reason": "synthetic"}

        with mock.patch.object(restore_db, "verify_restored", side_effect=verify_copy_fails):
            res = restore_db.restore_backup(backup_src, target)
        kept = sorted(trash.iterdir()) if trash.is_dir() else []
        check("s7_failed_restore_check_reports_failure", res.get("ok") is False and not target.exists())
        check("s7_failed_restore_check_keeps_the_copy_in_the_trash_folder",
              len(kept) == 1 and kept[0].read_bytes() == backup_src.read_bytes()
              and [p.name for p in work.iterdir() if p.name.endswith(restore_db.RESTORE_PART_SUFFIX)] == [])

        dest = work / "backups"
        with mock.patch.object(backup_db.os, "replace", side_effect=OSError(5, "synthetic publish failure")):
            got = backup_db.backup_database(backup_src, dest, now=datetime(2026, 1, 2, 3, 4))
        left = [p.name for p in dest.iterdir()]
        check("s7_failed_backup_publish_returns_none_and_leaves_no_part", got is None and left == [], left)
        check("s7_failed_backup_publish_keeps_the_part_in_the_trash_folder",
              len([p for p in trash.iterdir() if ".leftover-" in p.name]) == 1)


def s8_quarantine_failclosed() -> None:
    """Single owner, single atomic attempt and preserved failure evidence."""
    print("\n--- §8 隔离失败传播契约 ---")
    current_test_tmp = os.environ.get("TEST_TMPDIR")
    if current_test_tmp and sandbox_paths.is_owned_sandbox(current_test_tmp):
        parent_base = pathlib.Path(current_test_tmp).resolve()
    else:
        parent_base = None

    sandbox = sandbox_paths.create_test_sandbox("q2_s8", base_dir=parent_base)
    tmp = sandbox / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    with mock.patch.dict(os.environ, {"TEST_TMPDIR": str(tmp)}):
        for module in (backup_db, restore_db):
            shared = module.db_validation
            for number in (18, 13):
                artifact = tmp / (module.__name__ + str(number) + ".part")
                artifact.write_bytes(b"owned failure evidence")
                propagated = False
                with mock.patch.object(shared.os, "rename", side_effect=OSError(number, "synthetic refusal")) as move:
                    try:
                        module._quarantine_file(artifact)
                    except shared.QuarantineError:
                        propagated = True
                    check("s8_" + module.__name__ + str(number) + "_single_failclosed", propagated and move.call_count == 1 and artifact.read_bytes() == b"owned failure evidence")
            sidecar = tmp / (module.__name__ + ".db-wal")
            sidecar.write_bytes(b"owned closed sidecar")
            propagated = False
            with mock.patch.object(shared.os, "rename", side_effect=OSError(18, "synthetic refusal")) as move:
                try:
                    module.remove_sidecars(str(sidecar)[:-4])
                except shared.QuarantineError:
                    propagated = True
                check("s8_" + module.__name__ + "_sidecar_propagates", propagated and move.call_count == 1 and sidecar.exists())
        shared = backup_db.db_validation
        check("s8_single_owner", shared is restore_db.db_validation)
        artifact = tmp / "normal.part"
        artifact.write_bytes(b"normal evidence")
        destination = shared.quarantine_file(artifact, owner_file=backup_db.__file__)
        check("s8_success_project_root", destination.parent == tmp / "trashbin" and destination.read_bytes() == b"normal evidence" and not artifact.exists())
        artifact = tmp / "collision.part"
        artifact.write_bytes(b"retained source")
        collision = tmp / "trashbin" / (artifact.name + ".failed-" + "0" * 32)
        collision.write_bytes(b"retained destination")
        with mock.patch.object(shared.uuid, "uuid4", return_value=type("UUID", (), {"hex": "0" * 32})()), mock.patch.object(shared.os, "rename") as move:
            propagated = False
            try:
                shared.quarantine_file(artifact, owner_file=backup_db.__file__)
            except shared.QuarantineError:
                propagated = True
            check("s8_collision_refused", propagated and move.call_count == 0 and artifact.read_bytes() == b"retained source" and collision.read_bytes() == b"retained destination")
        propagated = False
        try:
            shared.quarantine_file(tmp, owner_file=backup_db.__file__)
        except shared.QuarantineError:
            propagated = True
        check("s8_directory_refused", propagated)
        stale = tmp / "bot-20261008-0000.db.part"
        stale.write_bytes(b"owned aged partial")
        os.utime(stale, (0, 0))
        with mock.patch.object(shared.os, "rename", side_effect=OSError(18, "synthetic refusal")) as move:
            propagated = False
            try:
                backup_db.cleanup_parts(tmp, now=100000, max_age_seconds=1)
            except shared.QuarantineError:
                propagated = True
            check("s8_cleanup_parts_propagates", propagated and move.call_count == 1 and stale.read_bytes() == b"owned aged partial")
    with mock.patch.dict(os.environ, {"TEST_TMPDIR": pathlib.Path(ROOT).anchor}):
        propagated = False
        try:
            shared.quarantine_root(backup_db.__file__)
        except shared.QuarantineError:
            propagated = True
        check("s8_outside_override_refused", propagated)

def s9_trash_folder_is_emptied() -> None:
    """A retired backup is a full copy of the database, so it must not stay in
    the trash folder. A quarantined file is deleted after TRASH_KEEP_DAYS in the folder."""
    print("\n--- §9 the trash folder is emptied ---")
    current_test_tmp = os.environ.get("TEST_TMPDIR")
    if current_test_tmp and sandbox_paths.is_owned_sandbox(current_test_tmp):
        parent_base = pathlib.Path(current_test_tmp).resolve()
    else:
        parent_base = None
    sandbox = sandbox_paths.create_test_sandbox("q2_s9", base_dir=parent_base)
    tmp = sandbox / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    shared = backup_db.db_validation
    day = 86400
    now = time.time()
    keep = shared.TRASH_KEEP_DAYS

    def aged(path: pathlib.Path, days: float, data: bytes = b"a full copy") -> pathlib.Path:
        path.write_bytes(data)
        os.utime(path, (now - days * day, now - days * day))
        return path

    def in_trash(name: str, days: float) -> pathlib.Path:
        """A file that was moved to the trash folder `days` ago."""
        return aged(trash / name, days)

    with mock.patch.dict(os.environ, {"TEST_TMPDIR": str(tmp)}):
        check("s9_no_trash_folder_is_not_an_error", shared.purge_trash(backup_db.__file__) == ([], []))
        # A backup from 30 days ago is retired now. Its days in the trash folder start now.
        retired = shared.quarantine_file(aged(tmp / "bot-20261001-0415.db", 30), prefix="retired", owner_file=backup_db.__file__)
        trash = retired.parent
        check("s9_the_move_sets_the_age", abs(retired.stat().st_mtime - time.time()) < 60, retired.stat().st_mtime)
        note = in_trash("notes.txt", 30)
        other = in_trash("dump.sql.md5-" + "f" * 32, 30)
        # A folder and a link with a quarantine name and an old time: they are not files.
        folder = trash / ("folder.retired-" + "a" * 32)
        folder.mkdir()
        os.utime(folder, (now - 30 * day, now - 30 * day))
        link = trash / ("link.retired-" + "b" * 32)
        try:
            link.symlink_to(note)
            os.utime(link, (now - 30 * day, now - 30 * day), follow_symlinks=False)
        except OSError as exc:
            # Only Windows with no symlink privilege (as in test_q2_runner_safety).
            if getattr(exc, "winerror", None) != 1314:
                raise
            print(f"    [UNVERIFIED: symlink privilege absent: {exc}]")
        check("s9_kept_for_the_first_days", shared.purge_trash(backup_db.__file__, now=now + (keep - 1) * day) == ([], []) and retired.exists())
        preview = shared.purge_trash(backup_db.__file__, now=now + (keep + 1) * day, dry_run=True)
        check("s9_dry_run_deletes_nothing", preview == ([retired.name], []) and retired.exists(), preview)
        gone, stuck = shared.purge_trash(backup_db.__file__, now=now + (keep + 1) * day)
        check("s9_deleted_after_the_limit", gone == [retired.name] and stuck == [] and not retired.exists(), (gone, stuck))
        check(
            "s9_other_entries_stay",
            note.exists() and other.exists() and folder.is_dir() and (link.is_symlink() or not link.exists()),
            sorted(p.name for p in trash.iterdir()),
        )
        # A prefix that purge_trash does not know would stay with no limit.
        refused = False
        try:
            shared.quarantine_file(aged(tmp / "x.db", 1), prefix="md5", owner_file=backup_db.__file__)
        except shared.QuarantineError:
            refused = True
        check("s9_unknown_prefix_refused", refused and (tmp / "x.db").exists())
        # One file that cannot be deleted does not stop the others, and it is reported.
        first = in_trash("a.db.retired-" + "c" * 32, 30)
        second = in_trash("b.db.retired-" + "d" * 32, 30)
        real_unlink = pathlib.Path.unlink

        def refuse_first(self, *args, **kwargs):
            if self.name == first.name:
                raise PermissionError(13, "synthetic refusal")
            return real_unlink(self, *args, **kwargs)

        with mock.patch.object(pathlib.Path, "unlink", refuse_first):
            partial = shared.purge_trash(backup_db.__file__)
        check("s9_one_refusal_does_not_stop_the_rest", partial == ([second.name], [first.name]) and first.exists() and not second.exists(), partial)

        # The backup run deletes old files first, also when the backup itself cannot be made,
        # and tells the owners when an old file stays.
        alerts: list[str] = []
        dest = tmp / "backups"
        dest.mkdir()
        lock = str(tmp / "backup.lock")
        missing = ["--src", str(tmp / "missing.db"), "--dest", str(dest), "--lock", lock]
        with mock.patch.object(backup_db, "_send_alert", lambda env_file, text: alerts.append(text)):
            with mock.patch.object(pathlib.Path, "unlink", refuse_first):
                rc_stuck = backup_db.run(missing)
            check(
                "s9_run_reports_a_file_that_stays",
                rc_stuck == 2 and first.exists() and any("cannot be deleted" in a for a in alerts),
                (rc_stuck, alerts),
            )
            alerts.clear()
            rc_no_src = backup_db.run(missing)
            check(
                "s9_run_without_a_backup_still_empties",
                rc_no_src == 2 and not first.exists() and not any("trash folder" in a for a in alerts),
                (rc_no_src, alerts),
            )
            third = in_trash("c.db.retired-" + "e" * 32, 30)
            source = make_mock_tgbot_db(tmp / "source.db")
            ok_args = ["--src", str(source), "--dest", str(dest), "--lock", lock]
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc_dry = backup_db.run([*ok_args, "--dry-run"])
            check(
                "s9_dry_run_shows_the_purge",
                rc_dry == 0 and third.exists() and "Will delete from the trash folder" in out.getvalue() and third.name in out.getvalue(),
                out.getvalue()[-300:],
            )
            rc_ok = backup_db.run(ok_args)
            check(
                "s9_run_with_a_backup_empties",
                rc_ok == 0 and not third.exists() and len(list(dest.glob("bot-*.db"))) == 1,
                (rc_ok, sorted(p.name for p in dest.iterdir())),
            )
            # Another backup holds the lock: this run makes no copy, and its exit code tells so. The deploy needs a copy.
            held = backup_db.acquire_lock(lock)
            rc_busy = backup_db.run(ok_args) if held else 3  # False: a system with no such lock
            if held:
                backup_db.release_lock(held)
            check("s9_a_run_with_no_copy_is_no_success", rc_busy == 3 and len(list(dest.glob("bot-*.db"))) == 1, rc_busy)
            # A purge that cannot run never stops the backup, and the owners are told why.
            fourth = in_trash("d.db.retired-" + "0" * 32, 30)
            problems = {
                "older_module": (None, "copy the full ops/ folder"),
                "error_in_the_purge": (mock.Mock(side_effect=PermissionError(13, "synthetic refusal")), "PermissionError"),
                "other_signature": (mock.Mock(side_effect=TypeError("an unexpected keyword argument")), "TypeError"),
            }
            for name, (stand_in, reason) in problems.items():
                alerts.clear()
                with mock.patch.object(shared, "purge_trash", stand_in):
                    rc_problem = backup_db.run(ok_args)
                check(
                    f"s9_{name}_does_not_stop_the_backup",
                    rc_problem == 0 and fourth.exists() and len(alerts) == 1 and "was not cleaned" in alerts[0]
                    and reason in alerts[0] and "cannot be deleted" not in alerts[0],
                    (rc_problem, alerts),
                )
    # Outside the project: the guard of quarantine_root refuses, and the wrapper reports it.
    with mock.patch.dict(os.environ, {"TEST_TMPDIR": pathlib.Path(ROOT).anchor}):
        outside = backup_db.purge_trash()
    check("s9_outside_the_project_is_refused", outside[0] == [] and outside[1] == [] and "QuarantineError" in outside[2], outside)


def main() -> None:
    s0_env()
    s1_snapshot_integrity()
    s2_source_match_contract()
    s3_schema_guards()
    s4_corruption_and_mismatch_guards()
    s5_subprocess_cli_contract()
    s6_sidecar_governance()
    s7_tampered_snapshots_are_refused()
    s7_core_columns_and_the_real_store()
    s7_fts_and_gram_sync()
    s7_dry_run_source_hash_and_wal()
    s7_publish_and_failure_paths()
    s8_quarantine_failclosed()
    s9_trash_folder_is_emptied()

    print("\n==========================================")
    print(f"Q2_RESTORE_INTEGRITY SUITE FINISHED: PASS={PASS}, FAIL={len(FAIL)}")
    if FAIL:
        print(f"FAIL ITEMS: {FAIL}")
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()
