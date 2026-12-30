"""The chat log: the table `messages`, the hourly counts, and the context reset of a chat.

`record` is the write of a member message and `add_her` the write of a message of hers; the insert
`_add` is private to this group. /forgetme keeps the messages of a member in the chat history
(locale key forgetme_done), so the history reads show them. The reads for a search, for another chat
or for a member page hide them with `not_opted_out("", "user_id")`. A prompt path drops the lines
of, about or to such a member with `Forgetme.drop_lines`; the rows of `_LINE_COLUMNS` have what it needs.
`visible` is the read of the last lines of a chat with that rule in it.
"""

from __future__ import annotations

import contextlib
import json
import math
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from itertools import islice, takewhile
from typing import Any, NamedTuple

from ..i18n import MEDIA_TAG_KEYS, bare_media_tags, media_tag_prefixes, template_variants
from ..names import mask_muted, name_forms, names_in_text
from .forgetme import Forgetme
from .plans import Plans
from .profiles import Profiles
from .tables import OPTED_OUT_IDS, Shared, TableGroup, not_opted_out

VISION_NOTE_MARK = " ｜ "


def is_bot_row(row: dict, bot_id: int, aliases: Iterable[str], unnamed: str) -> bool:
    """Only old rows without an account use the transcript name."""
    sender = int(row.get("user_id") or 0)
    return sender == bot_id if sender else (row.get("name") or unnamed) in aliases


def forward_kind(kind: str | None, *, store: bool = False) -> str:
    """Encode a member forward, or return the original kind of a forward. Empty for an ordinary row."""
    prefix = "member_forward:"
    if store:
        return prefix + (kind or "media")
    if kind == "own_forward":
        return kind
    return kind[len(prefix):] if kind and kind.startswith(prefix) else ""


def statement_kind(kind: str | None) -> bool:
    """A poll or a marked forward counts as activity without acting for the sender."""
    return kind != "poll" and not forward_kind(kind)


def forward_mark(row: dict) -> str:
    """Identify forwarded content without guessing who wrote it."""
    return "[forwarded] " if forward_kind(row.get("kind")) else ""


def shared_text(row: dict) -> str:
    text = str(row.get("text") or "")
    return forward_mark(row) + text if text else ""


def before_description(text: str | None, kind: str | None) -> str:
    """Media rows have no separate caption length. Only plain text and polls keep a literal separator."""
    value = text or ""
    kind = forward_kind(kind) or kind
    return value if kind in ("text", "poll") else value.partition(VISION_NOTE_MARK)[0]


def visual_description(text: str, kind: str | None) -> tuple[str, int] | None:
    """Return the media kind and the separator offset in the exact text that the reader will clip."""
    media = forward_kind(kind) or kind
    if media in ("photo", "video", "animation") and (separator := text.find(VISION_NOTE_MARK)) >= 0:
        return media, separator
    return None


def page_source_text(text: str | None, kind: str | None) -> str:
    """A member can supply a page by forwarding it, without being the author of the words."""
    kind = forward_kind(kind) or kind
    if kind not in ("text", "poll", "photo", "video", "animation", "document", "media", "voice"):
        return ""
    # Without a caption, these rows can start with a generated label, even before the description.
    # A truncated label can lack its closing bracket.
    if kind in ("animation", "media", "document") and (text or "").lstrip().startswith(media_tag_prefixes()):
        return ""
    return before_description(text, kind)


def member_parts(row: dict) -> tuple[str, str]:
    """Return the member's words and the visual description separately, even for old media rows."""
    kind, text = row.get("kind", "text"), row.get("text") or ""
    if kind in ("text", "voice"):
        return before_description(text, kind).strip(), ""
    # A forward or a poll can supply a link but is not the sender's own statement.
    if kind not in ("photo", "video", "animation", "media", "document"):
        return "", ""
    words, scene = text, ""
    if description := visual_description(text, kind):
        _, separator = description
        words, scene = text[:separator], text[separator + len(VISION_NOTE_MARK):]
    words = words.strip()
    if words.startswith("[") and words.endswith("]") and (words in bare_media_tags() or any(
        "{" in tag and words.startswith(tag.split("{", 1)[0]) and words.endswith(tag.rsplit("}", 1)[1])
        for key in (*MEDIA_TAG_KEYS, "quote_video_dur") for tag in template_variants(key)
    )):
        words = ""
    return words, scene.strip()


class ContextResetBoundary(NamedTuple):
    ts: float = 0.0
    max_id: int = 0
    # True when max_id is known, also when it is 0: a reset in an empty chat.
    by_id: bool = False

    def hides(self, row: dict[str, Any]) -> bool:
        """True if this row is from before the reset."""
        if self.by_id:
            return int(row.get("id") or 0) <= self.max_id
        return self.ts > 0 and int(row.get("ts") or 0) <= int(self.ts)


