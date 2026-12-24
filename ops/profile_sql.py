#!/usr/bin/env python3
"""High-frequency SQL query latency benchmarking and comparative profiling tool.

Measures latency distributions (P50/P90/P99), query template frequency,
EXPLAIN QUERY PLAN execution plans, slow query logs, and event-loop lag.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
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

# Ensure current project app module is importable
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(CURRENT_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from app.db import EventLoopLagSampler, Store


def setup_benchmark_data(store: Store, chat_id: int = -100999001) -> None:
    """Seed synthetic benchmark data for stable performance profiling."""
    members = [
        (999001, "Mai"),
        (999002, "Bocchi"),
        (999003, "Kita"),
    ]
    with store.transaction():
        for i in range(1, 151):
            uid, name = members[i % len(members)]
            reply_id = max(0, i - 1) if i % 3 == 0 else 0
            store.messages._add(  # noqa: SLF001 - a synthetic row for the measurement
                chat_id=chat_id,
                user_id=uid,
                name=name,
                text=f"合成对话测试数据片段编号 {i} 包含关键词交流与日常讨论",
                reply_to_id=reply_id,
                message_id=i,
            )
        for j in range(1, 51):
            store.memories.add(
                chat_id=chat_id,
                content=f"群聊主题测试技术记忆 {j} 号包含架构规范与运行优化记录",
                weight=j % 10,
            )


def measure_path(func: Any, iterations: int) -> dict[str, float]:
    """Measure latency distribution metrics for a single query path."""
    durations: list[float] = []
    for _ in range(iterations):
        t0 = time.perf_counter()
        func()
        durations.append((time.perf_counter() - t0) * 1000.0)
    durations.sort()
    n = len(durations)
    return {
        "count": n,
        "avg_ms": round(sum(durations) / n, 3),
        "min_ms": round(durations[0], 3),
        "max_ms": round(durations[-1], 3),
        "p50_ms": round(durations[int(n * 0.50)], 3),
        "p90_ms": round(durations[min(n - 1, int(n * 0.90))], 3),
        "p99_ms": round(durations[min(n - 1, int(n * 0.99))], 3),
    }


async def run_async_event_loop_benchmark(
    store: Store, chat_id: int, iterations: int
) -> dict[str, Any]:
    """Sample event-loop scheduling latency under mixed workload."""
    sampler = EventLoopLagSampler(interval_ms=10.0, lag_warning_threshold_ms=30.0)
    async with sampler:
        for _ in range(iterations):
            await asyncio.sleep(0.005)
            store.messages.recent(chat_id, limit=10)
    return sampler.get_stats()


def run_benchmark(
    db_path: str,
    iterations: int = 30,
    threshold_ms: float = 5.0,
    measure_loop: bool = True,
) -> dict[str, Any]:
    """Run complete performance benchmark across high-frequency query paths."""
    store = Store(db_path, retention=200)
    chat_id = -100999001
    setup_benchmark_data(store, chat_id=chat_id)

    # Enable SQL query profiler
    store.enable_profiling(slow_threshold_ms=threshold_ms)

    # Profile high-frequency query paths
    paths: dict[str, Any] = {}
    paths["recent_messages"] = measure_path(
        lambda: store.messages.recent(chat_id, limit=30), iterations
    )
    paths["active_messages_window"] = measure_path(
        lambda: store.profiles.active_messages_window(chat_id, limit=30), iterations
    )
    paths["recall"] = measure_path(
        lambda: store.memories.recall(chat_id, "技术规范", limit=5), iterations
    )
    now_ts = int(time.time())
    paths["recall_dated"] = measure_path(
        lambda: store.memories.recall_dated(chat_id, "规范", limit=5, expand_with=""), iterations
    )
    paths["profile"] = measure_path(
        lambda: store.profiles.get(chat_id, 999001), iterations
    )
    paths["chat_totals"] = measure_path(
        lambda: store.chat_totals(chat_id, since=now_ts - 86400), iterations
    )
    paths["add_message"] = measure_path(
        lambda: store.messages._add(chat_id, 999001, "Mai", "基准单条写入"), iterations  # noqa: SLF001 - the raw insert is a measured path
    )

    # Sample event-loop scheduling lag
    loop_stats: dict[str, Any] = {}
    if measure_loop:
        loop_stats = asyncio.run(
            run_async_event_loop_benchmark(store, chat_id, iterations)
        )

    # Extract profiler metrics
    sql_stats = store.get_profiling_stats()
    slow_queries = store.get_slow_queries()
    store.disable_profiling()
    store.close()

    return {
        "timestamp": time.time(),
        "iterations": iterations,
        "paths": paths,
        "sql_templates": sql_stats,
        "slow_queries": slow_queries,
        "event_loop_lag": loop_stats,
    }


def print_report(data: dict[str, Any], baseline: dict[str, Any] | None = None) -> None:
    """Print formatted performance profiling benchmark report."""
    print("=" * 80)
    print("SQL Query & Event Loop Performance Profiling Report")
    print("=" * 80)
    print(f"Iterations: {data.get('iterations')} | Timestamp: {time.ctime(data.get('timestamp', time.time()))}")
    print("-" * 80)
    print(f"{'Query Path':<28} | {'Count':<6} | {'Avg (ms)':<9} | {'P50 (ms)':<9} | {'P90 (ms)':<9} | {'P99 (ms)':<9}")
    print("-" * 80)

    paths = data.get("paths", {})
    base_paths = baseline.get("paths", {}) if baseline else {}

    for path_name, stats in paths.items():
        avg_str = f"{stats['avg_ms']:.3f}"
        if baseline and path_name in base_paths:
            base_avg = base_paths[path_name]["avg_ms"]
            delta = ((stats["avg_ms"] - base_avg) / base_avg) * 100.0 if base_avg > 0 else 0.0
            avg_str += f" ({delta:+.1f}%)"
        print(f"{path_name:<28} | {stats['count']:<6} | {avg_str:<9} | {stats['p50_ms']:<9.3f} | {stats['p90_ms']:<9.3f} | {stats['p99_ms']:<9.3f}")

    print("-" * 80)
    loop_stats = data.get("event_loop_lag", {})
    if loop_stats:
        print("Event Loop Lag Distribution:")
        print(f"  Samples: {loop_stats.get('sample_count')} | Avg lag: {loop_stats.get('avg_lag_ms')} ms")
        print(f"  P50: {loop_stats.get('p50_lag_ms')} ms | P90: {loop_stats.get('p90_lag_ms')} ms | P99: {loop_stats.get('p99_lag_ms')} ms | Slow ticks: {loop_stats.get('slow_ticks')}")
        print("-" * 80)

    slow = data.get("slow_queries", [])
    print(f"Total slow queries: {len(slow)}")
    for i, sq in enumerate(slow[:5], start=1):
        print(f"  [{i}] Duration: {sq.get('duration_ms')} ms | SQL: {sq.get('sql')[:60]}...")
        if sq.get("query_plan"):
            print(f"      Query plan: {sq.get('query_plan')[:2]}")
    print("=" * 80)


def main() -> int:
    """命令行主执行入口。"""
    parser = argparse.ArgumentParser(description="SQL query and event-loop latency profiling benchmark")
    parser.add_argument("--iterations", type=int, default=30, help="Number of iterations per query path")
    parser.add_argument("--db-path", type=str, default="", help="Database file path (defaults to temporary file)")
    parser.add_argument("--threshold-ms", type=float, default=5.0, help="Slow query threshold in milliseconds")
    parser.add_argument("--output", type=str, default="", help="Export benchmark metrics to JSON file")
    parser.add_argument("--compare", type=str, default="", help="Compare against baseline JSON file")
    parser.add_argument("--measure-loop", action=argparse.BooleanOptionalAction, default=True, help="Whether to sample event loop scheduling lag")

    args = parser.parse_args()

    temp_file = None
    if not args.db_path:
        fd, temp_file = tempfile.mkstemp(prefix="sql_bench_", suffix=".db")
        os.close(fd)
        target_db = temp_file
    else:
        target_db = args.db_path

    try:
        report_data = run_benchmark(
            db_path=target_db,
            iterations=args.iterations,
            threshold_ms=args.threshold_ms,
            measure_loop=args.measure_loop,
        )

        baseline_data = None
        if args.compare and os.path.exists(args.compare):
            with open(args.compare, encoding="utf-8") as f:
                baseline_data = json.load(f)

        print_report(report_data, baseline=baseline_data)

        if args.output:
            os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
            with open(args.output, "w", encoding="utf-8") as f:
                json.dump(report_data, f, ensure_ascii=False, indent=2)
            print(f"Benchmark metrics saved to: {args.output}")

    finally:
        if temp_file and os.path.exists(temp_file):
            with contextlib.suppress(Exception):
                os.remove(temp_file)

    return 0


if __name__ == "__main__":
    sys.exit(main())
