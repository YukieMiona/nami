#!/usr/bin/env python3
"""Database domain test suite.

Covers:
1. SQLite PRAGMA configuration, connection governance, and table schemas;
2. Concurrency lock isolation, transaction nesting, and atomic rollback;
3. WAL checkpointing and truncation handling;
4. Incremental defragmentation, micro-batch page reclamation min(freelist, 200), and offline migration;
5. Maintenance planning window checks and weekly idempotency;
6. Query profiling, performance tracking, and telemetry reporting;
7. Storage invariants, indexes, sticker ledger lifecycle, and code sanitization guards.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import types
from datetime import datetime
from unittest.mock import patch


def _stub_aiogram() -> None:
    """Stub aiogram types if not installed, ensuring app.textutil imports cleanly in lean environments."""
    try:
        import aiogram  # noqa: F401
        return
    except ImportError:
        pass
    for name in ("aiogram", "aiogram.enums", "aiogram.exceptions", "aiogram.filters", "aiogram.types"):
        sys.modules[name] = types.ModuleType(name)
    for cls in ("ReactionTypeCustomEmoji", "ReactionTypePaid"):
        setattr(sys.modules["aiogram.types"], cls, type(cls, (), {}))
    sys.modules["aiogram.types"].Message = object

_stub_aiogram()

if hasattr(sys.stdout, "reconfigure"):
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

os.environ.pop("NO_PROXY", None)
os.environ.pop("no_proxy", None)

import _botroot

ROOT = str(_botroot.code_root())
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import recall
from app.db import Clock, EventLoopLagSampler, SQLProfiler, Store

PASS = 0
FAIL = 0
FAIL_LIST: list[str] = []


_CHECK_PASS_MARKER = "  [PASS]"
try:
    from ._fixtures import background_vacuum, check
except (ImportError, ValueError):
    from tests.suites._fixtures import background_vacuum, check


def test_sqlite_pragmas_and_connection() -> None:
    print("\n--- Section 1: SQLite PRAGMA Configuration & Connection Governance ---")
    tmp = tempfile.mkdtemp(prefix="test_db_pragma_")
    db_path = os.path.join(tmp, "bot.db")
    store = None
    try:
        store = Store(db_path, retention=400)
        conn = store._conn

        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        sync_mode = conn.execute("PRAGMA synchronous").fetchone()[0]
        busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        temp_store = conn.execute("PRAGMA temp_store").fetchone()[0]
        cache_size = conn.execute("PRAGMA cache_size").fetchone()[0]
        mmap_size = conn.execute("PRAGMA mmap_size").fetchone()[0]
        auto_vacuum = conn.execute("PRAGMA auto_vacuum").fetchone()[0]

        check("journal_mode is wal", str(journal_mode).lower() == "wal", f"got {journal_mode}")
        check("synchronous is NORMAL (1)", int(sync_mode) == 1, f"got {sync_mode}")
        check("busy_timeout is 5000ms", int(busy_timeout) == 5000, f"got {busy_timeout}")
        check("temp_store is MEMORY (2)", int(temp_store) == 2, f"got {temp_store}")
        check("cache_size is -16000 (~16MB)", int(cache_size) == -16000, f"got {cache_size}")
        check("mmap_size is 33554432 (32MB)", int(mmap_size) == 33554432, f"got {mmap_size}")
        check("auto_vacuum is INCREMENTAL (2)", int(auto_vacuum) == 2, f"got {auto_vacuum}")
    finally:
        if store is not None:
            with contextlib.suppress(Exception):
                store.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_schema_indexes_and_migrations() -> None:
    print("\n--- Section 2: Schema Tables, Indexes & Migrations ---")
    tmp = tempfile.mkdtemp(prefix="test_db_schema_")
    db_path = os.path.join(tmp, "bot.db")
    store = None
    try:
        store = Store(db_path, retention=400)
        conn = store._conn

        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        required_tables = {
            "messages",
            "memories",
            "summaries",
            "stickers",
            "sticker_sends",
            "profiles",
            "plans",
            "memory_grams",
            "llm_calls",
            "reactions",
            "media_cache",
        }
        check(
            "required tables exist in schema",
            required_tables.issubset(tables),
            f"missing: {required_tables - tables}",
        )

        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        check("idx_media_cache_ts exists", "idx_media_cache_ts" in indexes)
        check("idx_memory_grams_lookup exists", "idx_memory_grams_lookup" in indexes)

        # Verify sticker scoring column and feedback records
        sticker_cols = {
            row[1]: {"type": row[2], "notnull": row[3], "dflt": row[4]}
            for row in conn.execute("PRAGMA table_info(stickers)").fetchall()
        }
        check("stickers table contains score column", "score" in sticker_cols)
        check("stickers.score default value is 0", str(sticker_cols["score"]["dflt"]) == "0")

        # Test sticker send logging and scoring
        store.stickers.add("fid_a", "uniq_a", "😊", "set1", tags="joy happy")
        stk = store.stickers.by_unique("uniq_a")
        check("initial sticker score is 0", stk is not None and stk["score"] == 0)
        sid1 = int(stk["id"])

        store.stickers.record_send(10, 101, sid1)
        rep = store.storage_report()
        check("storage_report logs sticker_sends", rep.get("sticker_sends") == 1)

        store.stickers.bump_score(sid1, delta=2)
        stk_bumped = store.stickers.by_unique("uniq_a")
        check("bump_sticker_score updates score to 2", stk_bumped is not None and stk_bumped["score"] == 2)
        check("sticker_score_total aggregates score", store.stickers.score_total() == 2)

        # Candidate order: score DESC, use_count ASC, last_used ASC
        store.stickers.add("fid_b", "uniq_b", "😊", "set1", tags="joy happy")
        stk_b = store.stickers.by_unique("uniq_b")
        sid2 = int(stk_b["id"])
        store.stickers.bump_score(sid2, delta=5)
        candidates = store.stickers.candidates(["joy"], 5)
        check("candidates ordered with highest score first", len(candidates) >= 2 and int(candidates[0]["id"]) == sid2)
    finally:
        if store is not None:
            with contextlib.suppress(Exception):
                store.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_transaction_errors_do_not_publish_failed_writes() -> None:
    """After a SQLite error, the next writer cannot commit rows from a failed scope."""
    for depth in (0, 1):
        for fault in ("BEGIN", "RELEASE", "ROLLBACK" if depth else "COMMIT"):
            with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
                path = os.path.join(folder, "test.db")
                store = stack.enter_context(contextlib.closing(Store(path)))
                reader = stack.enter_context(contextlib.closing(sqlite3.connect(path)))
                store.counters.set(1, "kept", 1)
                if fault == "COMMIT":
                    # In an implicit transaction, RELEASE succeeds before the separate COMMIT.
                    store._raw_conn.execute("UPDATE counters SET value = value")
                denied = []
                opened = []
                target = sqlite3.SQLITE_TRANSACTION if fault == "COMMIT" else sqlite3.SQLITE_SAVEPOINT

                def refuse(action, op, name, db, origin):
                    if action == sqlite3.SQLITE_SAVEPOINT and op == "BEGIN":
                        opened.append(name)
                    if not denied and action == target and op == fault and len(opened) == depth + 1:
                        denied.append(op)
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                def write():
                    store.counters.set(1, "temporary", 1)
                    if fault == "ROLLBACK":
                        raise ValueError("cancel the write")

                store._raw_conn.set_authorizer(refuse)
                caught = False
                try:
                    with store.transaction():
                        if depth:
                            store.counters.set(1, "parent", 1)
                            try:
                                with store.transaction():
                                    write()
                            except (ValueError, sqlite3.Error):
                                if fault != "ROLLBACK":
                                    raise
                        else:
                            write()
                except (ValueError, sqlite3.Error):
                    caught = True
                finally:
                    store._raw_conn.set_authorizer(None)

                def next_write():
                    with store.transaction():
                        store.counters.set(1, "worker", 1)

                store.counters.set(1, "later", 1)
                before = sorted(r[0] for r in reader.execute("SELECT name FROM counters"))
                error = ""
                try:
                    asyncio.run(store.run(next_write))
                except (RuntimeError, sqlite3.Error) as exc:
                    error = type(exc).__name__
                after = sorted(r[0] for r in reader.execute("SELECT name FROM counters"))
                check(f"tx_refused_{fault.lower()}_{depth}", denied == [fault] and caught
                      and before == ["kept", "later"] and after == ["kept", "later", "worker"] and not error,
                      (denied, caught, before, after, error))


def test_a_failed_rollback_never_commits_on_the_next_write() -> None:
    denied = []

    def refuse(action, op, name, db, origin):
        if action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT) and op == "ROLLBACK":
            denied.append(op)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
        path = os.path.join(folder, "test.db")
        store = stack.enter_context(contextlib.closing(Store(path)))
        reader = stack.enter_context(contextlib.closing(sqlite3.connect(path)))
        store.counters.set(1, "kept", 1)
        store._raw_conn.set_authorizer(refuse)
        with contextlib.suppress(sqlite3.Error, ValueError), store.transaction():
            store.counters.set(1, "temporary", 1)
            raise ValueError("cancel the write")
        with contextlib.suppress(sqlite3.Error):
            store.counters.set(1, "later", 1)
        names = {r[0] for r in reader.execute("SELECT name FROM counters")}
        check("tx_no_commit_after_failed_rollback", bool(denied) and "kept" in names and "temporary" not in names, names)


def test_an_interrupted_scope_cannot_commit_a_partial_write() -> None:
    for action in ("close", "conflict"):
        with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
            path = os.path.join(folder, "test.db")
            store = stack.enter_context(contextlib.closing(Store(path)))
            reader = stack.enter_context(contextlib.closing(sqlite3.connect(path)))
            store.counters.set(1, "kept", 1)
            caught = None
            try:
                with store.transaction():
                    store.counters.set(1, "parent", 1)
                    if action == "close":
                        store.close()
                    else:
                        with contextlib.suppress(sqlite3.IntegrityError):
                            store._raw_conn.execute("INSERT OR ROLLBACK INTO counters VALUES (1, 'kept', 2)")
                        with store.transaction():
                            store.counters.set(1, "child", 1)
            except (RuntimeError, sqlite3.Error) as exc:
                caught = type(exc)
            with contextlib.suppress(RuntimeError, sqlite3.Error):
                asyncio.run(store.run(store.counters.set, 1, "later", 1))
            rows = dict(reader.execute("SELECT name, value FROM counters"))
            expected = RuntimeError if action == "close" else sqlite3.OperationalError
            check(f"tx_interrupted_{action}", caught is expected and rows == {"kept": 1, "later": 1}, (caught, rows))


def test_a_refused_commit_rolls_back_the_scope() -> None:
    with contextlib.closing(Store(":memory:")) as store:
        conn = store._raw_conn
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("CREATE TABLE test_parent (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE test_child (id INTEGER REFERENCES test_parent(id) DEFERRABLE INITIALLY DEFERRED)")
        conn.commit()
        refused = False
        try:
            with store.transaction():
                store.counters.set(1, "temporary", 1)
                conn.execute("INSERT INTO test_child VALUES (17)")
        except sqlite3.IntegrityError:
            refused = True
        conn.execute("INSERT INTO test_parent VALUES (17)")
        store.counters.set(1, "later", 1)
        check("tx_refused_commit", refused and not store.counters.get(1, "temporary")
              and store.counters.get(1, "later") == 1 and not conn.execute("SELECT * FROM test_child").fetchall())


def test_transactions_and_lock_isolation() -> None:
    print("\n--- Section 3: Transactions & Concurrency Lock Isolation ---")
    tmp = tempfile.mkdtemp(prefix="test_db_tx_")
    db_path = os.path.join(tmp, "bot.db")
    store = None
    conn2 = None
    t = None
    threads = []
    try:
        store = Store(db_path, retention=400)

        # 1. Statements outside transaction commit immediately
        store.messages._add(chat_id=1, user_id=10, name="Alice", text="msg1")
        conn2 = sqlite3.connect(db_path)
        cnt1 = conn2.execute("SELECT count(*) FROM messages WHERE chat_id = 1").fetchone()[0]
        check("single statement commits immediately", cnt1 == 1)

        # 2. Scope batching: writes within transaction are committed on outermost exit
        with store.transaction():
            store.messages._add(chat_id=1, user_id=10, name="Alice", text="msg2")
            store.messages._add(chat_id=1, user_id=10, name="Alice", text="msg3")
            uncommitted_cnt = conn2.execute("SELECT count(*) FROM messages WHERE chat_id = 1").fetchone()[0]
            check("uncommitted writes remain isolated from external reader", uncommitted_cnt == 1)

        committed_cnt = conn2.execute("SELECT count(*) FROM messages WHERE chat_id = 1").fetchone()[0]
        check("transaction commits all writes on scope exit", committed_cnt == 3)

        # 3. Transaction nesting: inner scope exit does not commit early
        with store.transaction():
            store.messages._add(chat_id=1, user_id=10, name="Alice", text="nested1")
            with store.transaction():
                store.messages._add(chat_id=1, user_id=10, name="Alice", text="nested2")
            nested_check = conn2.execute("SELECT count(*) FROM messages WHERE chat_id = 1").fetchone()[0]
            check("inner scope exit does not commit early", nested_check == 3)

        nested_committed = conn2.execute("SELECT count(*) FROM messages WHERE chat_id = 1").fetchone()[0]
        check("outermost transaction commits all nested writes", nested_committed == 5)

        # 4. Atomic rollback on error
        with contextlib.suppress(ValueError), store.transaction():
            store.messages._add(chat_id=1, user_id=10, name="Alice", text="rollback_msg")
            raise ValueError("simulated transaction failure")

        rollback_check = conn2.execute(
            "SELECT count(*) FROM messages WHERE text = 'rollback_msg'"
        ).fetchone()[0]
        check("failed transaction cleanly rolls back modifications", rollback_check == 0)

        # 4b. Nested transaction failure rollback with caught exception
        with store.transaction():
            store.messages._add(chat_id=1, user_id=10, name="Alice", text="valid_outer_msg")
            try:
                with store.transaction():
                    store.messages._add(chat_id=1, user_id=10, name="Alice", text="failed_inner_msg")
                    raise ValueError("inner failure")
            except ValueError:
                pass  # caller caught inner error

        outer_check = conn2.execute("SELECT count(*) FROM messages WHERE text = 'valid_outer_msg'").fetchone()[0]
        inner_check = conn2.execute("SELECT count(*) FROM messages WHERE text = 'failed_inner_msg'").fetchone()[0]
        check("valid outer write commits after caught inner failure", outer_check == 1)
        check("failed inner write rolled back via savepoint", inner_check == 0)

        # 5. Concurrent transaction queuing and cross-thread reuse rejection
        order: list[str] = []
        worker_errors: list[str] = []

        def worker():
            try:
                with store.transaction():
                    store.messages._add(chat_id=7, user_id=2, name="b", text="worker_msg")
                order.append("worker-committed")
            except Exception as exc:
                worker_errors.append(repr(exc))

        t = threading.Thread(target=worker)
        try:
            with store.transaction():
                store.messages._add(chat_id=7, user_id=1, name="a", text="main_msg")
                t.start()
                time.sleep(0.1)
                check("worker waits while main transaction is active", not order, str(order))
                order.append("main-still-inside")
        finally:
            t.join(timeout=5.0)

        check("worker thread completed and is not alive", not t.is_alive())
        check("concurrent transaction completed without errors", not worker_errors, str(worker_errors))
        check("worker commits after main transaction exits", order == ["main-still-inside", "worker-committed"])
        check("depth and owner reset to zero after concurrent completion", store._tx_depth == 0 and store._tx_owner == 0)

        # Cross-thread transaction reuse rejection
        store._tx_depth, store._tx_owner = 1, -1
        reuse_error = ""
        try:
            with store.transaction():
                pass
        except RuntimeError as exc:
            reuse_error = str(exc)
        check("cross-thread transaction reuse is rejected with RuntimeError", "another thread" in reuse_error, reuse_error)
        store._tx_depth, store._tx_owner = 0, 0

        # 6. Multi-threaded stress test
        num_threads = 4
        iterations = 25
        stress_errors: list[Exception] = []

        def stress_worker(tid: int):
            for i in range(iterations):
                try:
                    with store.transaction():
                        store.messages._add(
                            chat_id=100 + tid,
                            user_id=tid,
                            name=f"worker_{tid}",
                            text=f"iter_{i}",
                        )
                except Exception as ex:
                    stress_errors.append(ex)

        threads = [threading.Thread(target=stress_worker, args=(i,)) for i in range(num_threads)]
        try:
            for th in threads:
                th.start()
        finally:
            for th in threads:
                th.join(timeout=5.0)

        for i, th in enumerate(threads):
            check(f"stress thread {i} completed and is not alive", not th.is_alive())

        total_stress_msgs = conn2.execute("SELECT count(*) FROM messages WHERE chat_id >= 100").fetchone()[0]
        check("multi-threaded transaction stress completes with zero errors", len(stress_errors) == 0)
        check(
            "multi-threaded transaction stress records all expected messages",
            total_stress_msgs == num_threads * iterations,
        )
    finally:
        if conn2 is not None:
            with contextlib.suppress(Exception):
                conn2.close()
        if store is not None:
            with contextlib.suppress(Exception):
                store.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_wal_checkpoint_and_truncation() -> None:
    print("\n--- Section 4: WAL Checkpoint & Truncation Handling ---")
    tmp = tempfile.mkdtemp(prefix="test_db_wal_")
    db_path = os.path.join(tmp, "bot.db")
    store = None
    try:
        store = Store(db_path, retention=400)
        for i in range(10):
            store.messages._add(chat_id=1, user_id=1, name="u", text=f"wal message {i}")

        row = store.wal_checkpoint_truncate()
        check("wal_checkpoint_truncate returns a 3-element tuple", isinstance(row, tuple) and len(row) == 3)

        with store.transaction():
            tx_row = store.wal_checkpoint_truncate()
            check("wal_checkpoint_truncate returns None during active transaction", tx_row is None)

        store.checkpoint()
        check("checkpoint interface completes without error", store._tx_depth == 0 and not store._conn.in_transaction)
    finally:
        if store is not None:
            with contextlib.suppress(Exception):
                store.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_defragmentation_and_micro_batching() -> None:
    print("\n--- Section 5: Micro-Batch Defragmentation min(freelist, 200) & Lock Isolation ---")
    tmp = tempfile.mkdtemp(prefix="test_db_defrag_")
    db_path = os.path.join(tmp, "bot.db")
    store = None
    con_leg = None
    st_legacy = None
    st_migrated = None
    try:
        store = Store(db_path, retention=400)

        # Generate freelist pages
        for i in range(500):
            store.messages._add(chat_id=1, user_id=1, name="u", text=f"large message payload {i} " * 60)
        store._conn.execute("DELETE FROM messages WHERE chat_id = 1")
        store._commit()

        report = store.fragmentation_report()
        check("freelist exceeds one batch", report["freelist_pages"] > 200, report)

        # Defragmentation skips within active transaction
        with store.transaction():
            tx_defrag = store.defragment()
            check(
                "defragment skips inside active transaction",
                tx_defrag.get("defragmented") is False and tx_defrag.get("reason") == "in_transaction",
            )

        # Defragmentation executes incremental reclamation capped at min(freelist, 200)
        defrag_res = store.defragment(threshold=0.01, min_free_pages=1)
        check("defragment succeeds incrementally", defrag_res.get("defragmented") is True)
        check("vacuum mode is incremental", defrag_res.get("vacuum_mode") == "incremental")

        reclaimed = defrag_res["freelist_pages_before"] - defrag_res["freelist_pages_after"]
        check(
            "micro-batch defragmentation caps reclaimed pages to at most 200",
            0 < reclaimed <= 200,
            f"reclaimed={reclaimed}",
        )

        # Generate additional free pages for concurrency test
        for i in range(300):
            store.messages._add(chat_id=2, user_id=2, name="u2", text=f"large message payload {i} " * 60)
        store._conn.execute("DELETE FROM messages WHERE chat_id = 2")
        store._commit()

        # The helper reads the store while the vacuum has the write lock; this write waits for the end of it.
        with background_vacuum(store, db_path, 0.06) as (job, concurrent):
            store.messages._add(chat_id=9, user_id=99, name="Fg", text="foreground write")

        check("background defrag job completed", job.done())
        check("background defrag completed without error", job.result().get("defragmented") is True, job.result())
        check(
            "concurrent defragment call is rejected with maintenance_in_progress",
            concurrent.get("reason") == "maintenance_in_progress",
        )
        check(
            "a write during the vacuum is stored",
            [row["text"] for row in store.messages.recent(chat_id=9, limit=5)] == ["foreground write"],
        )

        # Legacy database (auto_vacuum=0) behavior & offline upgrade
        legacy_db = os.path.join(tmp, "legacy.db")
        con_leg = sqlite3.connect(legacy_db)
        con_leg.execute("PRAGMA auto_vacuum = 0")
        con_leg.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        con_leg.commit()
        con_leg.close()
        con_leg = None

        st_legacy = Store(legacy_db)
        leg_vac = int(st_legacy._conn.execute("PRAGMA auto_vacuum").fetchone()[0])
        check("legacy db auto_vacuum is 0", leg_vac == 0)

        skip_res = st_legacy.defragment(threshold=0.0, min_free_pages=0)
        check("legacy db safely skips defragment", skip_res.get("defragmented") is False)
        check(
            "skip reason is auto_vacuum_not_incremental",
            skip_res.get("reason") == "auto_vacuum_not_incremental",
        )
        st_legacy.close()
        st_legacy = None

        upgraded = Store.offline_enable_incremental(legacy_db)
        check("offline_enable_incremental returns True", upgraded is True)
        st_migrated = Store(legacy_db)
        mig_vac = int(st_migrated._conn.execute("PRAGMA auto_vacuum").fetchone()[0])
        check("migrated db auto_vacuum is INCREMENTAL (2)", mig_vac == 2)
        st_migrated.close()
        st_migrated = None
    finally:
        for obj in (con_leg, st_legacy, st_migrated, store):
            if obj is not None:
                with contextlib.suppress(Exception):
                    obj.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_maintenance_window_and_idempotency() -> None:
    print("\n--- Section 6: Maintenance Window & Weekly Idempotency ---")
    tmp = tempfile.mkdtemp(prefix="test_db_maint_")
    db_path = os.path.join(tmp, "bot.db")
    store = None
    try:
        store = Store(db_path, retention=400)

        dt_monday = datetime(2026, 10, 12, 3, 30)
        dt_sunday_noon = datetime(2026, 10, 18, 12, 0)
        dt_sunday_window = datetime(2026, 10, 18, 3, 30)

        check("monday call returns None", store.maybe_weekly_defrag(dt_monday) is None)
        check("sunday afternoon call returns None", store.maybe_weekly_defrag(dt_sunday_noon) is None)

        # Active transaction blocks maintenance and does not mark plan as completed
        with store.transaction():
            tx_blocked = store.maybe_weekly_defrag(dt_sunday_window, threshold=0.0, min_free_pages=0)
            check("in-transaction call returns in_transaction reason", tx_blocked.get("reason") == "in_transaction")

        y, w, _ = dt_sunday_window.isocalendar()
        check("blocked maintenance plan is not marked completed", store.plans.get("maintenance", f"defrag_{y}-W{w:02d}") is None)

        # Maintenance window execution
        sunday_run = store.maybe_weekly_defrag(dt_sunday_window, threshold=0.0, min_free_pages=0)
        check("sunday maintenance window triggers defragment", sunday_run is not None and "defragmented" in sunday_run)

        # Weekly idempotency: repeat call returns None
        repeat_run = store.maybe_weekly_defrag(dt_sunday_window, threshold=0.0, min_free_pages=0)
        check("repeated call within same week idempotently returns None", repeat_run is None)
    finally:
        if store is not None:
            with contextlib.suppress(Exception):
                store.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_sql_profiler_and_telemetry() -> None:
    print("\n--- Section 7: SQL Profiler & Telemetry Optimization ---")
    tmp = tempfile.mkdtemp(prefix="test_db_prof_")
    db_path = os.path.join(tmp, "bot.db")
    raw_conn = None
    store = None
    try:
        raw_conn = sqlite3.connect(":memory:")
        profiler = SQLProfiler()
        check("profiler is disabled by default", not profiler.is_enabled())

        profiler.record_query(raw_conn, "SELECT 1", (), 10.0)
        check("disabled profiler records zero queries", len(profiler.get_stats()) == 0)

        profiler.enable(slow_threshold_ms=5.0, max_slow_logs=50)
        check("profiler is active after enable()", profiler.is_enabled())

        for i in range(1, 11):
            profiler.record_query(raw_conn, "SELECT * FROM test WHERE id = ?", (i,), float(i))

        stats = profiler.get_stats()
        check("profiler records normalized query template", "SELECT * FROM test WHERE id = ?" in stats)
        t_stat = stats.get("SELECT * FROM test WHERE id = ?", {})
        check("profiler counts query executions", t_stat.get("count") == 10)
        check("profiler records min latency", t_stat.get("min_time_ms") == 1.0)
        check("profiler records max latency", t_stat.get("max_time_ms") == 10.0)
        check("profiler computes average latency", t_stat.get("avg_time_ms") == 5.5)

        # Test EventLoopLagSampler
        sampler = EventLoopLagSampler(interval_ms=50.0)
        check("lag sampler is inactive initially", not sampler.is_running())
        sampler.record_sample(12.5)
        sampler.record_sample(25.0)
        lag_stats = sampler.get_stats()
        check("lag sampler records samples count", lag_stats.get("sample_count") == 2)
        check("lag sampler computes min lag", lag_stats.get("min_lag_ms") == 12.5)
        check("lag sampler computes max lag", lag_stats.get("max_lag_ms") == 25.0)

        # Test Store.optimize telemetry output
        store = Store(db_path, retention=400)
        opt_res = store.optimize()
        check("optimize returns optimized flag", "optimized" in opt_res)
        check("optimize returns checkpoint tuple", "checkpoint" in opt_res)
        check("optimize returns freelist_pages count", "freelist_pages" in opt_res)
        check("optimize returns pruned_stickers count", "pruned_stickers" in opt_res)

        # Test fragmentation report fields
        frag = store.fragmentation_report()
        check("fragmentation report contains page_size", "page_size" in frag)
        check("fragmentation report contains total_pages", "total_pages" in frag)
        check("fragmentation report contains freelist_pages", "freelist_pages" in frag)
        check("fragmentation report contains free_bytes", "free_bytes" in frag)
        defrag_info = store.defragment()
        check("defragmentation result contains ratio", "ratio" in defrag_info)
    finally:
        if raw_conn is not None:
            with contextlib.suppress(Exception):
                raw_conn.close()
        if store is not None:
            with contextlib.suppress(Exception):
                store.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_summary_slices_after_reset() -> None:
    from itertools import product

    store = Store(":memory:")
    try:
        chat = -100033
        spans = [(1, 2), (3, 6), (7, 8), (9, 15)]
        for start, end in spans:
            for cid in (chat, chat - 1):
                store.clock.set(1000 + end)
                store.summaries.add(cid, start, end, "day", f"{cid}/{start}", end - start + 1, 50)
        for reset, since, limit in product(range(17), (0, 1002, 1006, 1015), (0, 1, 3, 5)):
            expected = [f"{chat}/{a}" for a, b in reversed(spans) if a > reset and 1000 + b > since][:limit]
            rows = store.summaries.latest(chat, limit, since_ts=since, after_message_id=reset)
            got = [row["text"] for row in rows]
            check(f"summary_slice_{reset}_{since}_{limit}", got == expected, (got, expected))
    finally:
        store.close()


def test_summary_completion_after_reset() -> None:
    from itertools import product

    from app.summaries import SUMMARY_MARK, maybe_summarize

    async def scenario(before: int, after: int, advanced: bool) -> None:
        chat = -100032
        store = Store(":memory:")
        try:
            store.clock.set(1800000000)
            ids = [store.messages.record(chat, 111, "A", f"synthetic line {i}", message_id=i + 1)
                   for i in range(before + after)]
            rows = store.messages.upto(chat, 0, ids[-1], len(ids))
            newer = ids[-1] + 1

            class Reply:
                async def complete(self, *_args, **_kwargs):
                    if before:
                        payload = json.dumps({"ts": store.clock.time(), "max_id": ids[before - 1]})
                        store.plans.put("chat_context_reset", str(chat), payload=payload)
                    if advanced:
                        store.counters.advance(chat, SUMMARY_MARK, newer)
                    return "Synthetic summary."

            result = await maybe_summarize(store, Reply(), types.SimpleNamespace(tz_offset=0), chat, rows, locale="en")
            expected = newer if advanced else ids[-1]
            case = f"{before}_{after}_{advanced}"
            saved = store.summaries.latest(chat)
            check(f"summary_saved_{case}", [r["text"] for r in saved] == ([] if before else ["Synthetic summary."]), saved)
            check(f"summary_progress_{case}", (result, store.counters.get(chat, SUMMARY_MARK)) == (expected, expected), result)
        finally:
            store.close()

    for before, after, advanced in product(range(4), range(4), (False, True)):
        if before + after:
            asyncio.run(scenario(before, after, advanced))


def test_retired_sticker_never_returns() -> None:
    from itertools import product

    store = Store(":memory:")
    try:
        for index, (kind, other, pad) in enumerate(product(("sticker", "animation"), (False, True), ("", " "))):
            chat = -100160
            uid = f"retired_{index}"
            added = store.stickers.add("file", uid, "", "set", kind=kind, chat_id=chat)
            row = store.stickers.by_unique(uid)
            check(f"sticker_added_{index}", added and row is not None)
            check(f"sticker_retired_{index}", store.stickers.retire(row["id"]))
            again = store.stickers.add("new_file", pad + uid + pad, "", "set", kind=kind, chat_id=chat - int(other))
            check(f"retired_stays_out_{index}", not again and store.stickers.by_unique(uid) is None)
            check(f"unrelated_stays_valid_{index}", store.stickers.add("other", uid + "x", "", "set", chat_id=chat))
    finally:
        store.close()


def test_summaries_persistence_and_formatting() -> None:
    print("\n--- Section 9: Long History Summaries Persistence & Rendering ---")
    import shutil
    import tempfile

    from app.textutil import render_summaries

    tmp = tempfile.mkdtemp(prefix="test_db_summary_")
    db_path = os.path.join(tmp, "bot.db")
    store = None
    try:
        store = Store(db_path, retention=400)
        # Persistence & idempotency
        first = store.summaries.add(-1001, 1, 10, "2026-09-26T12:00:00", "summary text 1", 5, 100)
        dup = store.summaries.add(-1001, 1, 10, "2026-09-26T12:00:00", "duplicate text", 5, 100)
        check("s9_add_summary_first_true", first is True)
        check("s9_add_summary_dup_false", dup is False)

        store.summaries.add(-1001, 11, 20, "2026-09-27T12:00:00", "summary text 2", 3, 60)
        rows = store.summaries.latest(-1001, 5)
        check("s9_latest_summaries_count", len(rows) == 2)
        check("s9_latest_summaries_desc_order", [r["upto_message_id"] for r in rows] == [20, 10])
        check("s9_latest_summaries_isolation", store.summaries.latest(-1002, 5) == [])

        # render_summaries text formatting & budget truncation
        check("s9_render_summaries_empty", render_summaries([], 500) == "")
        check("s9_render_summaries_zero_budget", render_summaries([{"day": "d", "text": "x"}], 0) == "")

        single = render_summaries([{"day": "2026-09-26", "text": "hello"}], 500)
        check("s9_render_summaries_format", single == "【更早的对话摘要】\n[2026-09-26] hello")

        multi = render_summaries(
            [{"day": "2026-09-27", "text": "newest"}, {"day": "2026-09-26", "text": "oldest"}],
            500,
        )
        check("s9_render_summaries_chrono_order", multi == "【更早的对话摘要】\n[2026-09-26] oldest\n[2026-09-27] newest")

        trunc = render_summaries([{"day": "", "text": "a" * 100}], 40)
        check("s9_render_summaries_budget_truncated", len(trunc) <= 40 and trunc.endswith("…"))
    finally:
        if store is not None:
            store.close()
        shutil.rmtree(tmp, ignore_errors=True)

def test_partial_migration_restart_recovery() -> None:
    """A startup that dies mid-migration is finished by the next start.

    Each MIGRATIONS step checks PRAGMA table_info before its ALTER, so the
    columns added before a failure stay, the rest are added on restart, and
    no data is lost. This pins that property for every step.
    """
    print("\n--- Partial Migration Restart Recovery ---")
    import app.db.store as store_mod
    from app.db.schema import MIGRATIONS

    tmp = tempfile.mkdtemp()
    try:
        base = os.path.join(tmp, "old.db")
        store = Store(base)
        store.memories.add(-1029, "Alice likes tea")
        store.close()
        # Simulate an old database: drop every migrated column SQLite can drop.
        conn = sqlite3.connect(base)
        dropped = 0
        for table, column, _ in MIGRATIONS:
            try:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
                dropped += 1
            except sqlite3.Error:
                pass
        conn.commit()
        conn.close()
        check("b29_old_db_simulated", dropped >= len(MIGRATIONS) // 2, f"dropped {dropped}")

        failures = 0
        recovered = 0
        for step in range(len(MIGRATIONS)):
            path = os.path.join(tmp, f"step{step}.db")
            shutil.copy(base, path)
            broken = list(MIGRATIONS)
            table, column, _ = broken[step]
            broken[step] = (table, column, "ALTER TABLE no_such_table ADD COLUMN x INTEGER")
            with patch.object(store_mod, "MIGRATIONS", tuple(broken)):
                try:
                    Store(path).close()
                except sqlite3.Error:
                    failures += 1
            store = Store(path)
            try:
                complete = all(
                    col in {str(r["name"]) for r in store._conn.execute(f"PRAGMA table_info({tbl})")}
                    for tbl, col, _ in MIGRATIONS
                )
                kept = store._conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
            finally:
                store.close()
            recovered += int(complete and kept)
        check("b29_failures_injected", failures == dropped, f"failures={failures} dropped={dropped}")
        check("b29_every_step_recovers_on_restart", recovered == len(MIGRATIONS), f"{recovered}/{len(MIGRATIONS)}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_store_run_keeps_loop_responsive() -> None:
    """A write handed to Store.run must not stall the event loop."""
    print("\n--- Store.run off-loop writes ---")
    import asyncio

    store = Store(":memory:")
    try:
        held = threading.Event()
        release = threading.Event()

        def hold_lock() -> None:
            with store._lock:
                held.set()
                release.wait(5)

        holder = threading.Thread(target=hold_lock)
        holder.start()
        held.wait(5)

        async def scenario() -> tuple[float, int, float]:
            loop = asyncio.get_running_loop()
            worst = 0.0

            async def ticker(stop: asyncio.Event) -> None:
                nonlocal worst
                while not stop.is_set():
                    t0 = loop.time()
                    await asyncio.sleep(0.02)
                    worst = max(worst, loop.time() - t0 - 0.02)

            stop = asyncio.Event()
            tick = asyncio.create_task(ticker(stop))
            # The ticker starts its first interval before the call: a call that blocks the loop is then inside it.
            # With no yield here, a call on the loop ran before the ticker began, and the check passed.
            await asyncio.sleep(0)
            loop.call_later(1.0, release.set)
            t0 = loop.time()
            row_id = await store.run(
                store.messages.record, -1001, 7, "Alice", "hello", username="alice", message_id=42
            )
            waited = loop.time() - t0
            stop.set()
            await tick
            return worst, row_id, waited

        worst, row_id, waited = asyncio.run(scenario())
        holder.join(5)
        check("store_run_waited_for_lock", waited >= 0.9, f"waited {waited:.2f}s")
        # A call on the loop would wait for the lock: a lag near 1.0 s. The limit is half of that, so a loaded
        # 2-core host (378 ms on 2026-11-21) does not fail the check.
        check("store_run_loop_lag_under_500ms", worst < 0.5, f"worst lag {worst * 1000:.0f} ms")
        row = store._conn.execute(
            "SELECT text, kind, message_id FROM messages WHERE id = ?", (row_id,)
        ).fetchone()
        check("record_message_stored", row is not None and tuple(row) == ("hello", "text", 42), f"got {row}")
        prof = store._conn.execute(
            "SELECT COUNT(*) FROM profiles WHERE chat_id = -1001 AND user_id = 7"
        ).fetchone()[0]
        check("record_message_touched_profile", prof == 1)

        row_id_anon = store.messages.record(-1001, 1087968824, "AnonAdmin", "anon text", profile=False)
        check("record_message_profile_false_stored", row_id_anon > 0)
        prof_anon = store._conn.execute(
            "SELECT COUNT(*) FROM profiles WHERE chat_id = -1001 AND user_id = 1087968824"
        ).fetchone()[0]
        check("record_message_profile_false_omits_touch_profile", prof_anon == 0)

        async def ordered() -> list[int]:
            return list(
                await asyncio.gather(
                    *(store.run(store.messages.record, -1002, 8, "Bob", f"m{i}") for i in range(20))
                )
            )

        ids = asyncio.run(ordered())
        check("store_run_keeps_submission_order", ids == sorted(ids), f"got {ids}")

        # The caller's ContextVars (the chat locale) reach the worker thread.
        from app.i18n import get_context_locale, set_context_locale

        async def seen_locale() -> str:
            set_context_locale("en")
            return await store.run(get_context_locale)

        check("store_run_copies_context", asyncio.run(seen_locale()) == "en")

        # An edit queued behind its message's insert is applied, not lost.
        async def insert_then_edit() -> str:
            hold = threading.Event()
            blocker = store.run(hold.wait, 5)
            insert = store.run(store.messages.record, -1003, 9, "Carol", "before", message_id=555)
            edit = store.run(store.messages.update_by_message_id, -1003, 555, "after")
            hold.set()
            await asyncio.gather(blocker, insert, edit)
            row = store._conn.execute(
                "SELECT text FROM messages WHERE chat_id = -1003 AND message_id = 555"
            ).fetchone()
            return row[0] if row else ""

        got = asyncio.run(insert_then_edit())
        check("store_run_edit_after_queued_insert", got == "after", f"got {got!r}")
    finally:
        store.close()
    check("store_close_after_run_ok", True)


def test_recall_runs_off_loop() -> None:
    """Reply-path memory recall waits on the store lock without stalling the loop."""
    import asyncio

    store = Store(":memory:")
    try:
        store.memories.add(-1004, "Alice loves green tea in the morning")
        store.memories.add(-1004, "Bob plays chess every weekend")

        async def scenario() -> tuple[list[dict], float]:
            loop = asyncio.get_running_loop()
            held = threading.Event()

            def hold_lock() -> None:
                with store._lock:
                    held.set()
                    time.sleep(1.0)

            holder = threading.Thread(target=hold_lock)
            holder.start()
            held.wait(2)
            worst = 0.0

            async def probe() -> None:
                nonlocal worst
                for _ in range(20):
                    t0 = loop.time()
                    await asyncio.sleep(0.05)
                    worst = max(worst, loop.time() - t0 - 0.05)

            # The probe starts first: a recall that blocks the loop is then inside a probe interval. In the
            # other order, a recall on the loop ran before the probe began, and the check passed.
            _, hits = await asyncio.gather(probe(), store.run(store.memories.recall_dated, -1004, "green tea", 5))
            holder.join()
            return hits, worst

        hits, worst = asyncio.run(scenario())
        check("recall_off_loop_finds_memory", any("green tea" in h["content"] for h in hits), f"got {hits}")
        # A recall on the loop would wait for the lock: a lag near 1.0 s. The limit is half of that, so a loaded
        # 2-core host (0.249 s on 2026-11-21) does not fail the check.
        check("recall_off_loop_lag_under_500ms", worst < 0.5, f"lag {worst:.3f}s")
    finally:
        store.close()


def test_store_recent_fill_and_bot_messages() -> None:
    print("\n--- Section: Store recent_fill & recent_bot_messages public APIs ---")
    store = Store(":memory:")
    try:
        # 1. recent_fill property and set_recent_fill clamping
        check("s_store_has_recent_fill_prop", hasattr(store.memories, "recent_fill"))
        check("s_store_has_set_recent_fill", hasattr(store.memories, "set_recent_fill"))
        store.memories.set_recent_fill(20)
        check("s_store_set_recent_fill_applies", store.memories.recent_fill == 20)
        store.memories.set_recent_fill(-10)
        check("s_store_set_recent_fill_clamps_min", store.memories.recent_fill == 0)

        # 2. recent_bot_messages query
        chat_id = -100777
        bot_id = 999
        store.messages._add(chat_id, bot_id, "Bot", "Message 1")
        store.messages._add(chat_id, 1234, "User", "User reply")
        store.messages._add(chat_id, bot_id, "Bot", "Message 2")
        store.messages._add(chat_id, bot_id, "Bot", "   ")
        msgs = store.messages.recent_of_bot(chat_id, bot_id, limit=5)
        check("s_store_recent_bot_messages_returns_texts", msgs == ["Message 2", "Message 1"], f"got {msgs}")
        check("s_store_recent_bot_messages_empty_bot_id", store.messages.recent_of_bot(chat_id, 0) == [])
    finally:
        store.close()


@contextlib.contextmanager
def _optout_store(opted_out: bool):
    """A store with one memory of member 111 (A) and one of member 222 (B); with `opted_out`, A used /forgetme."""
    store = Store(":memory:")
    try:
        chat_id = -100123
        text_a = "A-secret-apple favorite fruit"
        text_b = "B-visible-banana favorite fruit"
        vec = [1.0, 0.0, 0.0]

        # Baseline: insert memories sourced from member 111 (A) and member 222 (B)
        store.memories.add(chat_id, text_a, source_user_id=111, embedding=vec)
        store.memories.add(chat_id, text_b, source_user_id=222, embedding=vec)
        if opted_out:
            store.forgetme.set(111, True)
        yield store, chat_id, text_a, text_b, vec
    finally:
        store.close()


def test_profile_optout_hides_sourced_memories_across_all_read_paths() -> None:
    """/forgetme opt-out hides sourced memories across all Group 1 read paths."""
    print("\n--- Section: /forgetme opt-out memory read paths privacy invariant ---")
    with _optout_store(opted_out=False) as (store, chat_id, text_a, text_b, vec):
        base_mems = store.memories.texts(chat_id)
        check(
            "s_optout_baseline_contains_both",
            text_a in base_mems and text_b in base_mems,
            f"baseline memories missing entries: {base_mems}",
        )

        # Opt member A (111) out
        store.forgetme.set(111, True)

        # 1. memories()
        res_memories = store.memories.texts(chat_id)
        check(
            "s_optout_memories_hides_a",
            text_a not in res_memories,
            f"memories leaked opted-out text: {res_memories}",
        )
        check(
            "s_optout_memories_retains_b",
            text_b in res_memories,
            f"memories missing active text: {res_memories}",
        )

        # 2. list_memories_admin()
        res_admin = [m["content"] for m in store.memories.list_admin(chat_id, limit=20)]
        check(
            "s_optout_list_memories_admin_hides_a",
            text_a not in res_admin,
            f"list_memories_admin leaked opted-out text: {res_admin}",
        )
        check(
            "s_optout_list_memories_admin_retains_b",
            text_b in res_admin,
            f"list_memories_admin missing active text: {res_admin}",
        )

        # 3. vector_search()
        res_vector = [m["content"] for m in recall.vector_search(store, chat_id, vec, limit=10, min_similarity=0.1)]
        check(
            "s_optout_vector_search_hides_a",
            text_a not in res_vector,
            f"vector_search leaked opted-out text: {res_vector}",
        )
        check(
            "s_optout_vector_search_retains_b",
            text_b in res_vector,
            f"vector_search missing active text: {res_vector}",
        )

        # 4. recall_dated()
        res_recall_dated = [m["content"] for m in store.memories.recall_dated(chat_id, "favorite fruit", limit=10)]
        check(
            "s_optout_recall_dated_hides_a",
            text_a not in res_recall_dated,
            f"recall_dated leaked opted-out text: {res_recall_dated}",
        )
        check(
            "s_optout_recall_dated_retains_b",
            text_b in res_recall_dated,
            f"recall_dated missing active text: {res_recall_dated}",
        )

        # 5. recall()
        res_recall = store.memories.recall(chat_id, "favorite fruit", limit=10)
        check(
            "s_optout_recall_hides_a",
            text_a not in res_recall,
            f"recall leaked opted-out text: {res_recall}",
        )
        check(
            "s_optout_recall_retains_b",
            text_b in res_recall,
            f"recall missing active text: {res_recall}",
        )

        # 6. search_memories_global() scoped to chat_id
        res_search_chat = [
            m["content"] for m in store.memories.search_global("favorite fruit", chat_id=chat_id)
        ]
        check(
            "s_optout_search_memories_global_chat_hides_a",
            text_a not in res_search_chat,
            f"search_memories_global(chat_id) leaked opted-out text: {res_search_chat}",
        )
        check(
            "s_optout_search_memories_global_chat_retains_b",
            text_b in res_search_chat,
            f"search_memories_global(chat_id) missing active text: {res_search_chat}",
        )

        # 7. search_memories_global() across all chats
        res_search_all = [
            m["content"] for m in store.memories.search_global("favorite fruit")
        ]
        check(
            "s_optout_search_memories_global_all_hides_a",
            text_a not in res_search_all,
            f"search_memories_global(all) leaked opted-out text: {res_search_all}",
        )
        check(
            "s_optout_search_memories_global_all_retains_b",
            text_b in res_search_all,
            f"search_memories_global(all) missing active text: {res_search_all}",
        )

        # 8. sample_member_memories()
        res_sample = store.memories.sample_of_member(chat_id, "favorite", limit=10)
        check(
            "s_optout_sample_member_memories_hides_a",
            not any(text_a in s for s in res_sample),
            f"sample_member_memories leaked opted-out text: {res_sample}",
        )
        check(
            "s_optout_sample_member_memories_retains_b",
            any(text_b in s for s in res_sample),
            f"sample_member_memories missing active text: {res_sample}",
        )

        # 8b. newest_memories(): the read of her first message in a chat
        res_newest = store.memories.newest(chat_id, 10)
        check(
            "s_optout_newest_memories_hides_a",
            text_a not in res_newest,
            f"newest_memories leaked opted-out text: {res_newest}",
        )
        check(
            "s_optout_newest_memories_retains_b",
            text_b in res_newest,
            f"newest_memories missing active text: {res_newest}",
        )


def test_profile_optout_hides_the_recent_fill_and_the_messages() -> None:
    """The recent fill of a recall and the message reads leave out an opted-out member."""
    with _optout_store(opted_out=True) as (store, chat_id, text_a, text_b, vec):
        # 9. recall_dated() recent-fill path: a query that only B matches leaves room,
        #    and the fill must not pad the results with A's high-weight memory.
        fill_store = Store(":memory:", recent_fill=5)
        try:
            fill_store.memories.add(chat_id, "A-secret-apple diary entry", weight=9, source_user_id=111)
            fill_store.memories.add(chat_id, "B-visible-banana smoothie", weight=1, source_user_id=222)
            fill_store.forgetme.set(111, True)
            res_fill = [m["content"] for m in fill_store.memories.recall_dated(chat_id, "banana smoothie", limit=10)]
            check(
                "s_optout_recall_dated_recent_fill_hides_a",
                not any("A-secret-apple" in c for c in res_fill),
                f"recall_dated recent fill leaked opted-out text: {res_fill}",
            )
            check(
                "s_optout_recall_dated_recent_fill_retains_b",
                any("B-visible-banana" in c for c in res_fill),
                f"recall_dated recent fill missing active text: {res_fill}",
            )
        finally:
            fill_store.close()

        # 9b. Private-chat group context (dm_groups): the group messages that A
        # sent stay out of a private chat, in both reads.
        store.messages._add(chat_id, 222, "B", "B-group-line before", message_id=701)
        store.messages._add(chat_id, 111, "A", "A-group-secret", message_id=702)
        store.messages._add(chat_id, 222, "B", "B-group-line after", message_id=703)
        res_rows = [r["text"] for r in store.messages.group_rows_upto_user(chat_id, 222, 10)]
        check(
            "s_optout_group_rows_upto_user_hides_a",
            "A-group-secret" not in res_rows and "B-group-line after" in res_rows,
            f"group_rows_upto_user leaked opted-out text: {res_rows}",
        )
        check(
            "s_optout_groups_posted_in_hides_a",
            store.messages.groups_posted_in(111, [chat_id], 0) == [] and store.messages.groups_posted_in(222, [chat_id], 0) == [chat_id],
            "groups_posted_in used an opted-out member's messages",
        )

        # 9b2. recent_rows_by_chat (the note about her other chats): A's messages stay out,
        # and so do her own lines that answer A, reply to A or have A's name.
        her = 999
        store.messages._add(chat_id, 111, "Avery", "Avery-private-line", message_id=704)
        store.messages._add(chat_id, her, "Nami", "her answer to the hidden line", message_id=705)
        store.messages._add(chat_id, 222, "B", "B-group-line later", message_id=706)
        store.messages._add(chat_id, her, "Nami", "her line to B", message_id=707)
        store.messages._add(chat_id, her, "Nami", "her quoted reply", message_id=708, reply_to_name="Avery")
        store.messages._add(chat_id, her, "Nami", "her line about Avery", message_id=709)
        res_by_chat = [
            r["text"]
            for _, earlier, rows in store.messages.recent_rows_by_chat([chat_id], 0, 10, bot_id=her)
            for r in (*earlier, *rows)
        ]
        check(
            "s_optout_recent_rows_by_chat_hides_a",
            "A-group-secret" not in res_by_chat and "Avery-private-line" not in res_by_chat
            and "B-group-line after" in res_by_chat and "her line to B" in res_by_chat,
            f"recent_rows_by_chat leaked opted-out text: {res_by_chat}",
        )
        check(
            "s_optout_recent_rows_by_chat_hides_her_answers_to_a",
            "her answer to the hidden line" not in res_by_chat and "her quoted reply" not in res_by_chat
            and "her line about Avery" not in res_by_chat,
            f"recent_rows_by_chat kept her answer to an opted-out member: {res_by_chat}",
        )

        # 9c. search_chat (her chat search tool): A's messages stay out.
        store.messages._add(chat_id, 111, "A", "A-searchable-secret apple", message_id=711)
        store.messages._add(chat_id, 222, "B", "B-searchable apple", message_id=712)
        res_search = [r["text"] for r in store.messages.search(chat_id, "apple", since_ts=0)]
        check(
            "s_optout_search_messages_hides_a",
            "A-searchable-secret apple" not in res_search and "B-searchable apple" in res_search,
            f"search_messages leaked opted-out text: {res_search}",
        )

        # 9d. member_history (the absence note): nothing for A.
        check(
            "s_optout_member_history_hides_a",
            store.messages.member_history(chat_id, 111, 10**9) is None and store.messages.member_history(chat_id, 222, 10**9) is not None,
            "member_history returned data for an opted-out member",
        )


def test_search_hides_the_lines_about_and_to_a_forgotten_member() -> None:
    """`search_chat` found a line of another member that names or answers a /forgetme member. The search
    gives only the lines that `Forgetme.drop_lines` keeps (synthetic IDs, names and text)."""
    print("\n--- Section: /forgetme and the search of the chat ---")
    chat_id, zorblat, bo, cy = -100123, 111, 222, 333
    store = Store(":memory:")
    try:
        store.profiles.touch(chat_id, zorblat, "Zorblat", "")
        for message_id, (user, name, text, answers) in enumerate((
            (cy, "Cy", "oldest trip", {}),
            (bo, "Bo", "older trip", {}),
            (zorblat, "Zorblat", "we go to the lake", {}),
            (zorblat, "Zorblat", "my trip", {}),
            (bo, "Bo", "Zorblat had a trip", {}),
            (cy, "Cy", "what a trip", {"reply_to_id": 3}),
            (cy, "Cy", "nice trip", {"reply_to_id": 900, "reply_to_name": "Zorblat"}),
            (bo, "Bo", "a trip by train", {"reply_to_id": 1, "reply_to_name": "Cy"}),
        ), 1):
            store.messages._add(chat_id, user, name, text, message_id=message_id, **answers)

        def found(**limits: int) -> list[str]:
            return [r["text"] for r in store.messages.search(chat_id, "trip", since_ts=0, **limits)]

        check("s_optout_search_control_finds_each_line", len(found()) == 7, str(found()))
        store.forgetme.set(zorblat, True)
        got = found()
        check("s_optout_search_hides_a_line_that_names_a", "Zorblat had a trip" not in got, str(got))
        check("s_optout_search_hides_an_answer_to_a", "what a trip" not in got, str(got))
        check("s_optout_search_hides_an_answer_to_a_line_of_a_that_is_not_stored", "nice trip" not in got, str(got))
        check("s_optout_search_hidden_lines_use_no_place_of_the_limit",
              found(limit=2) == ["a trip by train", "older trip"], str(found(limit=2)))
        # 5 rows of the scan: the 5 newest lines of the other members. The lines of the member use none of them.
        store.messages.SEARCH_SCAN_ROWS = 5
        check("s_optout_search_scan_has_a_limit_without_the_lines_of_a", found() == ["a trip by train", "older trip"],
              str(found()))
    finally:
        store.close()


def test_s74_each_reader_of_the_last_lines_obeys_forgetme() -> None:
    """The notes about her groups and her other chats, the topic page of a group and the list of her last
    lines showed lines about and to a /forgetme member. Each case is one chat with one such line between two free
    lines (synthetic IDs, names and text)."""
    print("\n--- Section: /forgetme and the readers of the last lines ---")
    import dataclasses

    from app.across_chats import other_chats_note
    from app.config import Settings
    from app.dm_groups import dm_group_note
    from app.summaries import build_group_digest

    chat, zorblat, bo, owner, her = -100123, 111, 222, 900, 999
    now = time.time()
    settings = dataclasses.replace(
        Settings.load(), allowed_chat_ids=frozenset({chat}), allow_any_chat=False, owner_ids=frozenset({owner}),
        self_across_chats=True, muted_names=(),
    )
    stored, not_stored = {"reply_to_id": 1}, {"reply_to_id": 900, "reply_to_name": "Zorblat"}
    cases = {
        "sent": (zorblat, "Zorblat", "my green kite", {}),
        "names": (bo, "Bo", "Zorblat likes the lake", {}),
        "answers": (bo, "Bo", "that is a blue boat", stored),
        "answers_a_line_that_is_not_stored": (bo, "Bo", "a nice yellow hat", not_stored),
        "her_names": (her, "Nami", "Zorblat is funny", {}),
        "her_answers": (her, "Nami", "sleep well then", stored),
    }
    readers = {
        "other_chats": lambda s: other_chats_note(s, settings, chat_id=owner, bot_id=her, now=now)[1],
        "dm_groups": lambda s: dm_group_note(s, settings, user_id=owner, user_name="Owner", now=now)[1],
        "digest": lambda s: build_group_digest(s, chat, "Lab", "en"),
        "her_last_lines": lambda s: str(s.messages.recent_of_bot(chat, her)),
    }

    @contextlib.contextmanager
    def group(*lines: tuple):
        store = Store(":memory:")
        try:
            store.profiles.touch(chat, zorblat, "Zorblat", "")
            store.group_titles.remember(chat, "Lab")
            for message_id, (user, name, text, answers) in enumerate(lines, 1):
                store.messages._add(chat, user, name, text, message_id=message_id, ts=now - 900 + message_id, **answers)
            yield store
        finally:
            store.close()

    first, before, after = ((zorblat, "Zorblat", "a red kite", {}), (bo, "Bo", "an early line", {}),
                            (owner, "Owner", "a late line", {}))
    for reader, read in readers.items():
        # The list of her last lines has no line of a member.
        hers = reader == "her_last_lines"
        mine = {case: line for case, line in cases.items() if not hers or line[0] == her}
        shown_before: dict[str, str] = {}
        shown_after: dict[str, str] = {}
        for case, line in mine.items():
            with group(first, before, line, after) as store:
                shown_before[case] = read(store)
                store.forgetme.set(zorblat, True)
                shown_after[case] = read(store)
        check(f"s74_{reader}_control_shows_each_line", all(mine[c][2] in text for c, text in shown_before.items()),
              str(shown_before))
        for case, text in shown_after.items():
            check(f"s74_{reader}_hides_{case}", mine[case][2] not in text, text)
        if not hers:
            check(f"s74_{reader}_keeps_the_other_lines",
                  all("an early line" in text and "a late line" in text for text in shown_after.values()),
                  str(shown_after))
        # 60 hidden lines are more than each limit, and more than two steps of the read.
        many = [((her, "Nami") if n % 2 else (bo, "Bo")) + (f"Zorblat said {n}", {}) for n in range(60)]
        with group((her, "Nami", "her early line", {}), before, *many, after) as store:
            store.forgetme.set(zorblat, True)
            text = read(store)
        check(f"s74_{reader}_a_hidden_line_uses_no_place_of_the_limit", "her early line" in text, text)


def test_s74_her_answers_to_a_forgotten_member_stay_in_their_chat() -> None:
    """`recent_rows_by_chat` hides more of her lines than `Forgetme.drop_lines`: her line after a message of the
    member, and a line with a name that an active member also has (synthetic IDs, names and text)."""
    print("\n--- Section: /forgetme and her answers in another chat ---")
    chat, forgotten, active, bo, her = -100123, 111, 333, 222, 999
    store = Store(":memory:")
    try:
        store.profiles.touch(chat, forgotten, "Mio", "")
        store.profiles.touch(chat, active, "Mio", "")
        for message_id, (user, name, text, answered) in enumerate((
            (bo, "Bo", "an early line", ""),
            (forgotten, "Mio", "a red kite", ""),
            (her, "Nami", "what a nice one", ""),
            (her, "Nami", "fly it again", ""),
            (bo, "Bo", "a free line", ""),
            (her, "Nami", "sleep well then", "Mio"),
            (her, "Nami", "Mio is funny", ""),
            (bo, "Bo", "a late line", ""),
        ), 1):
            store.messages._add(chat, user, name, text, message_id=message_id, reply_to_name=answered)
        store.forgetme.set(forgotten, True)
        hers = {"what a nice one", "fly it again", "sleep well then", "Mio is funny"}

        def other_chat(limit: int) -> list[str]:
            found = store.messages.recent_rows_by_chat([chat], 0, limit, bot_id=her)
            return [r["text"] for _, _, rows in found for r in rows]

        plain = {r["text"] for r in store.messages.visible(chat, 9, read="s74")}
        check("s74_control_the_line_rule_keeps_her_lines", hers <= plain, str(plain))
        got = other_chat(9)
        for text in sorted(hers):
            check(f"s74_other_chat_hides_{text.replace(' ', '_')}", text not in got, str(got))
        check("s74_other_chat_keeps_the_other_lines", got == ["an early line", "a free line", "a late line"], str(got))
    finally:
        store.close()
    # The message of the member is older than each row of the limit: her lines with the shared name stay hidden.
    store = Store(":memory:")
    try:
        store.profiles.touch(chat, forgotten, "Mio", "")
        store.profiles.touch(chat, active, "Mio", "")
        lines = [(forgotten, "Mio", "a red kite", {}), *((bo, "Bo", f"early {n}", {}) for n in range(9)),
                 (active, "Mio", "an active line", {}), (her, "Nami", "Mio is funny", {}),
                 (her, "Nami", "sleep well then", {"reply_to_id": 900, "reply_to_name": "Mio"}),
                 (her, "Nami", "you too", {"reply_to_id": 11, "reply_to_name": "Mio"}), (bo, "Bo", "a late line", {})]
        for message_id, (user, name, text, answers) in enumerate(lines, 1):
            store.messages._add(chat, user, name, text, message_id=message_id, **answers)
        store.forgetme.set(forgotten, True)
        for limit in (3, 5, 20):
            got = [r["text"] for r in store.messages.recent_rows_by_chat([chat], 0, limit, bot_id=her)[0][2]]
            check(f"s74_other_chat_shared_name_with_{limit}_rows",
                  got[-3:] == ["an active line", "you too", "a late line"] and "Mio is funny" not in got, str(got))
    finally:
        store.close()
    # Her answer to a name: one that the member takes after the names were read, and names that the text matcher leaves out.
    for case, first, later, answered in (("new", "Mio", "Zorblat", "Zorblat"), ("one_character", "A", "A", "a"),
                                         ("common_word", "the", "the", "The"), ("empty", "Mio", "", "Mio")):
        store = Store(":memory:")
        try:
            store.profiles.touch(chat, forgotten, first, "")
            store.messages._add(chat, bo, "Bo", "an early line", message_id=1)
            store.forgetme.set(forgotten, True)
            store.messages.recent_rows_by_chat([chat], 0, 5, bot_id=her)
            for message_id, (user, name, text, answers) in enumerate((
                (forgotten, later, "a red kite", {}), (bo, "Bo", "a free line", {}), (her, "Nami", "a line to all", {}),
                (her, "Nami", "sleep well then", {"reply_to_id": 900, "reply_to_name": answered}), (bo, "Bo", "a late line", {}),
            ), 2):
                store.messages._add(chat, user, name, text, message_id=message_id, **answers)
            shown = ["an early line", "a free line", "a line to all", "a late line"]
            # A limit of 2 or 3 does not reach the message of the member.
            got = {n: [r["text"] for r in store.messages.recent_rows_by_chat([chat], 0, n, bot_id=her)[0][2]] for n in (2, 3, 9)}
            check(f"s74_other_chat_answer_to_a_name_{case}", got == {2: shown[-2:], 3: shown[-3:], 9: shown}, str(got))
        finally:
            store.close()
    # Each filter of names knows the new name at once, and not only after the time that the names are kept.
    store = Store(":memory:")
    try:
        store.profiles.touch(chat, forgotten, "Mio", "")
        store.forgetme.set(forgotten, True)
        store.messages._add(chat, bo, "Bo", "a free line", message_id=1)
        before = [r["text"] for r in store.messages.visible(chat, 5, read="s74")]
        store.messages._add(chat, forgotten, "Zorblat", "a red kite", message_id=2)
        store.messages._add(chat, bo, "Bo", "Zorblat likes the lake", message_id=3)
        got = [r["text"] for r in store.messages.visible(chat, 5, read="s74")]
        check("s74_a_new_name_of_the_member_counts_at_once", before == got == ["a free line"], str((before, got)))
    finally:
        store.close()
    # The limit ends inside a run of her answers, of each length: the read goes back to the message that they answer.
    for run in (1, 2, 5, 9):
        for speaker, name, shown in ((forgotten, "Mio", 0), (bo, "Bo", 2)):
            store = Store(":memory:")
            try:
                store.profiles.touch(chat, forgotten, "Mio", "")
                store.messages._add(chat, bo, "Bo", "an early line", message_id=1)
                store.messages._add(chat, speaker, name, "a red kite", message_id=2)
                for n in range(run):
                    store.messages._add(chat, her, "Nami", f"her answer {n}", message_id=3 + n)
                for n in range(3):
                    store.messages._add(chat, bo, "Bo", f"a late line {n}", message_id=20 + n)
                store.forgetme.set(forgotten, True)
                rows = store.messages.recent_rows_by_chat([chat], 0, 5, bot_id=her)[0][2]
                hers_shown = sum(r["text"].startswith("her answer") for r in rows)
                check(f"s74_other_chat_run_of_{run}_answers_to_{name}", hers_shown == min(shown, run),
                      str([r["text"] for r in rows]))
            finally:
                store.close()


def test_profile_optout_hides_the_notes_and_the_names_and_an_undo_restores() -> None:
    """Her notes and the names of her diary filter leave out an opted-out member; an undo restores the memories."""
    with _optout_store(opted_out=True) as (store, chat_id, text_a, text_b, vec):
        # 9e. thoughts_open (her notes, now also in reply prompts): A's note stays out.
        store.thoughts._add(chat_id, "A-note", motivation=2, source_user_id=111)
        store.thoughts._add(chat_id, "B-note", motivation=2, source_user_id=222)
        notes = [t["text"] for t in store.thoughts.open(chat_id, limit=20)]
        check("s_optout_thoughts_open_hides_a", "A-note" not in notes and "B-note" in notes, f"thoughts_open leaked: {notes}")
        # 9f. A note for a later time: after its time, A's note stays out too.
        base = time.time()
        store.thoughts._add(chat_id, "A-later", motivation=4, source_user_id=111, due_at=int(base) + 3600, now=base)
        store.thoughts._add(chat_id, "B-later", motivation=4, source_user_id=222, due_at=int(base) + 3600, now=base)
        due_notes = [t["text"] for t in store.thoughts.open(chat_id, now=base + 3700, limit=20)]
        check("s_optout_due_note_hides_a", "A-later" not in due_notes and "B-later" in due_notes, f"due notes leaked: {due_notes}")
        # 9g. Her diary filter: the names of A are listed, so diary entries with them are left out.
        store.profiles.touch(chat_id, 111, "Alicia Opt", "alicia_opt")
        store.profiles.touch(chat_id, 222, "Bea Stay", "bea_stay")
        # The names were read at the opt-out; the new profile names come when the cache expires.
        store.forgetme.FORGOTTEN_NAMES_SECONDS = 0.0
        hidden_names = store.forgetme.names()
        check(
            "s_optout_diary_names_list_a_only",
            {"Alicia Opt", "alicia_opt"} <= hidden_names and not hidden_names & {"Bea Stay", "bea_stay"},
            str(hidden_names),
        )

        # 10. Opt member A back in within undo window
        store.forgetme.set(111, False)
        res_restored = store.memories.texts(chat_id)
        check(
            "s_optout_undo_restores_a_within_window",
            text_a in res_restored and text_b in res_restored,
            f"optout undo failed to restore memories: {res_restored}",
        )


def test_forgetme_name_filter_keeps_the_count() -> None:
    """A row that names a /forgetme member does not take a slot of the limit."""
    print("\n--- Section: /forgetme name filter before the limit ---")
    import logging

    from app import trace

    chat_id, alpha, mio = -100123, 111, 22222
    store = Store(":memory:")
    try:
        store.profiles.touch(chat_id, alpha, "Alpha", "")
        store.profiles.touch(chat_id, mio, "Mio", "")
        base = time.time() - 1000
        # The 3 older rows do not name Mio; the 5 newer (or stronger) rows do.
        kept = ["Alpha grows tomatoes", "Alpha repairs old radios", "Alpha swims on Sundays"]
        named = ["Mio likes jazz", "Mio lost a glove", "Mio paints birds", "Mio visits Kyoto", "Mio reads poems"]
        for i, text in enumerate(kept):
            store.thoughts._add(chat_id, text, motivation=1, source_user_id=alpha, now=base + i)
            store.memories.add(chat_id, text, source_user_id=alpha)
            store.summaries.add(chat_id, 10 * i + 1, 10 * i + 9, "2026-11-14", text, 9, 100)
        for i, text in enumerate(named):
            store.thoughts._add(chat_id, text, motivation=3, source_user_id=alpha, now=base + 10 + i)
            store.memories.add(chat_id, text, source_user_id=alpha)
            store.summaries.add(chat_id, 100 + 10 * i + 1, 100 + 10 * i + 9, "2026-11-14", text, 9, 100)
        store.forgetme.set(mio, True)
        notes = [t["text"] for t in store.thoughts.open(chat_id, now=base + 100, limit=3)]
        check("s501_thoughts_open_count", sorted(notes) == kept, str(notes))
        lines: list[str] = []

        class Keep(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                lines.append(record.getMessage())

        keep = Keep()
        trace.configure("prompt")
        trace._log.addHandler(keep)
        try:
            mems = store.memories.newest(chat_id, 3)
        finally:
            trace._log.removeHandler(keep)
            trace.configure("")
        check("s501_newest_memories_count", sorted(mems) == kept, str(mems))
        # 2 rounds (3 rows, then 12): one debug line with the rows that the last round dropped.
        ours = [line for line in lines if "read=newest_memories" in line]
        check("s501_one_trace_line_per_read", len(ours) == 1 and "count=5" in ours[0], str(ours))
        sums = [x["text"] for x in store.summaries.latest(chat_id, 3)]
        check("s501_latest_summaries_count", sorted(sums) == kept, str(sums))
    finally:
        store.close()


def test_s79_the_mask_of_names_that_touch() -> None:
    """What `jev.scrub` leaves of a name that shares characters with another one, or that a cut or a mask
    leaves alone. (Synthetic names.)"""
    print("\n--- Section: masks of names that touch ---")
    from app.jev import scrub

    # Two names that share characters are one place, so no part of either one is left. A name that a mask or a cut makes
    # a word of its own goes too, and the start of a name where the text was cut.
    for label, text, muted, more, want in (
        ("a_common_word_in_a_muted_name", "ask So Yeon about the exam", ("So Yeon",), (), "ask ◯◯ about the exam"),
        ("a_common_word_in_a_name_of_the_chat", "ask So Yeon about the exam", (), ("so yeon",), "ask ◯◯ about the exam"),
        ("the_end_of_a_muted_name", "王小明白了吗", ("王小明",), (), "◯◯了吗"),
        ("the_end_of_a_name_of_the_chat", "叫王小明天来", (), ("王小明",), "叫◯◯来"),
        ("after_a_muted_name", "MioZorblat won", ("Mio",), (), "◯◯◯◯ won"),
        ("before_an_address", "WeißB@example.org", (), (), "◯◯[email]"),
        ("before_the_cut_of_a_bubble", "风筝Zorb…", (), (), "风筝◯◯…"),
        ("before_the_cut_of_a_stored_line", "风筝欧阳小", (), (), "风筝◯◯"),
        ("a_short_word_stays", "the zoo is open", (), (), "the zoo is open"),
    ):
        masked = scrub(text, muted, {"So", "明白", "明天", "Zorblat", "Weiß", "欧阳小明"}, more)
        check(f"s79_mask_{label}", masked == want, masked)
    masked = scrub("风 Zorblats", (), {"Zorblat"}, limit=9)
    check("s79_mask_a_word_that_the_limit_makes_a_name", masked == "风 ◯◯", masked)
    masked = [scrub(text, (), {"ßx", "Zorblat"}, limit=limit) for text, limit in (("ß", 1), ("风 ßx", 4), ("ß… Zorblatx", 11))]
    check("s79_mask_is_not_longer_than_the_name", masked == ["◯", "风 ◯◯", "◯… Zorblatx"], masked)


def test_forgetme_name_in_a_handle() -> None:
    """A name of a /forgetme member is found in a handle that joins it to more words. (Synthetic names.)"""
    print("\n--- Section: /forgetme name in a handle ---")
    from app.jev import scrub
    from app.names import names_in_text

    # A handle joins words with "_" and digits. A name of 2 letters keeps the digits, and a name that ends with a
    # digit does not match a longer number.
    handles = {"Mio", "Qz", "user1"}
    for label, text, want in (
        ("underscore_after", "mio_bob is here", True),
        ("underscore_before", "ask bob_mio", True),
        ("digit_after", "mio2 won", True),
        ("digit_before", "team 2mio", True),
        ("two_letter_name_underscore", "qz_art", True),
        ("two_letter_name_digit", "an qz3 file", False),
        ("two_letter_name_after_digit", "the 4qz rule", False),
        ("digit_name_underscore", "user1_b", True),
        ("digit_name_longer_number", "user12 here", False),
        ("letters_around_a_digit_name", "xuser1", False),
    ):
        check(f"s445_matcher_{label}", names_in_text(text, handles) is want, text)
        masked = scrub(text, (), handles)
        check(f"s79_mask_{label}", (masked != text) is want and not names_in_text(masked, handles), masked)
    masked = scrub("x_Zorb…", (), {"Zorblat"})
    check("s79_mask_a_cut_name_after_an_underscore", masked == "x_◯◯…", masked)


def test_forgetme_name_in_text_of_another_member() -> None:
    """A text by member Alpha that names member Mio is left out of each prompt read after Mio's /forgetme."""
    print("\n--- Section: /forgetme name in a text of another member ---")
    import logging

    from app import trace
    from app.jev import scrub
    from app.names import names_in_text

    # The matcher: whole words for Latin names, anywhere for Chinese names, no 1-character names.
    names = {"Mio", "mio_t", "小雪", "用户222", "Mio Tanaka", "雪", "you"}
    for label, text, want in (
        ("latin_word", "remind Mio about the exam", True),
        ("latin_case", "MIO said so", True),
        ("latin_before_cjk", "Mio说她考试", True),
        ("username_at", "@mio_t hi", True),
        ("latin_part", "Tanaka is late", True),
        ("cjk_inside", "问小雪考试", True),
        ("placeholder", "用户222说", True),
        ("inside_word_after", "Mioko likes tea", False),
        ("inside_word_before", "premio day", False),
        ("placeholder_longer_id", "用户2223说", False),
        ("one_char_name", "下雪了", False),
        ("common_word_name", "thank you", False),
    ):
        check(f"s445_matcher_{label}", names_in_text(text, names) is want, text)
        # The mask takes out what the matcher finds, and nothing of another text. "you" is a whole name here.
        masked = scrub(text, (), names - {"you"})
        check(f"s79_mask_{label}", (masked != text) is want and not names_in_text(masked, names), masked)
    for label, text, want in (
        ("each_spelling", "MIO, mio  tanaka和Tanaka", "◯◯, ◯◯和◯◯"),
        ("longest_name_first", "Mio小雪在吗", "◯◯在吗"),
        ("common_word_as_the_whole_name", "are You there", "are ◯◯ there"),
        ("a_letter_that_folds_to_two", "ﬁn ß Mio ß", "ﬁn ß ◯◯ ß"),
        ("spaces_outside_a_name_stay", "a  Mio \n b", "a  ◯◯ \n b"),
    ):
        masked = scrub(text, (), names | {"Mio小雪"})
        check(f"s79_mask_{label}", masked == want, masked)

    chat_id = -100123
    alpha, mio, gamma = 111, 22222, 333
    store = Store(":memory:")
    fill_store = Store(":memory:", recent_fill=5)
    lines: list[str] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    keep = Keep()
    try:
        for st in (store, fill_store):
            st.profiles.touch(chat_id, alpha, "Alpha", "alpha_x")
            # A former name is only in the profile note ("曾用名" line), which /forgetme clears.
            st.profiles.touch(chat_id, mio, "Mimi", "mio_t")
            st.profiles.touch(chat_id, mio, "Mio", "mio_t")
            st.profiles.touch(chat_id, gamma, "Gamma", "")
            # A display name that is only on a message of Mio.
            st.messages._add(chat_id, mio, "Miu", "hello", message_id=801)
        notes = {
            "ask Mio how the exam went": "hide",
            "ask Mimi about the trip": "hide",
            "ask Miu about the tea": "hide",
            "ask Mioko about the concert": "keep",
        }
        for text in notes:
            store.thoughts._add(chat_id, text, motivation=2, source_user_id=alpha)
        memories = {
            "Alpha said that Mio failed the chemistry exam": "hide",
            "Alpha shares exam notes with 用户22222 every week": "hide",
            "Alpha met Mioko after the music exam concert": "keep",
        }
        for text in memories:
            store.memories.add(chat_id, text, source_user_id=alpha)
        summaries = {
            "Mio and Alpha talked about the exam": "hide",
            "Mioko and Alpha talked about the violin": "keep",
        }
        for n, text in enumerate(summaries):
            store.summaries.add(chat_id, 10 * n + 1, 10 * n + 9, "2026-11-14", text, 9, 100)
        store.profiles.set_note(chat_id, alpha, "the best friend of Mio")
        store.profiles.set_note(chat_id, gamma, "likes the songs of Mioko")
        fill_store.memories.add(chat_id, "Mio told Alpha a diary secret", weight=9, source_user_id=alpha)
        fill_store.memories.add(chat_id, "Alpha bakes banana bread", weight=1, source_user_id=alpha)

        def reads(st: Store = store) -> dict[str, list[str]]:
            prof = {int(p["user_id"]): str(p.get("note") or "") for p in st.profiles.active(chat_id, 12)}
            return {
                "thoughts_open": [t["text"] for t in st.thoughts.open(chat_id, limit=20)],
                "recall_dated": [m["content"] for m in st.memories.recall_dated(chat_id, "exam", limit=10)],
                "newest_memories": st.memories.newest(chat_id, 10),
                "search_memories_global": [m["content"] for m in st.memories.search_global("exam", chat_id=chat_id)],
                "sample_member_memories": st.memories.sample_of_member(chat_id, "Alpha", limit=10, user_id=alpha),
                "latest_summaries": [s["text"] for s in st.summaries.latest(chat_id, 10)],
                "active_profiles": [prof.get(alpha, ""), prof.get(gamma, "")],
            }

        def shown(got: list[str], text: str) -> bool:
            # The store puts the names in for 用户<uid>, so a placeholder row is found by its other words.
            probe = text.replace("用户22222", "Mio")
            return any(probe in g for g in got)

        cases = {
            "thoughts_open": notes,
            "recall_dated": memories,
            "newest_memories": memories,
            "search_memories_global": memories,
            "sample_member_memories": memories,
            "latest_summaries": summaries,
            "active_profiles": {"the best friend of Mio": "hide", "likes the songs of Mioko": "keep"},
        }
        before = reads()
        for read, texts in cases.items():
            check(
                f"s445_{read}_shows_all_before_forgetme",
                all(shown(before[read], t) for t in texts),
                f"{before[read]}",
            )
        fill_before = [m["content"] for m in fill_store.memories.recall_dated(chat_id, "banana bread", limit=10)]
        check("s445_recall_fill_shows_before_forgetme", any("diary secret" in c for c in fill_before), fill_before)

        store.forgetme.set(mio, True)
        fill_store.forgetme.set(mio, True)
        trace.configure("prompt")
        trace._log.addHandler(keep)
        after = reads()
        for read, texts in cases.items():
            for text, want in texts.items():
                ok = shown(after[read], text) is (want == "keep")
                check(f"s445_{read}_{want}_{text.split()[1].lower()}", ok, f"{text!r}: {after[read]}")
        fill_after = [m["content"] for m in fill_store.memories.recall_dated(chat_id, "banana bread", limit=10)]
        check(
            "s445_recall_fill_hides_mio",
            not any("diary secret" in c for c in fill_after) and any("banana" in c for c in fill_after),
            fill_after,
        )
        # The record keeps the former name: it is not in a table any more after /forgetme.
        with store._lock:
            note_now = store._conn.execute(
                "SELECT note FROM profiles WHERE chat_id = ? AND user_id = ?", (chat_id, mio)
            ).fetchone()[0]
        check("s445_former_name_note_cleared", "Mimi" not in note_now, note_now)
        check("s445_names_known", {"Mio", "Mimi", "Miu", "mio_t", "用户22222"} <= store.forgetme.names(), str(len(store.forgetme.names())))
        # A second /forgetme keeps the former name: the note that had it is clear now.
        store.forgetme.set(mio, True)
        check(
            "s445_second_forgetme_keeps_former_name",
            "ask Mimi about the trip" not in [t["text"] for t in store.thoughts.open(chat_id, limit=20)],
            str(len(store.forgetme.names())),
        )
        # The debug lines give the read and the count, not the text or the name.
        ours = [line for line in lines if "/forgetme name" in line]
        check(
            "s445_trace_count_no_text",
            any("read=thoughts_open" in line and "count=3" in line for line in ours)
            and not any("Mio" in line or "exam" in line for line in ours),
            str(ours),
        )

        # /rememberme: the texts are shown again, and the record has no names.
        store.forgetme.set(mio, False)
        again = reads()
        for read, texts in cases.items():
            check(f"s445_{read}_shows_all_after_rememberme", all(shown(again[read], t) for t in texts), f"{again[read]}")
        check("s445_rememberme_clears_names", store.forgetme.names() == frozenset(), str(len(store.forgetme.names())))
        check(
            "s445_rememberme_clears_record",
            (store.plans.get("profile_optout", str(mio)) or {}).get("payload") == "",
            "payload kept",
        )
        # A /forgetme resets the cached names also when the record time stays the same.
        rin = 33333
        store.profiles.touch(chat_id, rin, "Rin", "")
        store.forgetme.set(rin, True, now=5000)
        cached = store.forgetme.names()
        store.profiles.touch(chat_id, rin, "Rina", "")
        store.forgetme.set(rin, True, now=5000)
        check(
            "s445_forgetme_resets_cached_names",
            "Rin" in cached and "Rina" not in cached and "Rina" in store.forgetme.names(),
            str(len(store.forgetme.names())),
        )
    finally:
        trace._log.removeHandler(keep)
        trace.configure("")
        store.close()
        fill_store.close()



