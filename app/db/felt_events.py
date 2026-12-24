"""The history of her feelings about members: the table `felt_events`.

The read `since` hides the rows of members who used /forgetme.
"""

from __future__ import annotations

from typing import Any

from .tables import OPTED_OUT_IDS, TableGroup


class FeltEvents(TableGroup):
    """The table `felt_events`. `Store.felt_events`."""

    def add(
        self,
        chat_id: int,
        user_id: int,
        felt: str,
        delta: int,
        ts: int | None = None,
    ) -> int:
        """Record an applied or zero-delta feeling event to persistent history."""
        now = self._clock.now(ts)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO felt_events (chat_id, user_id, felt, delta, ts)"
                " VALUES (?, ?, ?, ?, ?)",
                (int(chat_id), int(user_id), str(felt), int(delta), now),
            )
            self._commit()
            return int(cur.lastrowid or 0)

    def since(
        self,
        chat_id: int,
        ts: int = 0,
        limit: int = 50,
    ) -> list[dict]:
        """Query recent felt events in chat, hiding rows from active /forgetme members."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, chat_id, user_id, felt, delta, ts FROM felt_events"
                " WHERE chat_id = ? AND ts >= ?"
                f" AND user_id NOT IN {OPTED_OUT_IDS}"
                " ORDER BY ts ASC, id ASC LIMIT ?",
                (int(chat_id), int(ts), max(1, int(limit))),
            ).fetchall()
        return [dict(r) for r in rows]

    def purge_old(self, days: int = 90, *, now: float | None = None) -> int:
        """Delete felt_events older than days (default 90)."""
        cutoff = self._clock.now(now) - max(1, days) * 86400
        with self._lock:
            cur = self._conn.execute("DELETE FROM felt_events WHERE ts < ?", (cutoff,))
            self._commit()
            return int(cur.rowcount or 0)

    def delete_of_members(self, member_match: str, params: tuple[Any, ...]) -> int:
        """Delete the rows whose user_id matches `member_match` (the end of a /forgetme).

        The caller holds `Store.transaction()`, which commits. Returns the count.
        """
        with self._lock:
            cur = self._conn.execute(f"DELETE FROM felt_events WHERE user_id {member_match}", params)
            return int(cur.rowcount or 0)
