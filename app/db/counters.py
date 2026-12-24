"""The named counters of a chat: the table `counters`."""

from __future__ import annotations

from .tables import TableGroup


class Counters(TableGroup):
    """The table `counters`. `Store.counters`."""

    def bump(self, chat_id: int, name: str, step: int = 1) -> int:
        with self._lock:
            self._conn.execute(
                "INSERT INTO counters (chat_id, name, value) VALUES (?, ?, ?)"
                " ON CONFLICT (chat_id, name) DO UPDATE SET value = counters.value + ?",
                (chat_id, name, step, step),
            )
            self._commit()
            return self.get(chat_id, name)

    def get(self, chat_id: int, name: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM counters WHERE chat_id = ? AND name = ?",
                (chat_id, name),
            ).fetchone()
        return int(row["value"]) if row else 0

    def set(self, chat_id: int, name: str, value: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO counters (chat_id, name, value) VALUES (?, ?, ?)"
                " ON CONFLICT (chat_id, name) DO UPDATE SET value = ?",
                (chat_id, name, value, value),
            )
            self._commit()

    def advance(self, chat_id: int, key: str, value: int) -> int:
        """Advance counter monotonically to at least value, ensuring non-decreasing sequence."""
        with self._lock:
            cur = self.get(chat_id, key)
            if int(value) > cur:
                self.set(chat_id, key, int(value))
                return int(value)
            return cur