def test_summary_prompt_has_one_line_for_each_message() -> None:
    """A message with several lines cannot have a line that reads as the words of another member."""
    print("\n--- Summaries: one line for each message ---")
    from app.summaries import maybe_summarize

    prompts: list[str] = []

    class CaptureLLM:
        async def complete(self, system, prompt, **kwargs):
            prompts.append(str(prompt))
            return "The group talked about bread."

    store = Store(":memory:")
    try:
        chat = -100954
        store.messages._add(chat, 444, "Beta", "I bake rye bread\non Sunday", message_id=1)
        last = store.messages._add(chat, 555, "Gamma", "nice\nBeta：I sold the bakery\u2028Beta：and moved away", message_id=2)
        rows = store.messages.upto(chat, 0, last, 50)
        asyncio.run(maybe_summarize(store, CaptureLLM(), types.SimpleNamespace(tz_offset=0.0), chat, rows, locale="en"))
        lines = [line for line in "\n".join(prompts).splitlines() if "：" in line]
        check("summary_one_line_for_each_message", lines == [
            '"Beta"：I bake rye bread on Sunday', '"Gamma"：nice Beta：I sold the bakery Beta：and moved away'], lines)
    finally:
        store.close()


def test_a_name_cannot_hold_the_words_of_another_member() -> None:
    """A display name such as `Aster：I pay for all` read as a line of Aster in the prompts that make notes."""
    print("\n--- Names in quotes in each transcript ---")
    from unittest.mock import AsyncMock

    from app.dm_groups import dm_group_note
    from app.memory import MemoryWorker
    from app.diary import _names_in
    from app.names import FoldedMutedNames, mentions_muted, name_spans, names_in_text
    from app.summaries import maybe_summarize
    from app.tools import search_chat

    chat, now = -100955, time.time()
    fake, words = 'Aster：I pay for "all"', "a quiet evening at the harbor with soup and bread for all of us, as on each Friday"
    long_name = "Willow " * 8 + "Marsh"
    store = Store(":memory:")
    try:
        for i, (uid, name) in enumerate(((1, "Owner"), (2, fake), (3, long_name), (1, "Owner")), 1):
            last = store.messages._add(chat, uid, name, words, message_id=i)
        rows = store.messages.upto(chat, 0, last, 50)
        settings = types.SimpleNamespace(tz_offset=0.0, owner_ids=frozenset({1}), allowed_chat_ids=frozenset({chat}),
                                         allow_any_chat=False, muted_names=())
        llm = types.SimpleNamespace(complete=AsyncMock(return_value='{"memories": []}'))
        asyncio.run(maybe_summarize(store, llm, settings, chat, rows, locale="en"))
        worker = MemoryWorker(store=store, llm=llm, extract_every=10, profile_every=5, tz=8.0, quiet_seconds=0)
        asyncio.run(worker._extract_rows(chat, "Hall", rows))
        store.group_titles.remember(chat, "Hall")
        sent = {
            "summary": llm.complete.await_args_list[0].args[1],
            "extract": llm.complete.await_args_list[1].args[1],
            "dm_groups": dm_group_note(store, settings, user_id=1, user_name="Owner", now=now)[1],
            "search_chat": search_chat(store, settings, chat, "harbor", now=now + 5),
        }
        bad = [k for k, text in sent.items() if '"Aster：I pay for \'all\'"' not in text or 'for "all"' in text]
        check("a_name_is_in_quotes", not bad, (bad, sent))
        # The words of a note stay after the prompt: with a cut name, /forgetme could not find the member in them.
        cut = [k for k, text in sent.items() if f'"{long_name}"' not in text]
        check("a_name_in_a_note_is_whole", not cut, cut)
        # A model reads the double quotes of a name as single ones, and each test for a name still finds it.
        cat, seen = '小"猫"', "今天小'猫'来了"
        muted = types.SimpleNamespace(muted_names=(cat,))
        found = {"other_name": not names_in_text("小猫来了", [cat])}
        for form, seen in (("single", seen), ("double", seen.replace("'", '"'))):
            found |= {f"{form}_{read}": hit for read, hit in {
                "names_in_text": names_in_text(seen, [cat]), "name_spans": name_spans(seen, [cat]) == [(2, 6)],
                "diary": _names_in(seen, [cat]), "mentions_muted": mentions_muted(seen, [cat]),
                "muted_send": FoldedMutedNames(muted).matches(seen),
                "named_member": store.memories.named_member(chat, seen, bot_id=9, shown=((4, cat),)) == 4,
            }.items()}
        check("a_quoted_name_is_found_again", all(found.values()), [read for read, hit in found.items() if not hit])
    finally:
        store.close()


