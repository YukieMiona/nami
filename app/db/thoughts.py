"""Her open notes: the table `thoughts` (what she may want to bring up).

The writes are private: only app/notes.py calls them. The read `open` hides the notes
from members who used /forgetme, and the notes that have the name of one.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..trace import trace
from .tables import Shared, TableGroup, not_opted_out


class Thoughts(TableGroup):
    """The table `thoughts`. `Store.thoughts`."""

    OPEN_MAX = 20
    # Notes for a later time (`due_at`) that can wait in one chat.
    WAITING_MAX = 5
    MAX_PASSES = 4

    def __init__(self, shared: Shared, without_forgotten: Callable[..., list]) -> None:
        super().__init__(shared)
        # `Forgetme.first_without`: the first rows that do not have the name of a /forgetme member.
        self._without_forgotten = without_forgotten

    def _add(
        self,
        chat_id: int,
        text: str,
        *,
        motivation: int,
        source_user_id: int = 0,
        hours: int = 24,
        due_at: int = 0,
        now: float | None = None,
    ) -> int:
        """Keep something that she may want to bring up. Returns 0 for a repeat or a full list.

        With `due_at` in the future the note waits: `open` hides it until then,
        and `hours` counts from that time. At most WAITING_MAX notes wait in a chat.
        """
        ts = self._clock.now(now)
        due = int(due_at) if int(due_at) > ts else 0
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(status = 'open' AND expires_at > ?), 0) AS total,"
                " COALESCE(SUM(text = ? AND (created_at > ? OR (status = 'open' AND expires_at > ?))), 0) AS same,"
                " COALESCE(SUM(status = 'open' AND due_at > ?), 0) AS waiting FROM thoughts WHERE chat_id = ?",
                (ts, text, ts - 86400, ts, ts, int(chat_id)),
            ).fetchone()
            # `same` looks back one day, so an ended thought does not return at once. A note
            # that is still open, or still waits for its time (up to 7 days), is also a repeat.
            if row["same"] or row["total"] >= self.OPEN_MAX:
                reason = "duplicate" if row["same"] else "open_limit"
                trace("proactive", "Note refused", chat=chat_id, reason=reason, count=row["total"])
                return 0
            if due and row["waiting"] >= self.WAITING_MAX:
                trace("proactive", "Note refused", chat=chat_id, reason="waiting_limit", waiting=row["waiting"])
                return 0
            cur = self._conn.execute(
                "INSERT INTO thoughts (chat_id, text, motivation, source_user_id, created_at, expires_at, due_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (int(chat_id), text, int(motivation), int(source_user_id), ts, (due or ts) + int(hours) * 3600, due),
            )
            self._commit()
            return int(cur.lastrowid or 0)

    def open(self, chat_id: int, *, now: float | None = None, limit: int = 3) -> list[dict]:
        """What is on her mind now, strongest first, hiding /forgetme members.

        A note from a /forgetme member, or a note that has the name of one, is left out.
        A note for a later time (`due_at`) is not here before that time.
        """
        ts = self._clock.now(now)

        def fetch(n: int) -> list:
            with self._lock:
                return self._conn.execute(
                    "SELECT id, text, motivation, passes, source_user_id FROM thoughts"
                    f" WHERE chat_id = ? AND status = 'open' AND expires_at > ? AND due_at <= ?{not_opted_out()}"
                    " ORDER BY motivation DESC, created_at DESC, id DESC LIMIT ?",
                    (int(chat_id), ts, ts, n),
                ).fetchall()

        rows = self._without_forgotten(fetch, max(1, int(limit)), "text", read="thoughts_open", chat_id=chat_id)
        return [dict(r) for r in rows]

    def _said(self, thought_id: int, *, now: float | None = None) -> bool:
        """Close the note as said. Its `expires_at` becomes the time it was said (a closed note has no other use
        for it), so `_said_of_member` can look back from that time. True when the note was open."""
        ts = self._clock.now(now)
        with self._lock:
            cur = self._conn.execute(
                "UPDATE thoughts SET status = 'said', expires_at = MIN(expires_at, ?) WHERE id = ? AND status = 'open'",
                (ts, int(thought_id)),
            )
            self._commit()
            return bool(cur.rowcount)

    # The most notes that one check of a topic reads.
    TOPIC_ROWS = 20

    def _member_notes(self, chat_id: int, source_user_id: int, status: str, since: float = 0) -> list[dict]:
        """Notes of one member in one chat with `status`, for the topic check of `notes`.

        Only plain notes: no note for a later time (`due_at`). The callers ask only for a member (> 0). A note of a /forgetme
        member, or a note with the name of one, is left out: the text can go to Jev. The caller holds no lock.
        """
        def fetch(n: int) -> list:
            with self._lock:
                return self._conn.execute(
                    "SELECT id, text FROM thoughts WHERE chat_id = ? AND source_user_id = ? AND status = ?"
                    f" AND due_at = 0 AND expires_at > ?{not_opted_out()} ORDER BY id DESC LIMIT ?",
                    (int(chat_id), int(source_user_id), status, int(since), n),
                ).fetchall()

        rows = self._without_forgotten(fetch, self.TOPIC_ROWS, "text", read="thoughts_topic", chat_id=chat_id)
        return [dict(r) for r in rows]

    def _topic_of(self, thought_id: int, *, now: float | None = None) -> dict | None:
        """For a note that she just said: its chat, its text, the names of the members of the chat, and the open
        notes of the same member in the chat (`others`). None for a note that has no member, that waited for a
        later time, or that has the name of a /forgetme member. The others leave out the same notes as
        `_member_notes`, so a /forgetme member gives no others."""
        with self._lock:
            row = self._conn.execute(
                "SELECT chat_id, text, source_user_id, due_at FROM thoughts WHERE id = ?",
                (int(thought_id),),
            ).fetchone()
        if row is None or int(row["source_user_id"]) <= 0 or int(row["due_at"]):
            return None
        if not self._without_forgotten(lambda n: [row], 1, "text", read="thoughts_topic", chat_id=row["chat_id"]):
            return None
        chat_id = int(row["chat_id"])
        others = [
            r for r in self._member_notes(chat_id, int(row["source_user_id"]), "open", self._clock.now(now))
            if int(r["id"]) != int(thought_id)
        ]
        return {"chat_id": chat_id, "text": str(row["text"]), "names": self._member_names(chat_id), "others": others}

    def _said_of_member(
        self, chat_id: int, source_user_id: int, *, hours: int = 24, now: float | None = None
    ) -> tuple[frozenset[str], list[dict]]:
        """The names of the members of the chat, and the notes of one member in the chat that she said in the
        last `hours` hours (`_member_notes`)."""
        since = self._clock.now(now) - int(hours) * 3600
        rows = self._member_notes(chat_id, source_user_id, "said", since)
        return (self._member_names(int(chat_id)) if rows else frozenset()), rows

    def _member_names(self, chat_id: int) -> frozenset[str]:
        """The display names and usernames of the members of `chat_id` (table `profiles`), lower case.

        For the topic rule of `notes`: a shared name is not a shared topic, and Jev gets no name.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT name, username FROM profiles WHERE chat_id = ?", (int(chat_id),)
            ).fetchall()
        return frozenset(
            str(value).strip().lower() for r in rows for value in (r["name"], r["username"]) if str(value or "").strip()
        )

    def _drop_chat(self, chat_id: int) -> int:
        """A context reset ends the notes that would bring the old topic back. Returns their count.

        A note for a time (`due_at`) stays: it belongs to that time and to the person who has the exam, not to the talk
        that ends now, and each member of a chat can start a new topic."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE thoughts SET status = 'dropped' WHERE chat_id = ? AND status = 'open' AND due_at = 0", (int(chat_id),)
            )
            self._commit()
            return int(cur.rowcount or 0)

    def _passed(self, thought_id: int) -> tuple[int, str] | None:
        """She looked at this and said nothing. After enough passes she lets it go.

        Returns (passes, status) after the change, or None when the note was not open."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE thoughts SET passes = passes + 1,"
                " status = CASE WHEN passes + 1 >= ? THEN 'dropped' ELSE status END"
                " WHERE id = ? AND status = 'open'",
                (self.MAX_PASSES, int(thought_id)),
            )
            changed = bool(cur.rowcount)
            self._commit()
            if not changed:
                return None
            row = self._conn.execute("SELECT passes, status FROM thoughts WHERE id = ?", (int(thought_id),)).fetchone()
        return (int(row["passes"]), str(row["status"])) if row else None

    def _purge_old(self) -> int:
        """Delete thoughts that ended or expired more than 7 days ago.

        A said note records its end in expires_at. Dropped notes have no end time and keep the creation cutoff.
        """
        cutoff = self._clock.now() - 7 * 86400
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM thoughts WHERE expires_at < ? OR (status NOT IN ('open', 'said') AND created_at < ?)",
                (cutoff, cutoff),
            )
            self._commit()
            return int(cur.rowcount or 0)

    def delete_of_members(self, member_match: str, params: tuple[Any, ...]) -> int:
        """Delete the notes whose source_user_id matches `member_match` (the end of a /forgetme).

        The caller holds `Store.transaction()`, which commits. Returns the count.
        """
        with self._lock:
            cur = self._conn.execute(f"DELETE FROM thoughts WHERE source_user_id {member_match}", params)
            return int(cur.rowcount or 0)
