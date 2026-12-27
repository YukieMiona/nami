#!/usr/bin/env python3
"""Backup & Recovery domain test suite.

Covers:
1. Online hot backup creation, roundtrip integrity, and atomic .part renaming;
2. Self-contained backup validation, delete journal mode, and zero sidecar invariants;
3. Orphan sidecar pruning, cascade cleanup, and quarantine handling;
4. Retention lifecycle limits (7 daily / 4 weekly) and disk capacity pre-flight guard;
5. Database restoration integrity, snapshot consistency, schema validation, and collision defense.
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

os.environ.pop("NO_PROXY", None)
os.environ.pop("no_proxy", None)

import _botroot

ROOT = str(_botroot.code_root())
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ops.backup_db import (
    BACKUP_KEEP_DAILY,
    BACKUP_KEEP_WEEKLY,
    backup_database,
    check_disk_capacity,
    cleanup_parts,
    prune_backups,
    prune_sidecars,
    remove_sidecars,
    verify_backup,
)
import ops.restore_db as restore_db
from ops.restore_db import (
    restore_backup,
    verify_restored,
    verify_snapshot_match,
)

PASS = 0
FAIL = 0
FAIL_LIST: list[str] = []


_CHECK_PASS_MARKER = "  [PASS]"
try:
    from ._fixtures import check
except (ImportError, ValueError):
    from tests.suites._fixtures import check


def make_sample_db(path: str | Path, messages_count: int = 5, memories_count: int = 3) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            text TEXT NOT NULL,
            ts INTEGER NOT NULL,
            kind TEXT NOT NULL DEFAULT 'text',
            reply_to_id INTEGER,
            reply_to_text TEXT,
            reply_to_name TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            ts INTEGER NOT NULL,
            weight REAL NOT NULL DEFAULT 1.0,
            status TEXT NOT NULL DEFAULT 'active'
        );
        """
    )
    for i in range(messages_count):
        conn.execute(
            "INSERT INTO messages (chat_id, user_id, name, text, ts) VALUES (?, ?, ?, ?, ?)",
            (-100, 1000 + i, f"User_{i}", f"Sample message text {i}", int(time.time()) + i),
        )
    for j in range(memories_count):
        conn.execute(
            "INSERT INTO memories (chat_id, content, ts) VALUES (?, ?, ?)",
            (-100, f"Sample memory content {j}", int(time.time()) + j),
        )
    conn.commit()
    conn.close()
    return p