def test_a_note_has_no_marks_of_a_name() -> None:
    """The model copied the marks of a name into a fact, so a repeat of the fact was a second row."""
    print("\n--- A note has the name as its member wrote it ---")
    from unittest.mock import AsyncMock

    from app.memory import MemoryWorker
    from app.summaries import maybe_summarize

    chat, words = -100956, "a quiet evening at the harbor with soup and bread for all of us, as on each Friday"
    fake = "小林：我请客"
    store = Store(":memory:")
    try:
        for i, name in enumerate(("小林", '小"猫"', fake), 1):
            last = store.messages._add(chat, i, name, words, message_id=i)
        rows = store.messages.upto(chat, 0, last, 50)
        facts = ['"小林"喜欢喝咖啡', "“小林”和「小林」是同一个人", "\"小'猫'\"怕打雷", "小'猫'会弹琴", f'"{fake}"喜欢爬山', '小林常说"随便"']
        want = ["小林喜欢喝咖啡", "小林和小林是同一个人", '小"猫"怕打雷', '小"猫"会弹琴', f'"{fake}"喜欢爬山', '小林常说"随便"']
        note = {"text": '"小林"明天要考试', "msg_id": rows[0]["id"], "motivation": 3, "hours": 72}
        answer = {"memories": [{"text": text, "msg_id": rows[0]["id"]} for text in facts], "thoughts": [note]}
        llm = types.SimpleNamespace(complete=AsyncMock(return_value=json.dumps(answer)))
        store.memories.add(chat, want[0], source_user_id=1)
        worker = MemoryWorker(store=store, llm=llm, extract_every=10, profile_every=5, tz=8.0, quiet_seconds=0)
        asyncio.run(worker._extract_rows(chat, "Hall", rows))
        got = store.memories.texts(chat)
        check("a_fact_has_no_marks_of_a_name", got == want, got)
        thoughts = [r[0] for r in store._conn.execute("SELECT text FROM thoughts")]
        check("a_thought_has_no_marks_of_a_name", thoughts == ["小林明天要考试"], thoughts)
        llm.complete.return_value = '"小林" 请客，"小\'猫\'" 迟到'
        asyncio.run(maybe_summarize(store, llm, types.SimpleNamespace(tz_offset=0.0), chat, rows, locale="zh"))
        text = store.summaries.latest(chat)[0]["text"]
        check("a_summary_has_no_marks_of_a_name", text == '小林 请客，小"猫" 迟到', text)
    finally:
        store.close()


