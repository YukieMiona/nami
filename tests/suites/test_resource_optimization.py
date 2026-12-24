#!/usr/bin/env python3
"""Resource footprint and lightweight convergence test suite.

Covers four core dimensions:
1. SQLite PRAGMA governance (cache_size=-16000, mmap_size=33554432, temp_store=MEMORY);
2. WAL truncation and idle convergence (wal_checkpoint_truncate and checkpoint APIs);
3. Multimodal temporary files and intermediate stream deterministic lifecycle cleanup;
4. Backup retention lifecycle rules (7-day/4-week) and disk capacity orphan sidecar cleanup.
"""

from __future__ import annotations

import asyncio
import datetime
import io
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


from app.db import Store
from app.media import (
    _download_data_url,
    _webm_montage,
    describe_photo,
    sticker_image_data_url,
)
from ops.backup_db import (
    BACKUP_KEEP_DAILY,
    BACKUP_KEEP_WEEKLY,
    backup_database,
    check_disk_capacity,
)

PASS = 0
FAIL = 0


_CHECK_PASS_MARKER = "  [PASS]"
try:
    from ._fixtures import background_vacuum, check
except (ImportError, ValueError):
    from tests.suites._fixtures import background_vacuum, check


def test_sqlite_pragmas_and_wal() -> None:
    print("\n--- Section 1: SQLite PRAGMA and WAL Truncation Governance ---")
    tmp = tempfile.mkdtemp(prefix="test_res_db_")
    db_path = os.path.join(tmp, "bot.db")
    try:
        st = Store(db_path, retention=400)
        cache_sz = st._conn.execute("PRAGMA cache_size").fetchone()[0]
        mmap_sz = st._conn.execute("PRAGMA mmap_size").fetchone()[0]
        temp_store = st._conn.execute("PRAGMA temp_store").fetchone()[0]
        busy_timeout = st._conn.execute("PRAGMA busy_timeout").fetchone()[0]
        journal_mode = st._conn.execute("PRAGMA journal_mode").fetchone()[0]

        check("cache_size explicitly limited to -16000 (~16MB)", cache_sz == -16000, f"actual={cache_sz}")
        check("mmap_size explicitly limited to 33554432 (32MB)", mmap_sz == 33554432, f"actual={mmap_sz}")
        check("temp_store is MEMORY (2)", temp_store == 2, f"actual={temp_store}")
        check("busy_timeout is 5000ms", busy_timeout == 5000, f"actual={busy_timeout}")
        check("journal_mode is wal", journal_mode.lower() == "wal", f"actual={journal_mode}")

        # Write a message to generate WAL increment
        st.messages._add(chat_id=123, user_id=456, name="Alice", text="hello wal")

        # Verify explicit wal_checkpoint_truncate
        row = st.wal_checkpoint_truncate()
        check("wal_checkpoint_truncate returns 3-tuple", isinstance(row, tuple) and len(row) == 3, f"row={row}")

        # Verify checkpoint is skipped within active transaction
        with st.transaction():
            tx_row = st.wal_checkpoint_truncate()
            check("Checkpoint skipped in active transaction and returns None", tx_row is None)

        # Verify checkpoint unified wrapper
        st.checkpoint()
        check("Checkpoint executes cleanly without error", True)

        # Verify defragment in active transaction safely skips
        with st.transaction():
            in_tx_defrag = st.defragment()
            check("Defragment safely skips within transaction", in_tx_defrag.get("defragmented") is False and in_tx_defrag.get("reason") == "in_transaction")

        # Verify defragment does not trigger when freelist ratio is low
        low_defrag = st.defragment(threshold=0.5, min_free_pages=1000)
        check("Defragment returns False when freelist ratio is below threshold", low_defrag.get("defragmented") is False)

        # Insert then delete messages to generate freelist pages
        for i in range(200):
            st.messages._add(chat_id=123, user_id=456, name="Alice", text=f"large message payload {i}" * 50)
        st._conn.execute("DELETE FROM messages WHERE chat_id = 123")
        st._commit()

        report_after_del = st.fragmentation_report()
        check("Freelist pages generated after deletion", report_after_del["freelist_pages"] > 0)

        # Verify fresh database initializes with auto_vacuum=2 (INCREMENTAL)
        auto_vac_init = int(st._conn.execute("PRAGMA auto_vacuum").fetchone()[0])
        check("fresh database initializes in INCREMENTAL mode", auto_vac_init == 2, f"actual={auto_vac_init}")

        # Execute steady-state incremental defragmentation with micro-batched executescript
        defrag_res = st.defragment(threshold=0.01, min_free_pages=1)
        check("defragment succeeds incrementally when threshold exceeded", defrag_res.get("defragmented") is True)
        check("vacuum mode hits incremental", defrag_res.get("vacuum_mode") == "incremental")
        check("Freelist pages decreased after defragmentation", defrag_res.get("freelist_pages_after") < defrag_res.get("freelist_pages_before"))
        check("Reclaimed free bytes > 0", defrag_res.get("free_bytes_reclaimed") > 0)
        check("incremental defragmentation reaches target", defrag_res.get("target_reached") is True)

        # Verify legacy database (auto_vacuum != 2) safely skips online full VACUUM
        legacy_db = os.path.join(tmp, "legacy.db")
        con_leg = sqlite3.connect(legacy_db)
        con_leg.execute("PRAGMA auto_vacuum = 0")
        con_leg.execute("CREATE TABLE dummy (id INTEGER PRIMARY KEY)")
        con_leg.commit()
        con_leg.close()

        st_legacy = Store(legacy_db)
        legacy_auto_vac = int(st_legacy._conn.execute("PRAGMA auto_vacuum").fetchone()[0])
        check("legacy db retains auto_vacuum=0", legacy_auto_vac == 0)

        for _ in range(100):
            st_legacy.messages._add(chat_id=99, user_id=1, name="u", text="legacy seed payload " * 40)
        st_legacy._conn.execute("DELETE FROM messages WHERE chat_id = 99")
        st_legacy._commit()

        legacy_report = st_legacy.fragmentation_report()
        check("legacy db has freelist pages", legacy_report["freelist_pages"] > 0)

        legacy_defrag_res = st_legacy.defragment(threshold=0.01, min_free_pages=1)
        check(
            "defragment safely skips VACUUM when auto_vacuum != 2",
            legacy_defrag_res.get("defragmented") is False,
        )
        check(
            "skip reason identifies as auto_vacuum_not_incremental",
            legacy_defrag_res.get("reason") == "auto_vacuum_not_incremental",
        )
        check("skip response contains ratio field", "ratio" in legacy_defrag_res)
        check("skip response contains freelist_pages field", "freelist_pages" in legacy_defrag_res)
        check("skip response contains total_pages field", "total_pages" in legacy_defrag_res)

        from datetime import datetime
        dt_sunday_check = datetime(2026, 10, 18, 3, 30)
        y_c, w_c, _ = dt_sunday_check.isocalendar()
        week_key_c = f"{y_c}-W{w_c:02d}"
        skip_plan_res = st_legacy.maybe_weekly_defrag(dt_sunday_check, threshold=0.01, min_free_pages=1)
        check("maybe_weekly_defrag returns non-incremental result", skip_plan_res is not None and skip_plan_res.get("reason") == "auto_vacuum_not_incremental")
        plan_rec = st_legacy.plans.get("maintenance", f"defrag_{week_key_c}")
        check("maintenance plan is recorded with status=skipped", plan_rec is not None and plan_rec.get("status") == "skipped")
        repeat_skip_res = st_legacy.maybe_weekly_defrag(dt_sunday_check, threshold=0.01, min_free_pages=1)
        check("repeat call returns None due to skipped status", repeat_skip_res is None)
        st_legacy.close()

        # Verify offline maintenance method successfully upgrades legacy db
        migrated = Store.offline_enable_incremental(legacy_db)
        check("offline method upgrades legacy db to INCREMENTAL", migrated is True)
        st_migrated = Store(legacy_db)
        check(
            "db reaches auto_vacuum=2 after offline upgrade",
            int(st_migrated._conn.execute("PRAGMA auto_vacuum").fetchone()[0]) == 2,
        )
        st_migrated.close()

        # Verify maybe_weekly_defrag window checks and idempotency
        from datetime import datetime
        dt_monday = datetime(2026, 10, 12, 3, 30)  # Monday 03:30
        dt_sunday_noon = datetime(2026, 10, 18, 12, 0)  # Sunday 12:00
        dt_sunday_window = datetime(2026, 10, 18, 3, 30)  # 周日 03:30 (维护窗口)

        check("非周日窗口 maybe_weekly_defrag 返回 None", st.maybe_weekly_defrag(dt_monday) is None)
        check("周日非低峰小时 maybe_weekly_defrag 返回 None", st.maybe_weekly_defrag(dt_sunday_noon) is None)

        # 验证事务内执行失败时不固化 done，允许后续重试
        with st.transaction():
            tx_blocked_res = st.maybe_weekly_defrag(dt_sunday_window, threshold=0.0, min_free_pages=0)
            check("事务内 maybe_weekly_defrag 返回未整理且不固化", tx_blocked_res is not None and tx_blocked_res.get("reason") == "in_transaction")
        y, w, _ = dt_sunday_window.isocalendar()
        check("事务冲突后 plan 未被过早标记为 done", st.plans.get("maintenance", f"defrag_{y}-W{w:02d}") is None)

        # 验证分批整理未达标时 (target_reached=False) 不过早固化 done
        mock_incomplete_res = {
            "defragmented": True,
            "target_reached": False,
            "freelist_pages_after": 500,
            "ratio_after": 0.4
        }
        with patch.object(st, "defragment", return_value=mock_incomplete_res):
            partial_run = st.maybe_weekly_defrag(dt_sunday_window, threshold=0.2, min_free_pages=100)
            check("分批整理未达标时返回整理结果", partial_run == mock_incomplete_res)
            check("分批整理未达标时不固化 done 允许下个心跳重试", st.plans.get("maintenance", f"defrag_{y}-W{w:02d}") is None)

        sunday_res = st.maybe_weekly_defrag(dt_sunday_window, threshold=0.0, min_free_pages=0)
        check("周日维护窗口内 maybe_weekly_defrag 触发整理", sunday_res is not None and "defragmented" in sunday_res)

        # 同一周内再次触发跳过（幂等性）
        sunday_repeat = st.maybe_weekly_defrag(dt_sunday_window, threshold=0.0, min_free_pages=0)
        check("同一周窗口重复触发 maybe_weekly_defrag 幂等跳过", sunday_repeat is None)

        st.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_media_stream_and_temp_lifecycle() -> None:
    print("\n--- §2 多模态临时文件与中间流闭环 ---")

    class TrackingBytesIO(io.BytesIO):
        def __init__(self, initial_bytes: bytes = b""):
            super().__init__(initial_bytes)
            self.was_closed = False

        def close(self) -> None:
            self.was_closed = True
            super().close()

    # 1. 验证 _download_data_url 中间流关闭
    track_buf1 = TrackingBytesIO(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00")
    bot_mock1 = AsyncMock()
    bot_mock1.download.return_value = track_buf1

    async def run_durl():
        return await _download_data_url(bot_mock1, "file_123")

    url1 = asyncio.run(run_durl())
    check("_download_data_url 返回非空 URL", bool(url1))
    check("_download_data_url 下载流在 finally 中被确定性关闭", track_buf1.was_closed)

    # 2. 验证 describe_photo 中间流关闭
    track_buf2 = TrackingBytesIO(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00")
    bot_mock2 = AsyncMock()
    bot_mock2.download.return_value = track_buf2
    msg_mock = MagicMock()
    photo_elem = MagicMock()
    photo_elem.file_id = "p_123"
    photo_elem.file_size = 100
    msg_mock.photo = [photo_elem]
    msg_mock.document = None
    llm_mock = AsyncMock()
    llm_mock.describe_image.return_value = "测试图片"

    async def run_describe():
        return await describe_photo(bot_mock2, llm_mock, msg_mock)

    caption, _ = asyncio.run(run_describe())
    check("describe_photo 成功提取描述", caption == "测试图片")
    check("describe_photo 下载流在 finally 中被确定性关闭", track_buf2.was_closed)

    # 3. 验证 sticker_image_data_url 中间流关闭
    track_buf3 = TrackingBytesIO(b"RIFF\x00\x00\x00\x00WEBPVP8 ")
    bot_mock3 = AsyncMock()
    bot_mock3.download.return_value = track_buf3
    sticker_mock = MagicMock()
    sticker_mock.file_id = "s_123"
    sticker_mock.file_size = 50

    async def run_sticker():
        return await sticker_image_data_url(bot_mock3, sticker_mock)

    _, st_kind = asyncio.run(run_sticker())
    check("sticker_image_data_url 成功解析静态 sticker", st_kind == "STATIC")
    check("sticker_image_data_url 下载流在 finally 中被确定性关闭", track_buf3.was_closed)

    # 4. 验证 _webm_montage 异常时临时文件夹与帧文件物理清理
    temp_dir = tempfile.gettempdir()
    pre_existing = {d for d in os.listdir(temp_dir) if d.startswith("sticker-")}

    with patch("subprocess.run", side_effect=RuntimeError("simulated ffmpeg crash")), patch("os.path.exists", return_value=True):
            res = _webm_montage(b"dummy webm data", suffix=".webm")
            check("_webm_montage 遭遇异常时优雅返回 None", res is None)

    # 检查当前是否新产生遗留的 sticker- 临时目录
    post_existing = {d for d in os.listdir(temp_dir) if d.startswith("sticker-")}
    new_lingering = post_existing - pre_existing
    check("_webm_montage 执行后无新遗留 sticker- 临时目录", len(new_lingering) == 0, f"new_lingering={new_lingering}")


def test_backup_retention_and_preflight_gates() -> None:
    print("\n--- §3 备份保留生命周期与前置核验 ---")

    check("固化每日备份保留上限为 7 份", BACKUP_KEEP_DAILY == 7, f"actual={BACKUP_KEEP_DAILY}")
    check("固化周备份保留上限为 4 份", BACKUP_KEEP_WEEKLY == 4, f"actual={BACKUP_KEEP_WEEKLY}")

    tmp = tempfile.mkdtemp(prefix="test_res_backup_")
    src_db = Path(tmp) / "source.db"
    dest_dir = Path(tmp) / "backups"
    dest_dir.mkdir(parents=True, exist_ok=True)

    try:
        # 创建有效源库
        con = sqlite3.connect(str(src_db))
        con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, text TEXT);")
        con.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, text TEXT);")
        con.execute("INSERT INTO messages (text) VALUES ('hello');")
        con.commit()
        con.close()

        # 1. 验证 check_disk_capacity 逻辑
        check("正常可用容量下 check_disk_capacity 通过", check_disk_capacity(dest_dir, required_bytes=1024))
        check("负数容量参数下防御性截断放行", check_disk_capacity(dest_dir, required_bytes=-100, min_headroom_bytes=-50))
        check(
            "超大容量要求下 check_disk_capacity 拦截阻断",
            not check_disk_capacity(dest_dir, required_bytes=1024, min_headroom_bytes=10**16),
        )

        # 2. 验证前置孤儿边车清理
        orphan_wal = dest_dir / "bot-20261001-1200.db-wal"
        orphan_shm = dest_dir / "bot-20261001-1200.db-shm"
        orphan_wal.write_bytes(b"orphan wal")
        orphan_shm.write_bytes(b"orphan shm")
        check("前置孤儿边车已创建", orphan_wal.is_file() and orphan_shm.is_file())

        # 执行 backup_database，前置核验应自动清理 orphan sidecars
        target = backup_database(src_db, dest_dir)
        check("backup_database 在容量充裕时成功生成备份", target is not None and target.is_file())
        check("生成备份前孤儿边车被确定性清理", not orphan_wal.exists() and not orphan_shm.exists())

        # 3. 验证容量不足时生命周期规则阻断且不产生破坏
        target_fail = backup_database(src_db, dest_dir, min_headroom_bytes=10**16)
        check("容量不足时 backup_database 阻断返回 None", target_fail is None)

    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_defragment_concurrent_lock_isolation() -> None:
    """Verify foreground read/write isolation while background defragmentation holds a write lock."""
    print("\n--- Section 4: Concurrency Lock Isolation & Micro-batching ---")
    tmp = tempfile.mkdtemp(prefix="test_res_defrag_iso_")
    db_path = os.path.join(tmp, "bot.db")
    try:
        st = Store(db_path, retention=400)
        # Fresh database starts in auto_vacuum=2 (INCREMENTAL)
        # Generate large freelist pages (> 200) by writing 500 large messages
        for i in range(500):
            st.messages._add(chat_id=1, user_id=10, name="User", text="seed content payload " * 150)
        st._conn.execute("DELETE FROM messages WHERE chat_id = 1")
        st._commit()

        initial_freelist = st.fragmentation_report()["freelist_pages"]
        check("Initial free pages generated for concurrent testing (> 200)", initial_freelist > 200)

        with background_vacuum(st, db_path, 0.05) as (job, concurrent):
            t_start = time.perf_counter()
            st.messages._add(chat_id=2, user_id=20, name="Alice", text="concurrent foreground write")
            st.fragmentation_report()
            st.profiles.active(chat_id=2, limit=5)
            fg_duration = time.perf_counter() - t_start

        result = job.result()
        check(
            "Concurrent defragment rejected with maintenance_in_progress",
            concurrent.get("reason") == "maintenance_in_progress",
        )
        check(
            "Foreground reads/writes proceed with low latency during background lock (< 200ms)",
            fg_duration < 0.20,
            f"actual={fg_duration:.4f}s",
        )
        check(
            "Background maintenance connection successfully completed",
            bool(result.get("defragmented")),
        )

        # Verify micro-batching capped reclaim to at most 200 pages
        reclaimed = result["freelist_pages_before"] - result["freelist_pages_after"]
        check("Micro-batching caps page reclamation to at most 200 pages", 0 < reclaimed <= 200, f"reclaimed={reclaimed}")

        recent = st.messages.recent(chat_id=2, limit=5)
        check(
            "Foreground concurrent message persisted properly",
            len(recent) == 1 and recent[0]["text"] == "concurrent foreground write",
        )

        st.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def test_maintenance_loop_decoupled_from_heartbeat() -> None:
    """核验维护循环作为独立后台协程运行，与心跳循环生命周期彻底解耦。"""
    from app.main import _maintenance_loop

    stop = asyncio.Event()
    mock_store = MagicMock()
    mock_store.maybe_weekly_defrag.return_value = {"defragmented": True}

    async def _run() -> None:
        task = asyncio.create_task(_maintenance_loop(mock_store, stop))
        await asyncio.sleep(0.02)
        stop.set()
        await task

    asyncio.run(_run())
    check("独立维护循环成功调用 maybe_weekly_defrag", mock_store.maybe_weekly_defrag.called)


