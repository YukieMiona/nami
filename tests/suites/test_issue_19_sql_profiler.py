#!/usr/bin/env python3
"""Issue 19: SQL and event-loop performance profiling unit test suite.

Coverage:
1. SQLProfiler activation/deactivation, duration distributions, and quantile calculations;
2. Slow query logging, EXPLAIN query plan extraction, and parameter masking privacy defenses;
3. Cursor consumption timing and slow query triggers;
4. Store nested transaction handling, rollback, and profiler telemetry synergy;
5. EventLoopLagSampler event-loop latency sampling and quantile distributions;
6. ops/profile_sql.py benchmark script execution and comparative analysis.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    with contextlib.suppress(Exception):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(CURRENT_DIR, "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from app.db import EventLoopLagSampler, SQLProfiler, Store  # noqa: E402
from app.db.profiler import ProfiledConnection

PASS = 0
FAIL = 0


try:
    from ._fixtures import check
except (ImportError, ValueError):
    from tests.suites._fixtures import check


def test_profiler_toggle_and_metrics() -> None:
    print("--- 1. SQLProfiler activation and metrics computation ---")
    raw_conn = sqlite3.connect(":memory:")
    profiler = SQLProfiler()

    check("1.1 Default state is disabled", profiler.is_enabled() is False)
    profiler.record_query(raw_conn, "SELECT 1", (), 10.0)
    check("1.2 Record count is zero when disabled", len(profiler.get_stats()) == 0)

    profiler.enable(slow_threshold_ms=5.0, max_slow_logs=50)
    check("1.3 Active state after enablement", profiler.is_enabled() is True)

    for i in range(1, 11):
        profiler.record_query(raw_conn, "SELECT * FROM test WHERE id = ?", (i,), float(i))

    stats = profiler.get_stats()
    check("1.4 Normalized template recorded successfully", "SELECT * FROM test WHERE id = ?" in stats)
    template_stat = stats.get("SELECT * FROM test WHERE id = ?", {})
    check("1.5 Call count matches iterations", template_stat.get("count") == 10, str(template_stat.get("count")))
    check("1.6 Minimum duration is correct", template_stat.get("min_time_ms") == 1.0, str(template_stat.get("min_time_ms")))
    check("1.7 Maximum duration is correct", template_stat.get("max_time_ms") == 10.0, str(template_stat.get("max_time_ms")))
    check("1.8 Average duration computation is correct", template_stat.get("avg_time_ms") == 5.5, str(template_stat.get("avg_time_ms")))
    check("1.9 P50 median matches expectation", template_stat.get("p50_ms") == 6.0, str(template_stat.get("p50_ms")))
    check("1.10 P90 quantile matches expectation", template_stat.get("p90_ms") == 10.0, str(template_stat.get("p90_ms")))

    profiler.clear()
    check("1.11 Clear successfully resets statistics", len(profiler.get_stats()) == 0)

    # A query that started before the clear and is read after it does not count in the new window.
    conn = ProfiledConnection(raw_conn, profiler)
    old = conn.execute("SELECT 1 AS old_window")
    profiler.clear()
    old.fetchall()
    conn.execute("SELECT 2 AS new_window").fetchall()
    stats = profiler.get_stats()
    check("1.12 An open query of the old window is not in the new one", len(stats) == 1 and "new_window" in next(iter(stats)), str(list(stats)))


def test_benchmark_loop_switch() -> None:
    print("\n--- 1b. ops/profile_sql.py measures the event loop, and --no-measure-loop turns that off ---")
    from unittest.mock import patch

    from ops import profile_sql

    got = []
    for args in ([], ["--measure-loop"], ["--no-measure-loop"]):
        with (
            patch.object(sys, "argv", ["profile_sql.py", *args]),
            patch.object(profile_sql, "run_benchmark", side_effect=lambda **k: got.append(k["measure_loop"]) or {}),
            patch.object(profile_sql, "print_report"),
        ):
            try:
                profile_sql.main()
            except SystemExit as exc:
                got.append(exc.code)
    check("1.13 The switch turns the loop measurement on and off", got == [True, True, False], str(got))


def test_slow_query_and_privacy_sanitization() -> None:
    print("\n--- 2. 慢查询追踪与参数脱敏隐私保护 ---")
    raw_conn = sqlite3.connect(":memory:")
    raw_conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, secret_msg TEXT)")
    raw_conn.execute("INSERT INTO users VALUES (1, '敏感用户私密对话内容测试')")

    profiler = SQLProfiler()
    profiler.enable(slow_threshold_ms=0.0)

    # 触发慢查询记录
    sql = "SELECT secret_msg FROM users WHERE id = ?"
    profiler.record_query(raw_conn, sql, (1,), 12.5)

    slow_logs = profiler.get_slow_queries()
    check("2.1 成功捕获慢查询记录", len(slow_logs) == 1, f"len={len(slow_logs)}")
    entry = slow_logs[0]
    check("2.2 慢查询耗时记录正确", entry.get("duration_ms") == 12.5)
    check("2.3 慢查询包含执行计划", len(entry.get("query_plan", [])) > 0, str(entry.get("query_plan")))

    # 验证长文本与敏感信息脱敏
    sensitive_text = "这是一段非常长且包含群友个人隐私信息的秘密聊天记录长文本"
    profiler.record_query(raw_conn, "INSERT INTO logs VALUES (?)", (sensitive_text,), 8.0)
    second_log = profiler.get_slow_queries()[1]
    params_summary = second_log.get("params_summary", "")
    check("2.4 敏感长文本参数执行脱敏抽象", "str(len=" in params_summary, params_summary)
    check("2.5 原始敏感文本未在日志摘要中暴露", sensitive_text not in params_summary)

    # 验证短字符串无条件脱敏保护
    short_user = "Alice"
    short_secret = "secret"
    profiler.record_query(
        raw_conn,
        "SELECT id FROM users WHERE name = ? AND token = ?",
        (short_user, short_secret),
        10.0,
    )
    third_log = profiler.get_slow_queries()[2]
    third_params = third_log.get("params_summary", "")
    check("2.6 短用户名无条件脱敏为 str(len=5)", f"str(len={len(short_user)})" in third_params, third_params)
    check("2.7 短密钥无条件脱敏为 str(len=6)", f"str(len={len(short_secret)})" in third_params, third_params)
    check("2.8 原始短敏感词未在慢查询日志中明文暴露", short_user not in third_params and short_secret not in third_params)

    dict_params = {"user": "Bob", "code": "pwd123", "count": 42}
    profiler.record_query(raw_conn, "SELECT 1 WHERE 1=1", dict_params, 5.0)
    fourth_log = profiler.get_slow_queries()[3]
    fourth_params = fourth_log.get("params_summary", "")
    check("2.9 字典短字符串参数脱敏为 str(len=3)", "str(len=3)" in fourth_params, fourth_params)
    check("2.10 字典非字符串参数原样保留", "'count': 42" in fourth_params, fourth_params)


def test_cursor_consumption_profiling() -> None:
    print("\n--- 3. 游标获取消费耗时真实计入与慢查询触发 ---")
    raw_conn = sqlite3.connect(":memory:")
    raw_conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, title TEXT)")
    raw_conn.executemany("INSERT INTO items VALUES (?, ?)", [(i, f"title_{i}") for i in range(1, 31)])

    def slow_row_factory(cursor: sqlite3.Cursor, row: tuple[Any, ...]) -> tuple[Any, ...]:
        time.sleep(0.0012)
        return row

    raw_conn.row_factory = slow_row_factory

    profiler = SQLProfiler()
    profiler.enable(slow_threshold_ms=20.0)
    pconn = ProfiledConnection(raw_conn, profiler)

    # 3.1 游标 fetchall 消费耗时累加计入总耗时并触发慢查询
    sql = "SELECT * FROM items ORDER BY id"
    cur = pconn.execute(sql)
    rows = cur.fetchall()
    check("3.1 游标 fetchall 成功获取完整数据", len(rows) == 30)

    stats = profiler.get_stats()
    check("3.2 查询模板进入统计", sql in stats)
    template_stat = stats.get(sql, {})
    total_time = template_stat.get("total_time_ms", 0.0)
    check("3.3 游标 fetchall 耗时计入查询总耗时 (>= 25ms)", total_time >= 25.0, f"actual={total_time}")

    slow_logs = profiler.get_slow_queries()
    check("3.4 消费耗时触发慢查询日志记录", len(slow_logs) == 1, f"len={len(slow_logs)}")
    if slow_logs:
        check("3.5 慢查询记录耗时包含消费时间", slow_logs[0].get("duration_ms", 0.0) >= 25.0)

    # 3.2 迭代器遍历消费耗时计入画像
    profiler.clear()
    sql_iter = "SELECT id FROM items WHERE id <= 25"
    cur_iter = pconn.execute(sql_iter)
    iter_rows = [r for r in cur_iter]
    check("3.6 迭代器完整遍历记录", len(iter_rows) == 25)
    stats_iter = profiler.get_stats()
    total_time_iter = stats_iter.get(sql_iter, {}).get("total_time_ms", 0.0)
    check("3.7 迭代器遍历耗时计入总耗时 (>= 20ms)", total_time_iter >= 20.0, f"actual={total_time_iter}")
    check("3.8 迭代器消费触发慢查询记录", len(profiler.get_slow_queries()) == 1)

    # 3.3 部分获取与游标关闭时触发累计结算
    profiler.clear()
    sql_close = "SELECT id FROM items WHERE id <= 20"
    cur_close = pconn.execute(sql_close)
    partial_rows = [cur_close.fetchone() for _ in range(18)]
    check("3.9 fetchone 获取部分记录", len(partial_rows) == 18)
    cur_close.close()
    stats_close = profiler.get_stats()
    total_time_close = stats_close.get(sql_close, {}).get("total_time_ms", 0.0)
    check("3.10 游标关闭时成功结算累计耗时 (>= 15ms)", total_time_close >= 15.0, f"actual={total_time_close}")


def test_store_integration_and_transaction_invariants() -> None:
    print("\n--- 4. Store 集成与事务机制保持 ---")
    store = Store(":memory:")
    check("4.1 Store 连接满足 sqlite3.Connection 类型要求", isinstance(store._conn, sqlite3.Connection))
    check("4.2 默认未开启画像", store.profiler.is_enabled() is False)

    store.enable_profiling(slow_threshold_ms=0.0)
    check("4.3 成功通过 Store 激活画像", store.profiler.is_enabled() is True)

    chat_id = -100999001
    # 验证事务机制与画像共存
    with store.transaction():
        mid = store.messages._add(chat_id, 999001, "Mai", "事务写入验证")
        store.memories.add(chat_id, "事务记忆验证", weight=5)

    check("4.4 事务提交后消息落盘成功", mid > 0)
    check("4.5 事务提交后记忆落盘成功", len(store.memories.texts(chat_id)) == 1)

    # 验证回滚机制
    try:
        with store.transaction():
            store.messages._add(chat_id, 999001, "Mai", "回滚消息")
            raise RuntimeError("故意中断以验证回滚")
    except RuntimeError:
        pass

    mems = store.memories.texts(chat_id)
    check("4.6 事务异常回滚保持原子性", len(mems) == 1)

    stats = store.get_profiling_stats()
    check("4.7 事务内执行正常采集画像统计", len(stats) >= 2, f"count={len(stats)}")

    store.clear_profiling_stats()
    check("4.8 清空 Store 画像统计成功", len(store.get_profiling_stats()) == 0)


def test_event_loop_lag_sampler() -> None:
    print("\n--- 5. EventLoopLagSampler 事件循环延迟采样 ---")
    sampler = EventLoopLagSampler(interval_ms=10.0, lag_warning_threshold_ms=25.0)

    async def _run_async_test():
        async with sampler:
            check("5.1 采样器在上下文管理器内处于运行状态", sampler.is_running() is True)
            await asyncio.sleep(0.03)
            # 模拟同步耗时操作以产生延迟
            time.sleep(0.06)
            await asyncio.sleep(0.03)
        check("5.2 上下文退出后采样器停止", sampler.is_running() is False)

    asyncio.run(_run_async_test())
    stats = sampler.get_stats()
    check("5.3 采集到有效样本数量", stats.get("sample_count", 0) >= 3, str(stats))
    check("5.4 成功统计平均延迟指标", stats.get("avg_lag_ms", 0.0) > 0.0)
    check("5.5 成功感知并记录超阈值跳变", stats.get("slow_ticks", 0) >= 1, str(stats.get("slow_ticks")))


def test_profile_sql_script_execution() -> None:
    print("\n--- 6. ops/profile_sql.py 脚本执行与前后对比 ---")
    script_path = os.path.join(CURRENT_DIR, "profile_sql.py")
    if not os.path.exists(script_path):
        script_path = os.path.join(PROJECT_ROOT, "ops", "profile_sql.py")

    sub_env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    with tempfile.TemporaryDirectory(prefix="test_bench_") as tmpdir:
        out_json1 = os.path.join(tmpdir, "bench1.json")
        proc1 = subprocess.run(
            [sys.executable, script_path, "--iterations", "5", "--output", out_json1],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=sub_env,
            cwd=PROJECT_ROOT,
        )
        check("6.1 profile_sql.py 独立运行成功", proc1.returncode == 0, proc1.stderr)
        check("6.2 成功生成基准导出 JSON 文件", os.path.exists(out_json1))

        if os.path.exists(out_json1):
            with open(out_json1, encoding="utf-8") as f:
                data1 = json.load(f)
            check("6.3 导出的 JSON 包含高频路径指标", "paths" in data1 and "recent_messages" in data1["paths"])
            check("6.4 导出的 JSON 包含事件循环延迟统计", "event_loop_lag" in data1)

        # 验证对比功能
        proc2 = subprocess.run(
            [sys.executable, script_path, "--iterations", "5", "--compare", out_json1],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=sub_env,
            cwd=PROJECT_ROOT,
        )
        check("6.5 compare 对比模式运行成功", proc2.returncode == 0, proc2.stderr)
        stdout_txt = proc2.stdout or ""
        check("6.6 终端输出包含对比变化率", "%" in stdout_txt, stdout_txt[:200])


def main() -> int:
    test_profiler_toggle_and_metrics()
    test_benchmark_loop_switch()
    test_slow_query_and_privacy_sanitization()
    test_cursor_consumption_profiling()
    test_store_integration_and_transaction_invariants()
    test_event_loop_lag_sampler()
    test_profile_sql_script_execution()

    print("\n" + "=" * 50)
    print(f"ISSUE_19_TESTS FINISHED: PASS={PASS}, FAIL={FAIL}")
    print("=" * 50)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
