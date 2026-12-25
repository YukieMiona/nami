"""The captions of media that a vision call already described: the table `media_cache`."""

from __future__ import annotations

from .tables import TableGroup


class MediaCache(TableGroup):
    """The table `media_cache`. `Store.media`."""

    def caption(self, unique_id: str, *, retry_after: int = 0) -> str | None:
        """A vision result already paid for, if this file has been seen.

        An empty row is a tombstone: the call ran and came back with nothing.
        `retry_after` says how long that tombstone holds, so a one-off failure
        is not remembered forever.
        """
        if not unique_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT caption, ts FROM media_cache WHERE unique_id = ?",
                (unique_id,),
            ).fetchone()
        if not row:
            return None
        caption = str(row["caption"] or "")
        if caption:
            return caption
        if retry_after > 0 and self._clock.now() - int(row["ts"] or 0) < retry_after:
            return ""
        return None

    def put_caption(self, unique_id: str, caption: str, *, max_chars: int = 600) -> None:
        """Store a caption, or an empty tombstone when nothing came back."""
        if not unique_id:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO media_cache (unique_id, caption, ts) VALUES (?, ?, ?)"
                " ON CONFLICT (unique_id) DO UPDATE SET caption = excluded.caption,"
                " ts = excluded.ts",
                (unique_id, caption[:max_chars], self._clock.now()),
            )
            self._commit()

    def size(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM media_cache").fetchone()
        return int(row["n"]) if row else 0