def test_maintenance_loop_ages_the_debug_log() -> None:
    """The maintenance loop rotates and deletes an old debug.log, also with no topic on and no new line."""
    from app import trace
    from app.main import _maintenance_loop

    folder = tempfile.mkdtemp()
    try:
        path = Path(folder) / trace.FILE_NAME
        path.write_text("11-01 00:00:00 [reply] an old line\n", encoding="utf-8")
        old = time.time() - 10 * 86400
        os.utime(path, (old, old))
        stop = asyncio.Event()

        async def _run() -> None:
            task = asyncio.create_task(_maintenance_loop(MagicMock(), stop, folder))
            await asyncio.sleep(0.05)
            stop.set()
            await task

        asyncio.run(_run())
        left = sorted(p.name for p in Path(folder).iterdir())
        check("s861_the_maintenance_loop_deletes_an_old_debug_log", left == [], left)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def main() -> None:
    test_sqlite_pragmas_and_wal()
    test_media_stream_and_temp_lifecycle()
    test_backup_retention_and_preflight_gates()
    test_defragment_concurrent_lock_isolation()
    test_maintenance_loop_decoupled_from_heartbeat()
    test_maintenance_loop_ages_the_debug_log()

    print("\n==========================================")
    print(f"RESOURCE_OPTIMIZATION SUITE FINISHED: PASS={PASS}, FAIL={FAIL}")
    print("==========================================")
    if FAIL > 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
