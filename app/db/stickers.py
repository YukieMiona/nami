"""Her stickers and GIFs: the tables `stickers`, `sticker_chats` and `sticker_sends`.

A sticker that Telegram refused is recorded in `plans` (kind `bad_stickers`), so it is not added again. What a member told
her about a sticker is there too (kind STICKER_NOTE), as the slang of a chat.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from typing import Any

from .forgetme import Forgetme
from .plans import Plans
from .schema import STICKER_TAG_MAX_TRIES
from .tables import Shared, TableGroup, not_opted_out

# The sticker_chats chat ID of a sticker that every chat can use (STICKER_SETS, and old rows).
STICKER_ALL_CHATS = 0
# The `plans` kind of what a member told her about a sticker. The key is `<chat ID>:<unique ID>` (STICKER_ALL_CHATS: an owner
# told her, for each chat), `payload` the text and `source` the ID of the member.
STICKER_NOTE = "sticker_note"
# A chat reuses only the stickers and GIFs seen in it, and those of every chat. The one value is the chat ID.
_SAME_ORIGIN = (
    " AND EXISTS (SELECT 1 FROM sticker_chats sc WHERE sc.unique_id = stickers.unique_id"
    f" AND sc.chat_id IN (?, {STICKER_ALL_CHATS}))"
)


class Stickers(TableGroup):
    """The tables `stickers`, `sticker_chats` and `sticker_sends`. `Store.stickers`."""

    def __init__(self, shared: Shared, plans: Plans, forgetme: Forgetme) -> None:
        super().__init__(shared)
        self._plans = plans
        self._forgetme = forgetme

    def notes(self, chat_id: int) -> dict[str, str]:
        """What she was told about stickers, by unique ID: in `chat_id`, and by an owner for each chat (this one wins).

        Without the notes of members who used /forgetme, and without the ones that name such a member."""
        found: dict[str, str] = {}
        with self._lock:
            for scope in (int(chat_id), STICKER_ALL_CHATS):
                start = f"{scope}:"
                rows = self._conn.execute(
                    "SELECT substr(key, ?) AS unique_id, payload FROM plans WHERE kind = ? AND substr(key, 1, ?) = ?"
                    + not_opted_out(column="CAST(source AS INTEGER)"),
                    (len(start) + 1, STICKER_NOTE, len(start), start),
                ).fetchall()
                rows = self._forgetme.drop_rows(rows, "payload", read="sticker_notes", chat_id=int(chat_id))
                found.update((row["unique_id"], row["payload"]) for row in rows)
        return found

    def set_note(self, unique_id: str, text: str, *, user_id: int, chat_id: int = STICKER_ALL_CHATS) -> None:
        """Keep what the member `user_id` told her about a sticker, in place of an earlier note of the same scope.

        The stored lines with the earlier note get the new one: a text in a line that no row of `plans` has could not be
        found at the /forgetme of its member."""
        key = f"{int(chat_id)}:{unique_id}"
        with self._transaction():
            earlier = (self._plans.get(STICKER_NOTE, key) or {}).get("payload")
            self._plans.put(STICKER_NOTE, key, payload=text, source=str(int(user_id)))
            if earlier and earlier != text:
                self._rewrite_lines([(unique_id, earlier, text, int(chat_id))])

    def take_out_of_lines(self, member_match: str, params: tuple[Any, ...]) -> int:
        """/forgetme: the stored lines with a sticker note of these members get the keywords again. Returns their count.

        /rememberme brings back the note itself (`notes`), for the lines after it."""
        with self._transaction():
            rows = self._conn.execute(
                f"SELECT key, payload FROM plans WHERE kind = ? AND CAST(source AS INTEGER) {member_match}", (STICKER_NOTE, *params)
            ).fetchall()
            swaps = []
            for row in rows:
                scope, _, unique_id = row["key"].partition(":")
                seen = self.by_unique(unique_id) or {}
                swaps.append((unique_id, row["payload"], str(seen.get("tags") or seen.get("emoji") or "").strip(), int(scope)))
            return self._rewrite_lines(swaps)

    def _rewrite_lines(self, swaps: list[tuple[str, str, str, int]]) -> int:
        """Put new words in place of a note in the stored sticker lines, and in the quotes of them. Returns the count of rows.

        A swap is (unique ID, note, new words, scope of the note). A line is `[<label> <words> · <pack>]`
        (`media.sticker_line`): a label has no space, and a note has no `·`. A line has a note when all its words are the
        note: "cat" is not in a line with "a big cat". Also a line with these words and a different pack loses them, because a
        sticker can leave its pack and a text that a member took back must not stay. It gets no new words: they can be wrong.
        The caller holds the transaction."""
        if not swaps:
            return 0
        known: dict[tuple[int, str], dict[str, str]] = {}
        for unique_id, old, new, scope in swaps:
            known.setdefault((scope, old), {})[(self.by_unique(unique_id) or {}).get("set_name") or ""] = new

        def swapped(text: str, chat_id: int) -> str:
            label, _, rest = text.partition(" ")
            if not label.startswith("[") or not rest.endswith("]"):
                return text
            words, _, pack = rest[:-1].partition(" · ")
            for scope in (chat_id, STICKER_ALL_CHATS):
                if (scope, words) in known:
                    bits = (known[scope, words].get(pack, ""), pack)
                    return " ".join((label, " · ".join(bit for bit in bits if bit))).rstrip() + "]"
            return text

        changed = []
        for row in self._conn.execute(
            "SELECT id, chat_id, kind, text, reply_to_text FROM messages WHERE kind = 'sticker' OR substr(reply_to_text, 1, 1) = '['"
        ):
            text = swapped(row["text"], row["chat_id"]) if row["kind"] == "sticker" else row["text"]
            quote = swapped(row["reply_to_text"], row["chat_id"])
            if (text, quote) != (row["text"], row["reply_to_text"]):
                changed.append((text, quote, row["id"]))
        self._conn.executemany("UPDATE messages SET text = ?, reply_to_text = ? WHERE id = ?", changed)
        return len(changed)

    def words(self, unique_id: str, *, chat_id: int) -> str:
        """What she knows of a sticker or GIF in `chat_id`: what she was told, else its keywords ("" for none)."""
        return self.notes(chat_id).get(unique_id) or str((self.by_unique(unique_id) or {}).get("tags") or "").strip()

    def _with_notes(self, rows: Iterable[sqlite3.Row], chat_id: int) -> list[dict]:
        """`rows` as dicts, with what she was told about a sticker in place of its keywords."""
        told = self.notes(chat_id)
        return [{**dict(row), "tags": told.get(row["unique_id"]) or row["tags"]} for row in rows]

    def delete_of_members(self, member_match: str, params: tuple[Any, ...]) -> int:
        """Delete the notes whose member matches `member_match` (the end of a /forgetme).

        The caller holds `Store.transaction()`, which commits. Returns the count. The lines are read one more time: a line
        that was on its way at the /forgetme (a reply that waits, a quote) can have a note that no row names after this.
        """
        with self._lock:
            self.take_out_of_lines(member_match, params)
            cur = self._conn.execute(
                f"DELETE FROM plans WHERE kind = ? AND CAST(source AS INTEGER) {member_match}", (STICKER_NOTE, *params)
            )
            return int(cur.rowcount or 0)

    def add(
        self,
        file_id: str,
        unique_id: str,
        emoji: str,
        set_name: str,
        tags: str = "",
        kind: str = "sticker",
        chat_id: int = STICKER_ALL_CHATS,
    ) -> bool:
        """Store a sticker or GIF once, and add `chat_id` to the chats that can use it.

        Each call adds its chat, also for a sticker that the store has. STICKER_ALL_CHATS = every chat.
        Returns True only when the sticker row is new.
        """
        unique_id = (unique_id or "").strip()
        if not unique_id:
            return False
        with self._lock:
            # Verify blacklist: stickers rejected by Telegram are permanently excluded from storage.
            bad = self._conn.execute(
                "SELECT 1 FROM plans WHERE kind = 'bad_stickers' AND key = ?",
                (unique_id,),
            ).fetchone()
            if bad:
                return False
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO stickers"
                " (file_id, unique_id, kind, emoji, set_name, tags, ts)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    file_id,
                    unique_id,
                    "animation" if kind == "animation" else "sticker",
                    emoji[:16],
                    set_name[:64],
                    tags[:200],
                    self._clock.now(),
                ),
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO sticker_chats (unique_id, chat_id) VALUES (?, ?)",
                (unique_id, int(chat_id)),
            )
            self._commit()
            return cur.rowcount > 0

    def count(self, *, tagged_only: bool = False, kind: str = "") -> int:
        sql = "SELECT COUNT(*) AS n FROM stickers"
        where: list[str] = []
        args: list[object] = []
        if kind:
            where.append("kind = ?")
            args.append(kind)
        if tagged_only:
            where.append("tags <> ''")
        if where:
            sql += " WHERE " + " AND ".join(where)
        with self._lock:
            row = self._conn.execute(sql, tuple(args)).fetchone()
        return int(row["n"]) if row else 0

    def find(self, emojis: list[str], *, chat_id: int = 0) -> dict | None:
        """Pure lookup: the least recently used sticker matching any emoji.

        Only stickers seen in `chat_id`, and those of every chat, are candidates.

        Falling back to a random sticker is the policy decision of the caller.
        """
        if not emojis:
            return None
        with self._lock:
            clause = " OR ".join("emoji = ?" for _ in emojis)
            row = self._conn.execute(
                "SELECT * FROM stickers WHERE kind = 'sticker'"
                f" AND ({clause}){_SAME_ORIGIN}"
                " ORDER BY score DESC, use_count ASC, last_used ASC",
                (*emojis, int(chat_id)),
            ).fetchone()
        return self._with_notes([row], chat_id)[0] if row else None

    @staticmethod
    def _in_sets(sets: Iterable[str]) -> tuple[str, tuple[str, ...]]:
        """The SQL for "only stickers of these sets" and its values; no sets: all stickers."""
        names = tuple(str(name) for name in sets if name)
        if not names:
            return "", ()
        # Telegram reads a set name without regard to case; a stored name has the case that Telegram gives.
        return f" AND set_name COLLATE NOCASE IN ({', '.join('?' for _ in names)})", names

    def random(self, sets: Iterable[str] = (), *, chat_id: int = 0) -> dict | None:
        """One sticker by chance that `chat_id` can use; with `sets`, only from the sticker sets with these names."""
        only, names = self._in_sets(sets)
        with self._lock:
            row = self._conn.execute(
                f"SELECT * FROM stickers WHERE kind = 'sticker'{only}{_SAME_ORIGIN} ORDER BY RANDOM() LIMIT 1",
                (*names, int(chat_id)),
            ).fetchone()
        return self._with_notes([row], chat_id)[0] if row else None

    def candidates(
        self, emojis: list[str], limit: int, sets: Iterable[str] = (), *, chat_id: int = 0
    ) -> list[dict]:
        """Emoji matches first, then the least-used leftovers, capped at `limit`.

        Only stickers seen in `chat_id`, and those of every chat, are candidates.

        With `sets`, only stickers of the sticker sets with these names.
        """
        if limit <= 0:
            return []
        rows: list[sqlite3.Row] = []
        seen: set[int] = set()
        only, names = self._in_sets(sets)
        with self._lock:
            if emojis:
                clause = " OR ".join("emoji = ?" for _ in emojis)
                for row in self._conn.execute(
                    f"SELECT * FROM stickers WHERE kind = 'sticker' AND ({clause}){only}{_SAME_ORIGIN}"
                    " ORDER BY score DESC, use_count ASC, last_used ASC LIMIT ?",
                    (*emojis, *names, int(chat_id), limit),
                ).fetchall():
                    seen.add(int(row["id"]))
                    rows.append(row)
            if len(rows) < limit:
                for row in self._conn.execute(
                    f"SELECT * FROM stickers WHERE kind = 'sticker'{only}{_SAME_ORIGIN}"
                    " ORDER BY score DESC, use_count ASC, last_used ASC LIMIT ?",
                    (*names, int(chat_id), limit * 3),
                ).fetchall():
                    if len(rows) >= limit:
                        break
                    if int(row["id"]) in seen:
                        continue
                    seen.add(int(row["id"]))
                    rows.append(row)
        return self._with_notes(rows, chat_id)

    def animation_candidates(self, keywords: list[str], limit: int, *, chat_id: int = 0) -> list[dict]:
        """Group GIFs that `chat_id` can use whose cached tags mention a keyword, least-used first.

        Animations carry no `emoji` of their own — Telegram leaves it empty —
        so the tag text the vision tagger wrote is the only handle on them. No
        keyword hit deliberately means no candidates: a GIF that has nothing to
        do with the conversation reads as a misfire, not as a bonus.
        """
        if limit <= 0 or not keywords:
            return []
        clause = " OR ".join("tags LIKE ?" for _ in keywords)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM stickers WHERE kind = 'animation' AND tags <> ''"
                f" AND ({clause}){_SAME_ORIGIN}"
                " ORDER BY score DESC, use_count ASC, last_used ASC LIMIT ?",
                (*[f"%{word}%" for word in keywords], int(chat_id), limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def untagged(self, limit: int, kind: str = "", sets: Iterable[str] = ()) -> list[dict]:
        """Stickers the vision tagger has not given up on yet; with `sets`, only those of these sticker sets."""
        only, names = self._in_sets(sets)
        sql = f"SELECT * FROM stickers WHERE tags = '' AND tag_tries < ?{only}"
        args: list[object] = [STICKER_TAG_MAX_TRIES, *names]
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, tuple(args)).fetchall()
        return [dict(r) for r in rows]

    def by_unique(self, unique_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM stickers WHERE unique_id = ?", (unique_id,)
            ).fetchone()
        return dict(row) if row else None

    def prune(self, max_stickers: int = 1500, min_keep_days: int = 30) -> int:
        """Prune long-unused, low-value stickers to keep local sticker catalog compact and active.

        Tiered pruning policy:
        1. Prune unpopular zombie stickers older than min_keep_days with 0 uses and score <= 0;
        2. If total count still exceeds limit, prune oldest inactive stickers by (last_used ASC, ts ASC).
        Returns the count of deleted records.
        """
        now = self._clock.now()
        cutoff_ts = now - (min_keep_days * 86400)
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM stickers").fetchone()
            total = int(row["c"]) if row else 0
            if total <= max_stickers:
                return 0
            overflow = total - max_stickers
            # Phase 1: Prune dormant unpopular stickers.
            deleted_rows = self._conn.execute(
                "DELETE FROM stickers WHERE id IN ("
                "  SELECT id FROM stickers"
                "  WHERE ts < ? AND use_count = 0 AND score == 0"
                "  ORDER BY ts ASC LIMIT ?"
                ")",
                (cutoff_ts, overflow),
            ).rowcount
            remaining_overflow = overflow - deleted_rows
            if remaining_overflow > 0:
                # Phase 2: Prune least recently used stickers while retaining used ones.
                more_deleted = self._conn.execute(
                    "DELETE FROM stickers WHERE id IN ("
                    "  SELECT id FROM stickers"
                    "  WHERE use_count = 0"
                    "  ORDER BY last_used ASC, ts ASC LIMIT ?"
                    ")",
                    (remaining_overflow,),
                ).rowcount
                deleted_rows += more_deleted
            if deleted_rows > 0:
                self._conn.execute(
                    "DELETE FROM sticker_chats WHERE unique_id NOT IN (SELECT unique_id FROM stickers)"
                )
                self._commit()
            return deleted_rows

    def set_tags(self, sticker_id: int, tags: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE stickers SET tags = ? WHERE id = ?", (tags[:200], sticker_id)
            )
            self._commit()

    def bump_tries(self, sticker_id: int) -> int:
        """Record one failed tagging attempt and return the new total.

        Without this a sticker the model cannot describe is re-downloaded and
        re-described on every repost, forever.
        """
        with self._lock:
            self._conn.execute(
                "UPDATE stickers SET tag_tries = tag_tries + 1 WHERE id = ?",
                (int(sticker_id),),
            )
            self._commit()
            row = self._conn.execute(
                "SELECT tag_tries FROM stickers WHERE id = ?", (int(sticker_id),)
            ).fetchone()
        return int(row["tag_tries"]) if row else 0

    def undo_try(self, sticker_id: int) -> None:
        """Take back one tagging attempt that the model never saw (the image input was blind)."""
        with self._lock:
            self._conn.execute(
                "UPDATE stickers SET tag_tries = MAX(tag_tries - 1, 0) WHERE id = ?", (int(sticker_id),)
            )
            self._commit()

    def bump(self, sticker_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE stickers SET use_count = use_count + 1, last_used = ? WHERE id = ?",
                (self._clock.now(), sticker_id),
            )
            self._commit()

    def retire(self, sticker_id: int) -> bool:
        """Remove a permanently broken or expired sticker/animation from the pool and blacklist its unique_id."""
        sid = int(sticker_id or 0)
        if sid <= 0:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT unique_id FROM stickers WHERE id = ?", (sid,)
            ).fetchone()
            if row and row["unique_id"]:
                uid = str(row["unique_id"]).strip()
                if uid:
                    now_int = self._clock.now()
                    self._conn.execute(
                        "INSERT OR REPLACE INTO plans (kind, key, payload, created_at, updated_at)"
                        " VALUES ('bad_stickers', ?, '1', ?, ?)",
                        (uid, now_int, now_int),
                    )
                    self._conn.execute("DELETE FROM sticker_chats WHERE unique_id = ?", (uid,))
            cur = self._conn.execute("DELETE FROM stickers WHERE id = ?", (sid,))
            self._commit()
            return cur.rowcount > 0

    def record_send(
        self, chat_id: int, message_id: int, sticker_id: int, ts: int = 0
    ) -> bool:
        """Record the Telegram message_id associated with an outbound sticker send.

        Returns False without writing if message_id or sticker_id is invalid, avoiding orphaned feedback links.
        """
        chat_id = int(chat_id)
        message_id = int(message_id)
        sticker_id = int(sticker_id)
        if message_id <= 0 or sticker_id <= 0:
            return False
        try:
            when = int(ts)
        except (TypeError, ValueError):
            when = 0
        if when <= 0:
            when = self._clock.now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO sticker_sends (chat_id, message_id, sticker_id, ts)"
                " VALUES (?, ?, ?, ?)",
                (chat_id, message_id, sticker_id, when),
            )
            self._commit()
        return True

    def id_for_message(self, chat_id: int, message_id: int) -> int:
        """Return sticker ID sent in this message, or 0 if not found."""
        message_id = int(message_id)
        if message_id <= 0:
            return 0
        with self._lock:
            row = self._conn.execute(
                "SELECT sticker_id FROM sticker_sends"
                " WHERE chat_id = ? AND message_id = ? ORDER BY id DESC LIMIT 1",
                (int(chat_id), message_id),
            ).fetchone()
        return int(row["sticker_id"]) if row else 0

    def bump_score(self, sticker_id: int, delta: int) -> int:
        """Apply reaction feedback score delta to a sticker, returning updated score.

        Performs UPDATE then SELECT new score. Score affects candidate ranking without clamping.
        """
        with self._lock:
            self._conn.execute(
                "UPDATE stickers SET score = score + ? WHERE id = ?",
                (int(delta), int(sticker_id)),
            )
            self._commit()
            row = self._conn.execute(
                "SELECT score FROM stickers WHERE id = ?", (int(sticker_id),)
            ).fetchone()
        return int(row["score"]) if row else 0

    def score_total(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(score), 0) AS n FROM stickers"
            ).fetchone()
        return int(row["n"]) if row else 0

    def stats(self) -> dict:
        """Ledger side of the sticker loop: what went out and what came back."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS total,"
                " COALESCE(SUM(score), 0) AS score_sum,"
                " COALESCE(SUM(CASE WHEN score <> 0 THEN 1 ELSE 0 END), 0) AS scored,"
                " COALESCE(SUM(use_count), 0) AS uses"
                " FROM stickers"
            ).fetchone()
            sent = self._conn.execute("SELECT COUNT(*) AS n FROM sticker_sends").fetchone()
            reacted = self._conn.execute(
                "SELECT COUNT(*) AS n FROM sticker_sends AS s"
                " WHERE EXISTS (SELECT 1 FROM reactions AS r"
                " WHERE r.chat_id = s.chat_id AND r.message_id = s.message_id"
                " AND r.new_emoji <> '')"
            ).fetchone()
        return {
            "total": int(row["total"]) if row else 0,
            "score_sum": int(row["score_sum"]) if row else 0,
            "scored": int(row["scored"]) if row else 0,
            "uses": int(row["uses"]) if row else 0,
            "sent": int(sent["n"]) if sent else 0,
            "reacted": int(reacted["n"]) if reacted else 0,
        }
