"""SQL profiling, query explanation, execution telemetry, and event-loop lag metrics."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import threading
import time
import weakref
from collections import deque
from collections.abc import Iterator
from typing import Any

log = logging.getLogger("tgbot")

class QueryStats:
    """SQL performance profile entry tracking duration and frequency distributions per normalized template."""

    def __init__(self) -> None:
        self.count: int = 0
        self.total_time_ms: float = 0.0
        self.min_time_ms: float = float("inf")
        self.max_time_ms: float = 0.0
        self.durations: deque[float] = deque(maxlen=1000)

    def record(self, duration_ms: float) -> None:
        """Record the duration of a single query execution."""
        self.count += 1
        self.total_time_ms += duration_ms
        self.min_time_ms = min(self.min_time_ms, duration_ms)
        self.max_time_ms = max(self.max_time_ms, duration_ms)
        self.durations.append(duration_ms)

    def to_dict(self) -> dict[str, Any]:
        """Export statistical summary dictionary for the current template."""
        if not self.durations:
            return {
                "count": 0,
                "total_time_ms": 0.0,
                "avg_time_ms": 0.0,
                "min_time_ms": 0.0,
                "max_time_ms": 0.0,
                "p50_ms": 0.0,
                "p90_ms": 0.0,
                "p95_ms": 0.0,
                "p99_ms": 0.0,
            }
        sorted_d = sorted(self.durations)
        n = len(sorted_d)
        return {
            "count": self.count,
            "total_time_ms": round(self.total_time_ms, 2),
            "avg_time_ms": round(self.total_time_ms / self.count, 2),
            "min_time_ms": round(self.min_time_ms, 2),
            "max_time_ms": round(self.max_time_ms, 2),
            "p50_ms": round(sorted_d[int(n * 0.50)], 2),
            "p90_ms": round(sorted_d[min(n - 1, int(n * 0.90))], 2),
            "p95_ms": round(sorted_d[min(n - 1, int(n * 0.95))], 2),
            "p99_ms": round(sorted_d[min(n - 1, int(n * 0.99))], 2),
        }


class SQLProfiler:
    """Pluggable SQL performance profiler collecting execution durations, invocation frequencies, and slow queries."""

    def __init__(self) -> None:
        self._enabled = False
        self._slow_threshold_ms = 50.0
        self._max_slow_logs = 100
        self._stats: dict[str, QueryStats] = {}
        self._slow_queries: deque[dict[str, Any]] = deque(maxlen=100)
        self._active_cursors: weakref.WeakSet[_ProfiledCursor] = weakref.WeakSet()
        self._lock = threading.Lock()

    def _register_cursor(self, cursor: _ProfiledCursor) -> None:
        """Register an active cursor to track lazy fetch durations."""
        with self._lock:
            self._active_cursors.add(cursor)

    def _unregister_cursor(self, cursor: _ProfiledCursor) -> None:
        """Unregister a settled cursor instance."""
        with self._lock:
            self._active_cursors.discard(cursor)

    def _flush_active_cursors(self) -> None:
        """Settle accumulated durations across all active cursors."""
        with self._lock:
            active = list(self._active_cursors)
        for cur in active:
            cur._finish()

    def is_enabled(self) -> bool:
        """Check whether the profiler is active."""
        return self._enabled

    def enable(
        self, slow_threshold_ms: float = 50.0, max_slow_logs: int = 100
    ) -> None:
        """Activate the profiler and configure slow query thresholds."""
        with self._lock:
            self._slow_threshold_ms = max(0.0, float(slow_threshold_ms))
            self._max_slow_logs = max(1, int(max_slow_logs))
            if self._slow_queries.maxlen != self._max_slow_logs:
                self._slow_queries = deque(
                    list(self._slow_queries), maxlen=self._max_slow_logs
                )
            self._enabled = True

    def disable(self) -> None:
        """Deactivate the profiler."""
        with self._lock:
            self._enabled = False
            self._active_cursors.clear()

    def clear(self) -> None:
        """Clear recorded profile statistics and slow query entries, invalidating in-flight cursors to prevent cross-window pollution."""
        with self._lock:
            for cur in list(self._active_cursors):
                cur._finished = True
            self._active_cursors.clear()
            self._stats.clear()
            self._slow_queries.clear()
            self._active_cursors.clear()

    @staticmethod
    def _normalize_sql(sql: str) -> str:
        """Normalize SQL query string and mask literals to protect data privacy."""
        s = sql.strip().rstrip(";")
        s = re.sub(r"\s+", " ", s)
        s = re.sub(r"'(?:''|[^'])*'", "'?'", s)
        return s[:500]

    @staticmethod
    def _sanitize_item(item: Any) -> Any:
        """Sanitize a single query parameter value for privacy protection."""
        if isinstance(item, str):
            return f"str(len={len(item)})"
        if isinstance(item, (bytes, bytearray, memoryview)):
            return f"bytes(len={len(item)})"
        return item

    @classmethod
    def _sanitize_params(cls, params: Any) -> Any:
        """Sanitize query parameters to protect privacy."""
        if isinstance(params, (list, tuple)):
            clean = [cls._sanitize_item(x) for x in params[:10]]
            if len(params) > 10:
                clean.append(f"...+{len(params) - 10}")
            return tuple(clean) if isinstance(params, tuple) else clean
        if isinstance(params, dict):
            return {k: cls._sanitize_item(v) for k, v in list(params.items())[:10]}
        return cls._sanitize_item(params)

    @staticmethod
    def _explain_query_plan(
        conn: sqlite3.Connection, sql: str, params: Any
    ) -> list[str]:
        """Extract the EXPLAIN QUERY PLAN execution plan for read-only queries."""
        trimmed = sql.strip().upper()
        if not (trimmed.startswith("SELECT") or trimmed.startswith("WITH")):
            return ["write_statement_explain_omitted"]
        try:
            plan_params = (
                params if isinstance(params, (list, tuple, dict)) else ()
            )
            cur = conn.execute(f"EXPLAIN QUERY PLAN {sql}", plan_params)
            rows = cur.fetchall()
            return [str(r[3]) if len(r) > 3 else str(r) for r in rows]
        except Exception as exc:
            return [f"explain_error: {type(exc).__name__}"]

    def record_query(
        self,
        conn: sqlite3.Connection,
        sql: str,
        params: Any,
        duration_ms: float,
    ) -> None:
        """Record a single SQL execution and evaluate slow query thresholds."""
        if not self._enabled:
            return
        normalized = self._normalize_sql(sql)
        with self._lock:
            if normalized not in self._stats:
                self._stats[normalized] = QueryStats()
            self._stats[normalized].record(duration_ms)

            if duration_ms >= self._slow_threshold_ms:
                plan = self._explain_query_plan(conn, sql, params)
                self._slow_queries.append({
                    "sql": normalized,
                    "duration_ms": round(duration_ms, 2),
                    "timestamp": time.time(),
                    "params_summary": str(self._sanitize_params(params)),
                    "query_plan": plan,
                })

    def get_stats(self) -> dict[str, Any]:
        """Export statistics dictionary across normalized query templates."""
        self._flush_active_cursors()
        with self._lock:
            return {k: v.to_dict() for k, v in self._stats.items()}

    def get_slow_queries(self) -> list[dict[str, Any]]:
        """Get the list of recorded slow query logs."""
        self._flush_active_cursors()
        with self._lock:
            return list(self._slow_queries)


class _ProfiledCursor:
    """Transparent proxy for SQLite cursor, capturing fetch consumption durations into query profiles."""

    def __init__(
        self,
        raw_cursor: sqlite3.Cursor,
        conn: sqlite3.Connection,
        profiler: SQLProfiler,
        sql: str = "",
        params: Any = (),
        initial_duration_ms: float = 0.0,
        finished: bool = True,
    ) -> None:
        object.__setattr__(self, "_raw_cursor", raw_cursor)
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_profiler", profiler)
        object.__setattr__(self, "_sql", sql)
        object.__setattr__(self, "_params", params)
        object.__setattr__(self, "_total_duration_ms", initial_duration_ms)
        object.__setattr__(self, "_finished", finished)
        if not finished and profiler.is_enabled():
            profiler._register_cursor(self)

    @property
    def __class__(self) -> Any:
        return self._raw_cursor.__class__

    def _finish(self) -> None:
        """Finalize cursor lifecycle and record total elapsed time into profile."""
        if self._finished or not self._profiler.is_enabled() or not self._sql:
            return
        self._finished = True
        self._profiler._unregister_cursor(self)
        self._profiler.record_query(
            self._conn, self._sql, self._params, self._total_duration_ms
        )

    def execute(self, sql: str, parameters: Any = ()) -> _ProfiledCursor:
        """Execute a single SQL statement on the cursor and initialize profiling duration."""
        self._finish()
        if not self._profiler.is_enabled():
            self._raw_cursor.execute(sql, parameters)
            self._sql = ""
            self._finished = True
            return self
        t0 = time.perf_counter()
        self._raw_cursor.execute(sql, parameters)
        duration_ms = (time.perf_counter() - t0) * 1000.0
        self._sql = sql
        self._params = parameters
        self._total_duration_ms = duration_ms
        if self._raw_cursor.description is None:
            self._profiler.record_query(
                self._conn, sql, parameters, duration_ms
            )
            self._finished = True
        else:
            self._finished = False
            self._profiler._register_cursor(self)
        return self

    def executemany(
        self, sql: str, seq_of_parameters: Any
    ) -> _ProfiledCursor:
        """Execute batch SQL statements on the cursor and initialize profiling duration."""
        self._finish()
        if not self._profiler.is_enabled():
            self._raw_cursor.executemany(sql, seq_of_parameters)
            self._sql = ""
            self._finished = True
            return self
        t0 = time.perf_counter()
        self._raw_cursor.executemany(sql, seq_of_parameters)
        duration_ms = (time.perf_counter() - t0) * 1000.0
        self._sql = sql
        self._params = "<executemany>"
        self._total_duration_ms = duration_ms
        if self._raw_cursor.description is None:
            self._profiler.record_query(
                self._conn, sql, "<executemany>", duration_ms
            )
            self._finished = True
        else:
            self._finished = False
            self._profiler._register_cursor(self)
        return self

    def fetchone(self) -> Any:
        """Fetch a single row and record fetch duration."""
        t0 = time.perf_counter()
        row = self._raw_cursor.fetchone()
        self._total_duration_ms += (time.perf_counter() - t0) * 1000.0
        if row is None:
            self._finish()
        return row

    def fetchmany(self, size: int | None = None) -> list[Any]:
        """Fetch a batch of rows and record fetch duration."""
        t0 = time.perf_counter()
        rows = (
            self._raw_cursor.fetchmany()
            if size is None
            else self._raw_cursor.fetchmany(size)
        )
        self._total_duration_ms += (time.perf_counter() - t0) * 1000.0
        if not rows or (size is not None and len(rows) < size):
            self._finish()
        return rows

    def fetchall(self) -> list[Any]:
        """Fetch all remaining rows and settle the accumulated query profile."""
        t0 = time.perf_counter()
        rows = self._raw_cursor.fetchall()
        self._total_duration_ms += (time.perf_counter() - t0) * 1000.0
        self._finish()
        return rows

    def __iter__(self) -> Iterator[Any]:
        """Iterate over the cursor rows."""
        return self

    def __next__(self) -> Any:
        """Fetch next row during iteration and record fetch duration."""
        t0 = time.perf_counter()
        try:
            row = next(self._raw_cursor)
        except StopIteration:
            self._total_duration_ms += (time.perf_counter() - t0) * 1000.0
            self._finish()
            raise
        self._total_duration_ms += (time.perf_counter() - t0) * 1000.0
        return row

    def close(self) -> None:
        """Close the cursor and settle the query execution profile."""
        t0 = time.perf_counter()
        try:
            self._raw_cursor.close()
        finally:
            self._total_duration_ms += (time.perf_counter() - t0) * 1000.0
            self._finish()

    def __enter__(self) -> _ProfiledCursor:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        self.close()

    def __del__(self) -> None:
        self._finish()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw_cursor, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in (
            "_raw_cursor",
            "_conn",
            "_profiler",
            "_sql",
            "_params",
            "_total_duration_ms",
            "_finished",
        ):
            object.__setattr__(self, name, value)
        else:
            setattr(self._raw_cursor, name, value)


class ProfiledConnection:
    """Transparent proxy for SQLite connection, capturing execution durations and profiling metrics."""

    def __init__(
        self, raw_conn: sqlite3.Connection, profiler: SQLProfiler
    ) -> None:
        object.__setattr__(self, "_raw_conn", raw_conn)
        object.__setattr__(self, "_profiler", profiler)
        object.__setattr__(self, "_last_cursor", None)

    @property
    def __class__(self) -> Any:
        return self._raw_conn.__class__

    def _flush_active_cursor(self) -> None:
        """Settle elapsed durations for active cursors on the current connection."""
        if self._last_cursor is not None:
            cur = self._last_cursor()
            if cur is not None:
                cur._finish()
            object.__setattr__(self, "_last_cursor", None)

    def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
        """Execute a single SQL statement and record duration when profiling is active."""
        if not self._profiler.is_enabled():
            return self._raw_conn.execute(sql, parameters)
        self._flush_active_cursor()
        t0 = time.perf_counter()
        cursor = self._raw_conn.execute(sql, parameters)
        duration_ms = (time.perf_counter() - t0) * 1000.0
        if cursor.description is None:
            self._profiler.record_query(
                self._raw_conn, sql, parameters, duration_ms
            )
            return _ProfiledCursor(
                cursor,
                self._raw_conn,
                self._profiler,
                sql,
                parameters,
                duration_ms,
                finished=True,
            )
        p_cursor = _ProfiledCursor(
            cursor,
            self._raw_conn,
            self._profiler,
            sql,
            parameters,
            duration_ms,
            finished=False,
        )
        object.__setattr__(self, "_last_cursor", weakref.ref(p_cursor))
        return p_cursor

    def executemany(
        self, sql: str, seq_of_parameters: Any
    ) -> sqlite3.Cursor:
        """Execute batch SQL statements and record duration when profiling is active."""
        if not self._profiler.is_enabled():
            return self._raw_conn.executemany(sql, seq_of_parameters)
        self._flush_active_cursor()
        t0 = time.perf_counter()
        cursor = self._raw_conn.executemany(sql, seq_of_parameters)
        duration_ms = (time.perf_counter() - t0) * 1000.0
        if cursor.description is None:
            self._profiler.record_query(
                self._raw_conn, sql, "<executemany>", duration_ms
            )
            return _ProfiledCursor(
                cursor,
                self._raw_conn,
                self._profiler,
                sql,
                "<executemany>",
                duration_ms,
                finished=True,
            )
        p_cursor = _ProfiledCursor(
            cursor,
            self._raw_conn,
            self._profiler,
            sql,
            "<executemany>",
            duration_ms,
            finished=False,
        )
        object.__setattr__(self, "_last_cursor", weakref.ref(p_cursor))
        return p_cursor

    def executescript(self, sql_script: str) -> sqlite3.Cursor:
        """Execute SQL script."""
        return self._raw_conn.executescript(sql_script)

    def commit(self) -> None:
        """Commit current transaction."""
        self._flush_active_cursor()
        self._raw_conn.commit()

    def rollback(self) -> None:
        """Rollback current transaction."""
        self._flush_active_cursor()
        self._raw_conn.rollback()

    def close(self) -> None:
        """Close underlying database connection."""
        self._flush_active_cursor()
        self._raw_conn.close()

    def cursor(self) -> sqlite3.Cursor:
        """Obtain a profiled cursor proxy for the underlying Cursor."""
        if not self._profiler.is_enabled():
            return self._raw_conn.cursor()
        return _ProfiledCursor(
            self._raw_conn.cursor(),
            self._raw_conn,
            self._profiler,
        )

    @property
    def row_factory(self) -> Any:
        return self._raw_conn.row_factory

    @row_factory.setter
    def row_factory(self, val: Any) -> None:
        self._raw_conn.row_factory = val

    @property
    def in_transaction(self) -> bool:
        return self._raw_conn.in_transaction

    @property
    def total_changes(self) -> int:
        return self._raw_conn.total_changes

    def __enter__(self) -> sqlite3.Connection:
        return self._raw_conn.__enter__()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        return self._raw_conn.__exit__(exc_type, exc_val, exc_tb)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw_conn, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in ("_raw_conn", "_profiler", "_last_cursor"):
            object.__setattr__(self, name, value)
        else:
            setattr(self._raw_conn, name, value)


class EventLoopLagSampler:
    """Lightweight event loop lag sampler measuring asyncio scheduling delays periodically."""

    def __init__(
        self,
        interval_ms: float = 50.0,
        max_samples: int = 1000,
        lag_warning_threshold_ms: float = 100.0,
    ) -> None:
        self.interval_ms = max(5.0, float(interval_ms))
        self.max_samples = max(10, int(max_samples))
        self.lag_warning_threshold_ms = float(lag_warning_threshold_ms)
        self._samples: deque[float] = deque(maxlen=self.max_samples)
        self._running = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._handle: asyncio.TimerHandle | None = None
        self._expected_time: float = 0.0
        self._slow_ticks = 0
        self._lock = threading.Lock()

    def is_running(self) -> bool:
        """Check whether the lag sampler is currently running."""
        return self._running

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Start periodic event loop latency sampling."""
        if self._running:
            return
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = asyncio.get_event_loop()
        self._loop = loop
        self._running = True
        self._schedule_next()

    def _schedule_next(self) -> None:
        """Register the next lag sampling timer."""
        if not self._running or self._loop is None or self._loop.is_closed():
            return
        delay_s = self.interval_ms / 1000.0
        self._expected_time = self._loop.time() + delay_s
        self._handle = self._loop.call_later(delay_s, self._on_timer_tick)

    def _on_timer_tick(self) -> None:
        """Calculate actual scheduling time skew when timer triggers."""
        if not self._running or self._loop is None:
            return
        actual_time = self._loop.time()
        lag_s = actual_time - self._expected_time
        lag_ms = max(0.0, lag_s * 1000.0)
        with self._lock:
            self._samples.append(lag_ms)
            if lag_ms >= self.lag_warning_threshold_ms:
                self._slow_ticks += 1
        self._schedule_next()

    def record_sample(self, lag_ms: float) -> None:
        """Record an individual latency sample value manually."""
        with self._lock:
            self._samples.append(max(0.0, float(lag_ms)))
            if lag_ms >= self.lag_warning_threshold_ms:
                self._slow_ticks += 1

    def stop(self) -> None:
        """Stop periodic event loop latency sampling."""
        self._running = False
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None

    def reset(self) -> None:
        """Reset latency sampling statistics."""
        with self._lock:
            self._samples.clear()
            self._slow_ticks = 0

    def get_stats(self) -> dict[str, Any]:
        """Compute and export event loop latency distribution summary."""
        with self._lock:
            samples = list(self._samples)
            slow_ticks = self._slow_ticks
        if not samples:
            return {
                "sample_count": 0,
                "min_lag_ms": 0.0,
                "max_lag_ms": 0.0,
                "avg_lag_ms": 0.0,
                "p50_lag_ms": 0.0,
                "p90_lag_ms": 0.0,
                "p95_lag_ms": 0.0,
                "p99_lag_ms": 0.0,
                "slow_ticks": 0,
            }
        samples.sort()
        n = len(samples)
        return {
            "sample_count": n,
            "min_lag_ms": round(samples[0], 2),
            "max_lag_ms": round(samples[-1], 2),
            "avg_lag_ms": round(sum(samples) / n, 2),
            "p50_lag_ms": round(samples[int(n * 0.50)], 2),
            "p90_lag_ms": round(samples[min(n - 1, int(n * 0.90))], 2),
            "p95_lag_ms": round(samples[min(n - 1, int(n * 0.95))], 2),
            "p99_lag_ms": round(samples[min(n - 1, int(n * 0.99))], 2),
            "slow_ticks": slow_ticks,
        }

    async def __aenter__(self) -> EventLoopLagSampler:
        """Async context manager entry."""
        self.start()
        return self

    async def __aexit__(
        self, exc_type: Any, exc_val: Any, exc_tb: Any
    ) -> None:
        """Async context manager exit."""
        self.stop()