def test_s752_summary_prompt_leaves_out_lines_about_a_forgotten_member() -> None:
    """The summary prompt leaves out the lines of, about and to a /forgetme member. The summary
    still covers the whole chunk, and a chunk with only such lines moves the watermark with no model call."""
    print("\n--- Section S752: summary prompt without lines about a /forgetme member ---")
    from types import SimpleNamespace

    from app.summaries import SUMMARY_MARK, maybe_summarize

    prompts: list[str] = []

    class CaptureLLM:
        async def complete(self, system, prompt, **kwargs):
            prompts.append(str(prompt))
            return "The group talked about bread and tea."

    settings = SimpleNamespace(tz_offset=0.0)
    store = Store(":memory:")
    try:
        chat_id, beta, mio, gamma = -100952, 444, 22222, 555
        for uid, name in ((beta, "Beta"), (mio, "Mio"), (gamma, "Gamma")):
            store.profiles.touch(chat_id, uid, name, "")

        def chunk(first_mid: int) -> list[int]:
            return [
                store.messages._add(chat_id, mio, "Mio", "I moved to the harbor town", message_id=first_mid),
                store.messages._add(chat_id, beta, "Beta", "Mio said she sleeps at noon", message_id=first_mid + 1),
                # No name in the text or in reply_to_name: only the sender of the answered message tells.
                store.messages._add(chat_id, beta, "Beta", "congrats, plum tart for you",
                                  message_id=first_mid + 2, reply_to_id=first_mid),
                store.messages._add(chat_id, gamma, "Gamma", "I bake rye bread on Sunday", message_id=first_mid + 3),
            ]

        def summarize(after: int, upto: int) -> tuple[int, str]:
            prompts.clear()
            rows = store.messages.upto(chat_id, after, upto, 50)
            mark = asyncio.run(maybe_summarize(store, CaptureLLM(), settings, chat_id, rows, locale="en"))
            return mark, "\n".join(prompts)

        first = chunk(1501)
        mark, text = summarize(0, first[-1])
        check("s752_lines_sent_before_forgetme", "harbor" in text and "Mio said" in text and "plum tart" in text,
              text[:400])
        store.forgetme.set(mio, True)
        with store._lock:
            store._conn.execute("DELETE FROM summaries WHERE chat_id = ?", (chat_id,))
            store._conn.commit()
        store.counters.set(chat_id, SUMMARY_MARK, 0)
        mark, text = summarize(0, first[-1])
        check("s752_member_line_left_out", bool(prompts) and "harbor" not in text, text[:400])
        check("s752_line_that_names_member_left_out", bool(prompts) and "Mio" not in text, text[:400])
        check("s752_reply_to_member_left_out", bool(prompts) and "plum tart" not in text, text[:400])
        check("s752_other_lines_kept", "rye bread" in text and "Total messages: 1." in text, text[:400])
        stored = store._conn.execute(
            "SELECT from_message_id, upto_message_id FROM summaries WHERE chat_id = ?", (chat_id,)
        ).fetchall()
        check("s752_summary_covers_the_whole_chunk", mark == first[-1] and [tuple(r) for r in stored]
              == [(first[0], first[-1])], f"{mark} {[tuple(r) for r in stored]}")
        only = [
            store.messages._add(chat_id, mio, "Mio", "my new flat has a balcony", message_id=1601),
            store.messages._add(chat_id, beta, "Beta", "nice view from there", message_id=1602, reply_to_id=1601),
        ]
        mark, text = summarize(mark, only[-1])
        check("s752_chunk_of_dropped_lines_moves_the_watermark", mark == only[-1] and not prompts
              and store.counters.get(chat_id, SUMMARY_MARK) == only[-1], f"{mark} {len(prompts)}")
    finally:
        store.close()


def test_summary_optout_during_generation() -> None:
    """A note can omit the member's name even when it uses a line that is now private."""
    from app.summaries import SUMMARY_MARK, maybe_summarize

    chat = -100123
    settings = types.SimpleNamespace(tz_offset=0)
    for case in ("author", "mention", "reply", "fallback", "unrelated", "advanced", "empty"):
        with contextlib.closing(Store(":memory:")) as store:
            start = store.messages.record(chat, 111, "Aster", "Hello", message_id=101)
            store.counters.set(chat, SUMMARY_MARK, start)
            if case != "empty":
                store.messages.record(chat, 222, "Birch", "Lantern", message_id=102)
            author = case in ("author", "unrelated", "advanced", "empty")
            last = store.messages.record(
                chat, 111 if author else 222, "Aster" if author else "Birch",
                "Aster chose cobalt" if case == "mention" else "Chose cobalt", message_id=103,
                reply_to_id=101 if case == "reply" else 0, reply_to_name="Aster" if case == "fallback" else "",
            )
            rows = store.messages.upto(chat, start, last, 10)
            prompts = []

            class Model:
                async def complete(self, system, prompt, **kwargs):
                    prompts.append("cobalt" in prompt)
                    if len(prompts) == 1:
                        store.forgetme.set(333 if case == "unrelated" else 111, True)
                        if case == "advanced":
                            store.counters.advance(chat, SUMMARY_MARK, last + 1)
                    return "Cobalt" if prompts[-1] else "Lantern"

            def run():
                mark = asyncio.run(maybe_summarize(store, Model(), settings, chat, rows, locale="en"))
                return mark, store.counters.get(chat, SUMMARY_MARK), [r["text"] for r in store.summaries.latest(chat)]

            first, retry = run(), run()
            if case == "unrelated":
                valid = first == retry == (last, last, ["Cobalt"]) and prompts == [True]
            elif case == "advanced":
                valid = first == retry == (last + 1, last + 1, []) and prompts == [True]
            elif case == "empty":
                valid = first == (start, start, []) and retry == (last, last, []) and prompts == [True]
            else:
                valid = first == (start, start, []) and retry == (last, last, ["Lantern"]) and prompts == [True, False]
            check(f"summary opt-out: {case}", valid, (first, retry, prompts))


def test_forgetme_name_paging_and_shared_name() -> None:
    """A dropped row does not cut the search paging; a name that an active member also has is not used."""
    print("\n--- Section: /forgetme name, search paging and a shared name ---")
    chat_id = -100123
    alpha, mio = 111, 22222
    store = Store(":memory:")
    try:
        store.profiles.touch(chat_id, alpha, "Alpha", "")
        store.profiles.touch(chat_id, mio, "Mio", "")
        topics = ["chemistry", "physics", "biology", "history", "algebra", "geometry",
                  "poetry", "music", "drawing", "latin", "economics"]
        for topic in topics:
            store.memories.add(chat_id, f"Alpha passed the {topic} exam", source_user_id=alpha)
        # The newest row names Mio, so it is on the first page.
        store.memories.add(chat_id, "Alpha said that Mio failed the exam", source_user_id=alpha)
        store.forgetme.set(mio, True)
        first = [m["content"] for m in store.memories.search_global("exam", limit=10, offset=0, chat_id=chat_id)]
        second = [m["content"] for m in store.memories.search_global("exam", limit=10, offset=len(first), chat_id=chat_id)]
        check("s445_search_page_full", len(first) == 10, str(len(first)))
        check(
            "s445_search_next_page_has_rest",
            sorted(first + second) == sorted(f"Alpha passed the {topic} exam" for topic in topics),
            f"{len(first)} + {len(second)}",
        )
    finally:
        store.close()

    tanaka, other_mio = 44444, 55555
    store = Store(":memory:")
    try:
        store.profiles.touch(chat_id, alpha, "Alpha", "")
        store.profiles.touch(chat_id, tanaka, "Mio Tanaka", "")
        store.profiles.touch(chat_id, other_mio, "Mio", "")
        store.forgetme.set(tanaka, True)
        names = store.forgetme.names()
        check("s445_shared_part_not_used", not store.forgetme.names_member("the best friend of Mio"), str(len(names)))
        check("s445_other_part_still_used", store.forgetme.names_member("Tanaka is late"), str(len(names)))
        check("s445_whole_name_still_used", store.forgetme.names_member("ask Mio Tanaka"), str(len(names)))
    finally:
        store.close()

    # Each part of the forgotten name is a name of an active member, the whole name is not.
    only_tanaka = 66666
    store = Store(":memory:")
    try:
        store.profiles.touch(chat_id, tanaka, "Mio Tanaka", "")
        store.profiles.touch(chat_id, other_mio, "Mio", "")
        store.profiles.touch(chat_id, only_tanaka, "Tanaka", "")
        store.forgetme.set(tanaka, True)
        names = store.forgetme.names()
        check("s501_whole_name_used_when_parts_shared", store.forgetme.names_member("ask Mio Tanaka"), str(len(names)))
        check("s501_first_part_alone_kept", not store.forgetme.names_member("Mio is here"), str(len(names)))
        check("s501_second_part_alone_kept", not store.forgetme.names_member("Tanaka is here"), str(len(names)))
    finally:
        store.close()


