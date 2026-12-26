"""The summaries of a chat: the table `summaries`.

`latest` goes to a prompt: it hides the summaries that have a name of a /forgetme member.
"""

from __future__ import annotations

from ..names import mask_muted
from .forgetme import Forgetme
from .tables import Shared, TableGroup


class Summaries(TableGroup):
    """The table `summaries`. `Store.summaries`."""

    def __init__(self, shared: Shared, forgetme: Forgetme) -> None:
        super().__init__(shared)
        self._forgetme = forgetme

    def latest(
        self,
        chat_id: int,
        limit: int = 3,
        since_ts: float | int = 0,
        after_message_id: int = 0,
        *,
        muted: tuple[str, ...] = (),
    ) -> list[dict]:
        """Recent historical conversation summaries for this chat, newest first; supports since_ts and after_message_id filters.

        A summary that has the name of a /forgetme member is left out.
        """
        if not chat_id or limit <= 0:
            return []
        where, args = "chat_id = ?", [chat_id]
        if after_message_id > 0:
            where, args = where + " AND from_message_id > ?", [*args, int(after_message_id)]
        if since_ts > 0:
            where, args = where + " AND ts > ?", [*args, int(since_ts)]

        def fetch(n: int) -> list:
            with self._lock:
                return self._conn.execute(
                    "SELECT id, from_message_id, upto_message_id, day, text,"
                    f" row_count, source_chars, ts FROM summaries WHERE {where}"
                    " ORDER BY upto_message_id DESC LIMIT ?",
                    (*args, n),
                ).fetchall()

        # A summary has no member as its source; one that names a /forgetme member is left out.
        rows = self._forgetme.first_without(fetch, int(limit), "text", read="latest_summaries", chat_id=chat_id)
        # Filter on the original first. A mask must never hide a match for /forgetme.
        result = [dict(r) for r in rows]
        if muted:
            for row in result:
                row["text"] = mask_muted(row["text"], muted)
        return result

    def add(
        self,
        chat_id: int,
        from_message_id: int,
        upto_message_id: int,
        day: str,
        text: str,
        row_count: int,
        source_chars: int,
    ) -> bool:
        """Write a summary row. Silently ignores if upto_message_id has already been recorded."""
        body = (text or "").strip()
        if not chat_id or not body:
            return False
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO summaries (chat_id, from_message_id,"
                " upto_message_id, day, text, row_count, source_chars, ts)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(chat_id),
                    int(from_message_id),
                    int(upto_message_id),
                    (day or "")[:16],
                    body[:2000],
                    int(row_count),
                    int(source_chars),
                    self._clock.now(),
                ),
            )
            self._commit()
            return bool(cur.rowcount)
