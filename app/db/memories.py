"""Her long-term memories: the tables `memories` and `memory_grams`, and the index `memories_fts`.

`add` writes one memory with its keys, bigrams and vector. The recall reads (`recall_dated`, `newest`,
`search_global`, `sample_of_member`, `texts`, `vectors`) can go to a prompt or to a user. Each one
hides the memories from members who used /forgetme (`not_opted_out()`, AGENTS.md rule 1), and the
memories that have a name of such a member. `unembedded` sends text to a service and uses the same
filter. Local maintenance (`dedupe`, `count`) keeps hidden rows. The vector scan reads through a read-only connection of its own.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import pathlib
import re
import sqlite3
import struct
import threading
import time
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone

try:
    from datetime import UTC
except ImportError:
    UTC = timezone.utc  # noqa: UP017 - Python 3.10 compatibility
from typing import Any, NamedTuple

from ..config import MEMORY_RECENT_FILL_MAX, recent_fill_from_env
from ..names import is_member_id, names_in_text, whole_name
from ..trace import trace
from .forgetme import Forgetme
from .profiles import Profiles
from .schema import GRAM_BATCH, GRAM_INSERT, RRF_POOL_FACTOR, RRF_POOL_FLOOR, SUPERSEDED_KEEP_DAYS
from .search import (
    as_query_text,
    avoid_clause,
    char_bigrams,
    expand_query_synonyms,
    extract_keywords,
    fts_terms,
    gram_keys,
    mem_hash,
    near_duplicate,
    near_grams,
    widen_short_query,
)
from .tables import OPTED_OUT_IDS, Shared, TableGroup, not_opted_out
from .vectors import vector_to_bytes

log = logging.getLogger("tgbot")

# After a reader error the vector scan uses the store lock, and tries the reader again after this.
_READER_RETRY_SECONDS = 600.0

# The only privacy value of a memory that a prompt can use. app/memory.py writes 'public' or 'avoid'.
_PROMPT_PRIVACY = "public"


class VectorRows(NamedTuple):
    """One page of memory vectors (`Memories.vectors`): the rows, and the seconds of the read."""

    rows: list[tuple[int, str, int, bytes]]
    read_s: float  # the read through the read-only connection, with the wait for it
    locked_s: float  # the read under the store lock (an in-memory store, or after a reader error)


def can_retire(author: int, end: int, old_author: int, old_end: int, *, bot_id: int = 0) -> bool:
    """The one rule: can the words of `author` take the place of an older near copy of `old_author`?

    A fact belongs to the one who said it. A near copy can say the opposite, so it takes the place only of
    the words of the same author, of a row with no known author (0) and of a row of hers (`bot_id`). Her own
    words take the place of her own rows only. `end` and `old_end` are the `invalid_at` of the two: a
    temporary statement never takes the place of a lasting one.
    """
    if end and not old_end:
        return False
    return author == old_author or (old_author in (0, bot_id) and author != bot_id)


def plan_dedupe_clusters(
    rows: Sequence[Any],
    *,
    threshold: float = 0.8,
    sample: int = 6,
    owners: Mapping[int, tuple[int, int]] | None = None,
    bot_id: int = 0,
    privacy_groups: list[set[int]] | None = None,
) -> tuple[list[tuple[int, int]], int, int, list[dict[str, Any]]]:
    """Cluster memory rows by bigram similarity and plan merges, holding no DB locks.

    `owners` has the source and the `invalid_at` of each row, by ID (none: one author, lasting). A cluster
    has the rows of one author. A row of another author is only retired by a direct match (`can_retire`).

    Returns:
        (plan, clusters_count, rows_in_clusters, examples)
        where plan is a list of (spoke_id, survivor_id).
    """
    data = [
        (
            int(row["id"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]),
            int(row["chat_id"] if isinstance(row, dict) or hasattr(row, "keys") else row[1]),
            str(row["content"] if isinstance(row, dict) or hasattr(row, "keys") else row[2]),
            int(row["weight"] if isinstance(row, dict) or hasattr(row, "keys") else row[3]),
            char_bigrams(str(row["content"] if isinstance(row, dict) or hasattr(row, "keys") else row[2])),
        )
        for row in rows
    ]
    owned = {item[0]: (owners or {}).get(item[0], (0, 0)) for item in data}
    parent = list(range(len(data)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    cross: list[tuple[int, int]] = []
    by_chat: dict[int, list[int]] = {}
    for i, item in enumerate(data):
        by_chat.setdefault(item[1], []).append(i)
    for idxs in by_chat.values():
        inverted: dict[str, list[int]] = {}
        for i in idxs:
            for gram in data[i][4]:
                inverted.setdefault(gram, []).append(i)
        for i in idxs:
            shared: dict[int, int] = {}
            for gram in data[i][4]:
                for j in inverted[gram]:
                    if j > i:
                        shared[j] = shared.get(j, 0) + 1
            for j, both in shared.items():
                if both < 2:
                    continue
                union_size = len(data[i][4]) + len(data[j][4]) - both
                if union_size and both / union_size >= threshold:
                    # A row of another author can match two facts that do not match each other.
                    a, b = data[i][0], data[j][0]
                    if owned[a][0] != owned[b][0]:
                        cross.append((a, b))
                    else:
                        union(i, j)

    groups: dict[int, list[int]] = {}
    for i in range(len(data)):
        groups.setdefault(find(i), []).append(i)
    plan: list[tuple[int, int]] = []
    examples: list[dict[str, Any]] = []
    for group in groups.values():
        if len(group) < 2:
            continue
        survivor_index = max(group, key=lambda i: data[i][0])
        survivor = data[survivor_index][0]
        permanent = max((data[i][0] for i in group if not owned[data[i][0]][1]), default=survivor)
        if permanent != survivor and privacy_groups is not None:
            privacy_groups.append({data[i][0] for i in group})
        for i in group:
            if i == survivor_index:
                continue
            if data[i][0] != permanent:
                plan.append((data[i][0], survivor if owned[data[i][0]][1] else permanent))
        if len(examples) < max(0, int(sample)):
            examples.append(
                {
                    "keep": survivor,
                    "drop": sorted(
                        data[i][0] for i in group if data[i][0] not in (survivor, permanent)
                    ),
                    "content": data[survivor_index][2][:80],
                }
            )
    if cross:
        # Rows arrive in ID order. Compare only direct matches between survivors, the newest row first.
        retired = {a for a, _ in plan}
        plan.extend(sorted(((a, b) for a, b in cross if a not in retired and b not in retired
                            and can_retire(*owned[b], *owned[a], bot_id=bot_id)), key=lambda pair: -pair[1]))
        if privacy_groups is not None:
            # The merge plan is complete. Only privacy can cross a link that a merge will retire.
            index = {row[0]: i for i, row in enumerate(data)}
            linked: set[int] = set()
            for a, b in cross:
                union(index[a], index[b])
                linked.add(index[a])
            mixed: dict[int, set[int]] = {find(i): set() for i in linked}
            for key, i in index.items():
                if (root := find(i)) in mixed:
                    mixed[root].add(key)
            privacy_groups.extend(mixed.values())
    clusters_count = sum(1 for group in groups.values() if len(group) > 1)
    rows_in_clusters = sum(len(group) for group in groups.values() if len(group) > 1)
    return plan, clusters_count, rows_in_clusters, examples


def _live(alias: str = "") -> str:
    """The SQL condition of a memory that a read for a prompt or a user can use.

    The row is live: it is not superseded, and it has not lapsed (`invalid_at` is 0 or later than
    now). The row is not from a member who used /forgetme (`not_opted_out()`, AGENTS.md rule 1).
    The condition has one parameter, the time now. `alias` is the table alias with its dot ("m.").
    Each such read of this module uses this condition, so a change of the rule has one place.
    """
    return f"{alias}superseded = 0 AND ({alias}invalid_at = 0 OR {alias}invalid_at > ?){not_opted_out(alias)}"


def _seen(alias: str = "") -> str:
    """The SQL value of the time of a fact: when it was observed, else when the row was written."""
    return f"COALESCE(NULLIF({alias}valid_from, 0), {alias}ts)"


def insert_grams(conn: Any, chat_id: int, content: str, memory_id: int) -> None:
    """Index one memory under the caller's lock and transaction. An empty key marks a row with no bigrams."""
    grams = gram_keys(content) or [""]
    for i in range(0, len(grams), GRAM_BATCH):
        conn.executemany(GRAM_INSERT, [(chat_id, gram, memory_id) for gram in grams[i:i + GRAM_BATCH]])