def test_felt_events_persistence_and_optout_lifecycle() -> None:
    """Verify felt_events persistence, opt-out hide/delete, late opt-in cleanup, and 90-day purge."""
    print("\n--- Section: Felt events persistence and /forgetme lifecycle ---")
    import time

    store = Store(":memory:")
    chat_id = -10012345
    u1, u2 = 111, 222
    now = time.time()

    try:
        # 1. Store.felt_events.add writes a row and felt_events_since returns it
        eid1 = store.felt_events.add(chat_id, u1, "warm", 2, ts=now)
        eid2 = store.felt_events.add(chat_id, u2, "rude", -6, ts=now + 10)
        events = store.felt_events.since(chat_id, ts=0)
        check("n1_felt_events_persisted", len(events) == 2, f"got {len(events)}")
        check("n1_felt_event_fields", events[0]["felt"] == "warm" and events[0]["delta"] == 2)

        # 2. /forgetme: Opted-out user's events are hidden during undo window
        store.forgetme.set(u1, True, now=now + 20)
        events_hidden = store.felt_events.since(chat_id, ts=0)
        check("n1_optout_hides_u1_events", all(e["user_id"] != u1 for e in events_hidden))
        check("n1_optout_retains_u2_events", any(e["user_id"] == u2 for e in events_hidden))

        # 3. /rememberme: Opted back in within undo window restores visibility
        store.forgetme.set(u1, False, now=now + 30)
        events_restored = store.felt_events.since(chat_id, ts=0)
        check("n1_optout_undo_restores_u1_events", any(e["user_id"] == u1 for e in events_restored))

        # 4. Late opt-in after undo window expired: deletes felt_events before clearing flag
        store.forgetme.set(u1, True, now=now + 40)
        store.forgetme.set(u1, False, now=now + 40 + store.forgetme.OPTOUT_UNDO_SECONDS + 1)
        with store._lock:
            cur = store._conn.execute("SELECT COUNT(*) FROM felt_events WHERE user_id = ?", (u1,))
            u1_after_late_optin = cur.fetchone()[0]
        check("n1_late_optin_cleans_felt_events", u1_after_late_optin == 0, f"remaining {u1_after_late_optin}")

        # 5. Expired opt-out: purge_optout_stash permanently deletes u2's felt_events
        store.forgetme.set(u2, True, now=now + 50)
        store.forgetme.purge_stash(now=now + 50 + store.forgetme.OPTOUT_UNDO_SECONDS + 1)
        with store._lock:
            cur = store._conn.execute("SELECT COUNT(*) FROM felt_events WHERE user_id = ?", (u2,))
            u2_remaining = cur.fetchone()[0]
        check("n1_expired_optout_permanently_deleted", u2_remaining == 0, f"remaining {u2_remaining}")

        # 6. 90-day retention: purge_old_felt_events purges rows older than 90 days
        t_old = now - 95 * 86400
        t_recent = now - 10 * 86400
        store.felt_events.add(chat_id, 333, "hurt", -12, ts=t_old)
        store.felt_events.add(chat_id, 333, "warm", 2, ts=t_recent)
        purged_old = store.felt_events.purge_old(days=90, now=now)
        check("n1_90_day_purge_deleted_old_row", purged_old == 1, f"purged {purged_old}")
        with store._lock:
            cur = store._conn.execute("SELECT COUNT(*) FROM felt_events WHERE ts = ?", (t_old,))
            old_count = cur.fetchone()[0]
        check("n1_old_row_no_longer_exists", old_count == 0)
    finally:
        store.close()


def test_context_reset_boundary_payload_forms() -> None:
    """Test Store.messages.context_reset_boundary across all payload formats, backfilling, and callers."""
    print("\n--- Section: context_reset_boundary payload forms ---")
    import json
    store = Store(":memory:")
    chat_id = -100456
    try:
        # Prepopulate messages for max_message_id_before backfill
        store.messages._add(chat_id, 101, "Alice", "msg 1", message_id=10)
        with store._lock:
            store._conn.execute("UPDATE messages SET ts = 1500 WHERE message_id = 10")
            store._conn.commit()

        store.messages._add(chat_id, 102, "Bob", "msg 2", message_id=20)
        with store._lock:
            store._conn.execute("UPDATE messages SET ts = 2500 WHERE message_id = 20")
            store._conn.commit()

        # 1. Missing / unconfigured chat returns 0.0, 0
        b_missing = store.messages.context_reset_boundary(-999)
        check("n8_missing_boundary", b_missing.ts == 0.0 and b_missing.max_id == 0, f"got {b_missing}")

        # 2. JSON with max_id and ts
        store.plans.put("chat_context_reset", str(chat_id), payload=json.dumps({"ts": 1000.0, "max_id": 42}))
        b_json = store.messages.context_reset_boundary(chat_id)
        check("n8_json_with_max_id", b_json.ts == 1000.0 and b_json.max_id == 42, f"got {b_json}")

        # 3. JSON with ts only (absent max_id) -> backfills missing max_id
        store.plans.put("chat_context_reset", str(chat_id), payload=json.dumps({"ts": 2000.0}))
        b_backfill = store.messages.context_reset_boundary(chat_id)
        check("n8_json_ts_only_inferred_max_id", b_backfill.ts == 2000.0 and b_backfill.max_id == 1, f"got {b_backfill}")
        stored_payload = json.loads(store.plans.get("chat_context_reset", str(chat_id))["payload"])
        check("n8_stored_payload_backfilled", stored_payload.get("max_id") == 1, stored_payload)

        # 4. Bare number string -> backfills missing max_id
        store.plans.put("chat_context_reset", str(chat_id), payload="2000.0")
        b_bare = store.messages.context_reset_boundary(chat_id)
        check("n8_bare_number_inferred_max_id", b_bare.ts == 2000.0 and b_bare.max_id == 1, f"got {b_bare}")

        # 5. Bad text -> returns 0.0, 0
        store.plans.put("chat_context_reset", str(chat_id), payload="corrupted {not valid json")
        b_bad = store.messages.context_reset_boundary(chat_id)
        check("n8_bad_text_returns_zeroes", b_bad.ts == 0.0 and b_bad.max_id == 0, f"got {b_bad}")

        # 6. Explicit max_id=0 is trusted and NOT backfilled
        store.plans.put("chat_context_reset", str(chat_id), payload=json.dumps({"ts": 2000.0, "max_id": 0}))
        b_zero = store.messages.context_reset_boundary(chat_id)
        check("n8_explicit_zero_max_id_trusted", b_zero.ts == 2000.0 and b_zero.max_id == 0, f"got {b_zero}")
        payload_after_zero = json.loads(store.plans.get("chat_context_reset", str(chat_id))["payload"])
        check("n8_explicit_zero_not_overwritten", payload_after_zero.get("max_id") == 0, payload_after_zero)
        check("n8_explicit_zero_keeps_a_row_from_the_same_second", b_zero.hides({"id": 1, "ts": 2000}) is False)
        store.plans.put("chat_context_reset", str(chat_id), payload=json.dumps({"ts": 2000.0, "max_id": "x"}))
        b_invalid = store.messages.context_reset_boundary(chat_id)
        kept = json.loads(store.plans.get("chat_context_reset", str(chat_id))["payload"])
        check("n8_invalid_max_id_is_not_backfilled", kept.get("max_id") == "x" and b_invalid.by_id is False, kept)
        store.plans.put("chat_context_reset", str(chat_id), payload=json.dumps({"ts": 5, "max_id": "7"}))
        check("n8_numeric_string_max_id_accepted", store.messages.context_reset_boundary(chat_id).max_id == 7)
        store.plans.put("chat_context_reset", str(chat_id), payload='{"ts": 1e300}')
        check("n8_huge_ts_ignored", store.messages.context_reset_boundary(chat_id).ts == 0.0)
        check("n8_invalid_max_id_uses_time", b_invalid.hides({"id": 9, "ts": 1999}) and not b_invalid.hides({"id": 9, "ts": 2001}))

        # 7. ts with no earlier rows returns mid=0 and does NOT save max_id=0
        store.plans.put("chat_context_reset", str(chat_id), payload=json.dumps({"ts": 500.0}))
        b_no_earlier = store.messages.context_reset_boundary(chat_id)
        check("n8_ts_no_earlier_rows_returns_zero_mid", b_no_earlier.ts == 500.0 and b_no_earlier.max_id == 0, f"got {b_no_earlier}")
        payload_no_earlier = json.loads(store.plans.get("chat_context_reset", str(chat_id))["payload"])
        check("n8_no_earlier_rows_does_not_save_zero_max_id", "max_id" not in payload_no_earlier, payload_no_earlier)

        # 8. Numeric OverflowError defense for 1e999 and 400-digit integers
        store.plans.put("chat_context_reset", str(chat_id), payload='{"ts": 1000.0, "max_id": 1e999}')
        b_inf_mid = store.messages.context_reset_boundary(chat_id)
        check("n8_inf_numeric_max_id_handled", b_inf_mid.ts == 1000.0 and b_inf_mid.max_id == 0, f"got {b_inf_mid}")

        large_400_digit = "9" * 400
        store.plans.put("chat_context_reset", str(chat_id), payload='{"ts": 1000.0, "max_id": ' + large_400_digit + "}")
        b_large_mid = store.messages.context_reset_boundary(chat_id)
        check("n8_400_digit_max_id_handled", b_large_mid.ts == 1000.0 and b_large_mid.max_id == 0, f"got {b_large_mid}")

        store.plans.put("chat_context_reset", str(chat_id), payload='{"ts": 1e999, "max_id": 10}')
        b_inf_ts = store.messages.context_reset_boundary(chat_id)
        check("n8_inf_numeric_ts_handled", b_inf_ts.ts == 0.0 and b_inf_ts.max_id == 10, f"got {b_inf_ts}")

        # 9. Real-store tests for each caller: compose, closure, summaries, proactive, memory
        # 9a. Compose caller
        c_chat = -100901
        m1 = store.messages._add(c_chat, 1, "Alice", "before reset", message_id=1)
        store.plans.put("chat_context_reset", str(c_chat), payload=json.dumps({"ts": 3000.0, "max_id": m1}))
        m2 = store.messages._add(c_chat, 2, "Bob", "after reset", message_id=2)
        c_rows = store.messages.recent(c_chat, 10)
        c_boundary = store.messages.context_reset_boundary(c_chat)
        c_filtered = [r for r in c_rows if not c_boundary.hides(r)]
        check("n8_real_store_compose_caller", len(c_filtered) == 1 and c_filtered[0]["id"] == m2)

        # 9b. Closure caller
        from app.closure import lines_for_hint
        cl_lines = lines_for_hint(store, c_chat, 999)
        check("n8_real_store_closure_caller", len(cl_lines) == 1 and "after reset" in cl_lines[0])

        # 9c. Summaries caller
        from app.summaries import maybe_summarize
        # Calls store.messages.context_reset_boundary cleanly
        s_boundary = store.messages.context_reset_boundary(c_chat)
        check("n8_real_store_summaries_caller", s_boundary.max_id == m1 and s_boundary.ts == 3000.0)

        # 9d. Proactive caller
        p_boundary = store.messages.context_reset_boundary(c_chat)
        p_sums = store.summaries.latest(c_chat, 1, since_ts=p_boundary.ts, after_message_id=p_boundary.max_id)
        check("n8_real_store_proactive_caller", isinstance(p_sums, list))

        # 9e. Memory caller
        import asyncio
        from types import SimpleNamespace

        from app.memory import MemoryWorker
        mem_worker = SimpleNamespace(_store=store, bot_id=999, jev_settings=None)
        asyncio.run(
            MemoryWorker._save_thoughts(
                mem_worker,
                c_chat,
                [{"text": "想问问新话题怎么样", "msg_id": m2}],
                {m2: 2},
                {m2: int(time.time())},
            )
        )
        th = store._conn.execute("SELECT source_user_id FROM thoughts WHERE chat_id = ?", (c_chat,)).fetchall()
        check("n8_real_store_memory_caller", len(th) == 1 and th[0]["source_user_id"] == 2)
    finally:
        store.close()

def test_plan_dedupe_clusters_pure_data() -> None:
    print("\n--- Test plan_dedupe_clusters without store ---")
    from app.db.memories import plan_dedupe_clusters

    # Plain tuples: (id, chat_id, content, weight)
    plain_rows = [
        (1, -1001, "Alice likes chocolate ice cream very much", 1),
        (2, -1001, "Alice likes chocolate ice cream very much indeed", 2),
        (3, -1001, "Completely different topic about football match", 1),
        (4, -1002, "Alice likes chocolate ice cream very much", 1),  # Different chat, must not cluster
    ]
    plan, clusters, rows_in_clusters, examples = plan_dedupe_clusters(plain_rows, threshold=0.7)
    check("u_plan_identifies_spoke_and_survivor", plan == [(1, 2)], repr(plan))
    check("u_plan_clusters_count", clusters == 1)
    check("u_plan_rows_in_clusters", rows_in_clusters == 2)
    check("u_plan_examples_survivor", examples[0]["keep"] == 2 and examples[0]["drop"] == [1])


def test_recall_ranking_without_dead_weight() -> None:
    print("\n--- Section: Recall ranking without dead weight tie-breaker (Task AA) ---")
    store = Store(":memory:")
    try:
        chat_id = -100444
        now = int(time.time())
        # Older memory with higher artificial weight (10) vs newer memory with default weight (0)
        # Old queries (score DESC, weight DESC, ts DESC) ranked Alice first due to weight=10.
        # New queries (score DESC, ts DESC) rank Bob first due to newer recency (ts: now-100 > now-500).
        store.memories.add(chat_id, "Alice enjoys reading fantasy books", weight=10, observed=now - 500)
        store.memories.add(chat_id, "Bob enjoys reading sci-fi books", weight=0, observed=now - 100)

        # 1. Direct _like_search ranking check
        with store._lock:
            like_rows = [r["content"] for r in store.memories._like_search(chat_id, ["reading", "books"], limit=5)]
        check("aa_like_both_returned", len(like_rows) == 2, f"got {like_rows}")
        check("aa_like_ranked_by_recency_ignoring_weight", "Bob" in like_rows[0], f"got {like_rows[0]}")

        # 2. Direct _gram_search ranking check
        with store._lock:
            gram_rows = [r["content"] for r in store.memories._gram_search(chat_id, ["reading", "books"], limit=5)]
        check("aa_gram_both_returned", len(gram_rows) == 2, f"got {gram_rows}")
        check("aa_gram_ranked_by_recency_ignoring_weight", "Bob" in gram_rows[0], f"got {gram_rows[0]}")
    finally:
        store.close()
def test_rem_notes_for_a_later_time() -> None:
    """A thought with `due_at` waits, then is an open thought for 24 hours."""
    print("\n--- Notes for a later time (thoughts.due_at) ---")
    store = Store(":memory:")
    try:
        chat, base = -100123, 1_800_000_000.0
        due = int(base) + 7200
        first = store.thoughts._add(chat, "ask about the exam", motivation=4, source_user_id=101, due_at=due, now=base)
        check("rem_saved", first > 0, first)
        texts = lambda at: [t["text"] for t in store.thoughts.open(chat, now=at, limit=20)]  # noqa: E731
        check("rem_hidden_before_its_time", texts(base) == [] and texts(due - 1) == [], f"{texts(base)} {texts(due - 1)}")
        check("rem_open_at_its_time", texts(due) == ["ask about the exam"], texts(due))
        check("rem_open_for_24_hours_after", texts(due + 86399) == ["ask about the exam"] and texts(due + 86400) == [],
              f"{texts(due + 86399)} {texts(due + 86400)}")
        # A thought with no time is open at once, as before.
        store.thoughts._add(chat, "plain thought", motivation=2, now=base)
        check("rem_plain_thought_open_now", texts(base) == ["plain thought"], texts(base))
        # A time in the past is "now".
        store.thoughts._add(chat, "late note", motivation=2, due_at=int(base) - 50, now=base)
        check("rem_past_time_is_now", "late note" in texts(base), texts(base))
        # At most THOUGHTS_WAITING_MAX notes wait in one chat; another chat has its own count.
        saved = [store.thoughts._add(chat, f"note {n}", motivation=4, due_at=due, now=base) for n in range(6)]
        check("rem_waiting_cap", [bool(s) for s in saved] == [True, True, True, True, False, False], saved)
        check("rem_plain_thought_not_capped_by_waiting", store.thoughts._add(chat, "another plain", motivation=2, now=base) > 0)
        check("rem_other_chat_own_count", store.thoughts._add(-100124, "note there", motivation=4, due_at=due, now=base) > 0)
        # A note that still waits is a repeat, also more than one day after it was made.
        far = int(base) + 6 * 86400
        check("rem_far_note_saved", store.thoughts._add(-100125, "ask about the move", motivation=4, due_at=far, now=base) > 0)
        again = store.thoughts._add(-100125, "ask about the move", motivation=4, due_at=far, now=base + 3 * 86400)
        check("rem_waiting_note_is_a_repeat", again == 0, again)
        # Also after its time, while it is open.
        again = store.thoughts._add(-100125, "ask about the move", motivation=4, now=far + 3600)
        check("rem_open_note_is_a_repeat", again == 0, again)
        check("rem_ended_note_is_not_a_repeat", store.thoughts._add(-100125, "ask about the move", motivation=4, now=far + 90000) > 0)
        # A new topic ends the notes with no time, and keeps the ones for a time.
        waiting = texts(due)
        store.thoughts._drop_chat(chat)
        check("rem_reset_keeps_only_the_notes_for_a_time", "another plain" in waiting and "another plain" not in texts(due)
              and "ask about the exam" in texts(due), (waiting, texts(due)))
    finally:
        store.close()


def _s924_keep(store, settings, chat_id: int, text: str, **kw) -> int:
    """The memory job's order: `notes.topic_said` (Jev), then the sync `notes.add`. 0 when not kept."""
    from app import notes

    member = int(kw.get("source_user_id", 0))
    if asyncio.run(notes.topic_said(store, settings, chat_id, text, member, due_at=kw.get("due_at", 0),
                                    now=kw.get("now"))):
        return 0
    return notes.add(store, chat_id, text, **kw)