def _finite_float(raw: Any) -> float:
    """A number that is safe to use as a time. Any other value is 0."""
    try:
        value = float(raw)
    except (ValueError, TypeError, OverflowError):
        return 0.0
    return value if math.isfinite(value) and abs(value) < 2**62 else 0.0


def _message_id(raw: Any) -> int | None:
    """A valid message id, or None."""
    if isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (ValueError, TypeError, OverflowError):
        return None
    return value if 0 <= value < 2**63 else None


def _parse_context_reset(payload: str) -> tuple[float, int | None, bool]:
    """(ts, max_id, whether the max_id key is present) from a stored reset payload."""
    try:
        data = json.loads(payload)
    except (ValueError, OverflowError):
        return _finite_float(payload), None, False
    if not isinstance(data, dict):
        return _finite_float(data), None, False
    has_key = data.get("max_id") is not None
    return _finite_float(data.get("ts")), _message_id(data.get("max_id")), has_key


# The chat-line columns of a messages read, with `reply_to_user_id`: the sender of the answered message
# (`reply_to_id` is its Telegram message ID), or 0 when that message is not stored. The /forgetme rule
# of the prompt paths (`Forgetme.drop_lines`) reads it. Alias `m` is the row.
# The `reply_to_id <> 0` test is in the ON clause. Inside the subquery, SQLite 3.40 with no sqlite_stat1
# does not use idx_messages_msg_id, and each reply row scans the chat. SQLite 3.46 of the
# image uses the index in both forms; this form uses it in both versions.
# A Telegram ID below 0 is of the time before the group became a supergroup (`Store.move_group`): it joins an
# answer to its message, and a reader gets 0, because no message of the chat has it now. Such a row is `moved`.
_LINE_COLUMNS = (
    "m.id, m.user_id, m.name, m.text, m.kind, m.topic_id, MAX(m.reply_to_id, 0) AS reply_to_id, m.reply_to_name,"
    " m.reply_to_text, m.ts, MAX(m.message_id, 0) AS message_id, m.message_id < 0 AS moved, COALESCE(o.user_id, 0) AS reply_to_user_id,"
    " o.kind AS reply_to_kind FROM messages m"
    " LEFT JOIN messages o ON m.reply_to_id <> 0 AND o.id = (SELECT p.id FROM messages p"
    " WHERE p.chat_id = m.chat_id AND p.message_id = m.reply_to_id ORDER BY p.id LIMIT 1)"
)


