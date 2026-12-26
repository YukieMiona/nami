"""What she did in her free time: the table `activities`.

The rows have no member data, so /forgetme does not apply to them (AGENTS.md rule 1).
"""

from __future__ import annotations

from collections.abc import Sequence

from ..page_url import without_tracking
from .tables import TableGroup


class Activities(TableGroup):
    """The table `activities`. `Store.activities`."""

    CHARS = 600

    def add(
        self,
        kind: str,
        observed: str,
        *,
        felt: str = "",
        source_url: str = "",
        hours: int = 36,
        now: float | None = None,
    ) -> int:
        """Record one activity. The two texts are cut to CHARS together."""
        ts = self._clock.now(now)
        observed = str(observed or "")[: self.CHARS]
        felt = str(felt or "")[: max(0, self.CHARS - len(observed))]
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO activities (kind, source_url, observed, felt, started_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (str(kind)[:40], str(source_url or "")[:500], observed, felt, ts, ts + max(1, int(hours)) * 3600),
            )
            self._commit()
            return int(cur.lastrowid or 0)

    @staticmethod
    def _kinds_sql(kinds: Sequence[str] | None, not_kinds: Sequence[str] | None) -> tuple[str, list[str | int]]:
        """The SQL and the values for a filter by kind (None: no filter)."""
        sql, values = "", []
        if kinds is not None:
            sql += f" AND kind IN ({','.join('?' * len(kinds)) or 'NULL'})"
            values += [str(k) for k in kinds]
        if not_kinds:
            sql += f" AND kind NOT IN ({','.join('?' * len(not_kinds))})"
            values += [str(k) for k in not_kinds]
        return sql, values

    def since(
        self,
        since: float,
        *,
        before: float | None = None,
        limit: int = 50,
        kinds: Sequence[str] | None = None,
        not_kinds: Sequence[str] | None = None,
    ) -> list[dict]:
        """Activities that started at or after `since` (and before `before`), newest first (a rest is a row too).

        `kinds` keeps only rows of these kinds and `not_kinds` leaves these out, so that rows of
        another kind (her visits to her world can be 48 a day) do not fill the limit. The rows
        have no member data, so no /forgetme filter applies (AGENTS.md rule 1).
        """
        where, values = self._kinds_sql(kinds, not_kinds)
        if before is not None:
            where += " AND started_at < ?"
            values.append(int(before))
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, kind, source_url, observed, felt, started_at, expires_at FROM activities"
                f" WHERE started_at >= ?{where} ORDER BY started_at DESC, id DESC LIMIT ?",
                (int(since), *values, max(1, int(limit))),
            ).fetchall()
        return [dict(r) for r in rows]

    def recent(
        self,
        *,
        now: float | None = None,
        limit: int = 2,
        kinds: Sequence[str] | None = None,
        not_kinds: Sequence[str] | None = None,
    ) -> list[dict]:
        """Her last activities that are not expired, newest first, for a prompt (a rest is a row too).

        `kinds` keeps only these kinds, `not_kinds` leaves these out. The rows have no member data,
        so no /forgetme filter applies (AGENTS.md rule 1: nothing in a row comes from a member).
        """
        ts = self._clock.now(now)
        where, values = self._kinds_sql(kinds, not_kinds)
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, kind, source_url, observed, felt, started_at FROM activities"
                f" WHERE expires_at > ? AND started_at <= ?{where} ORDER BY started_at DESC, id DESC LIMIT ?",
                (ts, ts, *values, max(1, int(limit))),
            ).fetchall()
        return [dict(r) for r in rows]

    def seen(self, source_url: str, *, since: float) -> bool:
        """Whether she looked at this page at or after `since`."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT source_url FROM activities WHERE started_at >= ? AND source_url != ''", (int(since),)
            ).fetchall()
        page = without_tracking(str(source_url or "")[:500])
        return any(without_tracking(row[0]) == page for row in rows)

    def purge_old(self, *, now: float | None = None) -> int:
        """Delete activities that expired more than 7 days ago."""
        cutoff = self._clock.now(now) - 7 * 86400
        with self._lock:
            cur = self._conn.execute("DELETE FROM activities WHERE expires_at < ?", (cutoff,))
            self._commit()
            return int(cur.rowcount or 0)