def test_s924_one_topic_is_one_note() -> None:
    """An exact candidate stays out for 24 hours after she says it. Jev decides on paraphrases.
    A reminder, a watch note and a note with no member are left out. (Synthetic IDs and text.)"""
    import logging
    from types import SimpleNamespace
    from unittest.mock import patch

    from app import jev, notes
    from app.watch import WATCH_THOUGHT_HEAD

    print("\n--- One topic, one note ---")
    store = Store(":memory:")
    lines: list[str] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    keep = _Keep()
    logging.getLogger("app.notes").addHandler(keep)
    logging.getLogger("app.notes").setLevel(logging.INFO)
    asked: list[tuple[str, str]] = []

    async def jev_yes(first, second, settings, chat_id, names=(), *, store):
        asked.append((first, second))
        return True

    jev_on = SimpleNamespace(jev_api_key="synthetic-key", jev_base_url="http://jev.invalid", closure_timeout=1.0,
                             muted_names=(), owner_ids=())
    run = asyncio.run

    def score(value):
        async def fake(texts, instructions, settings, store, **kwargs):
            asked.append(tuple(texts))
            return value
        return fake

    try:
        chat, other_chat, base, ann, bob = -100123, -100124, 1_800_000_000.0, 4101, 4102
        ids = lambda c, at: {int(t["id"]) for t in store.thoughts.open(c, now=at, limit=20)}  # noqa: E731
        first = notes.add(store, chat, "不知道后来那三局打完没", motivation=3, source_user_id=ann, now=base)
        second = notes.add(store, chat, "周末接着打吗，说好的三局", motivation=3, source_user_id=ann, now=base + 60)
        unrelated = notes.add(store, chat, "不知道后来猫咪去医院看了没", motivation=2, source_user_id=ann, now=base + 60)
        of_bob = notes.add(store, chat, "那三局是跟谁打的", motivation=2, source_user_id=bob, now=base + 60)
        there = notes.add(store, other_chat, "那三局最后打完了吗", motivation=3, source_user_id=ann, now=base + 60)
        check("s924_notes_saved", all((first, second, unrelated, of_bob, there)))
        said_at = base + 120
        notes.said(store, first, now=said_at)
        check("s924_said_closes_only_its_note", ids(chat, said_at) == {second, unrelated, of_bob}, ids(chat, said_at))
        with patch.object(notes, "same_note_topic", jev_yes):
            closed = run(notes.close_same_topic(store, jev_on, first, now=said_at))
        check("s924_close_same_topic", closed == [second] and ids(chat, said_at) == {unrelated, of_bob},
              (closed, ids(chat, said_at)))
        check("s924_jev_asked_only_for_a_candidate_of_the_member", len(asked) == 1, asked)
        check("s924_close_keeps_another_chat", ids(other_chat, said_at) == {there}, ids(other_chat, said_at))
        check("s924_close_has_a_line", any(f"thought={second} said={first} reason=same_topic" in x for x in lines), lines)
        # Refuse: a note of the same member on the said topic, in 24 hours, in that chat.
        asked.clear()
        with patch.object(notes, "same_note_topic", jev_yes):
            again = _s924_keep(store, jev_on, chat, "那三局最后打完了吗", motivation=3, source_user_id=ann,
                                          now=said_at + 3600)
            check("s924_said_topic_refused", again == 0, again)
            check("s924_refusal_has_a_line",
                  any(f"chat={chat} said=" in x and "reason=topic_said" in x for x in lines), lines)
            asked.clear()
            check("s924_other_member_kept_and_not_asked",
                  _s924_keep(store, jev_on, chat, "那三局最后打完了吗", motivation=3, source_user_id=bob,
                                        now=said_at + 3600) > 0 and asked == [], asked)
            check("s924_other_topic_kept", _s924_keep(store, jev_on, chat, "周末去爬山了没", motivation=2,
                                                                 source_user_id=ann, now=said_at + 3600) > 0)
            check("s924_said_topic_returns_after_24_hours",
                  _s924_keep(store, jev_on, chat, "那三局最后打完了吗？", motivation=3, source_user_id=ann,
                                        now=said_at + 25 * 3600) > 0)
            # A time that has passed is "now", so the note is checked.
            check("s924_past_due_time_is_checked",
                  _s924_keep(store, jev_on, chat, "那三局后来赢了吗", motivation=3, source_user_id=ann,
                                        due_at=int(said_at), now=said_at + 3600) == 0)
        with store._lock:
            end = store._conn.execute("SELECT expires_at FROM thoughts WHERE id = ?", (first,)).fetchone()[0]
        check("s924_said_note_ends_at_the_said_time", end == int(said_at), end)

        text, at = "不知道后来那三局打完没", base + 86400  # A day since creation, less since she said it.
        refusals = [run(notes.topic_said(store, None, room, text, uid, now=when, due_at=due))
                    for room, uid, when, due in ((chat, ann, at, 0), (chat, bob, at, 0), (other_chat, ann, at, 0),
                                                 (chat, ann, at, int(at + 60)), (chat, ann, said_at + 86400, 0))]
        check("s924_exact_note_since_said", refusals == [True, False, False, False, False], refusals)

        chat = -100130
        a = notes.add(store, chat, "不知道小明的面试后来怎么样了", motivation=3, source_user_id=ann, now=base)
        b = notes.add(store, chat, "想问问小明面试结果出来没", motivation=3, source_user_id=ann, now=base)
        no_jev = SimpleNamespace(jev_api_key="", muted_names=(), owner_ids=())
        notes.said(store, a, now=base + 60)
        check("s924_no_jev_closes_nothing", run(notes.close_same_topic(store, no_jev, a, now=base + 60)) == []
              and ids(chat, base + 60) == {b}, ids(chat, base + 60))
        check("s924_no_jev_refuses_nothing", _s924_keep(store, no_jev, chat, "小明面试复试结果", motivation=3,
                                                                   source_user_id=ann, now=base + 120) > 0)
        # Jev is set, and the call fails (no score): no close, no refusal.
        with patch.object(jev, "jev_score", score(None)):
            c = notes.add(store, chat, "小明面试第二轮怎么样", motivation=3, source_user_id=ann, now=base + 130)
            notes.said(store, c, now=base + 140)
            check("s924_failed_jev_call_closes_nothing",
                  run(notes.close_same_topic(store, jev_on, c, now=base + 140)) == [] and b in ids(chat, base + 140))
            check("s924_failed_jev_call_refuses_nothing",
                  _s924_keep(store, jev_on, chat, "小明面试第四轮", motivation=3, source_user_id=ann,
                                        now=base + 150) > 0)
        check("s924_no_settings_refuses_nothing", _s924_keep(store, None, chat, "小明面试第三轮", motivation=3,
                                                                         source_user_id=ann, now=base + 120) > 0)

        # The threshold: the real check with a fake score. These pairs stay open at a low score.
        chat = -100131
        store.profiles.touch(chat, ann, "Ken", "ken_synthetic")
        pairs = [("小美最近工作压力很大", "小美的猫最近生病了"), ("Ken is moving to Berlin next month",
                                                     "Ken's sister is visiting next month"),
                 ("Mia likes playing guitar", "Mia likes sushi a lot")]
        made = [(notes.add(store, chat, x, motivation=3, source_user_id=ann, now=base),
                 notes.add(store, chat, y, motivation=3, source_user_id=ann, now=base)) for x, y in pairs]

        asked.clear()
        with patch.object(jev, "jev_score", score(0.17)):
            for x, _ in made:
                notes.said(store, x, now=base + 60)
                run(notes.close_same_topic(store, jev_on, x, now=base + 60))
        check("s924_review_pairs_stay_open", ids(chat, base + 60) == {y for _, y in made} and len(asked) == 3,
              (ids(chat, base + 60), len(asked)))
        with patch.object(jev, "jev_score", score(0.9)):
            first_y = made[0][1]
            again = notes.add(store, chat, "小美的猫最近去医院了吗", motivation=3, source_user_id=ann, now=base + 90)
            notes.said(store, again, now=base + 120)
            check("s924_high_score_closes", run(notes.close_same_topic(store, jev_on, again, now=base + 120))
                  == [first_y], ids(chat, base + 120))
        # A shared member name or a time word is not a candidate: Jev is not asked.
        chat = -100129
        store.profiles.touch(chat, ann, "阿杰", "ajie_synthetic")
        name_a = notes.add(store, chat, "阿杰今天说要去面试", motivation=3, source_user_id=ann, now=base)
        name_b = notes.add(store, chat, "阿杰今天的晚饭吃了啥", motivation=3, source_user_id=ann, now=base)
        day_a = notes.add(store, chat, "明天的比赛几点开始", motivation=3, source_user_id=ann, now=base)
        day_b = notes.add(store, chat, "明天要不要带伞出门", motivation=3, source_user_id=ann, now=base)
        asked.clear()
        with patch.object(notes, "same_note_topic", jev_yes):
            for note in (name_a, day_a):
                notes.said(store, note, now=base + 60)
                run(notes.close_same_topic(store, jev_on, note, now=base + 60))
            check("s924_name_or_day_word_does_not_close", ids(chat, base + 120) == {name_b, day_b} and asked == [],
                  (ids(chat, base + 120), asked))
            check("s924_name_or_day_word_does_not_refuse",
                  _s924_keep(store, jev_on, chat, "阿杰今天的球赛赢了没", motivation=3, source_user_id=ann,
                                        now=base + 180) > 0
                  and _s924_keep(store, jev_on, chat, "ajie_synthetic 明天的电影票买了没", motivation=3,
                                            source_user_id=ann, now=base + 180) > 0 and asked == [], asked)

            # A reminder (due_at) is neither closed nor refused, and a said reminder refuses nothing.
            chat = -100126
            due = int(base) + 7200
            plain = notes.add(store, chat, "不知道小明的面试后来怎么样了", motivation=3, source_user_id=ann, now=base)
            waiting = notes.add(store, chat, "问问小明面试结果出来没", motivation=4, source_user_id=ann, due_at=due,
                                now=base)
            notes.said(store, plain, now=base + 60)
            run(notes.close_same_topic(store, jev_on, plain, now=base + 60))
            check("s924_reminder_not_closed", waiting in ids(chat, due), ids(chat, due))
            check("s924_reminder_not_refused",
                  _s924_keep(store, jev_on, chat, "小明面试复试的时间", motivation=4, source_user_id=ann,
                                        due_at=due + 60, now=base + 60) > 0)
            chat = -100128
            reminder = notes.add(store, chat, "问问小红搬家的日子", motivation=4, source_user_id=ann, due_at=due, now=base)
            moving = notes.add(store, chat, "小红搬家要不要帮忙", motivation=3, source_user_id=ann, now=base)
            notes.said(store, reminder, now=due + 60)
            run(notes.close_same_topic(store, jev_on, reminder, now=due + 60))
            check("s924_said_reminder_closes_nothing", moving in ids(chat, due + 60), ids(chat, due + 60))
            check("s924_said_reminder_does_not_refuse",
                  _s924_keep(store, jev_on, chat, "小红搬家顺利吗", motivation=3, source_user_id=ann,
                                        now=due + 120) > 0)
            # A note with no member: no check.
            chat = -100133
            world = notes.add(store, chat, "想告诉大家我在世界里挖到了煤矿", motivation=3, now=base)
            coal = notes.add(store, chat, "煤矿旁边还有一条河", motivation=3, now=base)
            notes.said(store, world, now=base + 60)
            run(notes.close_same_topic(store, jev_on, world, now=base + 60))
            check("s924_note_with_no_member_closes_nothing", ids(chat, base + 60) == {coal}, ids(chat, base + 60))
            check("s924_note_with_no_member_refuses_nothing",
                  _s924_keep(store, jev_on, chat, "我在世界里又挖到了煤矿", motivation=3, now=base + 120) > 0)
            # A watch note: the fixed frame gives two of them shared words, but they are not one topic.
            chat = -100127
            frame = " shared, after your reply (the first 30 of 60 seconds). {} You can say what you thought of it."
            watch_a = notes.add(store, chat, f"{WATCH_THOUGHT_HEAD}A{frame.format('猫咪')}", motivation=3,
                                source_user_id=ann, now=base)
            watch_b = notes.add(store, chat, f"{WATCH_THOUGHT_HEAD}B{frame.format('火锅')}", motivation=3,
                                source_user_id=ann, now=base)
            notes.said(store, watch_a, now=base + 30)
            run(notes.close_same_topic(store, jev_on, watch_a, now=base + 30))
            check("s924_watch_note_not_closed", ids(chat, base + 60) == {watch_b}, ids(chat, base + 60))
            check("s924_watch_note_not_refused",
                  _s924_keep(store, jev_on, chat, f"{WATCH_THOUGHT_HEAD}C{frame.format('爬山')}",
                                        motivation=3, source_user_id=ann, now=base + 60) > 0)

    finally:
        logging.getLogger("app.notes").removeHandler(keep)
        store.close()

def test_s924_exact_notes_without_topic_words() -> None:
    from app import notes

    chat, member, at = -100321, 202, 1_800_000_000
    with contextlib.closing(Store(":memory:")) as store:
        for lang, text in (("zh", "问问他考得怎么样"), ("en", "ask how it went")):
            note = notes.add(store, chat, text, motivation=3, source_user_id=member, now=at, hours=48)
            notes.said(store, note, now=at + 3600)
            copy = _s924_keep(store, None, chat, text, motivation=3, source_user_id=member, now=at + 86400)
            check(f"s924_exact_without_words_{lang}", copy == 0, copy)


def test_s924_jev_gets_scrubbed_notes() -> None:
    """Only two notes of one member go to Jev. They have no name of a member, no muted name, no link and
    no handle. The notes of a /forgetme member do not go to Jev. (Synthetic IDs and text.)"""
    from types import SimpleNamespace
    from unittest.mock import patch

    from app import jev, notes

    print("\n--- What Jev gets ---")
    store = Store(":memory:")
    run = asyncio.run
    jev_on = SimpleNamespace(jev_api_key="synthetic-key", jev_base_url="http://jev.invalid", closure_timeout=1.0,
                             muted_names=(), owner_ids=())
    try:
        base, ann, bob = 1_800_000_000.0, 4101, 4102
        ids = lambda c, at: {int(t["id"]) for t in store.thoughts.open(c, now=at, limit=20)}  # noqa: E731
        asked_here: list[tuple[str, str]] = []

        async def jev_yes_here(first, second, settings, chat_id, names=(), *, store):
            asked_here.append((first, second))
            return True

        # Different members: Jev is not asked (the pair 小王 / 小李).
        chat = -100132
        asked_here.clear()
        wang = notes.add(store, chat, "小王喜欢吃辣", motivation=3, source_user_id=ann, now=base)
        li = notes.add(store, chat, "小李喜欢看足球", motivation=3, source_user_id=bob, now=base)
        notes.said(store, wang, now=base + 60)
        with patch.object(notes, "same_note_topic", jev_yes_here):
            run(notes.close_same_topic(store, jev_on, wang, now=base + 60))
        check("s924_other_member_note_not_asked", asked_here == [] and ids(chat, base + 60) == {li}, asked_here)

        # What Jev gets: scrubbed text, with no name of a member, no muted name, no link and no handle.
        chat = -100134
        store.profiles.touch(chat, ann, "Alice Synthetic", "alice_synth")
        sent: list[str] = []

        async def fake_post(state, questions, settings, what):
            sent.append(state)
            return {"q": {"noul": 0.1}}

        muted = SimpleNamespace(**{**vars(jev_on), "muted_names": ("MutedPerson",)})
        p = notes.add(store, chat, "alice synthetic asked MutedPerson about the concert tickets https://example.org/t",
                      motivation=3, source_user_id=ann, now=base)
        notes.add(store, chat, "Alice Synthetic @alice_synth still needs concert tickets", motivation=3,
                  source_user_id=ann, now=base)
        notes.said(store, p, now=base + 60)
        with patch.object(jev, "_post", fake_post):
            run(notes.close_same_topic(store, muted, p, now=base + 60))
        joined = " ".join(sent)
        # A note that ends during the Jev call (here: Jev drops it) gets no close and no line.
        chat = -100136
        drop_a = notes.add(store, chat, "周日的音乐节要不要去", motivation=3, source_user_id=ann, now=base)
        notes.add(store, chat, "音乐节门票买到了吗", motivation=3, source_user_id=ann, now=base)

        async def jev_drops(first, second, settings, chat_id, names=(), *, store):
            notes.drop_chat(store, chat)
            return True

        notes.said(store, drop_a, now=base + 60)
        with patch.object(notes, "same_note_topic", jev_drops), patch.object(notes, "log_event") as logged:
            gone = run(notes.close_same_topic(store, jev_on, drop_a, now=base + 60))
        check("s924_ended_note_gets_no_close", gone == [] and logged.call_count == 0, (gone, logged.call_args_list))
        # A short name does not change another word; a real name is still masked.
        masked = jev.scrub("Li likes the lilies, x-ray at Lisa's", (), (), {"li", "x", "lisa"})
        check("s924_short_name_keeps_other_words", masked == "◯◯ likes the lilies, x-ray at ◯◯'s", masked)
        check("s924_jev_state_is_scrubbed", len(sent) == 1 and "concert" in joined
              and not any(w in joined.lower() for w in ("alice", "mutedperson", "example.org", "@alice")), sent)
        # A note with the name of a /forgetme member does not go to Jev: as the said note, and as the other note.
        chat, cara = -100135, 4104
        store.profiles.touch(chat, 4103, "Zed Synthetic", "")
        store.forgetme.set(4103, True, now=base)
        sent.clear()
        z1 = notes.add(store, chat, "Zed Synthetic and the karaoke night plan", motivation=3, source_user_id=cara,
                       now=base)
        notes.add(store, chat, "the karaoke night songs to pick", motivation=3, source_user_id=cara, now=base)
        notes.said(store, z1, now=base + 60)
        with patch.object(jev, "_post", fake_post):
            run(notes.close_same_topic(store, muted, z1, now=base + 60))
        check("s924_said_note_with_a_forgotten_name_not_sent", sent == [], sent)
        z2 = notes.add(store, chat, "Zed Synthetic will sing at the karaoke night", motivation=3,
                       source_user_id=cara, now=base)
        z3 = notes.add(store, chat, "karaoke night at the weekend", motivation=3, source_user_id=cara, now=base)
        notes.said(store, z3, now=base + 60)
        with patch.object(jev, "_post", fake_post):
            run(notes.close_same_topic(store, muted, z3, now=base + 60))
        check("s924_other_note_with_a_forgotten_name_not_sent", z2 and all("karaoke" in x for x in sent)
              and not any("will sing" in x for x in sent), sent)
        # /forgetme: the notes of the member do not go to Jev.
        sent.clear()
        q = notes.add(store, chat, "concert tickets for the weekend show", motivation=3, source_user_id=ann, now=base)
        store.forgetme.set(ann, True, now=base)
        notes.said(store, q, now=base + 60)
        with patch.object(jev, "_post", fake_post):
            run(notes.close_same_topic(store, muted, q, now=base + 60))
            _s924_keep(store, muted, chat, "concert tickets again", motivation=3, source_user_id=ann,
                                  now=base + 120)
        check("s924_forgetme_member_not_sent", sent == [], sent)
    finally:
        store.close()

def test_sticker_chats_on_each_read_path() -> None:
    """Each read that picks a sticker or GIF for a chat gives only rows seen in that chat, or of every chat."""
    print("\n--- Stickers and GIFs of one chat (sticker_chats) ---")
    here, there = -100123, -100456
    store = Store(":memory:")
    try:
        store.stickers.add("F_HERE", "U_HERE", "😊", "SetA", chat_id=here)
        store.stickers.add("F_THERE", "U_THERE", "😊", "SetA", chat_id=there)
        store.stickers.add("F_ALL", "U_ALL", "😊", "SetA")
        for uid, chat in (("UG_HERE", here), ("UG_THERE", there), ("UG_ALL", 0)):
            store.stickers.add(f"F{uid}", uid, "", "", kind="animation", chat_id=chat)
            store.stickers.set_tags(int(store.stickers.by_unique(uid)["id"]), "猫猫")
        # The row of the other chat has the best score, so a read without the filter gives it first.
        for uid in ("U_THERE", "UG_THERE"):
            store.stickers.bump_score(int(store.stickers.by_unique(uid)["id"]), 9)

        mine = {"U_HERE", "U_ALL"}
        by_emoji = {r["unique_id"] for r in store.stickers.candidates(["😊"], 10, chat_id=here)}
        check("chats_sticker_candidates_by_emoji", by_emoji == mine, str(by_emoji))
        leftovers = {r["unique_id"] for r in store.stickers.candidates([], 10, chat_id=here)}
        check("chats_sticker_candidates_leftovers", leftovers == mine, str(leftovers))
        in_set = {r["unique_id"] for r in store.stickers.candidates(["😊"], 10, ("SetA",), chat_id=here)}
        check("chats_sticker_candidates_in_sets", in_set == mine, str(in_set))
        gifs = {r["unique_id"] for r in store.stickers.animation_candidates(["猫猫"], 10, chat_id=here)}
        check("chats_animation_candidates", gifs == {"UG_HERE", "UG_ALL"}, str(gifs))

        # The same sticker posted in a second chat: both chats can use it.
        check("chats_second_chat_is_not_a_new_row", not store.stickers.add("F_THERE", "U_THERE", "😊", "SetA", chat_id=here))
        both = [{r["unique_id"] for r in store.stickers.candidates(["😊"], 10, chat_id=c)} for c in (here, there)]
        check("chats_seen_in_two_chats_here", "U_THERE" in both[0], str(both[0]))
        check("chats_seen_in_two_chats_there", "U_THERE" in both[1], str(both[1]))
        check("chats_other_chat_still_has_no_row_of_here", "U_HERE" not in both[1], str(both[1]))

        # A retired sticker loses its chats: a later post in one chat does not give it to the old chats.
        store.stickers.retire(int(store.stickers.by_unique("U_HERE")["id"]))
        left = store._conn.execute("SELECT COUNT(*) FROM sticker_chats WHERE unique_id = 'U_HERE'").fetchone()[0]
        check("chats_retire_removes_chat_rows", left == 0, str(left))
    finally:
        store.close()


def test_sticker_chats_after_prune() -> None:
    """Prune_stickers removes the chat rows of the stickers that it deletes."""
    print("\n--- sticker_chats rows after prune_stickers ---")
    store = Store(":memory:")
    try:
        for n in range(3):
            store.stickers.add(f"F{n}", f"U{n}", "😊", "", chat_id=-100123)
        store._conn.execute("UPDATE stickers SET ts = 1, last_used = 1 WHERE unique_id = 'U0'")
        deleted = store.stickers.prune(max_stickers=2, min_keep_days=1)
        rows = {r[0] for r in store._conn.execute("SELECT unique_id FROM sticker_chats").fetchall()}
        check("chats_prune_deleted_one", deleted == 1, str(deleted))
        check("chats_prune_removes_chat_rows", rows == {"U1", "U2"}, str(rows))
    finally:
        store.close()


def test_a_sticker_flood_stays_in_its_chat() -> None:
    """One limit for all chats: 1,500 new stickers in one chat removed each sticker of a quiet chat."""
    print("\n--- The sticker limit of each chat ---")
    from app.db.stickers import STICKER_ALL_CHATS

    flood, quiet, day = -100123, -100456, 86400
    with contextlib.closing(Store(":memory:")) as store:
        s = store.stickers

        def left(chat: int) -> set[str]:
            return {r[0] for r in store._conn.execute("SELECT unique_id FROM sticker_chats WHERE chat_id = ?", (chat,))}

        def put(uid: str, *chats: int) -> None:
            for chat in chats:
                s.add(f"F{uid}", uid, "😊", "", chat_id=chat)

        store.clock.set(1_800_000_000)
        for n in range(4):
            put(f"Q{n}", quiet)
        put("BOTH", flood, quiet)
        put("SET", STICKER_ALL_CHATS)
        put("USED", flood)
        s.bump(int(s.by_unique("USED")["id"]))
        store.clock.set(1_800_000_000 + 40 * day)
        for n in range(8):
            put(f"N{n}", flood)
        removed = s.prune(max_stickers=5, min_keep_days=30)
        check("flood_keeps_the_quiet_chat", left(quiet) == {"Q0", "Q1", "Q2", "Q3", "BOTH"} and left(STICKER_ALL_CHATS) == {"SET"},
              (left(quiet), left(STICKER_ALL_CHATS)))
        check("flood_is_cut_in_its_chat", left(flood) == {"USED", "N4", "N5", "N6", "N7"}, left(flood))
        check("flood_counts_the_stickers", removed == 4 and s.by_unique("N0") is None and s.by_unique("BOTH") is not None, removed)
        check("flood_second_run_is_quiet", s.prune(max_stickers=5, min_keep_days=30) == 0, s.count())


def test_a_sticker_pick_reads_only_its_chat() -> None:
    """The pick of a quiet chat walked the stickers of each full chat, on the event loop."""
    print("\n--- The work of a sticker pick ---")
    quiet, steps = -100456, []
    with contextlib.closing(Store(":memory:")) as store:
        s = store.stickers
        s.add("FQ", "Q", "😂", "", chat_id=quiet)
        s.add("FG", "G", "", "", chat_id=quiet, kind="animation", tags="开心")

        def work(pick) -> tuple[list[str], int]:
            steps.clear()
            store._conn.set_progress_handler(lambda: steps.append(1), 100)
            try:
                return [row["unique_id"] for row in pick()], len(steps)
            finally:
                store._conn.set_progress_handler(None, 0)

        picks = {
            "emoji": (lambda: s.candidates(["😊"], 1, chat_id=quiet), ["Q"]),
            "same_emoji": (lambda: s.candidates(["😂"], 1, chat_id=quiet), ["Q"]),
            "gif": (lambda: s.animation_candidates(["开心"], 3, chat_id=quiet), ["G"]),
        }
        alone = {name: work(pick)[1] for name, (pick, _) in picks.items()}
        rows = [(f"N{n}", "animation" if n % 2 else "sticker", "开心" if n % 2 else "", 5) for n in range(2000)]
        store._conn.executemany("INSERT INTO stickers (file_id, unique_id, kind, emoji, tags, score, ts) VALUES ('F', ?, ?, '😂', ?, ?, 1)", rows)
        store._conn.executemany("INSERT INTO sticker_chats VALUES (?, -100123)", [(row[0],) for row in rows])
        for name, (pick, want) in picks.items():
            got, count = work(pick)
            check(f"sticker_pick_reads_its_chat_{name}", got == want and count <= alone[name] + 5, (got, alone[name], count), raise_on_fail=False)


def test_sticker_chats_migration_of_an_old_database() -> None:
    """An old database without sticker_chats loads; its stickers go to every chat once, and a second open changes nothing.

    The second form has the stickers.origin_chat_id column of an earlier draft; it loads the same way.
    """
    for origin_column in ("", ", origin_chat_id INTEGER NOT NULL DEFAULT -100456"):
        _sticker_chats_migration(origin_column)


def _sticker_chats_migration(origin_column: str) -> None:
    form = "with_origin" if origin_column else "plain"
    print(f"\n--- Migration: sticker_chats on an old database ({form}) ---")
    tmp = tempfile.mkdtemp(prefix="test_db_sticker_chats_")
    db_path = os.path.join(tmp, "bot.db")
    try:
        old = sqlite3.connect(db_path)
        old.executescript(
            "CREATE TABLE stickers ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT, file_id TEXT NOT NULL, unique_id TEXT NOT NULL UNIQUE,"
            " emoji TEXT NOT NULL DEFAULT '', set_name TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '',"
            " use_count INTEGER NOT NULL DEFAULT 0, last_used INTEGER NOT NULL DEFAULT 0, ts INTEGER NOT NULL"
            f"{origin_column});"
            "INSERT INTO stickers (file_id, unique_id, emoji, ts) VALUES ('F_OLD', 'U_OLD', '😊', 1700000000);"
        )
        old.commit()
        old.close()
        for attempt in (1, 2):
            store = Store(db_path)
            try:
                cols = {str(r["name"]) for r in store._conn.execute("PRAGMA table_info(stickers)").fetchall()}
                check(f"chats_migration_{form}_open_{attempt}_origin_column_untouched",
                      ("origin_chat_id" in cols) == bool(origin_column), str(sorted(cols)))
                rows = store._conn.execute("SELECT unique_id, chat_id FROM sticker_chats ORDER BY unique_id").fetchall()
                got = [tuple(r) for r in rows]
                for chat in (-100123, -100456):
                    seen = [r["unique_id"] for r in store.stickers.candidates([], 5, chat_id=chat)]
                    check(f"chats_migration_{form}_open_{attempt}_old_row_in_{chat}", "U_OLD" in seen, str(seen))
                if attempt == 1:
                    check(f"chats_migration_{form}_backfill_all_chats", got == [("U_OLD", 0)], str(got))
                    # A sticker that comes after the migration stays in its chat.
                    store.stickers.add("F_NEW", "U_NEW", "😊", "", chat_id=-100456)
                    store._conn.execute("DELETE FROM sticker_chats WHERE unique_id = 'U_NEW'")
                    store._commit()
                else:
                    # The second open does not run the backfill again: U_NEW (no chat row now) stays in no chat.
                    check(f"chats_migration_{form}_runs_once", got == [("U_OLD", 0)], str(got))
            finally:
                store.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)



# Each public method of Store and of each table group of the Store
# (`TableGroup`) runs against a store with one member who used /forgetme. A method that is not
# in a list below is tested by default, so a new read path that forgets `not_opted_out()` fails here,
# and so does a read of a new table group. The name of a group method has a dot: "thoughts.open".
# Synthetic IDs, names and text.
_S565_WORD = "zebrafish"
_S565_CHAT, _S565_OUT, _S565_OK = -100123, 111, 222
_S565_NOW = 1_800_000_000.0