def test_hot_backup_atomic_writing() -> None:
    print("\n--- Section 1: Hot Backup Creation & Atomic Writes ---")
    tmp = tempfile.mkdtemp(prefix="test_bk_atomic_")
    con_src = None
    con_dst = None
    try:
        src = make_sample_db(Path(tmp) / "source.db", messages_count=10, memories_count=5)
        dest_dir = Path(tmp) / "backups"
        dest_dir.mkdir(parents=True, exist_ok=True)

        # 1. Hot backup generation
        target = backup_database(src, dest_dir)
        check("backup_database generates valid target path", target is not None and target.is_file())
        check("backup file naming follows convention", target.name.startswith("bot-") and target.suffix == ".db")

        # 2. Schema and row parity
        con_src = sqlite3.connect(str(src))
        con_dst = sqlite3.connect(str(target))
        src_msgs = con_src.execute("SELECT count(*) FROM messages").fetchone()[0]
        dst_msgs = con_dst.execute("SELECT count(*) FROM messages").fetchone()[0]
        src_mems = con_src.execute("SELECT count(*) FROM memories").fetchone()[0]
        dst_mems = con_dst.execute("SELECT count(*) FROM memories").fetchone()[0]
        check("message row counts match exactly", src_msgs == dst_msgs == 10)
        check("memory row counts match exactly", src_mems == dst_mems == 5)
        con_src.close()
        con_src = None
        con_dst.close()
        con_dst = None

        # 3. Leftover .part cleanup on crash simulation
        orphan_part = dest_dir / "bot-20261001-0900.db.part"
        orphan_part.write_bytes(b"corrupted partial backup")
        old_time = time.time() - 8000
        os.utime(str(orphan_part), (old_time, old_time))
        check("old .part file created", orphan_part.is_file())

        cleaned_parts = cleanup_parts(dest_dir, max_age_seconds=10.0)
        check("stale .part file cleaned by cleanup_parts", orphan_part.name in cleaned_parts and not orphan_part.exists())

    finally:
        for c in (con_src, con_dst):
            if c is not None:
                with contextlib.suppress(Exception):
                    c.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_backup_verification_and_self_contained() -> None:
    print("\n--- Section 2: Self-Contained Backup & Verification Invariants ---")
    tmp = tempfile.mkdtemp(prefix="test_bk_verify_")
    con_empty = None
    try:
        src = make_sample_db(Path(tmp) / "source.db")
        dest_dir = Path(tmp) / "backups"
        dest_dir.mkdir(parents=True, exist_ok=True)

        target = backup_database(src, dest_dir)
        check("backup target exists", target is not None and target.is_file())

        # 1. verify_backup invariants
        ver = verify_backup(target)
        check("verify_backup reports ok=True for valid backup", ver.get("ok") is True)
        check("integrity check passes", ver.get("integrity_ok") is True)
        check("journal_mode is self-contained delete mode", str(ver.get("journal_mode")).lower() == "delete")
        check("sidecars list is empty", ver.get("sidecars") == [])

        # 2. Corrupted file detection
        corrupted = dest_dir / "corrupted.db"
        corrupted.write_bytes(b"not a real sqlite database")
        ver_bad = verify_backup(corrupted)
        check("verify_backup reports ok=False for corrupted database", ver_bad.get("ok") is False)

        # 3. Missing tables detection
        empty_db = Path(tmp) / "empty.db"
        con_empty = sqlite3.connect(str(empty_db))
        con_empty.execute("CREATE TABLE dummy (id INT);")
        con_empty.commit()
        con_empty.close()
        con_empty = None
        ver_empty = verify_backup(empty_db)
        check("verify_backup detects missing tg-bot core tables", ver_empty.get("ok") is False)

    finally:
        if con_empty is not None:
            with contextlib.suppress(Exception):
                con_empty.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_sidecar_governance_and_pruning() -> None:
    print("\n--- Section 3: Sidecar Governance & Orphan Pruning ---")
    tmp = tempfile.mkdtemp(prefix="test_bk_sidecar_")
    try:
        dest_dir = Path(tmp) / "backups"
        dest_dir.mkdir(parents=True, exist_ok=True)

        # Create active backup with legitimate sidecars (simulated)
        active_db = dest_dir / "bot-20261001-1000.db"
        active_db.write_bytes(b"active db")
        active_wal = dest_dir / "bot-20261001-1000.db-wal"
        active_wal.write_bytes(b"active wal")

        # Create orphan sidecars without corresponding .db file
        orphan_wal = dest_dir / "bot-20261001-0800.db-wal"
        orphan_shm = dest_dir / "bot-20261001-0800.db-shm"
        orphan_journal = dest_dir / "bot-20261001-0800.db-journal"
        orphan_wal.write_bytes(b"orphan wal")
        orphan_shm.write_bytes(b"orphan shm")
        orphan_journal.write_bytes(b"orphan journal")

        check("orphan sidecars created", orphan_wal.is_file() and orphan_shm.is_file())

        pruned = prune_sidecars(dest_dir)
        check("prune_sidecars returns list of removed filenames", len(pruned) == 3)
        check("pruned names are sorted stably", pruned == sorted(pruned))
        check("orphan wal unlinked", not orphan_wal.exists())
        check("orphan shm unlinked", not orphan_shm.exists())
        check("orphan journal unlinked", not orphan_journal.exists())
        check("active sidecar retained when base db exists", active_wal.is_file())

        # Test remove_sidecars helper
        temp_wal = dest_dir / "bot-temp.db-wal"
        temp_wal.write_bytes(b"temp wal")
        cleaned = remove_sidecars(dest_dir / "bot-temp.db")
        check("remove_sidecars removes specific sidecar files", len(cleaned) == 1 and not temp_wal.exists())

    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_retention_lifecycle_and_disk_headroom() -> None:
    print("\n--- Section 4: Retention Lifecycle (7 Daily / 4 Weekly) & Disk Headroom ---")
    tmp = tempfile.mkdtemp(prefix="test_bk_retention_")
    try:
        check("BACKUP_KEEP_DAILY constant is 7", BACKUP_KEEP_DAILY == 7)
        check("BACKUP_KEEP_WEEKLY constant is 4", BACKUP_KEEP_WEEKLY == 4)

        dest_dir = Path(tmp) / "backups"
        dest_dir.mkdir(parents=True, exist_ok=True)

        # 1. Disk capacity pre-flight guard
        check("normal headroom passes check_disk_capacity", check_disk_capacity(dest_dir, required_bytes=1024))
        check("negative capacity defensively clamped and accepted", check_disk_capacity(dest_dir, required_bytes=-100))
        check(
            "unreasonable capacity blocked safely",
            not check_disk_capacity(dest_dir, required_bytes=1024, min_headroom_bytes=10**16),
        )

        src = make_sample_db(Path(tmp) / "source.db")
        blocked = backup_database(src, dest_dir, min_headroom_bytes=10**16)
        check("insufficient capacity blocks backup without side effects", blocked is None)

        # 2. Retention policy across 20 synthetic backups spanning 3 weeks
        base_time = datetime(2026, 9, 20, 10, 0, 0)
        created_files: list[Path] = []
        for day in range(20):
            t = base_time + timedelta(days=day)
            fname = t.strftime("bot-%Y%m%d-%H%M.db")
            fpath = dest_dir / fname
            fpath.write_bytes(b"synthetic backup data")
            created_files.append(fpath)

        check("20 synthetic backup files created", len(created_files) == 20)

        # Run pruning
        deleted = prune_backups(dest_dir, keep_daily=7, keep_weekly=4)
        check("prune_backups deletes excess historical backups", len(deleted) > 0)

        remaining = [p for p in dest_dir.iterdir() if p.suffix == ".db"]
        check("remaining backups capped to <= 11 (7 daily + 4 weekly)", len(remaining) <= 11)

    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_database_restore_integrity() -> None:
    print("\n--- Section 5: Database Restore Integrity & Snapshot Invariants ---")
    tmp = tempfile.mkdtemp(prefix="test_bk_restore_")
    try:
        src = make_sample_db(Path(tmp) / "source.db", messages_count=8, memories_count=4)
        dest_dir = Path(tmp) / "backups"
        dest_dir.mkdir(parents=True, exist_ok=True)

        backup_file = backup_database(src, dest_dir)
        check("backup file created for restore test", backup_file is not None and backup_file.is_file())

        # 1. Structure verification
        struct_res = verify_restored(backup_file)
        check("verify_restored passes for valid backup", struct_res.get("ok") is True)
        check("structure verification confirms table count > 0", struct_res.get("tables", 0) > 0)
        check("structure verification validates messages count", struct_res.get("counts", {}).get("messages") == 8)
        check("structure verification validates memories count", struct_res.get("counts", {}).get("memories") == 4)

        # 2. Full restore roundtrip
        restored_target = Path(tmp) / "restored.db"
        res_dict = restore_backup(backup_file, restored_target, force=False)
        check("restore_backup succeeds", res_dict.get("ok") is True and restored_target.is_file())

        match_ok, match_reason = verify_snapshot_match(backup_file, restored_target)
        check("restored database matches backup snapshot", match_ok is True, match_reason)

        # 3. Collision protection: existing target requires force=True
        collision_fail = restore_backup(backup_file, restored_target, force=False)
        check("restoring to existing target without force fails safely", collision_fail.get("ok") is False)

        collision_force = restore_backup(backup_file, restored_target, force=True)
        check("restoring to existing target with force=True succeeds", collision_force.get("ok") is True)

        # 4. Zero sidecar persistence after restore
        sidecars_after = [p.name for p in restored_target.parent.glob("restored.db-*")]
        check("zero persistent sidecars after restore operation", len(sidecars_after) == 0, f"sidecars={sidecars_after}")

    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_restore_never_overwrites_a_target_created_mid_restore() -> None:
    """The exists() check and the publish must not leave a race window."""
    print("\n--- Section 6: Restore Publish Is Atomic And Non-Overwriting ---")
    tmp = tempfile.mkdtemp(prefix="test_bk_restore_race_")
    real_snapshot_match = restore_db.verify_snapshot_match
    real_link = restore_db.os.link
    try:
        src = make_sample_db(Path(tmp) / "source.db", messages_count=3, memories_count=1)
        dest_dir = Path(tmp) / "backups"
        dest_dir.mkdir()
        backup_file = backup_database(src, dest_dir)
        sentinel = b"written by someone else"

        def leftovers(target: Path) -> list[str]:
            return [p.name for p in target.parent.glob(target.name + ".*.part")]

        # Another writer creates the target after the exists() check passed.
        for label, broken_link in (("link", False), ("O_EXCL fallback", True)):
            target = Path(tmp) / f"race_{'fallback' if broken_link else 'link'}.db"

            def create_target_late(backup, copy, _target=target):
                _target.write_bytes(sentinel)
                return real_snapshot_match(backup, copy)

            def no_hardlinks(src_path, dst_path):
                raise PermissionError("hard links not supported")

            restore_db.verify_snapshot_match = create_target_late
            if broken_link:
                restore_db.os.link = no_hardlinks
            try:
                res = restore_backup(backup_file, target, force=False)
            finally:
                restore_db.verify_snapshot_match = real_snapshot_match
                restore_db.os.link = real_link
            check(f"{label}: late-created target is refused", res.get("ok") is False, str(res))
            check(f"{label}: late-created target keeps its bytes", target.read_bytes() == sentinel)
            check(f"{label}: no temp copy left behind", not leftovers(target), str(leftovers(target)))

        # The fallback path still publishes when the name is free.
        fresh = Path(tmp) / "fresh_fallback.db"
        restore_db.os.link = no_hardlinks
        try:
            res = restore_backup(backup_file, fresh, force=False)
        finally:
            restore_db.os.link = real_link
        check("O_EXCL fallback publishes a free target", res.get("ok") is True and fresh.is_file())
        match_ok, _ = verify_snapshot_match(backup_file, fresh)
        check("O_EXCL fallback publishes the verified bytes", match_ok)
        check("O_EXCL fallback leaves no temp copy", not leftovers(fresh))

        # A fallback publish that fails after claiming the name must not leave
        # an empty target that blocks every later restore.
        stuck = Path(tmp) / "stuck_fallback.db"
        real_replace = restore_db.os.replace

        def replace_fails_on_target(src_path, dst_path, _target=stuck):
            if Path(dst_path) == _target:
                raise OSError("disk full")
            return real_replace(src_path, dst_path)

        restore_db.os.link = no_hardlinks
        restore_db.os.replace = replace_fails_on_target
        try:
            res = restore_backup(backup_file, stuck, force=False)
        finally:
            restore_db.os.link = real_link
            restore_db.os.replace = real_replace
        check("failed fallback publish reports failure", res.get("ok") is False, str(res))
        check("failed fallback publish retires its empty reservation", not stuck.exists())
        check("failed fallback publish leaves no temp copy", not leftovers(stuck), str(leftovers(stuck)))
        retry = restore_backup(backup_file, stuck, force=False)
        check("restore after a failed fallback publish succeeds", retry.get("ok") is True, str(retry))

        # Two restores racing for one target: exactly one wins.
        import threading

        shared = Path(tmp) / "shared.db"
        results: list[dict] = []
        barrier = threading.Barrier(2)

        def run() -> None:
            barrier.wait()
            results.append(restore_backup(backup_file, shared, force=False))

        threads = [threading.Thread(target=run) for _ in range(2)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        wins = sum(1 for r in results if r.get("ok"))
        check("concurrent restores: exactly one publishes", wins == 1, str(results))
        match_ok, _ = verify_snapshot_match(backup_file, shared)
        check("concurrent restores: published file is intact", match_ok)
        check("concurrent restores: no temp copies left", not leftovers(shared), str(leftovers(shared)))
    finally:
        restore_db.verify_snapshot_match = real_snapshot_match
        restore_db.os.link = real_link
        shutil.rmtree(tmp, ignore_errors=True)


def _rows(path: Path) -> list[str]:
    with contextlib.closing(sqlite3.connect(path)) as con:
        return [r[0] for r in con.execute("SELECT text FROM messages ORDER BY id")]


def _unclean(path: Path, texts: list[str], *, header: bytes = b"") -> Path:
    """The files of a WAL database whose program was killed: `texts` are only in its -wal."""
    live = make_sample_db(path.with_name("live-" + path.name), messages_count=0)
    with contextlib.closing(sqlite3.connect(live)) as con:
        con.executemany("INSERT INTO messages (chat_id, user_id, name, text, ts) VALUES (-100, 1000, 'Aster', ?, 1)",
                        [(t,) for t in texts])
        con.commit()
        for suffix in ("", "-wal"):
            shutil.copyfile(f"{live}{suffix}", f"{path}{suffix}")
    if header:
        path.write_bytes(header + path.read_bytes()[len(header):])
    return path


def test_restore_gives_exactly_the_rows_of_the_backup() -> None:
    """A -wal belongs to its main file: that of the old target must go, and that of the backup must count."""
    print("\n--- Section 7: Restore And The Files Beside A Database ---")
    from unittest.mock import patch

    old, new = ["old-1", "old-2", "old-3"], [f"Sample message text {i}" for i in range(4)]
    with tempfile.TemporaryDirectory(prefix="test_bk_wal_") as folder:
        root = Path(folder)
        trash = root / "trash"
        backup = backup_database(make_sample_db(root / "source.db", messages_count=4), root / "backups")

        def beside(target: Path) -> list[str]:
            return sorted(p.name for p in target.parent.glob(target.name + "?*"))

        with patch.object(restore_db.db_validation, "quarantine_root", return_value=trash):
            target = _unclean(root / "stale.db", old)
            res = restore_backup(backup, target, force=True)
            check("force over an unclean target gives the rows of the backup",
                  res["ok"] and _rows(target) == new, (res.get("reason"), _rows(target)))
            check("force leaves no file of the old target", not beside(target), beside(target))

            # The program stops just before the new file is in place: the target still has each of its rows.
            for header in (b"", b"damaged header!!"):
                target = _unclean(root / f"stopped{len(header)}.db", old, header=header)
                wal = Path(f"{target}-wal").read_bytes()
                seen: list = []

                def stop(src, dst, _target=target, _seen=seen):
                    _seen.append(beside(_target))
                    raise KeyboardInterrupt

                with patch.object(restore_db.os, "replace", stop), contextlib.suppress(KeyboardInterrupt):
                    restore_backup(backup, target, force=True)
                left = [n for n in seen[0] if not n.endswith(".part")] if seen else None
                check(f"no old -wal is left when the new file goes in place (header {header!r})", left == [], left)
                if header:
                    kept = [p.read_bytes() for p in trash.glob(target.name + "-wal.*")]
                    check("the -wal of a damaged target goes to the trash folder",
                          target.is_file() and kept == [wal], len(kept))
                else:
                    check("a stop before the publish loses no row of the target", _rows(target) == old, _rows(target))

            # A program has the target open: in WAL mode also with no transaction, else in a transaction.
            for mode in ("wal", "delete"):
                target = _unclean(root / f"open-{mode}.db", old)
                with contextlib.closing(sqlite3.connect(target, isolation_level=None)) as bot:
                    bot.execute(f"PRAGMA journal_mode = {mode}")
                    if mode == "delete":
                        bot.execute("BEGIN")
                    bot.execute("SELECT count(*) FROM messages").fetchall()
                    res = restore_backup(backup, target, force=True)
                    check(f"force refuses a target that a program has open ({mode})",
                          not res["ok"] and "open" in res.get("reason", ""), res)
                    if mode == "delete":
                        bot.execute("COMMIT")
                    try:
                        bot.execute("INSERT INTO messages (chat_id, user_id, name, text, ts) VALUES (-100, 1, 'Aster', 'later', 1)")
                        wrote = ""
                    except sqlite3.Error as exc:
                        wrote = str(exc)
                check(f"the program can write after the refusal ({mode})",
                      not wrote and _rows(target) == [*old, "later"], wrote or _rows(target))
                check(f"a refused restore leaves no temp copy ({mode})", not beside(target), beside(target))

            # A -wal with no main file would be read into the new one.
            target = root / "journal.db"
            Path(f"{target}-journal").write_bytes(b"synthetic")
            res = restore_backup(backup, target)
            check("a lone -journal at the target needs --force", not res["ok"] and not target.exists(), res)
            target = root / "empty-wal.db"
            for suffix in ("-wal", "-shm"):  # A read-only look at a WAL database leaves these two.
                Path(f"{target}{suffix}").write_bytes(b"")
            res = restore_backup(backup, target)
            check("an empty -wal is no target", res["ok"] and _rows(target) == new, res)
            target = _unclean(root / "orphan.db", old)
            target.unlink()
            res = restore_backup(backup, target)
            check("a lone -wal at the target needs --force", not res["ok"] and "--force" in res["reason"]
                  and beside(target) == ["orphan.db-wal"] and not target.exists(), (res, beside(target)))
            with contextlib.redirect_stderr(io.StringIO()):
                dry = restore_db.main(["--backup", str(backup), "--target", str(target), "--dry-run"])
            check("the dry run also refuses a lone -wal", dry == 2, dry)
            res = restore_backup(backup, target, force=True)
            check("force replaces a lone -wal", res["ok"] and _rows(target) == new and not beside(target), beside(target))

            # A copy of the folder of a stopped bot: the file is in WAL mode, and its -wal is gone.
            target = root / "from-folder.db"
            res = restore_backup(root / "source.db", target)
            check("a backup in WAL mode leaves no file of the temp copy",
                  res["ok"] and _rows(target) == new and not beside(target), beside(target))

            with patch.object(restore_db, "verify_snapshot_match", return_value=(False, "synthetic")):
                res = restore_backup(root / "source.db", root / "refused.db")
            check("a copy that failed its check is in the trash folder, with no file beside the target",
                  not res["ok"] and not beside(root / "refused.db") and len(list(trash.glob("refused.db.*"))) == 1,
                  (res, beside(root / "refused.db")))

            # A backup with rows in its -wal.
            source = _unclean(root / "crashed-copy.db", ["a", "b", "c", "d", "e"])
            target = root / "from-wal.db"
            res = restore_backup(source, target)
            check("the rows in the -wal of a backup are restored",
                  res["ok"] and res["verify"]["counts"]["messages"] == 5 and _rows(target) == list("abcde"), res)
            check("the restored file is complete without other files", not beside(target), beside(target))
            check("the comparison accepts the rows of the -wal", verify_snapshot_match(source, target)[0])
            main_only = root / "main-only.db"
            # A program was killed in a transaction without WAL: the main file has rows that were never committed.
            half = root / "half-written.db"
            whole = make_sample_db(root / "whole.db", messages_count=400)
            with contextlib.closing(sqlite3.connect(whole, isolation_level=None)) as con:
                con.execute("PRAGMA journal_mode = DELETE")
                con.execute("PRAGMA cache_size = 1")
                con.execute("BEGIN")
                con.execute("UPDATE messages SET text = text || ' never committed'")
                for suffix in ("", "-journal"):
                    shutil.copyfile(f"{whole}{suffix}", f"{half}{suffix}")
            res = restore_backup(half, root / "from-half.db")
            check("a backup with an open transaction is refused", not res["ok"] and not (root / "from-half.db").exists(), res)
            shutil.copyfile(source, main_only)
            check("the comparison refuses a copy without the -wal", not verify_snapshot_match(source, main_only)[0])
            with contextlib.closing(sqlite3.connect(target)) as con:
                con.execute("UPDATE messages SET text = 'x' WHERE id = 5")
                con.commit()
            check("the comparison refuses a changed row", not verify_snapshot_match(source, target)[0])

            # A link in another folder: SQLite reads the -wal beside the real file.
            (root / "links").mkdir()
            link = root / "links" / "latest.db"
            link.symlink_to(source)
            res = restore_backup(link, root / "from-link.db")
            check("the rows in the -wal of a linked backup are restored",
                  res["ok"] and _rows(root / "from-link.db") == list("abcde"), res)
            check("the comparison follows a link to the -wal", not verify_snapshot_match(link, main_only)[0])
            target = _unclean(root / "linked-target.db", old)
            link = root / "links" / "target.db"
            link.symlink_to(target)
            real_replace, moves = os.replace, []
            with patch.object(restore_db.os, "replace", lambda src, dst: moves.append((src, dst)) or real_replace(src, dst)):
                res = restore_backup(backup, link, force=True)
            check("force through a link replaces the file that it names",
                  res["ok"] and link.is_symlink() and _rows(target) == new and not beside(target), (res, _rows(target)))
            check("the temp copy is on the disk of the real file", [Path(src).parent for src, _ in moves] == [target.parent], moves)


def test_restore_when_the_trash_folder_gets_no_file() -> None:
    """The trash folder is on another disk, or the user cannot write there. Only files of the old target need it."""
    print("\n--- Section 8: Restore And A Trash Folder Out Of Reach ---")
    import errno
    from types import SimpleNamespace
    from unittest.mock import patch

    old, new = ["old-1", "old-2"], [f"Sample message text {i}" for i in range(4)]
    for name, code in (("another disk", errno.EXDEV), ("no permission", errno.EACCES)):
        with tempfile.TemporaryDirectory(prefix="test_bk_trash_") as folder:
            root = Path(folder)
            source = make_sample_db(root / "source.db", messages_count=4)
            crashed = _unclean(root / "crashed.db", ["a", "b"])

            def restore(backup: Path, target: Path, *, force: bool = False) -> dict:
                try:
                    return restore_backup(backup, target, force=force)
                except restore_db.QuarantineError as exc:
                    return {"ok": False, "reason": f"stopped: {exc}"}

            def left(target: Path) -> list[str]:
                return sorted(p.name for p in target.parent.glob(target.name + "?*"))

            with (patch.object(restore_db.db_validation, "quarantine_root", return_value=root / "trash"),
                  patch.object(restore_db.db_validation.os, "rename", side_effect=OSError(code, "synthetic"))):
                for case, backup, rows in (("a backup in WAL mode", source, new), ("a backup with a -wal", crashed, ["a", "b"])):
                    target = root / f"{case.replace(' ', '-')}.db"
                    res = restore(backup, target)
                    check(f"{name}: {case} is restored", res["ok"] and _rows(target) == rows, res)
                    check(f"{name}: {case} leaves no file of the temp copy", not left(target), left(target))

                target = _unclean(root / "open.db", old)
                with contextlib.closing(sqlite3.connect(target)) as bot:
                    bot.execute("SELECT count(*) FROM messages").fetchall()
                    res = restore(source, target, force=True)
                    parts = [n for n in left(target) if ".part" in n]
                check(f"{name}: an open target gives its reason and no temp copy",
                      "A program has the target open" in res.get("reason", "") and not parts, (res, parts))

                target = _unclean(root / "damaged.db", old, header=b"damaged header!!")
                wal = Path(f"{target}-wal")
                wal.chmod(0o600)
                before = target.read_bytes(), wal.read_bytes()
                res = restore(source, target, force=True)
                if code == errno.EXDEV:
                    kept = [(p.read_bytes(), p.stat().st_mode & 0o777) for p in (root / "trash").glob("damaged.db-wal.*")]
                    check(f"{name}: the -wal of a damaged target is copied to the trash folder",
                          res["ok"] and _rows(target) == new and kept == [(before[1], 0o600)], (res, len(kept)))
                    check(f"{name}: force leaves no other file", not left(target), left(target))
                    folder = root / "backups"
                    folder.mkdir()
                    names = [f"bot-2019010{n}-0415.db" for n in (1, 2)]
                    for n in names:
                        (folder / n).write_bytes(b"synthetic")
                    for free, stay in ((200 * 1024 * 1024 + 8, names), (200 * 1024 * 1024 + 9, names[1:])):
                        with patch.object(restore_db.db_validation.shutil, "disk_usage", return_value=SimpleNamespace(free=free)):
                            try:
                                cause = prune_backups(folder, keep_daily=1, keep_weekly=0) and 0
                            except restore_db.QuarantineError as exc:
                                cause = getattr(exc.__cause__, "errno", None)
                        check(f"{name}: a retired backup leaves 200 MB free there, {len(stay)} stay",
                              sorted(p.name for p in folder.iterdir()) == stay and cause == (errno.ENOSPC if len(stay) == 2 else 0), cause)
                else:
                    check(f"{name}: a damaged target with a -wal stays as it was",
                          not res["ok"] and (target.read_bytes(), wal.read_bytes()) == before, res)
                    check(f"{name}: a stopped restore leaves no temp copy", left(target) == ["damaged.db-wal"], left(target))


def _installed_backup(tmp: Path, uid: int, gid: int) -> None:
    """Exercise the installed commands with synthetic files, never the host configuration."""
    import subprocess

    home = tmp / "install"
    ops, data, dest = home / "ops", home / "data", home / "backups"
    trash, output = home / "000 temp/trashbin", home / "output"
    for folder in (ops, data, data / "backups", trash, output):
        folder.mkdir(parents=True, mode=0o700)
    for script in (Path(ROOT) / "ops").glob("*.py"):
        shutil.copyfile(script, ops / script.name)
    env = dict(os.environ, TEST_TMPDIR="", BOT_TEST_TMP_ROOT="", PYTHONPATH="")

    def cli(script, *args):
        return subprocess.run([sys.executable, "-B", ops / script, *args], cwd=home, env=env,
                              capture_output=True, text=True, timeout=20, umask=0o022)

    src = make_sample_db(data / "bot.db")
    dest.symlink_to("data/backups", target_is_directory=True)
    lock = home / "run/backup.lock"

    def backup(directory=dest):
        return cli("backup_db.py", "--lock", lock, "--env-file", home / ".env", "--src", src, "--dest", directory)

    if os.geteuid() != 0:
        result = backup()
        check("job_non_root_report", result.returncode == 0 and "uid=" in result.stderr, result.stderr)
        return
    original = backup()
    check("job_root_data_report", original.returncode == 0 and "uid=0" in original.stderr, original.stderr)
    published = next(dest.glob("bot-*.db"))
    for path in (src, data, data / "backups", output):
        os.chown(path, uid, gid)
    for n in range(1, 10):
        old = dest / f"bot-2020010{n}-0415.db"
        shutil.copyfile(published, old)
        old.chmod(0o644)
        os.utime(old, (1, 1))
    old = dest / "bot-20200101-0415.db"  # Outside both the daily and Sunday windows.
    old.chmod(0o600)
    expired = trash / ("old.db.retired-" + "0" * 32)
    expired.touch()
    os.utime(expired, (1, 1))
    result = backup()
    saved = max(dest.glob("bot-*.db"))
    check("job_linked_copy_as_data_user", result.returncode == 0 and saved.stat().st_uid == uid
          and saved.stat().st_gid == gid and lock.stat().st_uid == 0 and verify_backup(saved)["ok"], result.stderr)
    retired = list(trash.glob("bot-*.retired-*"))
    check("job_retire_root_files", trash.stat().st_uid == uid and not expired.exists()
          and bool(retired) and all(p.stat().st_uid == uid and verify_snapshot_match(old, p)[0] for p in retired))
    # Test the retention clock independently of the host's choice of identity.
    ops.chmod(0o755)
    os.chown(trash, uid, gid)
    aged = data / "aged.db"
    aged.write_bytes(b"legacy copy")
    aged.chmod(0o644)
    os.utime(aged, (1, 1))
    age_probe = ("import db_validation as db,sys,time; "
                 "p=db.quarantine_file(sys.argv[1],prefix='retired'); "
                 "db.purge_trash(now=time.time()+86400); print(p.exists()); "
                 "db.purge_trash(now=time.time()+8*86400); print(p.exists())")
    age = subprocess.run([sys.executable, "-B", "-c", age_probe, aged], cwd=ops, env=env,
                         user=uid, group=gid, extra_groups=[], capture_output=True, text=True, timeout=20)
    check("job_retired_age_starts_at_move", age.returncode == 0 and age.stdout.split() == ["True", "False"], age.stderr)
    aged.write_bytes(b"keep on a short copy")
    short = "import shutil; shutil.copyfileobj=lambda src,dst: None; " + age_probe
    failed = subprocess.run([sys.executable, "-B", "-c", short, aged], cwd=ops, env=env,
                            user=uid, group=gid, extra_groups=[], capture_output=True, text=True, timeout=20)
    check("job_short_copy_keeps_original", failed.returncode != 0 and "QuarantineError" in failed.stderr
          and aged.read_bytes() == b"keep on a short copy" and not list(trash.glob("aged.db.*")))
    ops.chmod(0o700)
    check("job_unreadable_old_copy_warning", result.returncode == 0 and old.exists() and "unreadable" in result.stderr
          and not (dest / "bot-20200102-0415.db").exists(), result.stderr)
    target = output / "copy.db"
    copy = cli("restore_db.py", "--backup", saved, "--target", target, "--no-compare")
    check("job_restore_as_data_user", copy.returncode == 0 and target.stat().st_uid == uid
          and verify_snapshot_match(saved, target)[0], copy.stderr)
    check("job_verify_as_data_user", cli("backup_db.py", "--verify", old).returncode == 2)
    os.setgroups([0])
    old.chmod(0o640)
    check("job_no_host_groups", cli("backup_db.py", "--verify", old).returncode == 2)
    probe = ("import sys,time,watchdog; "
             "print(watchdog.verify_backup_freshness(sys.argv[1],time.time()).valid)")

    def fresh():
        return subprocess.run([sys.executable, "-B", "-c", probe, dest], cwd=ops, env=env,
                              check=True, capture_output=True, text=True, timeout=20).stdout.strip()

    before = fresh()
    os.chown(saved, 0, 0)
    saved.chmod(0o600)
    check("job_watchdog_as_data_user", before == "True" and fresh() == "False")
    os.chown(data / "backups", 0, 0)
    refused = backup()
    check("job_linked_root_folder_requires_action", refused.returncode == 2 and "data/backups" in refused.stderr
          and (data / "backups").stat().st_uid == 0, refused.stderr)
    dest.unlink()
    dest.mkdir(mode=0o700)
    real = backup()
    check("job_real_backup_folder_migrates", real.returncode == 0 and dest.stat().st_uid == uid
          and any(p.stat().st_uid == uid for p in dest.glob("bot-*.db")), real.stderr)
    _host_layouts(home, uid, gid, cli, backup, probe, env)


def _host_layouts(home, uid, gid, cli, backup, probe, env):
    import subprocess

    tmp, ops, data, dest = home.parent, home / "ops", home / "data", home / "backups"
    trash, output = home / "000 temp/trashbin", home / "output"
    lock, src = home / "run/backup.lock", data / "bot.db"

    def owner():
        return max(dest.glob("bot-*.db")).stat()

    check("layout_umask", owner().st_mode & 0o777 == 0o644)
    tmp.chmod(0o700)
    blocked = backup()
    check("layout_no_traversal", blocked.returncode == 0 and owner().st_uid == 0 and str(tmp) in blocked.stderr)
    tmp.chmod(0o711)
    for folder in (home, trash.parent):
        folder.chmod(0o775)
        check(f"layout_host_group_{folder.name}", backup().returncode == 0 and owner().st_uid == uid)
        os.chown(folder, 0, gid)
        shared = backup()
        check(f"layout_shared_{folder.name}", shared.returncode == 0 and owner().st_uid == 0 and str(folder) in shared.stderr)
        os.chown(folder, 0, 0)
        folder.chmod(0o755)
    trash.parent.chmod(0o700)
    check("layout_searchable_trash", backup().returncode == 0 and owner().st_uid == uid and trash.parent.stat().st_mode & 1 == 1)
    trash.parent.chmod(0o755)
    os.chown(trash, uid + 1, gid)
    check("layout_previous_user", backup().returncode == 0 and trash.stat().st_uid == uid)
    os.chown(trash, uid, gid)
    os.chown(dest, 0, 0)
    alias = tmp / "alias"
    alias.symlink_to(home)
    check("layout_deploy_link", backup(alias / "backups").returncode == 0 and dest.stat().st_uid == uid)
    os.chown(dest, uid, gid)
    disk = tmp / "disk"
    data.rename(disk)
    restored = output / "missing-data.db"
    missing = cli("restore_db.py", "--backup", max(dest.glob("bot-*.db")), "--target", restored, "--no-compare")
    check("layout_missing_data", missing.returncode == 0 and restored.exists() and "data" in missing.stderr)
    data.symlink_to(disk)
    check("layout_data_link", backup().returncode == 0 and owner().st_uid == uid)
    data.unlink()
    disk.rename(data)
    os.chown(data, uid, 0)
    check("layout_no_root_group", backup().returncode == 0 and owner().st_gid == uid)
    os.chown(data, uid, gid)
    for suffix in ("-wal", "-shm", ".part"):
        private = dest / ("bot-20200101-0415.db" + suffix)
        private.touch(mode=0o600)
        os.utime(private, (1, 1))
        for n in range(1, 10):
            (dest / f"bot-2019010{n}-0415.db").touch(mode=0o644)
        result = backup()
        check("layout_private" + suffix, result.returncode == 0 and private.exists()
              and not (dest / "bot-20190101-0415.db").exists() and "unreadable" in result.stderr)
        private.unlink(missing_ok=True)
    stdin_probe = ("import os,sys,time,watchdog; watchdog.check_sqlite_integrity=lambda path: os.path.samefile(0, os.devnull); "
                   "print(watchdog.verify_backup_freshness(sys.argv[1],time.time()).valid)")
    observed = subprocess.run([sys.executable, "-B", "-c", stdin_probe, dest], cwd=ops, env=env,
                              input="", capture_output=True, text=True, timeout=20)
    check("layout_null_stdin", observed.stdout.strip() == "True")
    external = tmp / "external"
    external.mkdir(mode=0o755)
    custom = backup(external)
    check("host_custom_destination", custom.returncode == 0 and str(external) in custom.stderr
          and "data/backups" not in custom.stderr and any(external.glob("bot-*.db")))
    missing = backup(external / "new/nami")
    check("host_missing_destination", missing.returncode == 0 and any((external / "new/nami").glob("bot-*.db")), missing.stderr)
    shut = tmp / "shut"
    (shut / "own").mkdir(parents=True)
    shut.chmod(0o700)
    os.chown(shut / "own", uid, gid)
    below = backup(shut / "own")
    check("host_destination_below_a_closed_folder", below.returncode == 0 and any((shut / "own").glob("bot-*.db")), below.stderr)
    dest.rename(home / "primary")
    dest.symlink_to(external)
    linked = backup()
    check("host_backup_link", linked.returncode == 0 and str(external) in linked.stderr and "data/backups" not in linked.stderr)
    dest.unlink()
    dest.symlink_to("data/backups")
    private = tmp / "private"
    private.mkdir(mode=0o700)
    os.chown(data / "backups", uid, gid)
    as_bot = dict(cwd=data, env=env, user=uid, group=gid, extra_groups=[], check=True, timeout=20)
    subprocess.run([sys.executable, "-c", "import os,sys; os.rename('backups','old'); os.symlink(sys.argv[1],'backups')", private], **as_bot)
    denied = backup()
    check("host_bot_link_stays_unprivileged", denied.returncode == 2 and not list(private.iterdir())
          and "uid=0" not in denied.stderr and "data/backups" not in denied.stderr)
    dest.unlink()
    (home / "primary").rename(dest)
    os.chown(dest, uid + 1, gid)
    third = backup()
    check("host_preserve_third_owner", third.returncode == 0 and dest.stat().st_uid == uid + 1 and str(dest) in third.stderr)
    os.chown(dest, uid, gid)
    data.rename(private / "disk")
    data.symlink_to(private / "disk")
    closed = backup()
    check("host_data_parent", closed.returncode == 0 and owner().st_uid == 0 and str(private) in closed.stderr)
    data.unlink()
    (private / "disk").rename(data)
    trash.parent.rename(tmp / "temp")
    trash.parent.symlink_to(tmp / "temp")
    linked = backup()
    check("host_temp_link", linked.returncode == 0 and owner().st_uid == 0 and str(trash.parent) in linked.stderr)
    trash.parent.unlink()
    (tmp / "temp").rename(trash.parent)
    for mode, group, expected in ((0o750, gid + 1, 0), (0o775, gid, 0), (0o755, gid, uid)):
        home.chmod(mode)
        os.chown(home, 0, group)
        os.chown(data, uid, gid + 1)
        before = backup().returncode, owner().st_uid
        subprocess.run([sys.executable, "-c", "import os; os.chown('.', -1, os.getgid())"], **as_bot)
        check(f"host_stable_group_{mode:o}", before == (0, expected) and backup().returncode == 0 and owner().st_uid == expected)
    os.chown(home, 0, 0)
    for n in range(1, 10):
        (dest / f"bot-2019010{n}-0415.db").touch(mode=0o644)
    for recent in dest.glob("bot-20[2-9]*.db"):
        recent.unlink()
    full = ("import backup_db,errno,shutil,sys; shutil.copyfileobj=lambda *a: "
            "(_ for _ in ()).throw(OSError(errno.ENOSPC,'full')); sys.exit(backup_db.main())")
    kept = subprocess.run([sys.executable, "-B", "-c", full, "--src", src, "--dest", dest, "--lock", lock,
                           "--env-file", home / ".env"], cwd=ops, env=env, capture_output=True, text=True, timeout=20)
    check("host_published_before_full", kept.returncode == 0 and "space" in kept.stderr
          and (dest / "bot-20190101-0415.db").exists() and verify_backup(max(dest.glob("bot-*.db")))["ok"])
    part = dest / "bot-20190101-0415.db.part"
    part.touch(mode=0o644)
    os.utime(part, (1, 1))
    kept = subprocess.run(kept.args, cwd=ops, env=env, capture_output=True, text=True, timeout=20)
    check("host_published_before_full_part", kept.returncode == 0 and "space" in kept.stderr and part.exists(), kept.stderr)
    part.unlink()
    module = ops / "backup_user.py"
    module.rename(ops / "held.py")
    partial = backup()
    check("layout_partial_backup", partial.returncode == 2 and "copy the full ops/ folder" in partial.stderr
          and "copy the full ops/ folder" in (home / "run/backup.log").read_text())
    notice = subprocess.run([sys.executable, "-B", "-c", probe.replace(".valid", ".reason"), dest],
                            cwd=ops, env=env, capture_output=True, text=True, timeout=20)
    check("layout_partial_watchdog", notice.returncode == 0 and "copy the full ops/ folder" in notice.stdout)
    (ops / "held.py").rename(module)
    trash.rename(trash.with_name("retained"))
    trash.symlink_to(home / "run", target_is_directory=True)
    refused = backup()
    check("job_trash_link_refused", refused.returncode == 2 and (home / "run").stat().st_uid == 0, refused.stderr)


def test_backup_job_file_access() -> None:
    if sys.platform != "linux":
        return
    import subprocess

    root = os.getuid() == 0
    with tempfile.TemporaryDirectory(dir="/tmp" if root else None) as tmp:
        if root:
            Path(tmp).chmod(0o711)
            try:
                subprocess.run([sys.executable, "-B", "-c", "pass"], user=65534, group=65534, extra_groups=[], check=True)
            except PermissionError:
                print("Mixed ownership unavailable: cannot drop credentials")
                return
        else:
            _installed_backup(Path(tmp), os.getuid(), os.getgid())
        if root or (os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted"):
            cmd = [sys.executable, "-B", __file__, "--mixed-owners", tmp]
            run = subprocess.run(cmd if root else ["sudo", "-n", *cmd], capture_output=True, text=True, timeout=90)
            failures = [line for line in run.stdout.splitlines() if "[FAIL]" in line]
            check("job_mixed_owners", run.returncode == 0, " ".join(failures) + run.stderr)


def main() -> None:
    test_hot_backup_atomic_writing()
    test_backup_verification_and_self_contained()
    test_sidecar_governance_and_pruning()
    test_retention_lifecycle_and_disk_headroom()
    test_database_restore_integrity()
    test_restore_never_overwrites_a_target_created_mid_restore()
    test_restore_gives_exactly_the_rows_of_the_backup()
    test_restore_when_the_trash_folder_gets_no_file()
    test_backup_job_file_access()

    print("\n==========================================")
    print(f"BACKUP DOMAIN SUITE FINISHED: PASS={PASS}, FAIL={FAIL}")
    print("==========================================")
    if FAIL > 0:
        for err in FAIL_LIST:
            print(f"  [ERROR] {err}")
        raise SystemExit(1)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--mixed-owners"]:
        with tempfile.TemporaryDirectory(dir=sys.argv[2]) as root:
            Path(root).chmod(0o711)
            _installed_backup(Path(root), int(os.getenv("SUDO_UID", "0")) or 65534, int(os.getenv("SUDO_GID", "0")) or 65534)
        raise SystemExit(int(FAIL > 0))
    main()