class Messages(TableGroup):
    """The tables `messages` and `message_stats_hourly`. `Store.messages`."""

    def __init__(
        self,
        shared: Shared,
        plans: Plans,
        forgetme: Forgetme,
        profiles: Profiles,
        retention: int,
        prune_ledgers: Callable[[], None],
    ) -> None:
        super().__init__(shared)
        self._plans = plans
        self._forgetme = forgetme
        self._profiles = profiles
        self._retention = retention
        # `Store.prune_ledgers`: it caps the append-only tables of the other groups after a prune.
        self._prune_ledgers = prune_ledgers
        # Rows written since the last prune of each chat. Asking SQLite for
        # COUNT(*) on every stored message put a scan on the hot path.
        self._since_prune: dict[int, int] = {}
        self._listening: set[tuple[int, int]] = set()

    @contextlib.contextmanager
    def listening(self, chat_id: int, message_id: int) -> Iterator[None]:
        """The line of this message gets its words later (`finish_voice`): no other turn reads it before that. Only in
        memory, because no handler lives after a restart. A second delivery of the same message changes nothing."""
        key = (chat_id, message_id)
        with self._lock:
            mine = bool(message_id) and key not in self._listening and not self.has(chat_id, message_id)
            if mine:
                self._listening.add(key)
        try:
            yield
        finally:
            if mine:
                with self._lock:
                    self._listening.discard(key)

    def _waiting(self, chat_id: int, row: sqlite3.Row) -> bool:
        return (chat_id, row["message_id"]) in self._listening

    def _ready_prefix(self, chat_id: int, rows: list[sqlite3.Row]) -> list[dict]:
        """A memory or summary mark cannot pass a line whose words can still arrive."""
        ready = []
        for row in rows:
            if self._waiting(chat_id, row):
                break
            ready.append(dict(row))
        return ready

    def record(
        self,
        chat_id: int,
        user_id: int,
        name: str,
        text: str,
        username: str = "",
        kind: str = "text",
        profile: bool = True,
        once: bool = False,
        topic_id: int = 0,
        **msg_kwargs: Any,
    ) -> int:
        """Store one incoming message, bump its sender's profile, prune if due.

        The per-message write path of the chat handler as one call, so it can
        go to `run` in a single hop. Returns the new message row id. With
        `once`, a message_id that is already stored returns 0 and writes nothing.
        """
        with self._lock:
            if once and self.has(chat_id, int(msg_kwargs.get("message_id") or 0)):
                return 0
            row_id = self._add(chat_id, user_id, name, text, kind=kind, topic_id=topic_id, **msg_kwargs)
            if profile:
                self._profiles.touch(chat_id, user_id, name, username)
            if self.needs_prune(chat_id):
                self.prune(chat_id)
            return row_id

    def has(self, chat_id: int, message_id: int) -> bool:
        """True when the message of this ID is stored."""
        with self._lock:
            return message_id > 0 and self._conn.execute(
                "SELECT 1 FROM messages WHERE chat_id = ? AND message_id = ? LIMIT 1", (int(chat_id), int(message_id)),
            ).fetchone() is not None

    def is_own_forward(self, chat_id: int, message_id: int) -> bool:
        """A reply can lose the forward origin that the original message supplied."""
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM messages WHERE chat_id = ? AND message_id = ? AND kind = 'own_forward' LIMIT 1",
                (chat_id, message_id),
            ).fetchone() is not None

    def add_her(
        self,
        chat_id: int,
        bot_id: int,
        bot_name: str,
        text: str,
        kind: str = "text",
        reply_to_id: int = 0,
        reply_to_name: str = "",
        reply_to_text: str = "",
        message_id: int = 0,
        *,
        topic_id: int = 0,
    ) -> int:
        """Store one message that she sent, and return its row ID.

        The one writer of her rows: the bubbles of a reply and of a stream, her stickers, her own
        messages, an echo, a welcome and a line in another chat. Member rows go through
        `record`. The insert itself is `_add`, private to this group.
        """
        return self._add(
            chat_id, bot_id, bot_name, text, kind=kind, reply_to_id=reply_to_id, reply_to_name=reply_to_name,
            reply_to_text=reply_to_text, message_id=message_id, topic_id=topic_id,
        )

    def _add(
        self,
        chat_id: int,
        user_id: int,
        name: str,
        text: str,
        kind: str = "text",
        reply_to_id: int = 0,
        reply_to_name: str = "",
        reply_to_text: str = "",
        message_id: int = 0,
        ts: float | int | None = None,
        topic_id: int = 0,
    ) -> int:
        now = self._clock.now(ts)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO messages (chat_id, user_id, name, text, kind,"
                " reply_to_id, reply_to_name, reply_to_text, ts, message_id, topic_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    chat_id,
                    user_id,
                    name[:64],
                    text[:2000],
                    kind,
                    int(reply_to_id or 0),
                    reply_to_name[:64],
                    reply_to_text[:200],
                    now,
                    int(message_id or 0),
                    topic_id,
                ),
            )
            hour_ts = (now // 3600) * 3600
            self._conn.execute(
                "INSERT INTO message_stats_hourly (chat_id, user_id, hour_ts, name, msg_count)"
                " VALUES (?, ?, ?, ?, 1)"
                " ON CONFLICT (chat_id, user_id, hour_ts) DO UPDATE SET"
                "   name = excluded.name,"
                "   msg_count = message_stats_hourly.msg_count + 1",
                (chat_id, user_id, hour_ts, name[:64]),
            )
            self._commit()
            self._forgetme.name_written(user_id, name[:64])
            rowid = int(cur.lastrowid or 0)
            self._since_prune[chat_id] = self._since_prune.get(chat_id, 0) + 1
        return rowid

    def recent(self, chat_id: int, limit: int, *, topic_id: int | None = None) -> list[dict]:
        """Leave a voice out of other turns until its handler finishes. Later lines do not wait for it.

        With `topic_id`, the last `limit` rows of that topic, however many rows of other topics came after them."""
        with self._lock:
            cursor = self._conn.execute(
                f"SELECT {_LINE_COLUMNS} WHERE m.chat_id = ?"
                f"{'' if topic_id is None else ' AND m.topic_id = ?'} ORDER BY m.id DESC",
                (chat_id,) if topic_id is None else (chat_id, topic_id),
            )
            ready = (dict(r) for r in cursor if not self._waiting(chat_id, r))
            rows = list(islice(ready, limit if limit >= 0 else None))
        rows.reverse()
        return rows

    SPEAKER_ROWS = 300

    def speaker_names(self, chat_id: int) -> set[str]:
        """The names on the last SPEAKER_ROWS rows of the chat, hers too. Only for the parse of a line of hers: a model can
        copy `Name：text` from its prompt, and such a name must not go out. The names go to no prompt and to no member."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT name FROM (SELECT name FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?)",
                (int(chat_id), self.SPEAKER_ROWS),
            ).fetchall()
        return {str(r["name"]) for r in rows if r["name"]}

    MEMBER_HISTORY_ROWS = 50

    def member_history(self, chat_id: int, user_id: int, before_id: int) -> dict | None:
        """For the absence note: what the kept messages say about a member's return.

        ``earlier`` is the member's kept message times before row ``before_id``, newest
        first (at most MEMBER_HISTORY_ROWS), after the /reset boundary. ``first_ts`` is
        the time of row ``before_id``. ``oldest_ts`` is the chat's oldest kept message, or
        0 when a /reset hides older rows (then nothing is known before it). ``first_seen``
        is from the profile. None for a /forgetme member.
        """
        if self._forgetme.opted_out(user_id):
            return None
        boundary = self.context_reset_boundary(chat_id)
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, ts FROM messages WHERE chat_id = ? AND user_id = ? AND id < ?"
                " ORDER BY id DESC LIMIT ?",
                (int(chat_id), int(user_id), int(before_id), self.MEMBER_HISTORY_ROWS),
            ).fetchall()
            oldest = self._conn.execute(
                "SELECT id, ts FROM messages WHERE chat_id = ? ORDER BY id ASC LIMIT 1", (int(chat_id),)
            ).fetchone()
            head = self._conn.execute(
                "SELECT (SELECT ts FROM messages WHERE id = ?) AS first_ts,"
                " (SELECT COALESCE(MAX(first_seen), 0) FROM profiles WHERE chat_id = ? AND user_id = ?) AS first_seen",
                (int(before_id), int(chat_id), int(user_id)),
            ).fetchone()
        earlier = [int(r["ts"]) for r in rows if not boundary.hides(dict(r))]
        # A /reset that hides kept rows also hides what the member said before it.
        oldest_ts = 0 if oldest is None or boundary.hides(dict(oldest)) else int(oldest["ts"])
        return {
            "earlier": earlier,
            "complete": len(rows) < self.MEMBER_HISTORY_ROWS,
            "first_ts": int(head["first_ts"] or 0),
            "oldest_ts": oldest_ts,
            "first_seen": int(head["first_seen"]),
        }

    def recent_of_user(
        self, chat_id: int, user_id: int, limit: int = 12
    ) -> list[dict]:
        """Query the last N non-empty text messages sent by a member in the group (ascending by timestamp)."""
        with self._lock:
            cursor = self._conn.execute(
                f"SELECT {_LINE_COLUMNS} WHERE m.chat_id = ? AND m.user_id = ? AND trim(m.text) != ''"
                " ORDER BY m.id DESC",
                (int(chat_id), int(user_id)),
            )
            rows = list(islice((dict(r) for r in cursor if not self._waiting(chat_id, r)), max(1, int(limit))))
        rows.reverse()
        return rows

    def group_ids_seen(self, since_ts: float) -> list[int]:
        """IDs of the groups with a stored message since `since_ts`, newest first.

        IDs only (no member data), for the title lookup at startup when
        ALLOWED_CHAT_IDS=* gives no list.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT chat_id, MAX(ts) AS last FROM messages WHERE chat_id < 0 AND ts >= ?"
                " GROUP BY chat_id ORDER BY last DESC",
                (float(since_ts),),
            ).fetchall()
        return [int(r["chat_id"]) for r in rows]

    # The most rows that search reads. Production keeps about 450
    # messages per chat (418 in the busiest chat on 2026-11-09).
    SEARCH_SCAN_ROWS = 20000

    def search(
        self, chat_id: int, query: str, *, since_ts: float, after_id: int = 0, limit: int = 200
    ) -> list[dict]:
        """Messages of one chat whose text has the query (or each of its first
        3 words), newest first. For her `search_chat` tool, so the lines of, about
        or to a member who used /forgetme are hidden (`Forgetme.drop_lines`).

        The words are matched in Python with casefold(), because SQLite's
        lower() folds only ASCII (ÄPFEL would not match äpfel). The read walks
        the chat index newest first and stops at the first row older than
        `since_ts` (ids and times rise together), or after SEARCH_SCAN_ROWS.
        Only the rows with the words are read again with `_LINE_COLUMNS`, `limit` at a
        time. A row that drop_lines takes out does not use a place of `limit`.
        """
        words = " ".join(str(query or "").split())[:60].casefold().split()[:3]
        if not words:
            return []
        most = max(1, int(limit))
        kept: list[dict] = []
        with self._lock:
            cursor = self._conn.execute(
                "SELECT id, text, ts FROM messages"
                f" WHERE chat_id = ? AND id > ? AND trim(text) != ''{not_opted_out(column='user_id')}"
                " ORDER BY id DESC LIMIT ?",
                (int(chat_id), int(after_id), self.SEARCH_SCAN_ROWS),
            )
            window = takewhile(lambda r: float(r["ts"] or 0) >= float(since_ts), cursor)
            found = (int(r["id"]) for r in window if all(w in str(r["text"] or "").casefold() for w in words))
            while len(kept) < most and (ids := list(islice(found, most))):
                marks = ",".join("?" * len(ids))
                rows = self._conn.execute(
                    f"SELECT {_LINE_COLUMNS} WHERE m.id IN ({marks}) ORDER BY m.id DESC", ids
                ).fetchall()
                ready = [dict(r) for r in rows if not self._waiting(chat_id, r)]
                kept += self._forgetme.drop_lines(ready, read="search_chat", chat_id=chat_id)
        return kept[:most]

    def groups_posted_in(self, user_id: int, chat_ids: Iterable[int], since_ts: float) -> list[int]:
        """The groups in `chat_ids` where `user_id` sent a message since `since_ts`, newest first."""
        ids = [int(c) for c in chat_ids if int(c) < 0]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT chat_id, MAX(ts) AS last FROM messages WHERE user_id = ? AND ts >= ?"
                f" AND chat_id IN ({marks}){not_opted_out(column='user_id')}"
                " GROUP BY chat_id ORDER BY last DESC",
                (int(user_id), float(since_ts), *ids),
            ).fetchall()
        return [int(r["chat_id"]) for r in rows]

    def group_rows_upto_user(self, chat_id: int, user_id: int, limit: int) -> list[dict]:
        """The last `limit` messages of a group up to and including the newest one
        from `user_id` that `visible` shows, oldest first. For a private chat with that member."""
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(id) AS last FROM messages WHERE chat_id = ? AND user_id = ?",
                (int(chat_id), int(user_id)),
            ).fetchone()
            last = int(row["last"] or 0) if row else 0
            return self.visible(chat_id, limit, read="dm_groups", upto_id=last) if last else []

    def recent_rows_by_chat(
        self,
        chat_ids: Iterable[int],
        since_ts: float,
        per_chat: int,
        *,
        max_chats: int = 0,
        bot_id: int = 0,
        anchor_user: int = 0,
        anchor_rows: int = 0,
        before_ts: float = 0,
    ) -> list[tuple[int, list[dict], list[dict]]]:
        """Her other chats, for the note about them (app/across_chats.py).

        For each chat in `chat_ids` with a message since `since_ts`, the most recent
        chat first, at most `max_chats` of them (0: all): (chat ID, earlier rows, rows).
        `rows` are its last `per_chat` messages since then, oldest first. `earlier` is
        for `anchor_user`: when that member's newest message there is older than `rows`,
        the last `anchor_rows` messages up to it. With `before_ts`, `rows` has no message of that time or later.

        This read sends chat text to a prompt, so:
        - the lines that `visible` hides for /forgetme are hidden, with her own lines
          (`bot_id`) that answer such a member;
        - each chat's text from before its /reset is hidden.
        """
        ids = sorted({int(c) for c in chat_ids})
        want = max(1, int(per_chat))
        found: list[tuple[int, list[dict], list[dict]]] = []
        with self._lock:
            # The newest row of each chat first (one index step), so that only the most
            # recent chats are read in full.
            newest: list[tuple[float, int]] = []
            for chat_id in ids:
                head = self._conn.execute(
                    "SELECT ts FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT 1", (chat_id,)
                ).fetchone()
                if head is not None and float(head["ts"] or 0) >= float(since_ts):
                    newest.append((float(head["ts"] or 0), chat_id))
            newest.sort(reverse=True)
            for _, chat_id in newest:
                if max_chats and len(found) >= int(max_chats):
                    break
                boundary = self.context_reset_boundary(chat_id)
                # The IDs do not always rise with the times: a message that Telegram gave late has its own time.
                end = float(before_ts) or math.inf
                upto = 0
                if before_ts:
                    mark = self._conn.execute(
                        "SELECT MAX(id) AS last FROM messages WHERE chat_id = ? AND ts < ?", (chat_id, float(before_ts))
                    ).fetchone()
                    upto = int(mark["last"] or 0)
                rows = [
                    r
                    for r in self.visible(chat_id, want, read="other_chats", upto_id=upto, bot_id=bot_id)
                    if float(since_ts) <= float(r["ts"] or 0) < end and not boundary.hides(r)
                ]
                earlier: list[dict] = []
                if anchor_user and anchor_rows > 0:
                    mark = self._conn.execute(
                        "SELECT MAX(id) AS last FROM messages WHERE chat_id = ? AND user_id = ? AND ts >= ?",
                        (chat_id, int(anchor_user), float(since_ts)),
                    ).fetchone()
                    last = int(mark["last"] or 0) if mark else 0
                    if last and (not rows or last < int(rows[0]["id"])):
                        earlier = [
                            r
                            for r in self.visible(
                                chat_id, anchor_rows, read="other_chats", upto_id=last, bot_id=bot_id
                            )
                            if float(r["ts"] or 0) >= float(since_ts) and not boundary.hides(r)
                        ]
                if rows or earlier:
                    found.append((chat_id, earlier, rows))
        return found

    def visible(
        self, chat_id: int, limit: int, *, read: str, upto_id: int = 0, sender: int = 0, bot_id: int = 0
    ) -> list[dict]:
        """The last `limit` lines with text of a chat that a prompt or a page can show, oldest first.

        The lines of, about or to a member who used /forgetme are hidden (`Forgetme.drop_lines`);
        `read` is the name of the caller's read in its debug line. A hidden line uses no place of `limit`:
        the read goes back in the chat, at most to its oldest line. With `upto_id`, the lines up to that row.
        With `sender`, only the lines of that user. With `bot_id`, `_without_her_answers` hides more lines.
        """
        most = max(1, int(limit))
        where, args = "", [int(chat_id)]
        for column, value in (("m.id <=", upto_id), ("m.user_id =", sender)):
            if value:
                where += f" AND {column} ?"
                args.append(int(value))
        rows: list[dict] = []
        kept: list[dict] = []
        with self._lock:
            if not self._forgetme.names(shared=True):  # Nobody used /forgetme, so no line of hers answers such a member.
                bot_id = 0
            cursor = self._conn.execute(
                f"SELECT {_LINE_COLUMNS} WHERE m.chat_id = ?{where} AND trim(m.text) != '' ORDER BY m.id DESC", args
            )
            # Each step reads as many rows as all steps before it, so a long run of hidden lines takes few steps.
            # With `bot_id`, the oldest row is never her own: the line before a run of hers tells whom it answers.
            while (
                len(kept) < most or (bot_id and int(rows[0]["user_id"] or 0) == int(bot_id))
            ) and (older := cursor.fetchmany(len(rows) or most)):
                rows = [dict(r) for r in reversed(older) if not self._waiting(chat_id, r)] + rows
                kept = self._forgetme.drop_lines(
                    self._without_her_answers(rows, bot_id) if bot_id else rows, read=read, chat_id=chat_id
                )
        return kept[-most:]

    def _without_her_answers(self, rows: list[dict], bot_id: int) -> list[dict]:
        """`rows` (oldest first) without the messages of the members who used /forgetme, and without her
        own lines (`bot_id`) that answer such a member: a line of hers that comes after a hidden message and
        before the next message of a different member, that replies to that member, or that has that member's
        name. This hides more than `Forgetme.drop_lines`, which does not know the order of the lines and
        does not match a name that an active member also has. The names come from the store and not from `rows`,
        so the result does not change with the number of rows that were read."""
        hidden = {int(r[0]) for r in self._conn.execute(f"SELECT * FROM {OPTED_OUT_IDS}")}
        names = self._forgetme.names(shared=True)
        whole_names = {form for name in names for form in name_forms(name)[:1]}
        kept: list[dict] = []
        answering = False
        for row in rows:
            if int(row["user_id"] or 0) in hidden:
                answering = True
                continue
            if int(row["user_id"] or 0) == int(bot_id):
                # The name of the answered message counts only when its sender is not known (`Forgetme.drop_lines`).
                # It is a name and not a text, so also a name that `names_in_text` leaves out (1 character, "the") counts.
                answered = "" if int(row["reply_to_user_id"] or 0) else str(row["reply_to_name"] or "")
                if (
                    answering
                    or whole_names.intersection(name_forms(answered)[:1])
                    or any(names_in_text(text, names) for text in (answered, str(row["text"] or "")))
                ):
                    continue
            else:
                answering = False
            kept.append(row)
        return kept

    def recent_of_bot(
        self, chat_id: int, bot_id: int, limit: int = 5, *, with_hidden: bool = False, muted: tuple[str, ...] = ()
    ) -> list[str]:
        """Query recent text snippets sent by the bot in the chat (descending by id).

        The lines that `visible` shows. `with_hidden` gives all her lines, for a check in the code
        that she does not send a line again: a hidden line counts there, and it goes to no prompt.
        """
        if not bot_id:
            return []
        if with_hidden:
            rows = self.recent_of_user(chat_id, bot_id, limit)
        else:
            rows = self.visible(chat_id, limit, read="own_topics", sender=bot_id)
        return [mask_muted(text, muted)[:40] for r in reversed(rows) if (text := str(r["text"] or "").strip())]

    def upto(
        self, chat_id: int, after_id: int, upto_id: int, limit: int
    ) -> list[dict]:
        """Messages in range ``(after_id, upto_id]``, in ascending chronological order.

        The ``limit`` selects the oldest batch in the range. Watermark semantics
        dictate that all messages <= watermark have been processed; the watermark
        must advance monotonically upward. Selecting the newest batch would cause
        skipped gaps to be missed and permanently purged by subsequent prunes.
        Remaining messages are left for subsequent rounds.
        """
        if not chat_id or upto_id <= after_id or limit <= 0:
            return []
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_LINE_COLUMNS} WHERE m.chat_id = ? AND m.id > ? AND m.id <= ?"
                " ORDER BY m.id ASC LIMIT ?",
                (chat_id, after_id, upto_id, limit),
            ).fetchall()
            return self._ready_prefix(chat_id, rows)

    def bot_message_times(self, chat_id: int, user_id: int, since: int) -> list[int]:
        """Timestamps of every message sent by the bot in a group since the given timestamp.

        Short-window rate limiting accounts for actual outbound messages: each segment or sticker
        in a reply counts as one. Counting directly from persistent SQLite storage preserves continuity.
        """
        if not chat_id or not user_id:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts FROM messages"
                " WHERE chat_id = ? AND user_id = ? AND ts >= ? ORDER BY ts",
                (int(chat_id), int(user_id), int(since)),
            ).fetchall()
        return [int(row["ts"] or 0) for row in rows]

    def last_text(
        self,
        chat_id: int,
        exclude_ids: Iterable[int] = (),
        exclude_user_id: int = 0,
        *,
        topic_id: int = 0,
    ) -> tuple[int, str]:
        """Most recent message that has text and a recorded message_id.

        Used by callers as a fallback quote anchor when pure media messages (photos/stickers) have no body text.
        ``exclude_user_id`` passes the bot's own ID to avoid anchoring back to the bot's own previous turn.
        """
        sql = (
            "SELECT message_id, text FROM messages"
            " WHERE chat_id = ? AND topic_id = ? AND message_id > 0"
            " AND TRIM(COALESCE(text, '')) <> ''"
        )
        params: list = [chat_id, topic_id]
        skip = [int(i) for i in exclude_ids]
        if skip:
            sql += " AND id NOT IN (" + ",".join("?" for _ in skip) + ")"
            params.extend(skip)
        if exclude_user_id:
            sql += " AND user_id <> ?"
            params.append(int(exclude_user_id))
        sql += " ORDER BY id DESC LIMIT 1"
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        if row is None:
            return (0, "")
        return (int(row["message_id"]), str(row["text"] or ""))

    def anchor_labels(self, chat_id: int, message_id: int) -> tuple[str, str]:
        """Fetch author and text of an ingested message to complete the reply chain context.

        Outbound messages only record ``reply_to_id``; capturing both columns at outbound time ensures
        historical reply chains remain traceable. Anchors may reference recent conversation or older
        messages targeted via ``[[reply:#id]]``.
        """
        if message_id <= 0:
            return ("", "")
        with self._lock:
            row = self._conn.execute(
                "SELECT name, text FROM messages"
                " WHERE chat_id = ? AND message_id = ?"
                " ORDER BY id DESC LIMIT 1",
                (int(chat_id), int(message_id)),
            ).fetchone()
        if row is None:
            return ("", "")
        return (str(row["name"] or ""), str(row["text"] or ""))

    def update_text(self, row_id: int, text: str) -> None:
        """Fill in a caption that only became worth paying for later."""
        with self._lock:
            self._conn.execute(
                "UPDATE messages SET text = ? WHERE id = ?", (text[:2000], int(row_id))
            )
            self._commit()

    def finish_voice(
        self, chat_id: int, message_id: int, row_id: int, text: str, kind: str, *,
        reply_to_id: int = 0, reply_to_name: str = "", reply_to_text: str = "",
    ) -> bool:
        """Fill the line that waited for its words, and show it to each read. False: the line is gone."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE messages SET text = ?, kind = ?, reply_to_id = ?, reply_to_name = ?, reply_to_text = ?"
                " WHERE id = ? AND chat_id = ?",
                (text[:2000], kind, reply_to_id, reply_to_name[:64], reply_to_text[:200], row_id, chat_id),
            )
            self._commit()
            self._listening.discard((chat_id, message_id))
            return cur.rowcount == 1

    def mark_spoken(self, chat_id: int, message_id: int) -> None:
        """She said the words of her text `message_id` aloud too: the voice message came after the text. The row then has the
        kind of a voice message, and her prompt tells it. A second row would have the same words two times."""
        with self._lock:
            self._conn.execute(
                "UPDATE messages SET kind = 'voice' WHERE chat_id = ? AND message_id = ?", (int(chat_id), int(message_id))
            )
            self._commit()

    def update_by_message_id(
        self, chat_id: int, message_id: int, text: str
    ) -> int:
        """Update an ingested message with edited text, returning affected row count.

        Telegram edit events only provide message_id, whereas `update_text` requires database row id.
        Locates specifically by (chat_id, message_id). Returns 0 if never stored or past retention window.
        """
        clean = (text or "").strip()[:2000]
        if not chat_id or not message_id or not clean:
            return 0
        with self._lock:
            cur = self._conn.execute(
                "UPDATE messages SET text = ? WHERE chat_id = ? AND message_id = ?",
                (clean, int(chat_id), int(message_id)),
            )
            changed = int(cur.rowcount or 0)
            self._commit()
        return changed

    def count(self, chat_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        return int(row["n"]) if row else 0

    def after(self, chat_id: int, after_id: int, limit: int) -> list[dict]:
        """The oldest `limit` messages of a chat with a row id above `after_id`, oldest first.

        For the memory walk (`MemoryWorker`), which reads a backlog in chunks from its watermark.
        `recent` gives only the newest rows, so a long backlog would lose its older half.
        This read does not hide a /forgetme member: the walk moves its watermark to the last row of
        each chunk, and `MemoryWorker._extract_rows` leaves out the lines of such a member, and the lines
        that name or answer one. `reply_to_user_id`: see `_LINE_COLUMNS`.
        """
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_LINE_COLUMNS} WHERE m.chat_id = ? AND m.id > ? ORDER BY m.id ASC LIMIT ?",
                (int(chat_id), int(after_id), int(limit)),
            ).fetchall()
            return self._ready_prefix(chat_id, rows)

    def ts_of(self, message_id: int) -> float:
        """The time of the message with row id `message_id`, as a unix time; 0.0 when there is no such row.

        The memory worker waits for a pause in a group: it reads the time of the newest message here.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT ts FROM messages WHERE id = ?", (int(message_id),)
            ).fetchone()
        if not row:
            return 0.0
        try:
            return float(dict(row).get("ts") or 0)
        except (TypeError, ValueError):
            return 0.0

    def min_id(self, chat_id: int) -> int:
        """Oldest row id currently retained for a chat.

        Used to detect when rolling retention pruning has discarded historical
        messages above watermarks.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MIN(id), 0) AS n FROM messages WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
        return int(row["n"]) if row else 0

    def max_id(self, chat_id: int) -> int:
        """Newest row id for a chat.

        The rolling window deletes old rows, so this never goes backwards while
        COUNT(*) gets pinned at `retention`. Anything that tracks progress over
        time must rely on this monotonic maximum id.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS n FROM messages WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
        return int(row["n"]) if row else 0

    def count_since(self, chat_id: int, after_id: int, upto_id: int = 0) -> int:
        """Count actual messages stored for this chat between after_id and upto_id.

        Prevents global autoincrement ID jumps in other chats from skewing
        per-chat pending message counts.
        """
        with self._lock:
            if upto_id > 0:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS c FROM messages WHERE chat_id = ? AND id > ? AND id <= ?",
                    (chat_id, after_id, upto_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS c FROM messages WHERE chat_id = ? AND id > ?",
                    (chat_id, after_id),
                ).fetchone()
        return int(row["c"]) if row else 0

    @property
    def retention(self) -> int:
        """How many of the newest rows `prune` keeps per chat."""
        return self._retention

    def needs_prune(self, chat_id: int) -> bool:
        """True once the window has drifted well past its target size.

        Checking an exact multiple of some step is fragile: the count only lands
        on a multiple by luck. The count is tracked in memory because this runs
        after every stored message.
        """
        slack = max(24, self._retention // 10)
        written = self._since_prune.get(chat_id)
        if written is None:
            return self.count(chat_id) > self._retention + slack
        return written > slack

    def prune(self, chat_id: int) -> None:
        """Keep only the newest `retention` rows for a chat."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM messages WHERE chat_id = ? AND id NOT IN"
                " (SELECT id FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?)",
                (chat_id, chat_id, self._retention),
            )
            self._commit()
            self._since_prune[chat_id] = 0
            self._prune_ledgers()

    def mark_context_reset(self, chat_id: int, now: float) -> int:
        """Start a new context at `now`: the newest message of the chat is the boundary. Returns its ID."""
        with self._lock:
            max_id = self.max_id(chat_id)
            self._plans.put("chat_context_reset", str(int(chat_id)), payload=json.dumps({"ts": now, "max_id": max_id}))
            return max_id

    def context_reset_boundary(self, chat_id: int) -> ContextResetBoundary:
        """The context-reset boundary. A legacy payload with no max_id gets one saved."""
        key = str(int(chat_id))
        with self._lock:
            entry = self._plans.get("chat_context_reset", key)
            if not entry or not entry.get("payload"):
                return ContextResetBoundary()
            reset_ts, max_id, has_key = _parse_context_reset(str(entry["payload"]).strip())
            if max_id is not None:
                return ContextResetBoundary(reset_ts, max_id, True)
            if has_key or reset_ts <= 0:
                return ContextResetBoundary(reset_ts)
            inferred = self.max_id_before(chat_id, reset_ts)
            if inferred <= 0:
                return ContextResetBoundary(reset_ts)
            # The boundary is known already, so a failed save must not stop a reply.
            with contextlib.suppress(sqlite3.Error, OSError):
                self._plans.put("chat_context_reset", key, payload=json.dumps({"ts": reset_ts, "max_id": inferred}))
            return ContextResetBoundary(reset_ts, inferred, True)

    def max_id_before(self, chat_id: int, ts: float | int) -> int:
        """Query maximum message ID in group prior to given timestamp."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS n FROM messages WHERE chat_id = ? AND ts <= ?",
                (chat_id, int(ts)),
            ).fetchone()
            return int(row["n"]) if row else 0
