"""The ledger of model requests: the table `llm_calls` (tokens, cost, retries). No member data."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone

try:
    from datetime import UTC
except ImportError:
    UTC = timezone.utc  # noqa: UP017 - Python 3.10 compatibility
from typing import Any

from ..cost import cost_of, is_peak
from .tables import TableGroup


class LlmLedger(TableGroup):
    """The table `llm_calls`. `Store.llm`."""

    def record_call(
        self,
        *,
        kind: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        duration_ms: int,
        cached_tokens: int = 0,
        status: str = "ok",
        error: str = "",
        chat_id: int = 0,
        usage_known: bool = True,
        request_id: str = "",
        attempt: int = 1,
        retry_reason: str = "",
        **_extra: Any,
    ) -> None:
        """Append one model request to the accounting table.

        chat_id identifies calling group (0 indicates background task), enabling per-group cost accounting in /stats.
        request_id correlates retry attempts for a logical request; attempt tracks the attempt number.
        """
        with self._lock:
            # Record telemetry fields: status, error, chat_id, request_id, attempt, retry_reason.
            self._conn.execute(
                "INSERT INTO llm_calls (ts, kind, model, input_tokens, cached_tokens,"
                " output_tokens, duration_ms, status, error, chat_id, usage_known,"
                " request_id, attempt, retry_reason)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    self._clock.now(),
                    kind[:24],
                    model[:64],
                    int(input_tokens or 0),
                    int(cached_tokens or 0),
                    int(output_tokens or 0),
                    int(duration_ms or 0),
                    status[:16],
                    error[:200],
                    int(chat_id or 0),
                    1 if usage_known else 0,
                    str(request_id or "")[:64],
                    max(1, int(attempt or 1)),
                    str(retry_reason or "")[:100],
                ),
            )
            self._commit()

    def usage_since(self, since: int, chat_id: int = 0) -> dict:
        """Totals for one ledger window, distinguishing distinct user requests and upstream attempts."""
        where = "ts >= ?"
        params: list = [int(since)]
        if chat_id:
            where += " AND chat_id = ?"
            params.append(int(chat_id))
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS calls,"
                " COUNT(*) AS attempts,"
                " COUNT(DISTINCT CASE WHEN request_id <> '' THEN request_id ELSE id END) AS requests,"
                " COALESCE(SUM(input_tokens), 0) AS input_tokens,"
                " COALESCE(SUM(cached_tokens), 0) AS cached_tokens,"
                " COALESCE(SUM(output_tokens), 0) AS output_tokens,"
                " COALESCE(SUM(duration_ms), 0) AS duration_ms,"
                " COALESCE(SUM(CASE WHEN status <> 'ok' THEN 1 ELSE 0 END), 0) AS failed,"
                " COALESCE(SUM(CASE WHEN usage_known = 0 THEN 1 ELSE 0 END), 0) AS unknown_usage"
                f" FROM llm_calls WHERE {where}",
                tuple(params),
            ).fetchone()
        return dict(row) if row is not None else {}

    def usage_by_kind_since(self, since: int, chat_id: int = 0) -> list[dict]:
        """Aggregate model usage details in window by request kind (chat/vision/memory), distinguishing requests and attempts."""
        where = "ts >= ?"
        params: list = [int(since)]
        if chat_id:
            where += " AND chat_id = ?"
            params.append(int(chat_id))
        with self._lock:
            rows = self._conn.execute(
                "SELECT kind,"
                " COUNT(*) AS calls,"
                " COUNT(*) AS attempts,"
                " COUNT(DISTINCT CASE WHEN request_id <> '' THEN request_id ELSE id END) AS requests,"
                " COALESCE(SUM(input_tokens), 0) AS input_tokens,"
                " COALESCE(SUM(cached_tokens), 0) AS cached_tokens,"
                " COALESCE(SUM(output_tokens), 0) AS output_tokens,"
                " COALESCE(SUM(duration_ms), 0) AS duration_ms,"
                " COALESCE(SUM(CASE WHEN status <> 'ok' THEN 1 ELSE 0 END), 0) AS failed"
                f" FROM llm_calls WHERE {where}"
                " GROUP BY kind ORDER BY calls DESC, kind",
                tuple(params),
            ).fetchall()
        return [dict(row) for row in rows]

    def usage_by_model_since(self, since: int) -> list[dict]:
        """Model use in the window for each model: attempts, requests, failed attempts, output tokens
        and the time. Counts and model names only (no chat ID, no error text)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT model,"
                " COUNT(*) AS calls,"
                " COUNT(DISTINCT CASE WHEN request_id <> '' THEN request_id ELSE id END) AS requests,"
                " COALESCE(SUM(output_tokens), 0) AS output_tokens,"
                " COALESCE(SUM(duration_ms), 0) AS duration_ms,"
                " COALESCE(SUM(CASE WHEN status <> 'ok' THEN 1 ELSE 0 END), 0) AS failed"
                " FROM llm_calls WHERE ts >= ?"
                " GROUP BY model ORDER BY calls DESC, model",
                (int(since),),
            ).fetchall()
        return [dict(row) for row in rows]

    def recent_failures(self, since: int, limit: int = 3) -> list[dict]:
        """Return recent model failure records within the window, including retry reasons and attempt numbers."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, kind, error, model, attempt, retry_reason FROM llm_calls"
                " WHERE status != 'ok' AND ts >= ?"
                " ORDER BY ts DESC LIMIT ?",
                (int(since), int(limit)),
            ).fetchall()
        return [dict(row) for row in rows]

    def retry_stats_since(self, since: int, chat_id: int = 0) -> dict[str, Any]:
        """Return detailed retry metrics within the window, failure reason distribution, and affected models."""
        where = "ts >= ?"
        params: list = [int(since)]
        if chat_id:
            where += " AND chat_id = ?"
            params.append(int(chat_id))
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, model, status, retry_reason, attempt, usage_known,"
                " input_tokens, output_tokens, duration_ms, request_id"
                f" FROM llm_calls WHERE {where}"
                " ORDER BY id ASC",
                tuple(params),
            ).fetchall()
        total_attempts = len(rows)
        retried_attempts = sum(1 for r in rows if int(r["attempt"] or 1) > 1)
        failed_attempts = sum(1 for r in rows if r["status"] != "ok")
        # Legacy row IDs are integers. A request ID is text, even if it contains only digits.
        distinct_reqs = len({r["request_id"] or r["id"] for r in rows})
        reasons: dict[str, int] = {}
        models_used: dict[str, int] = {}
        for r in rows:
            reason = str(r["retry_reason"] or "").strip()
            if reason:
                reasons[reason] = reasons.get(reason, 0) + 1
            mod = str(r["model"] or "").strip()
            if mod:
                models_used[mod] = models_used.get(mod, 0) + 1
        return {
            "attempts": total_attempts,
            "requests": distinct_reqs,
            "retries": retried_attempts,
            "failed": failed_attempts,
            "reasons": reasons,
            "models": models_used,
        }

    def unattributed_calls(self, since: int) -> int:
        """Count model calls not associated with a chat (chat_id=0) within the window."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM llm_calls WHERE ts >= ? AND chat_id = 0",
                (int(since),),
            ).fetchone()
        return int(row["n"]) if row else 0

    def spend_since(
        self,
        since: int,
        overrides: dict[str, tuple[float, float, float]] | None = None,
        chat_id: int = 0,
        kinds: Iterable[str] | None = None,
    ) -> float:
        """Calculate total model cost in currency within the window, applying peak/off-peak rates based on timestamp. Billed on known usage only.

        `kinds`: only the calls of these kinds (`llm_calls.kind`); None: all kinds."""
        where = "ts >= ? AND usage_known = 1"
        params: list = [int(since)]
        if chat_id:
            where += " AND chat_id = ?"
            params.append(int(chat_id))
        if kinds is not None:
            names = sorted(set(kinds))
            if not names:
                return 0.0
            where += f" AND kind IN ({','.join('?' * len(names))})"
            params.extend(names)
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, model, input_tokens, cached_tokens, output_tokens"
                f" FROM llm_calls WHERE {where}",
                tuple(params),
            ).fetchall()
        total = 0.0
        for row in rows:
            moment = datetime.fromtimestamp(int(row["ts"]), UTC)
            total += cost_of(
                model=row["model"],
                input_tokens=int(row["input_tokens"] or 0),
                cached_tokens=int(row["cached_tokens"] or 0),
                output_tokens=int(row["output_tokens"] or 0),
                peak=is_peak(moment),
                overrides=overrides,
            )
        return total
