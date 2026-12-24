"""Her mood curve of each day: the table `moods`."""

from __future__ import annotations

from .plans import PlanStatus
from .tables import TableGroup


class Moods(TableGroup):
    """The table `moods`. `Store.moods`."""

    def get(self, key: str) -> dict | None:
        """Read daily mood curve row, returning None if absent."""
        with self._lock:
            row = self._conn.execute(
                "SELECT key, status, baseline, events, curve, source, error,"
                " created_at, updated_at FROM moods WHERE key = ?",
                (str(key),),
            ).fetchone()
        return dict(row) if row else None

    def put(
        self,
        key: str,
        *,
        status: str = PlanStatus.PENDING,
        baseline: float = 0.0,
        events: str = "",
        curve: str = "",
        source: str = "",
        error: str = "",
    ) -> None:
        """Write daily mood curve row; empty curve only updates status while preserving existing curve."""
        now = self._clock.now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO moods (key, status, baseline, events, curve, source,"
                " error, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET"
                " status = excluded.status,"
                " baseline = CASE WHEN excluded.curve = '' THEN moods.baseline"
                "                 ELSE excluded.baseline END,"
                " events = CASE WHEN excluded.curve = '' THEN moods.events"
                "               ELSE excluded.events END,"
                " curve = CASE WHEN excluded.curve = '' THEN moods.curve"
                "              ELSE excluded.curve END,"
                " source = CASE WHEN excluded.source = '' THEN moods.source"
                "          ELSE excluded.source END,"
                " error = excluded.error,"
                " updated_at = excluded.updated_at",
                (
                    str(key),
                    str(status),
                    float(baseline),
                    str(events),
                    str(curve),
                    str(source),
                    str(error),
                    now,
                    now,
                ),
            )
            self._commit()
