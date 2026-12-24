"""The emoji reactions of members to messages: the table `reactions`."""

from __future__ import annotations

from collections.abc import Iterable

from .tables import TableGroup


class Reactions(TableGroup):
    """The table `reactions`. `Store.reactions`."""

    def add(
        self,
        *,
        chat_id: int,
        message_id: int,
        user_id: int = 0,
        name: str = "",
        old_emoji: str = "",
        new_emoji: str = "",
        ts: int = 0,
    ) -> None:
        """Record one reaction change. Removals land here with an empty new_emoji."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO reactions"
                " (chat_id, message_id, user_id, name, old_emoji, new_emoji, ts)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    int(chat_id),
                    int(message_id),
                    int(user_id),
                    name[:64],
                    old_emoji[:64],
                    new_emoji[:64],
                    self._clock.now(ts or None),
                ),
            )
            self._commit()

    def for_message(self, chat_id: int, message_id: int) -> list[dict]:
        """Every recorded change on one message, oldest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT user_id, name, old_emoji, new_emoji, ts"
                " FROM reactions WHERE chat_id = ? AND message_id = ?"
                " ORDER BY id",
                (int(chat_id), int(message_id)),
            ).fetchall()
        return [dict(row) for row in rows]

    def totals(self, since: int) -> list[dict]:
        """How many of each emoji landed, newest window first.

        Read this from /stats to see which way the group leans without paying a
        single model token for it.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT new_emoji AS emoji, COUNT(*) AS n FROM reactions"
                " WHERE ts >= ? AND new_emoji <> ''"
                " GROUP BY new_emoji ORDER BY n DESC LIMIT 20",
                (int(since),),
            ).fetchall()
        return [dict(row) for row in rows]

    def counts_for_messages(
        self, chat_id: int, message_ids: Iterable[int]
    ) -> dict[int, list[tuple[str, int]]]:
        """Aggregate active reactions for a batch of messages in one query.

        Returns {message_id: [(emoji, count), ...]} sorted by count DESC.
        Only the user's latest reaction state on each message is counted.
        """
        clean_ids = [int(mid) for mid in message_ids if mid and int(mid) > 0]
        if not clean_ids:
            return {}
        placeholders = ",".join("?" for _ in clean_ids)
        query = f"""
            WITH latest AS (
                SELECT message_id, user_id, new_emoji,
                       ROW_NUMBER() OVER (
                           PARTITION BY message_id, user_id ORDER BY id DESC
                       ) AS rn
                FROM reactions
                WHERE chat_id = ? AND message_id IN ({placeholders})
            )
            SELECT message_id, new_emoji AS emoji, COUNT(*) AS cnt
            FROM latest
            WHERE rn = 1 AND new_emoji <> ''
            GROUP BY message_id, new_emoji
            ORDER BY cnt DESC, new_emoji
        """
        with self._lock:
            rows = self._conn.execute(query, (int(chat_id), *clean_ids)).fetchall()
        res: dict[int, list[tuple[str, int]]] = {}
        for r in rows:
            mid = int(r["message_id"])
            res.setdefault(mid, []).append((str(r["emoji"]), int(r["cnt"])))
        return res