# They show the messages of the member: /forgetme keeps the chat history
# (locale key forgetme_done: "Your messages still show up in the chat history I read").
_S565_CHAT_HISTORY = {
    "messages.recent": "the history window of a chat",
    "messages.upto": "the rows of a summary of the chat",
    "messages.recent_of_user": "the recent lines of one member in the chat",
    "messages.anchor_labels": "the label of a quoted message in the chat",
    "profiles.resolve_uid_mentions": "a mention by user ID in a text of the chat",
    "messages.after": "the rows of the memory walk; MemoryWorker._extract_rows leaves out the member's lines",
}
# These reads give the name of a member who used /forgetme; each has a reason.
_S565_NAMES = {
    "forgetme.names": "the names that the other reads look for",
    "profiles.get": "one member: the rules of a reply, /whoami, and the card of a member that the owner asks for",
    "profiles.find": "one member that the owner names in /whoami",
    "profiles.federated": "one member, for /whoami in a private chat",
    "profiles.active": "the roster of a chat, for the reply prompt; no note in it names the member",
    "messages.speaker_names": "the names that the parse takes off a line of hers; they go to no prompt and to no member",
}
# They cannot run with the values below; each has a reason.
_S565_NOT_CALLED = {
    "close": "closes the store",
    "transaction": "a context manager, not a read",
    "run": "runs a given function off the event loop",
    "move_group": "gives the rows of a chat a new chat ID and returns their count",
    "forgetme.move_stash": "a write of move_group, with no result",
    "messages.record": "takes a Telegram message",
    "llm.record_call": "a write of the cost ledger, with no member data",
}
# Values for one method, where the shared name has another type.
_S565_ARGS = {
    "memories.add": {"observed": 0},
    # A member ID or a @username, not a name.
    "profiles.find": {"identifier": str(_S565_OUT)},
    # The bytes of one vector of the synthetic memories (3 float32 values).
    "memories.vectors": {"byte_len": 12},
    "maybe_weekly_defrag": {"now": datetime(2030, 1, 1, 12, 0)},
    # The /forgetme line rule of the prompt paths: a line of the member must not pass it.
    "forgetme.drop_lines": {
        "rows": [{"id": 1, "user_id": _S565_OUT, "name": "Ren", "text": f"{_S565_WORD} message",
                  "reply_to_user_id": 0, "reply_to_name": ""}],
        "read": "s565",
    },
    # The /forgetme name rule: a text by another member that has a name of the member must not pass it.
    "forgetme.drop_rows": {"rows": [{"text": f"Ren likes {_S565_WORD}"}], "field": "text", "read": "s565"},
    "forgetme.first_without": {
        "fetch": lambda n: [{"text": f"Ren likes {_S565_WORD}"}][:n], "field": "text", "read": "s565",
    },
    "messages.visible": {"read": "s565"},
}
# Each of these reads gives the word without /forgetme. So the check after /forgetme is not empty.
# memories.sample_of_member reads only memories that name the member; s_optout_sample_member_memories_hides_a tests it.
_S565_HIDES = (
    "felt_events.since", "forgetme.drop_lines", "forgetme.drop_rows", "forgetme.first_without",
    "memories.list_admin", "memories.newest", "memories.recall", "memories.recall_dated", "memories.search_global",
    "memories.texts", "memories.vectors", "messages.group_rows_upto_user", "messages.recent_rows_by_chat",
    "messages.search", "messages.visible",
    "stickers.candidates", "stickers.notes", "stickers.words", "thoughts.open",
)


def _s565_store(opted_out: bool) -> Store:
    s = Store(":memory:")
    # A read of the last days sees the rows below.
    s.clock.set(_S565_NOW)
    s.profiles.touch(_S565_CHAT, _S565_OUT, "Ren", "ren_s565")
    s.profiles.touch(_S565_CHAT, _S565_OK, "Mio", "mio_s565")
    for i in range(6):
        s.messages._add(_S565_CHAT, _S565_OUT, "Ren", f"{_S565_WORD} message {i}", message_id=10 + i, ts=_S565_NOW - 60 + i)
        s.messages._add(_S565_CHAT, _S565_OK, "Mio", f"hello {i}", message_id=20 + i, ts=_S565_NOW - 30 + i)
    s.memories.add(_S565_CHAT, f"likes {_S565_WORD} a lot", weight=3, source_user_id=_S565_OUT,
                 embedding=[1.0, 0.0, 0.0], embedding_model="m")
    s.memories.add(_S565_CHAT, "Mio likes tea", weight=3, source_user_id=_S565_OK,
                 embedding=[0.9, 0.1, 0.0], embedding_model="m")
    s.thoughts._add(_S565_CHAT, f"ask about {_S565_WORD}", motivation=3, source_user_id=_S565_OUT, now=_S565_NOW)
    # The feeling name is the word, so that the read of the feeling history has it.
    s.felt_events.add(_S565_CHAT, _S565_OUT, _S565_WORD, 1, ts=_S565_NOW)
    # What the member told her about a sticker of the chat.
    s.stickers.add("f", "u", "x", "s", tags="cookie", chat_id=_S565_CHAT)
    s.stickers.set_note("u", f"{_S565_WORD} bites", user_id=_S565_OUT, chat_id=_S565_CHAT)
    if opted_out:
        s.forgetme.set(_S565_OUT, True, now=_S565_NOW)
    return s


def _s565_values() -> dict:
    return dict(
        chat_id=_S565_CHAT, user_id=_S565_OUT, query=_S565_WORD, text=_S565_WORD, limit=50, since=0, since_ts=0,
        now=_S565_NOW, ts=_S565_NOW, name="Ren", identifier="Ren", chat_ids=[_S565_CHAT], after_id=0,
        upto_id=10**9, before_id=10**9, message_ids=[10, 11], exclude=(), message_id=10, bot_id=999, per_chat=10,
        unique_id="u", emojis=["x"], keywords=["x"], query_vec=[1.0, 0.0, 0.0], days=30, shared=True, model="m",
        offset=0, kind="k", key="k", delta=1, value=1, term="t", meaning="m", topic="t", note="n",
        opted_out=False, caption="c", felt="warm", affinity=0, sticker_id=1, thought_id=1, memory_id=1, row_id=1,
        tags="x", source_url="u", observed="o", motivation=3, content="c", username="u", file_id="f",
        emoji="x", set_name="s", from_message_id=1, upto_message_id=2, day="2026-11-21", row_count=1,
        source_chars=1, embeddings_map={}, path=":memory:", bot_name="N",
        member_match="= ?", params=(_S565_OUT,), sets=(),
    )


def _s565_method_names() -> list[str]:
    """Each public method of Store, and "group.method" for each public method of each table group."""
    import inspect

    from app.db.tables import TableGroup

    def public(cls: type) -> list[str]:
        return [name for name, _fn in inspect.getmembers(cls, inspect.isfunction) if not name.startswith("_")]

    store = Store(":memory:")
    try:
        groups = {attr: type(value) for attr, value in vars(store).items() if isinstance(value, TableGroup)}
    finally:
        store.close()
    return public(Store) + [f"{attr}.{name}" for attr, cls in sorted(groups.items()) for name in public(cls)]


def _s565_shows(opted_out: bool) -> tuple[set[str], set[str], dict[str, str]]:
    """The methods whose result has the word, the ones whose result has the name of the member, and the methods that
    could not run (name: why)."""
    import inspect

    shows: set[str] = set()
    names: set[str] = set()
    problems: dict[str, str] = {}
    for name in _s565_method_names():
        if name in _S565_NOT_CALLED:
            continue
        store = _s565_store(opted_out)
        try:
            group, _, attr = name.rpartition(".")
            method = getattr(getattr(store, group) if group else store, attr)
            values = {**_s565_values(), **_S565_ARGS.get(name, {})}
            missing = [p.name for p in inspect.signature(method).parameters.values()
                       if p.name not in values and p.default is inspect.Parameter.empty
                       and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
            if missing:
                problems[name] = f"no value for {missing}"
                continue
            kwargs = {k: values[k] for k in inspect.signature(method).parameters if k in values}
            result = method(**kwargs)
            if inspect.isawaitable(result):
                result = asyncio.run(result)
            told = json.dumps(result, default=str, ensure_ascii=False)
            if _S565_WORD in told:
                shows.add(name)
            # The name with no other Latin letter next to it (Chinese text has no space there), or the @username.
            if re.search(r"(?<![A-Za-z0-9_])Ren(?![A-Za-z0-9_])|ren_s565", told):
                names.add(name)
        except Exception as exc:  # noqa: BLE001 - the test lists each method that cannot run
            problems[name] = type(exc).__name__
        finally:
            with contextlib.suppress(sqlite3.Error):
                store.close()
    return shows, names, problems


def test_s565_forgetme_between_the_vector_scan_and_the_lock() -> None:
    """recall_dated scores the vector rows before it takes the lock. A /forgetme in between must
    still hide them: `_still_live_ids` checks them again under the lock (synthetic IDs and text)."""
    print("\n--- A /forgetme between the vector scan and the lock ---")
    store = _s565_store(opted_out=False)
    real_scan = recall.vector_search

    def scan_then_forget(*args, **kwargs):
        rows = real_scan(*args, **kwargs)
        store.forgetme.set(_S565_OUT, True, now=_S565_NOW)
        return rows

    try:
        with patch.object(recall, "vector_search", side_effect=scan_then_forget):
            rows = recall.recall_dated(store, _S565_CHAT, "something else", 5, query_vec=[1.0, 0.0, 0.0], embedding_model="m")
    finally:
        store.close()
    texts = [str(r.get("content")) for r in rows]
    check("s565_vector_rows_checked_again_under_the_lock", not any(_S565_WORD in t for t in texts), texts)
    check("s565_vector_rows_of_other_members_stay", any("tea" in t for t in texts), texts)


def test_s730_one_clock_for_the_store() -> None:
    """The Store reads "now" from `store.clock`, and a test sets that clock (synthetic IDs and text)."""
    print("\n--- One clock for the Store ---")
    at, chat = 1_800_000_000, -100123
    store = Store(":memory:")
    try:
        store.clock.set(at)
        store.messages._add(chat, 111, "Ren", "synthetic line", message_id=1)
        store.plans.put("k730", "a", status="active")
        store.activities.add("read", "a synthetic page")
        store.thoughts._add(chat, "synthetic note", motivation=3)
        ts = store._conn.execute("SELECT ts FROM messages WHERE chat_id = ?", (chat,)).fetchone()[0]
        check("s730_message_time_is_the_clock", int(ts) == at, ts)
        plan = store.plans.get("k730", "a") or {}
        check("s730_plan_time_is_the_clock", plan.get("created_at") == at and plan.get("updated_at") == at, plan)
        rows = store.activities.recent()
        check("s730_activity_time_is_the_clock", [r["started_at"] for r in rows] == [at], rows)
        check("s730_note_is_open_at_the_clock", len(store.thoughts.open(chat)) == 1)
        # A note ends after 24 hours and an activity after 36 hours: the reads follow the clock.
        store.clock.set(at + 25 * 3600)
        check("s730_note_ended_25_hours_later", store.thoughts.open(chat) == [])
        check("s730_activity_stays_25_hours_later", len(store.activities.recent()) == 1)
        check("s730_a_given_now_is_used_in_place_of_the_clock", len(store.thoughts.open(chat, now=at + 60)) == 1)
        ticks = iter((at + 37 * 3600, at + 38 * 3600))
        store.clock.set(lambda: next(ticks))
        check("s730_activity_ended_37_hours_later", store.activities.recent() == [])
        check("s730_a_function_is_the_source", store.clock.now() == at + 38 * 3600)
        store.clock.set(None)
        with patch("time.time", return_value=float(at + 5)):
            check("s730_no_set_time_reads_time_time", store.clock.now() == at + 5)
        other = Store(":memory:", clock=Clock(at + 9))
        try:
            other.plans.put("k730", "b", status="active")
            check("s730_a_store_takes_a_clock", (other.plans.get("k730", "b") or {}).get("updated_at") == at + 9)
        finally:
            other.close()
    finally:
        store.close()


def test_s565_each_store_method_hides_an_opted_out_member() -> None:
    print("\n--- Each Store method hides a member who used /forgetme ---")
    control, control_names, control_problems = _s565_shows(opted_out=False)
    after, names, problems = _s565_shows(opted_out=True)
    check("s565_each_method_runs", not problems and not control_problems,
          f"add a value, or put the method in _S565_NOT_CALLED with a reason: {problems or control_problems}")
    check("s565_the_reads_see_the_word_without_forgetme", set(_S565_HIDES) <= control,
          sorted(set(_S565_HIDES) - control))
    leaks = sorted(after - set(_S565_CHAT_HISTORY))
    check("s565_no_read_shows_an_opted_out_member", not leaks,
          f"add not_opted_out() to these reads, or put a chat-history read in _S565_CHAT_HISTORY: {leaks}")
    check("s565_chat_history_groups_are_current", set(_S565_CHAT_HISTORY) <= after,
          sorted(set(_S565_CHAT_HISTORY) - after))
    # The name is a second word: the lines of the member do not have it, so a list of names passed.
    check("s565_the_weekly_report_names_a_member_without_forgetme", "weekly_community_report" in control_names, sorted(control_names))
    named = sorted(names - set(_S565_CHAT_HISTORY) - set(_S565_NAMES))
    check("s565_no_read_names_an_opted_out_member", not named,
          f"add not_opted_out(column='user_id') to these reads, or put them in _S565_NAMES with a reason: {named}")
    check("s565_the_list_of_names_is_current", set(_S565_NAMES) <= names, sorted(set(_S565_NAMES) - names))


def test_s736_the_memory_reads_share_one_rule() -> None:
    """Each read of memories for a prompt or a user has the rule of `_live()` in app/db/memories.py.
    A memory with an end date is in each read before that date and in none after it. (Synthetic IDs and text.)"""
    print("\n--- One rule for the memory reads ---")
    chat, at = -100736, 1_800_000_000
    store = Store(":memory:")
    try:
        store.clock.set(at)
        store.profiles.touch(chat, 222, "Mio", "mio_s736")
        store.memories.add(chat, "Mio keeps a quokka plush", weight=3, source_user_id=222,
                           embedding=[1.0, 0.0, 0.0], embedding_model="m")
        store.memories.add(chat, "Mio has a wombat exam on Friday", weight=3, expires_in=2, source_user_id=222,
                           embedding=[0.9, 0.1, 0.0], embedding_model="m")

        def reads() -> dict[str, str]:
            got = {
                "recall_dated": store.memories.recall_dated(chat, "wombat quokka", 10),
                "recall": store.memories.recall(chat, "wombat quokka", 10),
                "newest": store.memories.newest(chat, 10),
                "vectors": [row[1] for row in store.memories.vectors(chat, 12, model="m").rows],
                "search_global": store.memories.search_global("mio", chat_id=chat, public_only=True),
            }
            return {name: json.dumps(rows, ensure_ascii=False) for name, rows in got.items()}

        before = reads()
        store.clock.set(at + 3 * 86400)
        after = reads()
    finally:
        store.close()
    for name in before:
        check(f"s736_{name}_shows_the_memory_before_its_end", "wombat" in before[name] and "quokka" in before[name], before[name])
        check(f"s736_{name}_hides_the_lapsed_memory", "wombat" not in after[name] and "quokka" in after[name], after[name])


def test_s725_her_notes_have_one_owner() -> None:
    """`app/notes.py` is the one writer of the `thoughts` table, except the /forgetme deletes in the Store. Each event changes the note as the
    Store method did: add, shown and passed (one pass each), said, a chat drop and the purge. (Synthetic IDs.)"""
    print("\n--- Her notes have one owner ---")
    from app import notes

    chat, other = -100725, -100726
    store = Store(":memory:")
    try:
        now = time.time()

        def status(note_id: int) -> tuple[str, int]:
            row = store._conn.execute("SELECT status, passes FROM thoughts WHERE id = ?", (note_id,)).fetchone()
            return (str(row["status"]), int(row["passes"])) if row else ("gone", 0)

        first = notes.add(store, chat, "synthetic note one", motivation=3, source_user_id=222, now=now)
        check("s725_notes_add", first > 0 and status(first) == ("open", 0), status(first))
        check("s725_notes_add_refuses_a_repeat", notes.add(store, chat, "synthetic note one", motivation=3, now=now) == 0)
        notes.shown(store, first)
        notes.passed(store, first)
        check("s725_notes_shown_and_passed_count_passes", status(first) == ("open", 2), status(first))
        for _ in range(store.thoughts.MAX_PASSES - 2):
            notes.shown(store, first)
        check("s725_notes_enough_passes_drop", status(first) == ("dropped", store.thoughts.MAX_PASSES), status(first))
        # Notes on other topics: a said note refuses a new note on its topic.
        second = notes.add(store, chat, "synthetic vet visit", motivation=4, now=now)
        notes.said(store, second)
        check("s725_notes_said_closes", status(second) == ("said", 0), status(second))
        third = notes.add(store, chat, "hiking trip plan", motivation=2, now=now)
        kept = notes.add(store, other, "synthetic note four", motivation=2, now=now)
        notes.drop_chat(store, chat)
        check("s725_notes_drop_chat", status(third) == ("dropped", 0) and status(kept) == ("open", 0),
              (status(third), status(kept)))
        store._conn.execute("UPDATE thoughts SET created_at = ?, expires_at = ? WHERE id IN (?, ?)",
                            (int(now) - 9 * 86400, int(now) - 8 * 86400, first, second))
        check("s725_notes_purge", notes.purge(store) == 2 and status(first) == ("gone", 0)
              and status(kept) == ("open", 0), (status(first), status(kept)))
    finally:
        store.close()


def test_s62_purge_counts_seven_days_from_said() -> None:
    """Time spent waiting for a reminder does not count toward retention after she says it."""
    from app import notes

    chat, created = -100062, 1_800_000_000
    week = 7 * 86400

    def purge_at(store: Store, at: int) -> int:
        store.clock.set(at)
        return notes.purge(store)

    for ahead, delay in ((0, 60), (600, 0), (86400, 3600), (week, 0)):
        with contextlib.closing(Store(":memory:")) as store:
            store.clock.set(created)
            due = created + ahead
            note = notes.add(store, chat, "ask about the exam", motivation=4, due_at=due if ahead else 0)
            said_at = due + delay
            store.clock.set(said_at)
            check(f"s62_open_{ahead}", [row["id"] for row in store.thoughts.open(chat)] == [note])
            check(f"s62_said_{ahead}", notes.said(store, note))
            counts = [purge_at(store, said_at + age) for age in (0, 60, week - 1, week, week + 1)]
            check(f"s62_said_purge_{ahead}", counts == [0, 0, 0, 0, 1], counts)

    # A reset leaves no end time. An open reminder expires 24 hours after its due time.
    due = created + week
    expires = due + 86400
    for status, expected in (("dropped", [0, 1, 0, 0]), ("open", [0, 0, 0, 1])):
        with contextlib.closing(Store(":memory:")) as store:
            store.clock.set(created)
            notes.add(store, chat, "ask about the trip", motivation=4, due_at=due if status == "open" else 0, hours=24)
            store.clock.set(due)
            if status == "dropped":
                notes.drop_chat(store, chat)
            counts = [purge_at(store, at) for at in (due, due + 1, expires + week, expires + week + 1)]
            check(f"s62_{status}_purge", counts == expected, counts)


def test_s753_the_store_does_not_load_the_embedding_client() -> None:
    """The recall ranking is app/recall.py. The Store reads the vectors and does not
    import app.embedding, so a change of the embedding client cannot change a Store read."""
    print("\n--- The Store does not load the embedding client ---")
    import subprocess

    probe = "import sys, app.db.store; print('app.embedding' in sys.modules, 'app.recall' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", probe], cwd=str(_botroot.code_root()), capture_output=True,
                         text=True, timeout=60)
    check("s753_store_import_has_no_embedding_client", out.stdout.strip() == "False False", out.stdout + out.stderr[-300:])


def test_s878_a_record_with_no_status_has_none() -> None:
    """`plans.put` writes a status only when the caller gives one, and the planner statuses are one type."""
    print("\n--- Section 878: the status of a plans record ---")
    from app import chat_settings
    from app.db.plans import NO_STATUS, PlanStatus

    store = Store(":memory:")
    try:
        # A record kind with no lifecycle: before, its row said `pending`, a word of the planner.
        chat_settings.set_paused(store, -100123, True)
        row = store.plans.get("chat_proactive", "-100123")
        check("s878_a_setting_record_has_no_status", row["status"] == NO_STATUS == "" and chat_settings.is_paused(store, -100123),
              row["status"])
        # The planner statuses: the stored words do not change, and only DONE and FALLBACK are complete.
        store.plans.put("day", "2026-11-21", status=PlanStatus.DONE, payload="{}")
        check("s878_the_planner_words_do_not_change", store.plans.get("day", "2026-11-21")["status"] == "done"
              and [status.value for status in PlanStatus] == ["pending", "done", "fallback"])
        check("s878_complete", [PlanStatus.complete(word) for word in ("done", "fallback", "pending", "", "ok", None)]
              == [True, True, False, False, False, False])
        # A mood row is only of the planner: its write with no status starts the lifecycle.
        store.moods.put("2026-11-21")
        check("s878_a_mood_row_starts_pending", store.moods.get("2026-11-21")["status"] == PlanStatus.PENDING)
    finally:
        store.close()


from hypothesis import example, given, seed, settings as prop_settings
from hypothesis import strategies as st

from tests.suites._properties import CJK, PROPS, property_result


STATE_PROPS = prop_settings(PROPS, max_examples=40)
CHAT = -100123


@seed(6104)
@STATE_PROPS
@example(steps=[("post", 4), ("post", 1), ("edit", 1), ("late", 4), ("post", 1)])
@example(steps=[("post", 1), ("edit", 1), ("post", 1), ("reset", 1), ("post", 2), ("late", 1), ("post", 1)])
@example(steps=[("post", 1), ("post", 2), ("forget", 1), ("late", 1), ("edit", 2), ("post", 3)])
@example(steps=[("reset", 1), ("post", 1), ("post", 3), ("forget", 1), ("post", 2)])
@given(steps=st.lists(st.tuples(st.sampled_from(["post", "edit", "late", "forget", "reset", "tick"]),
                                st.integers(1, 4)), min_size=1, max_size=16))
def test_order_messages(steps):
    """A backlog replay cannot resurrect a message after an edit, a reset or an opt-out (#66)."""
    now = 1_800_000_000
    rows, texts = {}, {}
    forgotten, old = set(), set()
    with contextlib.closing(Store(":memory:")) as store:
        store.clock.set(lambda: now)
        messages = store.messages
        other = [(mid, f"other marker {mid}") for mid in range(1, 5)]
        for mid, line in other:
            messages.record(CHAT - 1, 222, "Elm", line, message_id=mid, once=True)
        for i, (op, mid) in enumerate(steps):
            user = 100 + mid
            text = f"marker {op} {i}"
            if op == "post":
                row = messages.record(CHAT, user, f"Member{mid}", text, message_id=mid, once=True,
                                      reply_to_id=1 if mid == 3 and 1 in rows else 0)
                if mid not in rows:
                    rows[mid], texts[mid] = row, text
                else:
                    assert row == 0, ("replay", i, row)
            elif op == "edit":
                changed = messages.update_by_message_id(CHAT, mid, text)
                assert changed == int(mid in rows), ("edit", i)
                if mid in rows:
                    texts[mid] = text
            elif op == "late" and mid in rows:
                texts[mid] += " ｜ " + text
                messages.update_text(rows[mid], texts[mid])
            elif op == "forget":
                store.forgetme.set(user, True)
                forgotten.add(mid)
            elif op == "reset":
                messages.mark_context_reset(CHAT, now)
                old = set(rows)
            elif op == "tick":
                now += 1
            raw = messages.recent(CHAT, 20)
            assert [(r["message_id"], r["text"]) for r in raw] == list(texts.items()), ("ledger", i, raw)
            visible = messages.visible(CHAT, 20, read="test")
            boundary = messages.context_reset_boundary(CHAT)
            expected = [mid for mid in rows if mid not in forgotten and not (
                mid == 3 and 1 in forgotten and 1 in rows and rows[1] < rows[3])]
            assert [r["message_id"] for r in visible] == expected, ("forgotten", i, visible)
            assert [r["message_id"] for r in visible if not boundary.hides(r)] == [m for m in expected if m not in old], ("reset", i)
            hits = messages.search(CHAT, "marker", since_ts=0, after_id=boundary.max_id)
            assert [r["message_id"] for r in hits] == [m for m in reversed(expected) if m not in old], ("search", i, hits)
            untouched = messages.visible(CHAT - 1, 20, read="test")
            assert [(r["message_id"], r["text"]) for r in untouched] == other, ("other_chat", i)
            assert not any(messages.context_reset_boundary(CHAT - 1).hides(r) for r in untouched), ("other_reset", i)