class Memories(TableGroup):
    """The tables `memories` and `memory_grams`, and the index `memories_fts`. `Store.memories`."""

    def __init__(
        self, shared: Shared, forgetme: Forgetme, profiles: Profiles, path: str, recent_fill: int | None = None
    ) -> None:
        super().__init__(shared)
        self._forgetme = forgetme
        self._profiles = profiles
        self._path = path
        # None means "read MEMORY_RECENT_FILL": scripts and tests build the
        # Store without a Settings object, and both paths must agree.
        if recent_fill is None:
            self._recent_fill = recent_fill_from_env()
        else:
            self._recent_fill = max(0, min(MEMORY_RECENT_FILL_MAX, int(recent_fill)))
        # True when the Store made the full-text index `memories_fts` (`Store._setup_fts`).
        self.fts = False
        # A read-only connection for the vector scan, opened on first use. In WAL
        # mode it reads the committed rows while the main connection writes, so the scan
        # does not take the store lock. `_reader_lock` keeps it to one thread at a time.
        self._reader: sqlite3.Connection | None = None
        # 0: try the reader. A time: do not try it before then (math.inf: never, an in-memory
        # store or a closed one).
        self._reader_retry_at = 0.0
        self._reader_lock = threading.Lock()

    def close_reader(self) -> None:
        """Close the read-only connection of the vector scan. `Store.close` calls it; no scan opens it again."""
        with self._reader_lock:
            if self._reader is not None:
                self._reader.close()
                self._reader = None
            self._reader_retry_at = math.inf

    def _scan_reader(self) -> sqlite3.Connection | None:
        """The read-only connection for the vector scan, or None (an in-memory store, or it failed).

        Call with `_reader_lock` held. After an error the scan reads through the main
        connection under the store lock, as before, for _READER_RETRY_SECONDS.
        """
        if self._reader is not None or time.monotonic() < self._reader_retry_at:
            return self._reader
        if not self._path or self._path == ":memory:" or not os.path.isfile(self._path):
            self._reader_retry_at = math.inf
            return None
        try:
            uri = pathlib.Path(self._path).resolve().as_uri() + "?mode=ro"
            # `timeout` is the busy handler (5 s), as `busy_timeout` on the main connection.
            reader = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=5.0)
            reader.row_factory = sqlite3.Row
            # A small page cache: the scan reads each row once (220 MB container, see above).
            reader.execute("PRAGMA cache_size = -4000")
        except sqlite3.Error as exc:
            self._reader_error(exc)
            return None
        self._reader = reader
        return reader

    def _reader_error(self, exc: sqlite3.Error) -> None:
        """Drop the reader after an error; the scan uses the store lock until the retry time.

        Call with `_reader_lock` held. SQLite opens lazily, so an error can come on the
        first read too (a WAL recovery, a busy or read-only file).
        """
        log.warning(
            "Vector scan reader unavailable, using the store lock for %d s: %s", int(_READER_RETRY_SECONDS), exc
        )
        if self._reader is not None:
            with contextlib.suppress(sqlite3.Error):
                self._reader.close()
            self._reader = None
        self._reader_retry_at = time.monotonic() + _READER_RETRY_SECONDS

    @property
    def recent_fill(self) -> int:
        """Configured fill count of recent memory additions for recall headroom."""
        return self._recent_fill

    def set_recent_fill(self, value: int) -> None:
        """Update the recent memory fill count clamped within valid bounds."""
        self._recent_fill = max(0, min(MEMORY_RECENT_FILL_MAX, int(value)))

    def texts(self, chat_id: int) -> list[str]:
        """Each memory text of a chat that is not superseded, also a lapsed one, without /forgetme members.

        No prompt path calls it (the tests do), so it does not use `_live()`.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT content FROM memories WHERE chat_id = ? AND superseded = 0"
                f"{not_opted_out()}"
                " ORDER BY id",
                (chat_id,),
            ).fetchall()
        return [str(r["content"]) for r in rows]

    def delete_of_members(self, member_match: str, params: tuple[Any, ...]) -> int:
        """Delete memories (and their grams) whose source_user_id matches `member_match` (the end of a /forgetme).

        A fact of another member that one of these rows had replaced comes back (`_buried_by`).
        The caller holds `Store.transaction()`, which commits. Returns how many memories were deleted.
        """
        gone = f"SELECT id FROM memories WHERE source_user_id {member_match}"
        with self._lock:
            back = self._buried_by(member_match, params)
            self._conn.execute(f"DELETE FROM memory_grams WHERE memory_id IN ({gone})", params)
            cur = self._conn.execute(f"DELETE FROM memories WHERE id IN ({gone})", params)
            for row, privacy in back:
                self._conn.execute(
                    "UPDATE memories SET superseded = 0, superseded_by = 0, privacy = ? WHERE id = ?", (privacy, row["id"])
                )
                self._index(row["chat_id"], row["content"], row["id"])
        return int(cur.rowcount or 0)

    def _buried_by(self, member_match: str, params: tuple[Any, ...]) -> list[tuple[Any, str]]:
        """The facts of other members that rows of these members had replaced, each with its privacy when it comes back.

        `can_retire` lets no member do this now. An older row can still have it, until `prune_ledgers` deletes it.
        A row stays retired when its source is not a known member (the words can be those of the member who leaves)
        or used /forgetme, when it has ended, when it is older than the retired rows that the store keeps, when its
        own member said it in other words later, and when a near copy has ended: an owner can have deleted that copy
        (`invalidate`). The row is 'avoid' when a near copy is. The caller holds the lock.
        """
        now = self._clock.now()
        rows = self._conn.execute(
            f"SELECT r.id, r.chat_id, r.content, r.source_user_id, r.invalid_at, r.privacy, d.privacy AS taker, {_seen('r.')} AS seen"
            " FROM memories r JOIN memories d ON d.id = r.superseded_by"
            f" WHERE r.superseded = 1 AND d.source_user_id {member_match} AND r.source_user_id != d.source_user_id"
            " AND r.ts >= ? AND (r.invalid_at = 0 OR r.invalid_at > ?)"
            " AND EXISTS (SELECT 1 FROM profiles p WHERE p.user_id = r.source_user_id)"
            f"{not_opted_out('r.')}",
            (*params, now - SUPERSEDED_KEEP_DAYS * 86400, now),
        ).fetchall()
        back = []
        chats: dict[int, list[tuple[Any, set[str]]]] = {}
        for row in rows:
            # The store lock is held: the bigrams of a chat are made once, for all its buried rows.
            if (chat := row["chat_id"]) not in chats:
                chats[chat] = [(other, char_bigrams(other["content"])) for other in self._conn.execute(
                    f"SELECT id, content, source_user_id, invalid_at, privacy, {_seen()} AS seen FROM memories WHERE chat_id = ?", (chat,)
                )]
            own = char_bigrams(row["content"])
            near = [other for other, grams in chats[chat] if other["id"] != row["id"] and near_grams(grams, own)]
            if any(
                0 < other["invalid_at"] <= now
                or (other["source_user_id"] == row["source_user_id"] and (other["seen"], other["id"]) > (row["seen"], row["id"]))
                for other in near
            ):
                continue
            private = "avoid" in (row["privacy"], row["taker"], *(other["privacy"] for other in near))
            back.append((row, "avoid" if private else row["privacy"]))
        return back

    def _index(self, chat_id: int, content: str, memory_id: int) -> None:
        """Index a row that is live again. A row from before the bigram index has no grams. The caller holds the lock."""
        if not self._conn.execute("SELECT 1 FROM memory_grams WHERE memory_id = ? LIMIT 1", (memory_id,)).fetchone():
            insert_grams(self._conn, chat_id, content, memory_id)

    def _retire(self, ids: Sequence[int], survivor: int) -> None:
        """`survivor` takes the place of `ids`. The caller asked `can_retire` and holds the lock.

        `superseded_by` names the survivor only when both have one author. A row that its author replaced with
        the words of another member must not come back when that member leaves (`_buried_by`).
        """
        self._conn.execute(
            "UPDATE memories SET superseded = 1, superseded_by ="
            " CASE WHEN source_user_id = (SELECT s.source_user_id FROM memories s WHERE s.id = ?) THEN ? ELSE 0 END"
            f" WHERE id IN ({', '.join('?' for _ in ids)})",
            (survivor, survivor, *ids),
        )

    def _new_owner(self, chat_id: int, memory_id: int, old_author: int) -> None:
        """The row now has the words of another member. The rows that `old_author` replaced with it stay retired
        when the new owner leaves (`_buried_by`). The caller holds the lock."""
        self._conn.execute(
            "UPDATE memories SET superseded_by = 0 WHERE chat_id = ? AND superseded = 1 AND superseded_by = ? AND source_user_id = ?"
            " AND source_user_id != (SELECT s.source_user_id FROM memories s WHERE s.id = ?)",
            (chat_id, memory_id, old_author, memory_id),
        )

    def _near_rows(self, chat_id: int, content: str) -> list[Any]:
        """The rows of a chat that are near copies of `content` and that no newer wording replaced. The caller holds the lock."""
        if len(content) < 8:
            return []
        # Candidate expansion: match pairs with >= 2 shared bigrams within initial 8 characters.
        # Enables near-duplicate detection for texts with diverse prefixes under 0.8 similarity threshold.
        # Preserves precision while expanding candidate recall window.
        head_grams = char_bigrams(re.sub(r"\s+", "", content)[:8])
        columns = f"SELECT id, content, privacy, source_user_id, invalid_at, {_seen()} AS seen FROM memories"
        if len(head_grams) >= 2:
            hits = " + ".join("(content LIKE ?)" for _ in head_grams)
            rows = self._conn.execute(
                f"{columns} WHERE chat_id = ? AND superseded = 0 AND (({hits}) >= 2)",
                (chat_id, *[f"%{g}%" for g in sorted(head_grams)]),
            ).fetchall()
        else:
            # Fallback to 8-character prefix exact matching for short strings under two bigrams.
            rows = self._conn.execute(
                f"{columns} WHERE chat_id = ? AND superseded = 0 AND substr(content, 1, 8) = ?", (chat_id, content[:8])
            ).fetchall()
        return [row for row in rows if near_duplicate(str(row["content"]), content)]

    def _hide_rows(self, rows: Iterable[Any]) -> None:
        """Give these rows the label 'avoid'. The caller holds the lock."""
        self._conn.executemany("UPDATE memories SET privacy = 'avoid' WHERE id = ?", [(row["id"],) for row in rows])

    def add(
        self,
        chat_id: int,
        content: str,
        weight: int = 0,
        observed: int = 0,
        expires_in: int = 0,
        privacy: str = "public",
        reweight: bool = True,
        embedding: Sequence[float] | bytes | None = None,
        embedding_model: str = "",
        source_user_id: int = 0,
        bot_id: int = 0,
        inferred: bool = False,
        named: bool = False,
    ) -> None:
        """Store one memory, collapsing exact and near repeats.

        A repeat of something already known bumps that row's weight instead of
        writing a second copy. When the new wording covers an older row that it
        can retire (`can_retire`: a member never replaces the fact of another
        member), the older one is flagged `superseded` and stays on disk: the
        ledger keeps its history, and recall simply stops offering the stale version.

        `observed` is when the chat happened, not when the row was written.
        Dated recall renders that timestamp as the memory's date, so dating a
        slow extraction pass to the write time would put every fact on the
        wrong day.

        `expires_in` is a lifetime in days measured from `observed`, for facts
        that stop being true on their own (a plan, a trip, a temporary state).
        Zero means the row never expires. Expiry is kept apart from
        `superseded`: replacement is about wording, expiry is about the fact.

        Privacy only ever tightens: a repeat or a rewording of an `avoid` row
        stays `avoid`, and a repeat marked `avoid` hides an existing public row
        and its near copies, whoever said them.
        A repeat of a row that expired or was superseded is a fresh statement:
        that row comes back with the new validity window instead of the repeat
        being swallowed by a copy recall no longer offers. Replays
        (`reweight=False`) and statements whose window already closed leave
        retired and replaced rows as they are.

        `source_user_id` is the sender of the message the memory came from
        (0 when unknown). Recall hides memories from members who used
        /forgetme, and `Forgetme.purge_stash` deletes them once the undo window
        has passed. `inferred`: no line was cited for the statement. `named`: the
        source is then only the member whose name is in the text, and nobody knows
        who said it. Words with no known speaker do not replace the words of a
        member, and do not bring back a wording that its member replaced.
        """
        content = " ".join(content.split())
        if not content:
            return
        content = content[:500]
        digest = mem_hash(content)
        now = self._clock.now()
        seen = int(observed) or now
        # Expiry lifespan relative to observation timestamp; 0 denotes permanent retention.
        try:
            days = int(expires_in)
        except (TypeError, ValueError):
            days = 0
        invalid_at = seen + days * 86400 if days > 0 else 0
        privacy = (privacy or "public")[:16]

        # Convert embedding to compact float32 binary format
        emb_bytes = None
        if embedding is not None:
            if isinstance(embedding, (list, tuple)):
                emb_bytes = vector_to_bytes(embedding) or None
            elif isinstance(embedding, bytes) and len(embedding) >= 4 and len(embedding) % 4 == 0:
                try:
                    floats = struct.unpack(f"{len(embedding) // 4}f", embedding)
                    if all(math.isfinite(x) for x in floats):
                        emb_bytes = embedding
                except struct.error:
                    emb_bytes = None

        with self._lock:
            # Prefer a live copy; otherwise the newest expired/superseded one.
            dup = self._conn.execute(
                f"SELECT id, privacy, invalid_at, superseded, source_user_id, source_user_id IN {OPTED_OUT_IDS} AS hidden FROM memories"
                " WHERE chat_id = ? AND (hash = ? OR content = ?)"
                " ORDER BY (superseded = 0 AND (invalid_at = 0 OR invalid_at > ?)) DESC, id DESC"
                " LIMIT 1",
                (chat_id, digest, content, now),
            ).fetchone()
            # Only an explicit source can take over a repeat, especially during the /forgetme undo window.
            # A shared ID (a channel, an anonymous admin) cannot consent, so it does not take over a hidden fact. Nor does she.
            speaker = 0 if named else int(source_user_id or 0)
            if dup is not None and (inferred or (dup["hidden"] and not is_member_id(source_user_id, bot_id))):
                source_user_id = 0
            dup_live = bool(
                dup
                and int(dup["superseded"]) == 0
                and (int(dup["invalid_at"]) == 0 or int(dup["invalid_at"]) > now)
            )
            if dup_live:
                dup_id = int(dup["id"])
                old_inv = int(dup["invalid_at"])
                # A refreshed expiring fact keeps the later window; a permanent
                # row is never turned into an expiring one, nor the reverse.
                new_inv = max(old_inv, invalid_at) if old_inv and invalid_at else old_inv
                self._conn.execute(
                    "UPDATE memories SET weight = weight + ?,"
                    " privacy = CASE WHEN ? = 'avoid' THEN 'avoid' ELSE privacy END,"
                    " invalid_at = ?,"
                    # A verified, consenting member repeating an opted-out member's fact
                    # makes it theirs, so the purge does not take their statement with it.
                    # An unattributed repeat (0) never clears an opt-out.
                    " source_user_id = CASE WHEN ? > 0"
                    f" AND ? != ? AND (source_user_id IN {OPTED_OUT_IDS} OR (? > 0 AND source_user_id = ?))"
                    f" AND ? NOT IN {OPTED_OUT_IDS}"
                    " THEN ? ELSE source_user_id END,"
                    " embedding = COALESCE(embedding, ?),"
                    " embedding_model = CASE WHEN embedding IS NULL AND ? IS NOT NULL"
                    " THEN ? ELSE embedding_model END"
                    " WHERE id = ?",
                    (
                        1 if reweight else 0,
                        privacy,
                        new_inv,
                        int(source_user_id or 0), bot_id, int(source_user_id or 0), bot_id, bot_id,
                        int(source_user_id or 0),
                        int(source_user_id or 0),
                        emb_bytes,
                        emb_bytes,
                        embedding_model[:64],
                        dup_id,
                    ),
                )
                self._new_owner(chat_id, dup_id, int(dup["source_user_id"]))
                # A member can also restate a lasting fact after a temporary change.
                transferred = bot_id and dup["source_user_id"] == bot_id and source_user_id != bot_id and self._conn.execute(
                    "SELECT 1 FROM memories WHERE id=? AND source_user_id!=?", (dup_id, bot_id)
                ).fetchone()
                restated = (
                    not old_inv and not invalid_at and source_user_id > 0 and source_user_id != bot_id
                    and not self._forgetme.opted_out(source_user_id)
                )
                if not (transferred or restated) or not reweight or (invalid_at and invalid_at <= now):
                    if privacy == "avoid":
                        self._hide_rows(self._near_rows(chat_id, content))
                    self._commit()
                    return
                if restated:
                    self._conn.execute("UPDATE memories SET valid_from=MAX(COALESCE(NULLIF(valid_from,0),ts),?) WHERE id=?", (seen, dup_id))

            # A statement whose own window already closed (a slow pass over old
            # messages) must neither resurrect a row nor retire live ones.
            new_live = invalid_at == 0 or invalid_at > now
            if dup is not None and (not reweight or not new_live):
                # Replays re-send observations that were already applied; the
                # row's retirement or replacement since then stands.
                return

            near = [row for row in self._near_rows(chat_id, content) if dup is None or row["id"] != dup["id"]] if new_live else []
            if self._unproven(speaker, dup, near, source_user_id, bot_id, now):
                if privacy == "avoid":
                    self._hide_rows(near)
                    self._commit()
                return
            # An anonymous repeat keeps the stored author when it revives a row.
            author = source_user_id or (dup["source_user_id"] if dup is not None else 0)
            # Use the stored lifetime on an exact repeat. A temporary wording cannot retire a permanent fact.
            ends = new_inv if dup_live else invalid_at
            stale = [
                int(row["id"]) for row in near
                if can_retire(author, ends, row["source_user_id"], row["invalid_at"], bot_id=bot_id)
                and not (dup_live and restated and (row["seen"] > seen or (not transferred and not row["invalid_at"])))
            ]
            # A rewording of an avoid row must not make that fact public, whoever says it.
            near_avoid = any(row["privacy"] == "avoid" for row in near)
            if near_avoid or (dup is not None and str(dup["privacy"]) == "avoid"):
                privacy = "avoid"
            if privacy == "avoid":
                self._hide_rows(near)

            if dup_live:
                new_id = dup_id
                if near_avoid:
                    self._conn.execute("UPDATE memories SET privacy='avoid' WHERE id=?", (new_id,))
            elif dup is not None:
                # Revive the expired/superseded copy as a fresh statement.
                new_id = int(dup["id"])
                self._conn.execute(
                    "UPDATE memories SET superseded = 0, superseded_by = 0, ts = ?,"
                    " valid_from = ?, invalid_at = ?, privacy = ?, weight = weight + ?,"
                    " embedding = COALESCE(?, embedding),"
                    " embedding_model = CASE WHEN ? IS NOT NULL THEN ? ELSE embedding_model END,"
                    " source_user_id = CASE WHEN ? > 0 THEN ? ELSE source_user_id END"
                    " WHERE id = ?",
                    (
                        now,
                        seen,
                        invalid_at,
                        privacy,
                        1 if reweight else 0,
                        emb_bytes,
                        emb_bytes,
                        embedding_model[:64],
                        int(source_user_id or 0),
                        int(source_user_id or 0),
                        new_id,
                    ),
                )
                self._new_owner(chat_id, new_id, int(dup["source_user_id"]))
                self._index(chat_id, content, new_id)
            else:
                cursor = self._conn.execute(
                    "INSERT INTO memories"
                    " (chat_id, content, weight, ts, hash, valid_from, invalid_at, privacy, embedding,"
                    " embedding_model, source_user_id)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        chat_id,
                        content,
                        weight,
                        now,
                        digest,
                        seen,
                        invalid_at,
                        privacy,
                        emb_bytes,
                        embedding_model[:64],
                        int(source_user_id or 0),
                    ),
                )
                new_id = int(cursor.lastrowid or 0)
                if new_id:
                    # Persist memory row and bigram inverted index atomically within the same transaction.
                    insert_grams(self._conn, chat_id, content, new_id)
            if stale and new_id:
                if dup_live:
                    marks = ", ".join("?" for _ in stale)
                    self._conn.execute(f"UPDATE memories SET weight=weight+(SELECT SUM(weight) FROM memories WHERE id IN ({marks}))"
                                       " WHERE id=?", (*stale, new_id))
                self._retire(stale, new_id)
            self._commit()

    @staticmethod
    def _unproven(speaker: int, dup: Any, near: Sequence[Any], source: int, bot_id: int, now: int) -> bool:
        """True when the row would go to a member who is not known to have said it, and who has other words on the fact.

        The member replaced this wording, or has a live near copy, which the next `dedupe` would retire for the new
        row. Only that member can change the fact. The owner of the row is `source`, else the author of the repeat.
        """
        owner = source or (dup["source_user_id"] if dup is not None else 0)
        if owner in (0, bot_id, speaker):
            return False
        return bool(dup is not None and dup["superseded"]) or any(
            row["source_user_id"] == owner and (not row["invalid_at"] or row["invalid_at"] > now) for row in near
        )

    def invalidate(self, chat_id: int, memory_id: int, at: int = 0, *, live: bool = False) -> bool:
        """Retire one memory: it stops being true from `at` onward.

        This is not the same axis as `superseded`. Superseded says a newer
        wording replaced this row; invalidation says the fact itself stopped
        holding (the trip ended, the plan changed). The row stays on disk for
        the ledger, and recall stops offering it once `at` has passed.

        `at` defaults to now; a timestamp at or below zero means now. Returns
        whether a row was actually touched, so callers can tell a real
        retirement from an unknown id. With `live`, a row that she no longer uses is not
        touched: a newer wording took its place, it lapsed, or its member used /forgetme.
        """
        try:
            when = int(at)
        except (TypeError, ValueError):
            when = 0
        if when <= 0:
            when = self._clock.now()
        with self._lock:
            cursor = self._conn.execute(
                f"UPDATE memories SET invalid_at = ? WHERE chat_id = ? AND id = ?{f' AND {_live()}' if live else ''}",
                (when, chat_id, memory_id, *((self._clock.now(),) if live else ())),
            )
            self._commit()
        return cursor.rowcount > 0

    def dedupe(
        self,
        *,
        threshold: float = 0.8,
        apply: bool = False,
        sample: int = 6,
        chat_id: int | None = None,
        bot_id: int = 0,
    ) -> dict:
        """Collapse near-duplicate memories, keeping the newest row of each cluster.

        The table grew two kinds of redundancy: the importer wrote rows straight
        into `memories` (one boilerplate line sits there 84 times), and the
        extractor keeps restating known facts in fresh words. Recall then spends
        its budget on the same fact three times. Similarity is exactly
        `near_duplicate`'s Jaccard over bigrams, so identical content scores 1.0
        and collapses too.

        Read-only unless `apply=True`. Applying sets `superseded = 1` and
        `superseded_by = <newest id>` on the older rows and folds their weights
        into the survivor, so "how often was this said" survives the merge.
        Clusters are found with a union-find over an inverted bigram index, so
        this reads the whole table once per chat. `can_retire` decides each merge, as in
        `add`: near copies of two members stay, and a label `avoid` hides both.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, chat_id, content, weight, source_user_id, invalid_at FROM memories"
                " WHERE superseded = 0 AND (? IS NULL OR chat_id = ?) ORDER BY id",
                (chat_id, chat_id),
            ).fetchall()
        privacy_groups: list[set[int]] = []
        plan, clusters, rows_in_clusters, examples = plan_dedupe_clusters(
            rows, threshold=threshold, sample=sample, privacy_groups=privacy_groups if apply else None,
            owners={r["id"]: (r["source_user_id"], r["invalid_at"]) for r in rows}, bot_id=bot_id,
        )
        merged = 0
        if apply and (plan or privacy_groups):
            now = self._clock.now()
            with self._transaction():
                # Read current labels before the first merge. A later pass cannot see retired rows.
                if privacy_groups:
                    hidden = {r[0] for r in self._conn.execute(
                        "SELECT id FROM memories WHERE privacy='avoid' AND (? IS NULL OR chat_id=?)", (chat_id, chat_id)
                    )}
                    for group in privacy_groups:
                        if not group.isdisjoint(hidden):
                            self._conn.executemany("UPDATE memories SET privacy='avoid' WHERE id=?", [(i,) for i in group - hidden])
                # A row can change while the lock is free, so each step reads it now.
                for spoke, survivor in plan:
                    pair = {r["id"]: r for r in self._conn.execute(
                        "SELECT id, weight, privacy, source_user_id, invalid_at FROM memories WHERE id IN (?, ?) AND superseded = 0",
                        (spoke, survivor),
                    )}
                    if len(pair) < 2 or 0 < pair[survivor]["invalid_at"] <= now:
                        continue
                    old, new = pair[spoke], pair[survivor]
                    if not can_retire(new["source_user_id"], new["invalid_at"], old["source_user_id"], old["invalid_at"], bot_id=bot_id):
                        continue
                    self._conn.execute("UPDATE memories SET weight = weight + ? WHERE id = ?", (old["weight"], survivor))
                    if old["privacy"] == "avoid":
                        self._hide_rows([new])
                    self._retire([spoke], survivor)
                    merged += 1
        return {
            "scanned": len(rows),
            "threshold": threshold,
            "clusters": clusters,
            "rows_in_clusters": rows_in_clusters,
            "superseded": merged if apply else len(plan),
            "applied": bool(merged),
            "examples": examples,
        }

    def list_admin(
        self, chat_id: int, limit: int = 20, offset: int = 0
    ) -> list[dict]:
        """Live memories of one chat, newest fact first, for the owner commands.

        Ordered by the date the fact was observed rather than the write time, so
        the listing matches what dated recall offers. Rows that already lapsed
        are still returned: the caller labels them, because "why is it still
        saying this" is usually about a row that is about to expire.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, content, weight, privacy,"
                " COALESCE(NULLIF(valid_from, 0), ts) AS observed, invalid_at"
                " FROM memories"
                " WHERE chat_id = ? AND superseded = 0"
                f"{not_opted_out()}"
                " ORDER BY observed DESC, id DESC LIMIT ? OFFSET ?",
                (chat_id, max(1, int(limit)), max(0, int(offset))),
            ).fetchall()
        return [dict(row) for row in rows]

    def page(self, chat_id: int, *, limit: int = 50, query: str = "") -> tuple[int, list[dict]]:
        """How many memories of a chat she can still use, and the newest of them (the memory page of the control app).

        `query`: only the memories with this text; a letter from a to z matches in both cases. Unlike
        `list_admin`, a memory that lapsed is not in the list: it is what a tap on "delete" gives.
        """
        text = re.sub(r"([\\%_])", r"\\\1", " ".join(query.split()))
        where = f" FROM memories WHERE chat_id = ? AND {_live()} AND content LIKE ? ESCAPE '\\'"
        params = (chat_id, self._clock.now(), f"%{text}%")
        with self._lock:
            total = self._conn.execute(f"SELECT COUNT(*) AS n{where}", params).fetchone()
            rows = self._conn.execute(
                f"SELECT id, content, COALESCE(NULLIF(valid_from, 0), ts) AS observed{where} ORDER BY observed DESC, id DESC LIMIT ?",
                (*params, max(1, int(limit))),
            ).fetchall()
        return int(total["n"]), [dict(row) for row in rows]

    def _like_search(
        self,
        chat_id: int,
        keys: list[str],
        limit: int,
        avoid: str = "",
        avoid_params: list[str] | None = None,
    ) -> list:
        """Keyword-overlap ranking, for the words the trigram index cannot see.

        Chinese keywords are mostly two characters, and a trigram index needs
        three, so those queries would come back empty. Counting how many keys
        each row contains still gives a real relevance order; a fact the group
        kept repeating outranks a one-off, and recency breaks the rest of the
        ties. The caller holds the lock.
        """
        clause = " OR ".join("content LIKE ?" for _ in keys)
        score = " + ".join("(content LIKE ?)" for _ in keys)
        now = self._clock.now()
        return self._conn.execute(
            "SELECT id, content, COALESCE(NULLIF(valid_from, 0), ts) AS ts,"
            " weight, (%s) AS score"
            " FROM memories"
            f" WHERE chat_id = ? AND {_live()}{avoid}"
            f" AND ({clause})"
            " ORDER BY score DESC, ts DESC LIMIT ?" % score,
            (
                *(f"%{k}%" for k in keys),
                chat_id,
                now,
                *(avoid_params or []),
                *(f"%{k}%" for k in keys),
                limit,
            ),
        ).fetchall()

    def _gram_search(
        self,
        chat_id: int,
        keys: list[str],
        limit: int,
        avoid: str = "",
        avoid_params: list[str] | None = None,
    ) -> list:
        """Bigram-inverted-index search, for the two-character keys FTS5 misses.

        `extract_keywords` returns mostly two-character Chinese words and the trigram
        tokenizer needs three, so those keys used to reach SQLite only through
        the LIKE scan in `_like_search`. This path answers them from
        `idx_memory_grams_lookup` instead: a row's score is how many distinct
        bigrams of the query it contains, and weight plus recency break the ties
        exactly as `_like_search` does. Rows come back as `sqlite3.Row` carrying
        `content`, `ts`, `weight` and `score`, so the two ranking paths are
        interchangeable for the caller.

        Grams are never deleted when a memory is superseded or expires, so the
        liveness filters below are what keep the index honest. The caller holds
        the lock; a query that cuts no bigram at all returns an empty list
        without touching SQLite.
        """
        grams = gram_keys(" ".join(keys))
        if not grams:
            return []
        marks = ", ".join("?" for _ in grams)
        return self._conn.execute(
            "SELECT m.id AS id, m.content AS content,"
            " COALESCE(NULLIF(m.valid_from, 0), m.ts) AS ts,"
            " m.weight AS weight, hit.n AS score"
            " FROM ("
            "   SELECT memory_id, COUNT(DISTINCT gram) AS n FROM memory_grams"
            f"   WHERE chat_id = ? AND gram IN ({marks})"
            "   GROUP BY memory_id"
            " ) AS hit"
            " JOIN memories m ON m.id = hit.memory_id"
            f" WHERE m.chat_id = ? AND {_live('m.')}{avoid}"
            " ORDER BY score DESC, ts DESC LIMIT ?",
            (
                chat_id,
                *grams,
                chat_id,
                self._clock.now(),
                *(avoid_params or []),
                limit,
            ),
        ).fetchall()

    def _still_live_ids(self, chat_id: int, ids: list[int]) -> set[int]:
        """The ids that are still live and not from a /forgetme member. The caller holds the lock."""
        if not ids:
            return set()
        marks = ",".join("?" * len(ids))
        rows = self._conn.execute(
            f"SELECT id FROM memories WHERE chat_id = ? AND id IN ({marks}) AND {_live()}",
            (int(chat_id), *ids, self._clock.now()),
        ).fetchall()
        return {int(r["id"]) for r in rows}

    def _rrf(
        self,
        rankings: Sequence[Sequence],
        k: int = 60,
        top: int | None = None,
    ) -> list:
        """Reciprocal-rank fusion of several rankings over the same memories.

        Every ranking is a best-first list of rows; a row's fused score is the
        sum of `1 / (k + rank)` over each ranking that returned it, with ranks
        starting at 1. Rows are matched by their `content`, so a memory that both
        the trigram index and the bigram index like is counted twice and rises
        above one that only a single path found. `k = 60` is the value from the
        original RRF paper: it damps the gap between rank 1 and rank 2, so
        agreement between the two paths outweighs either path's own order.

        The result is best-first and unique, keeping the first row object seen
        for each `content` (so the rows stay `sqlite3.Row`), truncated to `top`
        when it is given. Ties keep insertion order.
        """
        fused: dict[str, list] = {}
        for ranking in rankings:
            for rank, row in enumerate(ranking, start=1):
                key = str(row["content"])
                weight = 1.0 / (k + rank)
                entry = fused.get(key)
                if entry is None:
                    fused[key] = [weight, row]
                else:
                    entry[0] += weight
        rows = [entry[1] for entry in sorted(fused.values(), key=lambda e: -e[0])]
        if top is not None:
            rows = rows[: max(0, int(top))]
        return rows

    def _search(
        self,
        chat_id: int,
        query: str,
        keys: list[str],
        limit: int,
        exclude: Iterable[str] = (),
        vector_rows: list[dict] | None = None,
    ) -> list:
        """Relevance search over one chat's live memories.

        FTS5 ranks the terms its trigram index can see (bm25 returns a negative
        score where a smaller number means a better match, so that order is ASC,
        and the call has to name the table because an alias is not accepted);
        `_gram_search` ranks the short keys that index cannot see. Both paths
        fetch up to pool_limit candidate rows (max(limit * 3, 24)) so that items
        ranked modestly in both branches can still outscore single-branch leaders
        in reciprocal-rank fusion. The two rankings are fused with RRF, and the
        fused result is truncated to limit. When the fusion still comes up short,
        `_like_search` backfills the rest: rows whose content already came back
        from the fusion are dropped and the backfill stops at limit, so the
        result carries no duplicates and never grows past limit. Either
        retrieval path failing degrades to LIKE instead of breaking the recall.
        The caller holds the lock.
        """
        terms = fts_terms(query, keys)
        avoid, avoid_params = avoid_clause(exclude)
        # Dual-ranked RRF scoring yields 2/(60+24)=0.0238, exceeding single-engine top score 1/(60+1)=0.0164.
        # Candidate pool clamped to max(24, limit * 3) covering RRF intersection points.
        pool_limit = max(limit * RRF_POOL_FACTOR, RRF_POOL_FLOOR)
        rankings: list[list] = []
        if self.fts and terms:
            ftx_avoid, ftx_params = avoid_clause(exclude, "m.")
            match = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
            try:
                rankings.append(
                    list(
                        self._conn.execute(
                            "SELECT m.id AS id, m.content AS content,"
                            " COALESCE(NULLIF(m.valid_from, 0), m.ts) AS ts"
                            " FROM memories_fts JOIN memories m ON m.id = memories_fts.rowid"
                            f" WHERE memories_fts MATCH ? AND m.chat_id = ? AND {_live('m.')}"
                            f"{ftx_avoid}"
                            " ORDER BY bm25(memories_fts) ASC LIMIT ?",
                            (match, chat_id, self._clock.now(), *ftx_params, pool_limit),
                        ).fetchall()
                    )
                )
            except sqlite3.Error as exc:
                # The text of an FTS5 error can quote the query, and the query is chat text.
                log.warning("FTS5 query failed error=%s; LIKE is used", type(exc).__name__)
        try:
            rankings.append(
                self._gram_search(chat_id, keys, pool_limit, avoid, avoid_params)
            )
        except sqlite3.Error as exc:
            log.warning("Bigram index query failed error=%s; LIKE is used", type(exc).__name__)

        if vector_rows:
            # Scored before the caller took the lock (recall_dated). Check them again
            # under the lock: a /forgetme, a supersede or an invalidation in between hides them.
            live = self._still_live_ids(chat_id, [int(r["id"]) for r in vector_rows])
            kept = [r for r in vector_rows if int(r["id"]) in live]
            if kept:
                rankings.append(kept)
        rows = self._rrf(rankings, top=limit)
        if len(rows) < limit and keys:
            # Fallback only supplements missing items, avoiding duplicated ranking overrides.
            # Direct concatenation avoided to prevent duplicates and limit overflows.
            seen = {str(row["content"]) for row in rows}
            for row in self._like_search(chat_id, keys, limit, avoid, avoid_params):
                if len(rows) >= limit:
                    break
                content = str(row["content"])
                if content in seen:
                    continue
                seen.add(content)
                rows.append(row)
        return rows

    def vectors(
        self,
        chat_id: int,
        byte_len: int,
        *,
        model: str = "",
        exclude: Iterable[str] = (),
        before_id: int = 2**63 - 1,
        limit: int = 1000,
        now: int | None = None,
    ) -> VectorRows:
        """One page of the live memory vectors of a chat, for the recall ranking (app/recall.py).

        A row is live and is not from a member who used /forgetme (`_live()`), and its
        vector has `byte_len` bytes. With `model`, the row must have that embedding model (rows
        with no model are left out until they are indexed again). `exclude` names people that she
        must not talk about. The rows have an id below `before_id`, newest id first, at most `limit`.
        Each row is `(id, content, ts, embedding)`; `ts` is the observed date.

        It reads through the read-only connection, so it does not take the store lock; an
        in-memory store, or a reader after an error, takes the lock for this page. The rows are
        the committed ones: a write inside an open `transaction()` is not seen. The caller must not
        hold the store lock. The result also gives the time of the read and the time under the lock.
        """
        avoid, avoid_params = avoid_clause(exclude)
        # Enforce dimension and model isolation at SQLite query level:
        # 1. length(embedding) must match query vector byte size exactly.
        # 2. When model is provided, match embedding_model (or empty legacy records with matching dimensions).
        where_clauses = [
            "chat_id = ?",
            "embedding IS NOT NULL",
            "length(embedding) = ?",
            _live(),
        ]
        params: list[Any] = [chat_id, byte_len, self._clock.now(now)]

        if model:
            # Strict model isolation: require exact model match, untagged rows are excluded until re-indexed
            where_clauses.append("embedding_model = ?")
            params.append(model[:64])

        if avoid_params:
            where_clauses.append(avoid.lstrip(" AND"))
            params.extend(avoid_params)

        query_sql = (
            "SELECT id, content, COALESCE(NULLIF(valid_from, 0), ts) AS ts, embedding"
            " FROM memories"
            f" WHERE {' AND '.join(where_clauses)} AND id < ?"
            " ORDER BY id DESC LIMIT ?"
        )
        t0 = time.perf_counter()
        with self._reader_lock:
            reader = self._scan_reader()
            if reader is not None:
                try:
                    rows = reader.execute(query_sql, (*params, before_id, limit)).fetchall()
                except sqlite3.Error as exc:
                    self._reader_error(exc)
                    reader = None
        read_s = time.perf_counter() - t0
        locked_s = 0.0
        if reader is None:
            t0 = time.perf_counter()
            with self._lock:
                rows = self._conn.execute(query_sql, (*params, before_id, limit)).fetchall()
            locked_s = time.perf_counter() - t0
        return VectorRows([tuple(row) for row in rows], read_s, locked_s)

    def backfill_embeddings(
        self,
        chat_id: int,
        embeddings_map: dict[int, Sequence[float] | bytes],
        model: str = "",
    ) -> int:
        """Backfill vector embeddings for existing memory rows lacking embeddings."""
        if not embeddings_map:
            return 0
        updated = 0
        with self._lock:
            for mem_id, vec in embeddings_map.items():
                if isinstance(vec, (list, tuple)):
                    b_data = struct.pack(f"{len(vec)}f", *vec)
                else:
                    b_data = vec
                cursor = self._conn.execute(
                    "UPDATE memories SET embedding = ?, embedding_model = ? WHERE id = ? AND chat_id = ?",
                    (b_data, model[:64], mem_id, chat_id),
                )
                updated += cursor.rowcount
            if updated > 0:
                self._commit()
        return updated

    def _unembedded_filter(self, chat_id: int | None, model: str) -> tuple[str, list[int | str]]:
        clauses = [_live()]
        params: list[int | str] = [self._clock.now()]
        if chat_id is not None:
            clauses.append("chat_id = ?")
            params.append(chat_id)
        if model:
            clauses.append("(embedding IS NULL OR embedding_model != ?)")
            params.append(model[:64])
        else:
            clauses.append("embedding IS NULL")
        return " AND ".join(clauses), params

    def unembedded(
        self,
        chat_id: int | None = None,
        model: str = "",
        limit: int = 100,
        skip: Iterable[int] = (),
    ) -> list[dict]:
        """Oldest texts for the embedding service. A hidden row never takes a slot in the batch."""
        where_sql, params = self._unembedded_filter(chat_id, model)
        where_sql += " AND id NOT IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(sorted(skip)))
        size = max(1, int(limit))
        with self._lock:
            names = self._forgetme.names()
            # Check names with the same matcher as recall. Stop the cursor after `size` visible rows.
            rows = self._conn.execute(
                f"SELECT id, chat_id, content, ts FROM memories WHERE {where_sql} ORDER BY id ASC", params,
            )
            visible = []
            for row in rows:
                if names and names_in_text(row["content"], names):
                    continue
                visible.append(dict(row))
                if len(visible) == size:
                    break
            return visible

    def recall_dated(
        self,
        chat_id: int,
        query: str,
        limit: int,
        exclude: Iterable[str] = (),
        expand_with: str = "",
        allow_avoid: bool = False,
        vector_rows: list[dict] | None = None,
    ) -> list[dict]:
        """Recalled memories with the timestamp they were recorded at.

        The stamp matters: a memory saying 「明天过生日」 was written on some
        past day, and without the date the model reads 「明天」 as right now.

        Ranking is by relevance rather than recency. A second pass with fewer
        keywords widens the net; only then, and only for the last few slots,
        may the newest rows top the list up. A weak query therefore yields a
        short honest list instead of fourteen lines of noise.

        `expand_with` is the text of the message being replied to. A follow-up
        like 「嗯」 or 「+1」 carries no searchable word of its own, so the reply
        body stands in for it; a query that already yields keywords is used
        unchanged.

        `exclude` names people the bot must stay quiet about. They are dropped
        inside the queries rather than after them, so a banned row never eats
        one of the caller's slots.

        `vector_rows` are the rows of the vector leg, best first, that the recall ranking scored
        (`app.recall.recall_dated`) before this call takes the lock. None: no vector leg.
        Each row is checked again under the lock (`_still_live_ids`).
        """
        picked: list[dict] = []
        seen: set[str] = set()
        # Type fallback accommodating Quote objects passed as query text.
        query = as_query_text(query)
        extra = as_query_text(expand_with).strip()
        query = widen_short_query(query, extra)
        # A row that names a /forgetme member is left out in each leg, so that it does
        # not use a slot. The names include 用户<uid>, so the check before the names are put in works.
        forgotten = self._forgetme.names()
        left_out: set[str] = set()

        def take(rows, cap: int) -> None:
            for row in rows:
                if len(picked) >= cap:
                    return
                content = str(row["content"])
                if content in seen:
                    continue
                seen.add(content)
                if forgotten and names_in_text(content, forgotten):
                    left_out.add(content)
                    continue
                # The ID is for the debug line of the reply context; the prompt reads `content` and `ts`.
                picked.append({"id": int(row["id"] or 0), "content": content, "ts": int(row["ts"] or 0)})

        keys = extract_keywords(query)
        with self._lock:
            if keys or vector_rows is not None:
                take(
                    self._search(chat_id, query, keys, limit, exclude, vector_rows=vector_rows),
                    limit,
                )
            if len(picked) < limit and len(keys) > 2:
                take(
                    self._search(chat_id, query, keys[:2], limit, exclude),
                    limit,
                )
            if len(picked) < limit:
                syn_terms = expand_query_synonyms(query)
                for syn in syn_terms:
                    if len(picked) >= limit:
                        break
                    syn_keys = extract_keywords(syn)
                    if syn_keys:
                        take(
                            self._search(chat_id, syn, syn_keys, limit, exclude),
                            limit,
                        )
            # Second-pass quoted query expansion deliberately avoided to prevent off-topic inflation.
            # Short queries are expanded via widen_short_query while long queries remain focused.
            # Long queries maintain exact term constraints without extraneous expansion.
            # Return empty list on zero hits to allow callers to utilize sliding window context.
            # Avoid injecting unverified memories into prompt context.
            room = min(limit, len(picked) + self._recent_fill) if picked else 0
            if len(picked) < room:
                take(
                    self._newest_live(chat_id, self._recent_fill, exclude, public_only=not allow_avoid),
                    room,
                )
        if left_out:
            trace("prompt", "Texts left out for a /forgetme name", read="recall_dated", chat=chat_id, count=len(left_out))
        out = picked[:limit]
        if not allow_avoid:
            # Privacy gate: a prompt gets only rows with the privacy value 'public' (_PROMPT_PRIVACY).
            # The search paths above do not filter on privacy, so this drops the other rows here.
            with self._lock:
                avoid_rows = {
                    r[0] for r in self._conn.execute(
                        "SELECT content FROM memories WHERE chat_id = ? AND privacy != ?",
                        (chat_id, _PROMPT_PRIVACY)
                    ).fetchall()
                }
            if avoid_rows:
                out = [item for item in out if str(item.get("content", "")) not in avoid_rows]

        for item in out:
            if "content" in item:
                item["content"] = self._profiles.resolve_uid_mentions(chat_id, str(item["content"]))
        return out

    def _newest_live(
        self,
        chat_id: int,
        limit: int,
        exclude: Iterable[str] = (),
        *,
        public_only: bool = True,
        by_observed: bool = False,
    ) -> list:
        """The newest live memories of one chat, as a prompt can use them.

        The rows of `_live()`: not superseded, not lapsed, and not from a member who used
        /forgetme. With `public_only` the row must also have
        the privacy value 'public'. `exclude` names people that she must not talk about.
        The order is the newest row id first; with `by_observed`, the newest observed date
        first (`COALESCE(valid_from, ts)`), then the row id. The caller holds the lock.
        """
        avoid, avoid_params = avoid_clause(exclude)
        privacy = " AND privacy = ?" if public_only else ""
        order = "COALESCE(NULLIF(valid_from, 0), ts) DESC, id DESC" if by_observed else "id DESC"
        return self._conn.execute(
            "SELECT id, content, COALESCE(NULLIF(valid_from, 0), ts) AS ts"
            " FROM memories"
            f" WHERE chat_id = ? AND {_live()}{privacy}{avoid}"
            f" ORDER BY {order} LIMIT ?",
            (
                chat_id,
                self._clock.now(),
                *((_PROMPT_PRIVACY,) if public_only else ()),
                *avoid_params,
                max(0, int(limit)),
            ),
        ).fetchall()

    def newest(self, chat_id: int, limit: int, exclude: Iterable[str] = ()) -> list[str]:
        """The newest memories of one chat that a reply can use, for a prompt with no query.

        The rows pass the same rule as the recent fill of :meth:`recall_dated`: live, not
        from a /forgetme member, privacy 'public', and no name from `exclude`. The newest
        observed fact comes first. A row that names a /forgetme member is left out.
        The text has its user placeholders resolved, so a caller
        must check muted names again (persona.mentions_muted), as the reply path does.
        Her first message in a chat uses this read (app/proactive.py).
        """
        if not chat_id or limit <= 0:
            return []
        exclude = tuple(exclude)

        def fetch(n: int) -> list:
            with self._lock:
                return self._newest_live(chat_id, n, exclude, public_only=True, by_observed=True)

        rows = self._forgetme.first_without(fetch, int(limit), "content", read="newest_memories", chat_id=chat_id)
        return [self._profiles.resolve_uid_mentions(chat_id, str(row["content"])) for row in rows]

    def recall(
        self,
        chat_id: int,
        query: str,
        limit: int,
        exclude: Iterable[str] = (),
    ) -> list[str]:
        """Plain-text view of :meth:`recall_dated`."""
        return [
            row["content"]
            for row in self.recall_dated(chat_id, query, limit, exclude=exclude)
        ]

    def count(self, chat_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM memories WHERE chat_id = ?"
                " AND superseded = 0",
                (chat_id,)
            ).fetchone()
        return int(row["n"]) if row else 0

    def search_global(
        self,
        query: str,
        limit: int = 10,
        offset: int = 0,
        chat_id: int | None = None,
        *,
        public_only: bool = False,
    ) -> list[dict]:
        """Search memories by keywords, preserving historical search semantics.

        Shared search endpoints must pass public_only=True to return only non-expired public records.
        Filtered before pagination. invalid_at=0 indicates permanent validity.
        """
        q = (query or "").strip().lower()
        if not q:
            return []
        term = f"%{q}%"
        limit_v = max(1, min(50, limit))
        offset_v = max(0, offset)
        # With `public_only` (each caller in app/): the rows of `_live()` that are public. Without it:
        # also a lapsed row or a row that is not public, never a row of a /forgetme member.
        rule = f"{_live()} AND privacy = 'public'" if public_only else f"superseded = 0{not_opted_out()}"
        rule_params: tuple[int, ...] = (self._clock.now(),) if public_only else ()
        scope_clause = ""
        scope_params: tuple[int, ...] = ()
        if chat_id is not None and chat_id != 0:
            scope_clause = "chat_id = ? AND "
            scope_params = (chat_id,)
        sql = (
            "SELECT id, chat_id, content, ts, weight FROM memories"
            f" WHERE {scope_clause}lower(content) LIKE ? AND {rule}"
            " ORDER BY id DESC LIMIT ? OFFSET ?"
        )
        params = (*scope_params, term, *rule_params)
        # The results go to members (the inline search): a row that names a /forgetme member is
        # left out. The rows are left out before the page is cut, so `offset` counts the
        # rows that are kept, and a page is short only at the end of the results.
        if not self._forgetme.names():
            with self._lock:
                rows = self._conn.execute(sql, (*params, limit_v, offset_v)).fetchall()
        else:
            kept: list = []
            raw_pos = 0
            batch = 200
            while len(kept) < offset_v + limit_v:
                with self._lock:
                    chunk = self._conn.execute(sql, (*params, batch, raw_pos)).fetchall()
                raw_pos += len(chunk)
                kept += self._forgetme.drop_rows(chunk, "content", read="search_memories_global", chat_id=chat_id or 0)
                if len(chunk) < batch:
                    break
            rows = kept[offset_v:offset_v + limit_v]
        out = [dict(r) for r in rows]
        for item in out:
            cid = int(item.get("chat_id") or chat_id or 0)
            if "content" in item:
                item["content"] = self._profiles.resolve_uid_mentions(cid, str(item["content"]))
        return out

    _PROFILE_MILESTONE_TERMS = frozenset({
        "去世", "离世", "病逝", "伴侣", "恋人", "纪念", "重病",
        "医院", "黑盒", "戒指", "葬礼", "陪护", "心衰", "家暴",
    })

    _PROFILE_STOP_BIGRAMS = frozenset({
        "群友", "觉得", "认为", "表示", "可以", "自己", "没有", "不能",
        "不要", "不会", "因为", "所以", "但是", "还是", "或者", "如果",
        "就是", "一个", "一起", "常和", "喜欢", "吐槽", "打算", "准备",
        "常聊", "讨论", "提到", "自称", "曾因", "想买", "需要", "工作",
        "生活", "问题", "东西", "时候", "现在", "以前", "以后", "今天",
        "明天", "昨天", "非常", "特别", "比较", "有点", "一些", "这种",
        "那个", "什么", "怎么", "朋友", "大家", "经常", "平时", "群里",
    })

    _STALE_RELATIVE_TIME_RE = re.compile(r"(近期|最近|三个月前|上个月|下个月|下周|上周|近日)")

    def _member_names(self, chat_id: int, bot_id: int) -> list[tuple[int, str]]:
        """Current profiles supersede old display names. Messages fill gaps for IDs with no profile."""
        with self._lock:
            owners = self._conn.execute(
                "SELECT user_id, name FROM profiles WHERE chat_id = ? UNION SELECT user_id, name FROM messages m"
                " WHERE chat_id = ? AND NOT EXISTS (SELECT 1 FROM profiles p WHERE p.chat_id=m.chat_id AND p.user_id=m.user_id)",
                (chat_id, chat_id),
            )
            return [(uid, " ".join(name.split()).casefold()) for uid, name in owners if is_member_id(uid, bot_id)]

    def named_member(self, chat_id: int, text: str, *, bot_id: int, shown: tuple[tuple[int, str], ...] = ()) -> int:
        """Only one full display name can resolve an uncertain source. Shared names stay ambiguous after an opt-out."""
        folded = " ".join(text.split()).casefold()
        matched = {uid for uid, name in (*self._member_names(chat_id, bot_id), *shown)
                   if name.lstrip("@") in folded and names_in_text(text, (whole_name(name),))}
        if len(matched) != 1:
            return 0
        uid = matched.pop()
        return 0 if self._forgetme.opted_out(uid) else uid

    def sample_of_member(
        self,
        chat_id: int,
        name: str,
        limit: int = 28,
        user_id: int | None = None,
        *,
        bot_id: int = 0,
    ) -> list[str]:
        """Sample member long-term memories using MMR (Maximal Marginal Relevance) diversity ranking across periods.

        Retains significant life events, major changes, and health background without censorship,
        assigning milestone weights to key relationships and pivotal experiences.
        Prefixes memories with [YYYY-MM] and sanitizes stale relative time phrases for memories older than 45 days.
        """
        raw_name = (name or "").strip()
        if (not raw_name and not user_id) or limit <= 0:
            return []
        tokens: list[str] = []
        if raw_name:
            tokens.append(raw_name.lower())
            for part in raw_name.split():
                p = part.strip().lower()
                if len(p) >= 2 and p not in tokens:
                    tokens.append(p)
        if user_id and int(user_id) > 0:
            uid_str = str(int(user_id))
            if uid_str not in tokens:
                tokens.append(uid_str)
        if not tokens:
            return []

        with self._lock:
            key = " ".join(raw_name.split()).casefold()
            same_name = {uid for uid, other in self._member_names(chat_id, bot_id) if other == key}
            if user_id:
                same_name.add(user_id)
            shared = len(same_name) > 1
            if shared and not user_id:
                return []
            keys = [*tokens[:3], str(user_id)] if shared else tokens[:4]
            clauses = " OR ".join("lower(content) LIKE ?" for _ in keys)
            params: list[object] = [int(chat_id), self._clock.now(), bot_id, bot_id, *(f"%{t}%" for t in keys)]
            # The rows of `_live()` that have no end date (`invalid_at = 0`): a row with an end date
            # was never in the sample of a member (the first version of this read).
            rows = self._conn.execute(
                f"SELECT content, source_user_id, COALESCE(NULLIF(valid_from, 0), ts) AS m_ts FROM memories"
                f" WHERE chat_id = ? AND {_live()} AND invalid_at = 0"
                f" AND (? = 0 OR source_user_id != ?) AND ({clauses}) ORDER BY id ASC",
                tuple(params),
            ).fetchall()

        # The rows go to the profile prompt of a member: a row that names a /forgetme member is left out.
        rows = self._forgetme.drop_rows(rows, "content", read="sample_member_memories", chat_id=chat_id)
        now_ts = self._clock.now()
        all_contents: list[str] = []
        for r in rows:
            txt = str(r["content"] or "").strip()
            if not txt:
                continue
            sender = r["source_user_id"]
            if shared:
                subjects = re.findall(r"(?:(?<![a-z])(?:user\s*id|uid|id)|(?:用户|用戶|ユーザー)\s*(?:id)?)\s*[:：]?\s*(\d+)", txt, re.I)
                if (set(subjects) if subjects else {str(sender)}) != {str(user_id)}:
                    continue
            txt = self._profiles.resolve_uid_mentions(chat_id, txt)
            m_ts = int(r["m_ts"] or 0)
            if m_ts > 0:
                ym = datetime.fromtimestamp(m_ts, tz=UTC).strftime("%Y-%m")
                if now_ts - m_ts > 45 * 86400:
                    txt = self._STALE_RELATIVE_TIME_RE.sub("曾", txt)
                txt = f"[{ym}] {txt}"
            all_contents.append(txt)
        n = len(all_contents)
        if n <= limit:
            return all_contents
        if limit == 1:
            return [all_contents[-1]]
        if limit == 2:
            return [all_contents[0], all_contents[-1]]

        # Extract term features (CJK bigrams + alphanumeric words), omitting self-referential tokens.
        name_tokens = set(tokens)

        def _feats(text: str) -> set[str]:
            low = text.lower()
            for nt in name_tokens:
                low = low.replace(nt, " ")
            fset: set[str] = set()
            for run in re.findall(r"[\u4e00-\u9fff]{2,}", low):
                for idx in range(len(run) - 1):
                    bg = run[idx : idx + 2]
                    if bg not in self._PROFILE_STOP_BIGRAMS:
                        fset.add(bg)
            for w in re.findall(r"[a-z0-9]{2,12}", low):
                if w not in name_tokens:
                    fset.add(w)
            return fset

        mem_feats = [_feats(c) for c in all_contents]
        df: Counter[str] = Counter()
        for fset in mem_feats:
            for f in fset:
                df[f] += 1

        # Initial feature weights combining high frequency traits, unique traits, and 2.5x milestone weights.
        weights: dict[str, float] = {
            f: (math.log(1.0 + c) + 0.5) * (2.5 if f in self._PROFILE_MILESTONE_TERMS else 1.0)
            for f, c in df.items()
        }

        def _decay(idx: int) -> None:
            for f in mem_feats[idx]:
                if f in weights:
                    weights[f] *= 0.25

        # Anchor boundary epochs; divide intermediate entries into temporal buckets using MMR selection.
        _decay(0)
        _decay(n - 1)
        inner_slots = limit - 2
        inner_len = n - 2
        selected_indices = [0]
        for b in range(inner_slots):
            start = 1 + (b * inner_len) // inner_slots
            end = 1 + ((b + 1) * inner_len) // inner_slots
            if end <= start:
                end = min(n - 1, start + 1)
            mid_pos = (start + end) // 2
            best_idx = max(
                range(start, end),
                key=lambda idx: (
                    round(sum(weights.get(f, 0.0) for f in mem_feats[idx]), 6),
                    -abs(idx - mid_pos),
                ),
            )
            if best_idx not in selected_indices:
                selected_indices.append(best_idx)
                _decay(best_idx)
        if (n - 1) not in selected_indices:
            selected_indices.append(n - 1)
        selected_indices.sort()
        return [all_contents[idx] for idx in selected_indices]