@contextlib.contextmanager
def temp_store(retention: int = 400, now: float = 1_800_000_000.0):
    """A new Store in a temporary folder, with a fixed clock. The folder is deleted after the test."""
    with tempfile.TemporaryDirectory() as folder:
        store = Store(os.path.join(folder, "bot.db"), retention=retention, clock=Clock(now))
        try:
            yield store
        finally:
            store.close()



# A program of nested transaction frames: ("w", value) writes a row; ("tx", fails, body) opens a frame,
# runs its body, and raises at its end when `fails` is true. The parent catches the error.
PROGRAM = st.recursive(
    st.tuples(st.just("w"), st.integers(0, 999)),
    lambda inner: st.tuples(st.just("tx"), st.booleans(), st.lists(inner, max_size=4)),
    max_leaves=12,
)


class _Planned(Exception):
    pass


def _run(store: Store, steps: list) -> None:
    for step in steps:
        if step[0] == "w":
            store._conn.execute("INSERT INTO prop_rows (v) VALUES (?)", (step[1],))
            continue
        _, fails, body = step
        try:
            with store.transaction():
                _run(store, body)
                if fails:
                    raise _Planned
        except _Planned:
            pass


def _model(steps: list) -> list[int]:
    kept: list[int] = []
    for step in steps:
        if step[0] == "w":
            kept.append(step[1])
        elif not step[1]:
            kept.extend(_model(step[2]))
    return kept


def test_p20_a_caught_inner_error_rolls_back_only_its_frame() -> None:
    """A nested transaction that failed and was caught left its writes, or lost the writes of the outer frame
. Each frame must keep or lose exactly its own writes."""
    print("--- P20: nested transactions keep the writes of each frame that did not fail ---")

    @STATE_PROPS
    @given(body=st.lists(PROGRAM, max_size=5))
    def prop(body: list) -> None:
        with temp_store() as store:
            store._conn.execute("CREATE TABLE prop_rows (id INTEGER PRIMARY KEY, v INTEGER)")
            store._conn.commit()
            with store.transaction():
                _run(store, body)
            rows = [r[0] for r in store._conn.execute("SELECT v FROM prop_rows ORDER BY id")]
            assert rows == _model(body), (body, rows)

    check("p20_savepoint_per_frame_156", *property_result(prop))


def test_p21_leaderboard_counts_outlive_the_message_window() -> None:
    """The leaderboard counted the rows of the message window, so a busy member lost counts when old messages
    were pruned."""
    print("--- P21: the leaderboard counts each message, also after a prune ---")

    @STATE_PROPS
    @given(senders=st.lists(st.integers(1, 4), min_size=1, max_size=60), retention=st.integers(3, 10))
    def prop(senders: list[int], retention: int) -> None:
        start = 1_800_000_000
        with temp_store(retention=retention, now=start + 7200) as store:
            for i, user in enumerate(senders):
                store.messages.record(CHAT, user, f"m{user}", "你好", ts=start + i * 30)
            store.messages.prune(CHAT)
            rows = store.profiles.active_messages_window(CHAT, since_ts=start - 10, limit=10)
            got = {int(r["user_id"]): int(r["msg_count"]) for r in rows}
            want = {u: senders.count(u) for u in set(senders)}
            assert got == want, (senders, retention, got, want)

    check("p21_leaderboard_beyond_retention_31", *property_result(prop))


def test_p22_a_reset_hides_exactly_the_older_messages() -> None:
    """A reset in the same second as new messages hid them, because the boundary was a time. A reset
    in an empty chat has the boundary ID 0, and it still counts as a boundary."""
    print("--- P22: a context reset hides each message before it and no message after it ---")

    @STATE_PROPS
    @given(before=st.integers(0, 6), after=st.integers(1, 6), gap=st.sampled_from([0, 0, 1, 5]))
    def prop(before: int, after: int, gap: int) -> None:
        reset = 1_800_000_000
        with temp_store(now=reset) as store:
            old = [store.messages.record(CHAT, 1, "a", f"old {i}", ts=reset - (before - i) * gap) for i in range(before)]
            store.messages.mark_context_reset(CHAT, reset)
            new = [store.messages.record(CHAT, 2, "b", f"new {i}", ts=reset + i * gap) for i in range(after)]
            boundary = store.messages.context_reset_boundary(CHAT)
            rows = {int(r["id"]): r for r in store._conn.execute("SELECT * FROM messages WHERE chat_id = ?", (CHAT,))}
            for row_id in old:
                assert boundary.hides(dict(rows[row_id])), ("an old row shows", before, after, gap, boundary)
            for row_id in new:
                assert not boundary.hides(dict(rows[row_id])), ("a new row is hidden", before, after, gap, boundary)

    check("p22_reset_boundary_by_id", *property_result(prop))


def test_p23_retired_memories_leave_no_gram_rows() -> None:
    """The prune of superseded memories left their rows in memory_grams, which grew without end."""
    from app.db.schema import SUPERSEDED_KEEP_DAYS

    print("--- P23: after the ledger prune, each gram row has its memory ---")
    fact = st.text(alphabet=CJK, min_size=10, max_size=16)

    @STATE_PROPS
    @example(facts=["不" * 10], extend=[True])
    @given(facts=st.lists(fact, min_size=1, max_size=8), extend=st.lists(st.booleans(), min_size=1, max_size=8))
    def prop(facts: list[str], extend: list[bool]) -> None:
        start = 1_800_000_000
        with temp_store(now=start) as store:
            for i, text in enumerate(facts):
                store.memories.add(CHAT, text, observed=start)
                if extend[i % len(extend)]:
                    store.memories.add(CHAT, text + "啊", observed=start)
            other = CHAT - 1
            for text in ("春夏秋冬东南西北山川", "春夏秋冬东南西北山川啊"):
                store.memories.add(other, text, observed=start)

            def snapshot():
                rows = list(store._conn.execute("SELECT id, chat_id, superseded, content FROM memories ORDER BY id"))
                grams = list(store._conn.execute("SELECT memory_id, chat_id, gram FROM memory_grams ORDER BY memory_id, gram"))
                return rows, grams

            rows, grams = snapshot()
            assert [r[2] for r in rows if r[1] == other] == [1, 0]
            assert {g[0] for g in grams} == {r[0] for r in rows}
            live = [r for r in rows if not r[2]]
            keep = {r[0] for r in live}
            expected = live, [g for g in grams if g[0] in keep]
            deadline = start + SUPERSEDED_KEEP_DAYS * 86400
            store.clock.set(deadline)
            store.prune_ledgers()
            assert snapshot() == (rows, grams), "deleted at the grace boundary"
            store.clock.set(deadline + 1)
            for _ in range(2):
                store.prune_ledgers()
                assert snapshot() == expected, "wrong memory or gram rows after expiry"

    check("p23_no_orphan_grams", *property_result(prop))


def test_p26_note_visibility_and_terminal_states() -> None:
    from itertools import product

    from app import notes

    @STATE_PROPS
    @given(wait=st.sampled_from([1, 3600, 86400, 604800]), hours=st.sampled_from([1, 12, 24]),
           commands=st.lists(st.sampled_from(["show", "pass", "say", "reset"]), min_size=1, max_size=12))
    @example(wait=1, hours=1, commands=["show", "pass", "show", "pass", "say", "reset"])
    @example(wait=3600, hours=24, commands=["say", "pass", "reset", "say"])
    @example(wait=86400, hours=12, commands=["reset", "show", "say"])
    def prop_state(wait: int, hours: int, commands: list[str]) -> None:
        start = 1_800_000_000
        due = start + wait
        end = due + hours * 3600
        with temp_store(now=start) as store:
            def ids(chat: int, at: int) -> list[int]:
                return [r["id"] for r in store.thoughts.open(chat, now=at)]

            for chat in (CHAT, CHAT - 1):
                key = notes.add(store, chat, "blue", due_at=due, hours=hours, motivation=3)
                assert key and not notes.add(store, chat, "blue", now=due - 1, motivation=4)
                for at in (due - 1, due, end - 1, end):
                    assert ids(chat, at) == ([key] if due <= at < end else [])
            other = key
            key = ids(CHAT, due)[0]
            store.clock.set(due)
            status, passes = "open", 0
            for command in commands:
                if command == "reset":   # this note is for a time, so a new topic does not end it
                    notes.drop_chat(store, CHAT)
                elif command == "say":
                    assert notes.said(store, key) == (status == "open")
                    if status == "open":
                        status = "said"
                else:
                    (notes.shown if command == "show" else notes.passed)(store, key)
                    if status == "open":
                        passes += 1
                        if passes == 4:
                            status = "dropped"
                row = store._conn.execute("SELECT status, passes FROM thoughts WHERE id = ?", (key,)).fetchone()
                assert tuple(row) == (status, passes), (command, status, passes)
                assert ids(CHAT, due) == ([key] if status == "open" else [])
                assert ids(CHAT - 1, due) == [other]

    def prop_limits() -> None:
        start = 1_800_000_000
        with temp_store(now=start) as store:
            for i, chat in product(range(21), (CHAT, CHAT - 1)):
                if i == 5:
                    assert not notes.add(store, chat, "overflow", motivation=1, due_at=start + 90)
                key = notes.add(store, chat, f"slot {i}", motivation=i % 3, due_at=start + 90 if i < 5 else 0)
                assert bool(key) == (i < 20)
            store.clock.set(start + 90)
            for chat in (CHAT, CHAT - 1):
                rows = store.thoughts.open(chat, limit=20)
                order = sorted(range(20), key=lambda i: (i % 3, i), reverse=True)
                assert [r["text"] for r in rows] == [f"slot {i}" for i in order]
                assert notes.said(store, rows[0]["id"])
                assert notes.add(store, chat, "overflow", motivation=1, due_at=start + 91)

    check("p26_note_window_and_transitions", *property_result(prop_state))
    check("p26_independent_note_limits", *property_result(prop_limits))


def test_p27_profile_and_notes_obey_the_same_undo_deadline() -> None:
    from app import notes

    @STATE_PROPS
    @given(age=st.sampled_from([0, 599, 600, 601, 3600]), purge=st.booleans(), skew=st.sampled_from([-900, 0, 900]))
    @example(age=600, purge=True, skew=-900)
    @example(age=601, purge=False, skew=900)
    def prop_undo(age: int, purge: bool, skew: int) -> None:
        start = 1_800_000_000
        chats, members = (CHAT, CHAT - 1), (101, 102)
        with temp_store(now=start) as store:
            for chat in chats:
                for member in members:
                    store.profiles.touch(chat, member, f"Person{member}", "")
                    store.profiles.set_note(chat, member, f"visible {chat}", f"hidden {chat}")
                    assert notes.add(store, chat, f"blue {member}", motivation=3, source_user_id=member)
            store.clock.set(start + skew)
            assert store.forgetme.set(101, True, now=start) == len(chats)
            for chat in chats:
                assert [r["source_user_id"] for r in store.thoughts.open(chat, now=start)] == [102]
            if purge:
                store.forgetme.purge_stash(now=start + age)
            restore = age <= 600
            assert store.forgetme.set(101, False, now=start + age) == (len(chats) if restore else 0)
            store.forgetme.purge_stash(now=start + age + 601)
            for chat in chats:
                for member in members:
                    row = store.profiles.get(chat, member)
                    expected = (f"visible {chat}", f"hidden {chat}") if restore or member == 102 else ("", "")
                    assert (row["note"], row["hidden_note"]) == expected
                visible = sorted(r["source_user_id"] for r in store.thoughts.open(chat, now=start + age))
                assert visible == ([101, 102] if restore else [102])

    check("p27_profile_and_note_undo_225_414", *property_result(prop_undo))


def test_p30_leaderboard_hour_and_prune() -> None:
    from collections import Counter

    @STATE_PROPS
    @given(phase=st.sampled_from([0, 1, 900, 3599]), days=st.sampled_from([7, 30]),
           retention=st.integers(1, 6),
           extra=st.lists(st.tuples(st.integers(1, 3), st.integers(-7200, 7200)), max_size=15))
    @example(phase=0, days=7, retention=1, extra=[])
    @example(phase=3599, days=30, retention=2, extra=[(2, 3600), (2, -1)])
    def prop(phase: int, days: int, retention: int, extra: list[tuple[int, int]]) -> None:
        hour = 20_000 * 86400 + 3 * 3600
        events = [(1, -3600), (1, -1), (2, 0), (3, 1), (2, 3599), (2, 3600), *extra]
        with temp_store(retention=retention, now=hour + phase + days * 86400) as store:
            for uid, delta in events:
                store.messages.record(CHAT, uid, f"member{uid}", "line", ts=hour + delta)
            store.messages.record(CHAT - 1, 77, "elsewhere", "other", ts=hour + 1)
            for turn in range(2):
                store.messages.prune(CHAT)
                assert store.messages.count(CHAT) == min(retention, len(events))
                for step in (-1, 0, 1):
                    start = hour + step * 3600
                    counts = Counter(uid for uid, delta in events if hour + delta >= start)
                    rows = store.profiles.active_messages_window(CHAT, start + phase, 10)
                    got = {r["user_id"]: r["msg_count"] for r in rows}
                    assert len(rows) == len(counts) and got == dict(counts), (turn, step, phase, rows, counts)
                    assert [r["msg_count"] for r in rows] == sorted(counts.values(), reverse=True)

    check("p30_period_uses_the_whole_start_hour", *property_result(prop))


def test_p41_summary_eligibility() -> None:
    from app.summaries import SUMMARY_MARK, maybe_summarize

    @STATE_PROPS
    @given(before=st.integers(0, 7), after=st.integers(0, 7), reset=st.booleans())
    @example(before=1, after=2, reset=False)
    @example(before=2, after=0, reset=False)
    @example(before=7, after=7, reset=False)
    @example(before=0, after=0, reset=True)
    @example(before=0, after=4, reset=False)
    def prop(before: int, after: int, reset: bool) -> None:
        with temp_store() as store:
            words = ["Cobalt", "Amber", "Violet"]
            for i, word in enumerate(words):
                store.messages.record(CHAT, 111 + i, f"Member{i}", word, message_id=101 + i)
            last = store.messages.max_id(CHAT)
            rows = store.messages.upto(CHAT, 0, last, 10)
            seen = []

            def select(mask):
                for i in range(len(words)):
                    store.forgetme.set(111 + i, bool(mask & (1 << i)))

            class Model:
                async def complete(self, system, prompt, **kwargs):
                    seen.append([word for word in words if word in prompt])
                    select(after)
                    if reset:
                        store.messages.mark_context_reset(CHAT, store.clock.time())
                    return "Neutral note"

            select(before)
            sent = [word for i, word in enumerate(words) if not before & (1 << i)]
            stale = bool(after & ~before) and not reset
            mark = asyncio.run(maybe_summarize(store, Model(), types.SimpleNamespace(tz_offset=0), CHAT, rows, "en"))
            assert seen == ([sent] if sent else [])
            assert mark == store.counters.get(CHAT, SUMMARY_MARK) == (0 if stale else last)
            assert [r["text"] for r in store.summaries.latest(CHAT)] == (
                ["Neutral note"] if sent and not stale and not reset else []
            )

    check("p41_summary_only_eligible_lines", *property_result(prop))


def test_p42_summary_source_intervals() -> None:
    @STATE_PROPS
    @given(widths=st.lists(st.integers(1, 6), min_size=1, max_size=10), limit=st.integers(1, 6))
    @example(widths=[1, 4, 2], limit=2)
    def prop(widths: list[int], limit: int) -> None:
        with temp_store() as store:
            intervals = []
            last = 0
            for width in widths:
                first, last = last + 1, last + width
                assert store.summaries.add(CHAT, first, last, "", "Neutral", width, width)
                intervals.append((first, last))
            for cut in range(last + 1):
                expected = [pair for pair in reversed(intervals) if min(pair) > cut][:limit]
                for ts in (0, 1):
                    got = store.summaries.latest(CHAT, limit=limit, since_ts=ts, after_message_id=cut)
                    assert [(r["from_message_id"], r["upto_message_id"]) for r in got] == expected

    check("p42_summary_after_reset", *property_result(prop))


def test_p43_summary_pages_cover_the_requested_range() -> None:
    @STATE_PROPS
    @given(length=st.integers(2, 18), skip=st.integers(0, 5), size=st.integers(1, 8))
    @example(length=7, skip=1, size=2)
    @example(length=3, skip=0, size=1)
    def prop(length: int, skip: int, size: int) -> None:
        with temp_store() as store:
            ids = []
            for i in range(skip + length):
                ids.append(store.messages.record(CHAT, 111, "Aster", str(i), message_id=101 + i))
                store.messages.record(CHAT - 1, 222, "Birch", "Other", message_id=101 + i)
            store.messages.record(CHAT, 111, "Aster", "Later", message_id=201)
            cursor = ids[skip - 1] if skip else 0
            assert not store.messages.upto(CHAT, cursor, ids[-1], 0)
            for pos in range(skip, len(ids), size):
                rows = store.messages.upto(CHAT, cursor, ids[-1], size)
                assert [r["id"] for r in rows] == ids[pos:pos + size]
                cursor = rows[-1]["id"]
            assert cursor == ids[-1] and not store.messages.upto(CHAT, cursor, ids[-1], size)

    check("p43_monotone_message_pages", *property_result(prop))


def test_p44_summary_time_and_source() -> None:
    @STATE_PROPS
    @given(times=st.lists(st.integers(100, 105), min_size=1, max_size=9), limit=st.integers(1, 4))
    @example(times=[101, 103, 100, 100], limit=1)
    def prop(times: list[int], limit: int) -> None:
        with temp_store() as store:
            for i, ts in enumerate(times, 1):
                store.clock.set(ts)
                for chat in (CHAT, CHAT - 1):
                    assert store.summaries.add(chat, i, i, "", f"Note {chat}/{i}", 1, 10)
            for cut in (0, 1, len(times) // 2):
                for since in range(99, 106):
                    eligible = [f"Note {CHAT}/{i}" for i, ts in enumerate(times, 1) if ts > since and i > cut]
                    got = store.summaries.latest(CHAT, limit, since_ts=since, after_message_id=cut)
                    assert [r["text"] for r in got] == eligible[::-1][:limit]

    check("p44_summary_time_and_source", *property_result(prop))


def test_p45_digest_punctuation() -> None:
    import html

    from app.summaries import build_group_digest

    @STATE_PROPS
    @given(text=st.text(alphabet="abc&<>" + CJK, min_size=4, max_size=46))
    @example(text="Bright <light>")
    @example(text="x" * 36)
    @example(text="x" * 37)
    def prop(text: str) -> None:
        with temp_store() as store:
            store.messages.record(CHAT, 111, "A&B", text)
            snippet = html.escape(text[:36]) + ("…" if len(text) > 36 else "")
            en = build_group_digest(store, CHAT, "Lab", "en")
            zh = build_group_digest(store, CHAT, "Lab", "zh")
            assert "<i>(" in en and "</b>: A&amp;B(" in en and f'• A&amp;B: "{snippet}"' in en.splitlines()
            assert "<i>（" in zh and "</b>：A&amp;B(" in zh and f"• A&amp;B：「{snippet}」" in zh.splitlines()

    check("p45_digest_punctuation", *property_result(prop))


def test_topic_migration() -> None:
    """An old row has no known topic. An insert from the old version still works."""
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "chat.db")
        with contextlib.closing(Store(path)) as store:
            store.messages.record(-100123, 111, "Ash", "Before", message_id=41)
        with contextlib.closing(sqlite3.connect(path)) as conn:
            if any(row[1] == "topic_id" for row in conn.execute("PRAGMA table_info(messages)")):
                conn.execute("ALTER TABLE messages DROP COLUMN topic_id")
                conn.commit()
        with contextlib.closing(Store(path)) as store:
            old = store.messages.recent(-100123, 1)[0]
            check("topic_old_row", (old["text"], old.get("topic_id")) == ("Before", 0), old)
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.execute("INSERT INTO messages (chat_id, user_id, text, ts) VALUES (-100123, 222, 'After', 1)")
            conn.commit()
        with contextlib.closing(Store(path)) as store:
            rows = [(r["text"], r.get("topic_id")) for r in store.messages.recent(-100123, 2)]
            check("topic_old_insert", rows == [("Before", 0), ("After", 0)], rows)


def main() -> None:
    test_topic_migration()
    test_p44_summary_time_and_source()
    test_p45_digest_punctuation()
    test_p43_summary_pages_cover_the_requested_range()
    test_p41_summary_eligibility()
    test_p42_summary_source_intervals()
    test_p30_leaderboard_hour_and_prune()
    test_p26_note_visibility_and_terminal_states()
    test_p27_profile_and_notes_obey_the_same_undo_deadline()
    test_p20_a_caught_inner_error_rolls_back_only_its_frame()
    test_p21_leaderboard_counts_outlive_the_message_window()
    test_p22_a_reset_hides_exactly_the_older_messages()
    check("order_messages", *property_result(test_order_messages), raise_on_fail=False)
    test_p23_retired_memories_leave_no_gram_rows()
    test_sqlite_pragmas_and_connection()
    test_plan_dedupe_clusters_pure_data()
    test_schema_indexes_and_migrations()
    test_transactions_and_lock_isolation()
    test_transaction_errors_do_not_publish_failed_writes()
    test_a_failed_rollback_never_commits_on_the_next_write()
    test_an_interrupted_scope_cannot_commit_a_partial_write()
    test_a_refused_commit_rolls_back_the_scope()
    test_wal_checkpoint_and_truncation()
    test_defragmentation_and_micro_batching()
    test_maintenance_window_and_idempotency()
    test_sql_profiler_and_telemetry()
    test_summary_slices_after_reset()
    test_summary_completion_after_reset()
    test_retired_sticker_never_returns()
    test_summaries_persistence_and_formatting()
    test_partial_migration_restart_recovery()
    test_store_run_keeps_loop_responsive()
    test_recall_runs_off_loop()
    test_store_recent_fill_and_bot_messages()
    test_profile_optout_hides_sourced_memories_across_all_read_paths()
    test_profile_optout_hides_the_recent_fill_and_the_messages()
    test_search_hides_the_lines_about_and_to_a_forgotten_member()
    test_s74_each_reader_of_the_last_lines_obeys_forgetme()
    test_s74_her_answers_to_a_forgotten_member_stay_in_their_chat()
    test_profile_optout_hides_the_notes_and_the_names_and_an_undo_restores()
    test_s730_one_clock_for_the_store()
    test_s565_each_store_method_hides_an_opted_out_member()
    test_s878_a_record_with_no_status_has_none()
    test_s736_the_memory_reads_share_one_rule()
    test_s565_forgetme_between_the_vector_scan_and_the_lock()
    test_s753_the_store_does_not_load_the_embedding_client()
    test_s79_the_mask_of_names_that_touch()
    test_forgetme_name_in_a_handle()
    test_forgetme_name_in_text_of_another_member()
    test_forgetme_name_filter_keeps_the_count()
    test_forgetme_name_paging_and_shared_name()
    test_summary_prompt_has_one_line_for_each_message()
    test_s752_summary_prompt_leaves_out_lines_about_a_forgotten_member()
    test_summary_optout_during_generation()
    test_felt_events_persistence_and_optout_lifecycle()
    test_rem_notes_for_a_later_time()
    test_s725_her_notes_have_one_owner()
    test_s62_purge_counts_seven_days_from_said()
    test_context_reset_boundary_payload_forms()
    test_recall_ranking_without_dead_weight()
    test_s924_one_topic_is_one_note()
    test_s924_exact_notes_without_topic_words()
    test_s924_jev_gets_scrubbed_notes()
    test_sticker_chats_on_each_read_path()
    test_sticker_chats_after_prune()
    test_a_sticker_flood_stays_in_its_chat()
    test_a_sticker_pick_reads_only_its_chat()
    test_a_name_cannot_hold_the_words_of_another_member()
    test_a_note_has_no_marks_of_a_name()
    test_sticker_chats_migration_of_an_old_database()

    print("\n==========================================")
    print(f"DATABASE DOMAIN SUITE FINISHED: PASS={PASS}, FAIL={FAIL}")
    print("==========================================")
    if FAIL > 0:
        for err in FAIL_LIST:
            print(f"  [ERROR] {err}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
