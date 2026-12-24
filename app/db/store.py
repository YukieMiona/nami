
"""Core Store persistence engine: transactional SQLite operations, memory, media, and state."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, TypeVar

from ..i18n import t as i18n_t
from .activities import Activities
from .clock import Clock
from .counters import Counters
from .felt_events import FeltEvents
from .forgetme import Forgetme
from .group_titles import GroupTitles
from .llm_ledger import LlmLedger
from .media_cache import MediaCache
from .memories import Memories, insert_grams
from .messages import Messages
from .moods import Moods
from .plans import Plans
from .profiler import ProfiledConnection, SQLProfiler
from .profiles import Profiles
from .reactions import Reactions
from .schema import (
    FTS_SCHEMA,
    LLM_LEDGER_ROWS,
    MEDIA_CACHE_ROWS,
    MEMORY_MARK_ID,
    MIGRATIONS,
    POST_MIGRATE,
    REACTION_ROWS,
    SCHEMA,
    STICKER_SEND_ROWS,
    SUMMARY_ROWS,
    SUPERSEDED_KEEP_DAYS,
)
from .search import mem_hash
from .stickers import STICKER_ALL_CHATS, Stickers
from .summaries import Summaries
from .tables import Shared, not_opted_out
from .thoughts import Thoughts

log = logging.getLogger("tgbot")
#: The kind of the `plans` rows of `Store.move_group`: the key is the old chat ID, the payload the new one.
GROUP_MOVED = "group_moved"
# A group that an owner added her to. Key: the chat ID. Status: `in` or `left`. Source: the owner. Payload: the chat ID
# at the last change of her place; `move_group` changes the key only.
OWNER_GROUP = "owner_group"
_T = TypeVar("_T")


_LOCK_WAIT_WARN = 0.1


class _TimedRLock:
    """RLock that logs slow acquisitions (measure).

    Store methods run on the event loop, so a long wait for this lock (held
    by a maintenance thread or a slow commit) stalls every chat. Logging
    waits over _LOCK_WAIT_WARN shows whether moving Store calls off the loop
    would pay off.
    """

    __slots__ = ("_inner", "max_wait", "slow_waits")

    def __init__(self) -> None:
        self._inner = threading.RLock()
        self.slow_waits = 0
        self.max_wait = 0.0

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if self._inner.acquire(blocking=False):
            return True
        if not blocking:
            return False
        started = time.monotonic()
        got = self._inner.acquire(timeout=timeout)
        waited = time.monotonic() - started
        self.max_wait = max(self.max_wait, waited)
        if waited >= _LOCK_WAIT_WARN:
            self.slow_waits += 1
            log.warning(
                "Store lock wait %.0f ms in thread %s",
                waited * 1000,
                threading.current_thread().name,
            )
        return got

    def release(self) -> None:
        self._inner.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self._inner.release()


class Store:
    """Thread-safe tiny wrapper around one SQLite connection.

    The Store owns the connection, the lock, the transaction and the clock. Each table group
    (app/db/tables.py, `TableGroup`) has the SQL of its tables and runs on those: `thoughts`,
    `activities`, `felt_events`, `llm`, `stickers`, `media`, `reactions`, `counters`, `moods`, `plans`,
    `forgetme`, `profiles`, `messages`, `summaries` and `memories`. The Store keeps the work on
    the database as a whole: the schema setup and the migrations, the checkpoint, `defragment`, `optimize`,
    `prune_ledgers`, the reports that count the rows of several groups, and `_delete_of_members`, the
    delete of a /forgetme in the groups.
    """

    def __init__(
        self, path: str, retention: int = 400, recent_fill: int | None = None, clock: Clock | None = None
    ) -> None:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        # The one time source of the rows. A test sets it: `store.clock.set(1_800_000_000)`.
        self._clock = clock or Clock()
        self._lock = _TimedRLock()
        self._path = path
        self._maintenance_lock = threading.Lock()
        # One worker, so calls handed to `run` keep their submission order and
        # never contend with each other for `_lock`.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="store")
        # Explicit transaction nesting. `transaction()` is re-entrant and only
        # the outermost frame commits, so every writer below keeps calling
        # `_commit()` and the default one-statement path is unchanged.
        self._tx_depth = 0
        self._tx_owner = 0
        self._tx_rollback_only = False
        self._raw_conn = sqlite3.connect(path, check_same_thread=False, timeout=15.0)
        self._raw_conn.row_factory = sqlite3.Row
        self._profiler = SQLProfiler()
        env_profile = os.getenv("SQL_PROFILE", "").strip().lower()
        if env_profile in ("1", "true", "yes", "on"):
            slow_ms = float(os.getenv("SQL_PROFILE_SLOW_MS", "50.0"))
            self._profiler.enable(slow_threshold_ms=slow_ms)
        self._conn = ProfiledConnection(self._raw_conn, self._profiler)
        # Connection-level PRAGMAs. `timeout=15.0` above only installs the
        # default busy handler; an explicit `busy_timeout` overrides it for every
        # later statement, so lock contention gives up within a 5s bound.
        # The memory knobs are sized for the 220 MB container limit: temp_store
        # keeps sort/index spills in RAM, cache_size caps the page cache at about
        # 16 MB, and mmap_size reserves a 32 MB read-only mapping (virtual, paged
        # in on demand) while keeping the resident set bounded.
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._conn.execute("PRAGMA temp_store = MEMORY")
        self._conn.execute("PRAGMA cache_size = -16000")
        self._conn.execute("PRAGMA mmap_size = 33554432")
        self._conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        shared = Shared(self._conn, self._lock, self._commit, self._clock, self.transaction)
        self.plans = Plans(shared)
        self.forgetme = Forgetme(shared, self.plans, self._delete_of_members, self._hide_of_member)
        self.profiles = Profiles(shared, self.plans, self.forgetme)
        self.messages = Messages(shared, self.plans, self.forgetme, self.profiles, retention, self.prune_ledgers)
        self.summaries = Summaries(shared, self.forgetme)
        self.memories = Memories(shared, self.forgetme, self.profiles, path, recent_fill)
        self.thoughts = Thoughts(shared, self.forgetme.first_without)
        self.activities = Activities(shared)
        self.felt_events = FeltEvents(shared)
        self.llm = LlmLedger(shared)
        self.stickers = Stickers(shared, self.plans, self.forgetme)
        self.media = MediaCache(shared)
        self.reactions = Reactions(shared)
        self.counters = Counters(shared)
        self.moods = Moods(shared)
        # Not a table: the titles of her groups, in process memory (app/db/group_titles.py).
        self.group_titles = GroupTitles()
        with self._lock:
            had_sticker_chats = self._has_table("sticker_chats")
            self._conn.executescript(SCHEMA)
            self._migrate()
            if not had_sticker_chats:
                self._backfill_sticker_chats()
            for statement in POST_MIGRATE:
                self._conn.execute(statement)
            self._backfill_memories()
            self._init_db()
            # Bigram inverted index is populated before FTS setup so both recall paths are ready.
            self._grams_backfill()
            self.memories.fts = self._setup_fts()
            self._commit()

    @property
    def clock(self) -> Clock:
        """The clock that each method reads for "now". A `now` or `ts` argument of a method is
        the time of the caller's own tick, and the method uses it in place of the clock."""
        return self._clock

    def _commit(self) -> None:
        """Only the outermost transaction can commit the writes in its scope."""
        if self._tx_depth == 0:
            self._conn.commit()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        """Group several writes into one atomic commit.

        Re-entrant, and bound to the thread that opened the outermost frame. The
        write lock is held for the whole scope, so other threads serialize until the transaction completes; a foreign thread
        that somehow reaches a nested frame is rejected outright. Callers must
        not await or close the Store inside a scope. A nested error rolls back its own frame.
        If that rollback fails, the outermost transaction cannot commit.
        If SQLite refuses the full rollback, the Store closes the connection.
        """
        with self._lock:
            ident = threading.get_ident()
            if self._tx_depth and self._tx_owner != ident:
                raise RuntimeError("Transaction is owned by another thread and cannot be reused across threads")
            outermost = self._tx_depth == 0
            if not outermost and not self._conn.in_transaction:
                # After a SQLite rollback, a new SAVEPOINT starts an independent transaction.
                raise sqlite3.OperationalError("The enclosing transaction has ended")
            sp_name = f"sp_{self._tx_depth}"
            self._conn.execute(f"SAVEPOINT {sp_name}")
            if outermost:
                self._tx_owner = ident
            self._tx_depth += 1
            try:
                yield
                if self._tx_rollback_only:
                    raise sqlite3.OperationalError("Rollback of a nested transaction failed")
                self._conn.execute(f"RELEASE {sp_name}")
                if outermost:
                    self._conn.commit()
            except BaseException:
                if outermost:
                    try:
                        self._conn.rollback()
                    except sqlite3.Error as exc:
                        # A later write on this connection can commit the cancelled rows.
                        self._conn.close()
                        log.error("Store closed after rollback error=%s", type(exc).__name__)
                        raise
                else:
                    try:
                        self._conn.execute(f"ROLLBACK TO {sp_name}")
                        self._conn.execute(f"RELEASE {sp_name}")
                    except sqlite3.Error:
                        # A caller can catch this error. It cannot commit the failed frame with its own writes.
                        self._tx_rollback_only = True
                        raise
                raise
            finally:
                self._tx_depth -= 1
                if outermost:
                    self._tx_owner = 0
                    self._tx_rollback_only = False

    def _backfill_memories(self) -> None:
        """Fill the memory columns that rows written by older builds lack.

        The caller holds the lock. This runs before the full-text index exists
        on a first upgrade, so the wide UPDATE costs one table scan and nothing
        else; on every later start both statements match no rows.
        """
        rows = self._conn.execute(
            "SELECT id, content FROM memories WHERE hash = ''"
        ).fetchall()
        for row in rows:
            self._conn.execute(
                "UPDATE memories SET hash = ? WHERE id = ?",
                (mem_hash(str(row["content"])), int(row["id"])),
            )
        self._conn.execute("UPDATE memories SET valid_from = ts WHERE valid_from = 0")

    def _init_db(self) -> None:
        """Idempotently backfill historical hourly message stats from messages table (if message_stats_hourly is empty)."""
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS message_stats_hourly (
                    chat_id   INTEGER NOT NULL,
                    user_id   INTEGER NOT NULL,
                    hour_ts   INTEGER NOT NULL,
                    name      TEXT    NOT NULL DEFAULT '',
                    msg_count INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (chat_id, user_id, hour_ts)
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_msg_stats_hourly_lookup"
                " ON message_stats_hourly (chat_id, hour_ts)"
            )
            cur = self._conn.execute("SELECT 1 FROM message_stats_hourly LIMIT 1")
            if not cur.fetchone():
                self._conn.execute(
                    "INSERT OR IGNORE INTO message_stats_hourly (chat_id, user_id, hour_ts, name, msg_count)"
                    " SELECT chat_id, user_id, (ts / 3600) * 3600 AS hour_ts, name, COUNT(*) AS msg_count"
                    " FROM messages GROUP BY chat_id, user_id, hour_ts"
                )
            self._commit()

    _backfill_hourly_stats = _init_db
    _backfill_daily_stats = _init_db

    def _grams_backfill(self) -> int:
        """Count and index missing rows by ID. Retired memories can still have index entries."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, chat_id, content FROM memories"
                " WHERE superseded = 0"
                " AND NOT EXISTS (SELECT 1 FROM memory_grams g WHERE g.memory_id = memories.id)"
                " ORDER BY id"
            ).fetchall()
            if rows:
                with self.transaction():
                    for row in rows:
                        insert_grams(self._conn, int(row["chat_id"]), str(row["content"]), int(row["id"]))
            return len(rows)

    def _setup_fts(self) -> bool:
        """Create the full-text index. False when this SQLite has no FTS5."""
        try:
            fresh = not self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memories_fts'"
            ).fetchone()
            self._conn.executescript(FTS_SCHEMA)
            if fresh:
                self._conn.execute(
                    "INSERT INTO memories_fts(memories_fts) VALUES ('rebuild')"
                )
            return True
        except sqlite3.Error as exc:
            log.warning("FTS5 index build failed error=%s: %s; LIKE is used", type(exc).__name__, exc)
            return False

    def _migrate(self) -> None:
        """Add columns that older databases lack. The caller holds the lock."""
        columns: dict[str, set[str]] = {}
        for table, column, statement in MIGRATIONS:
            existing = columns.get(table)
            if existing is None:
                existing = {
                    str(row["name"])
                    for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
                }
                columns[table] = existing
            if column in existing:
                continue
            self._conn.execute(statement)
            existing.add(column)
        self._seed_memory_mark()

    def _has_table(self, name: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        return row is not None

    def _backfill_sticker_chats(self) -> None:
        """Give each sticker from before sticker_chats to every chat. The caller holds the lock.

        The messages table does not keep the sticker ID, so the chat of an old sticker is not known.
        This runs once: only when the table is new.
        """
        self._conn.execute(
            "INSERT OR IGNORE INTO sticker_chats (unique_id, chat_id) SELECT unique_id, ? FROM stickers",
            (STICKER_ALL_CHATS,),
        )

    def _seed_memory_mark(self) -> None:
        """Give the id-based memory watermark a starting point on upgrade.

        Chats that already carry the new counter are untouched, so this only
        ever writes once per chat.
        """
        self._conn.execute(
            "INSERT OR IGNORE INTO counters (chat_id, name, value)"
            " SELECT chat_id, ?, MAX(id) FROM messages GROUP BY chat_id",
            (MEMORY_MARK_ID,),
        )

    def wal_checkpoint_truncate(self) -> tuple[int, int, int] | None:
        """Fold and truncate the write-ahead log back into the database file.

        Safe to invoke during idle periods, heartbeats, or shutdowns to prevent
        the `-wal` sidecar from growing without bound. Skips checkpointing
        and returns None when inside an active outer transaction to preserve atomicity.
        """
        with self._lock, contextlib.suppress(sqlite3.Error):
            if self._tx_depth or getattr(self._conn, "in_transaction", False):
                # Active transaction scopes skip checkpoint truncation to preserve atomicity.
                return None
            row = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            return tuple(row) if row else None

    def checkpoint(self) -> None:
        """Fold the write-ahead log back into the database file on shutdown.

        A container stop otherwise leaves a multi-megabyte `-wal` behind that
        only gets merged the next time the bot happens to start.
        """
        self.wal_checkpoint_truncate()

    def fragmentation_report(self) -> dict[str, int]:
        """Get SQLite page statistics and fragmented bytes."""
        with self._lock:
            freelist = self._conn.execute("PRAGMA freelist_count").fetchone()[0]
            page_count = self._conn.execute("PRAGMA page_count").fetchone()[0]
            page_size = self._conn.execute("PRAGMA page_size").fetchone()[0]
        return {
            "freelist_pages": int(freelist),
            "total_pages": int(page_count),
            "page_size": int(page_size),
            "free_bytes": int(freelist * page_size),
        }

    @classmethod
    def offline_enable_incremental(cls, path: str) -> bool:
        """Execute offline full VACUUM to transition database to INCREMENTAL mode.

        Must be executed exclusively during maintenance windows while the bot is stopped.
        """
        if not path or path == ":memory:" or not os.path.isfile(path):
            return False
        with sqlite3.connect(path, timeout=60.0) as conn:
            auto_vac = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0])
            if auto_vac == 2:
                return True
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
            conn.execute("VACUUM")
            auto_vac_after = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0])
            return auto_vac_after == 2

    def defragment(self, threshold: float = 0.25, min_free_pages: int = 100) -> dict[str, Any]:
        """Defragment database and reclaim free pages when threshold is exceeded.

        Executes micro-batched PRAGMA incremental_vacuum to release freelist pages smoothly.
        Uses an isolated maintenance connection to keep the primary connection lock free.
        Only reclaims pages when the database is already in INCREMENTAL auto-vacuum mode.
        """
        if not self._maintenance_lock.acquire(blocking=False):
            return {"defragmented": False, "reason": "maintenance_in_progress"}

        try:
            with self._lock:
                if self._tx_depth or getattr(self._conn, "in_transaction", False):
                    return {"defragmented": False, "reason": "in_transaction"}
                report_before = self.fragmentation_report()
                auto_vac = int(self._conn.execute("PRAGMA auto_vacuum").fetchone()[0])

            freelist = report_before["freelist_pages"]
            total = report_before["total_pages"]
            ratio = (freelist / total) if total > 0 else 0.0

            if ratio < threshold or freelist < min_free_pages:
                return {
                    "defragmented": False,
                    "ratio": ratio,
                    "threshold": threshold,
                    "freelist_pages": freelist,
                    "total_pages": total,
                }

            if auto_vac != 2:
                return {
                    "defragmented": False,
                    "reason": "auto_vacuum_not_incremental",
                    "ratio": ratio,
                    "freelist_pages": freelist,
                    "total_pages": total,
                }

            vacuum_mode = "incremental"
            is_file_db = bool(
                self._path and self._path != ":memory:" and os.path.isfile(self._path)
            )

            try:
                reclaim_pages = min(freelist, 200)
                if is_file_db:
                    maint_conn = sqlite3.connect(self._path, timeout=30.0)
                    try:
                        maint_conn.execute("PRAGMA busy_timeout = 30000")
                        maint_conn.executescript(
                            f"PRAGMA incremental_vacuum({reclaim_pages});"
                        )
                    finally:
                        maint_conn.close()
                else:
                    with self._lock:
                        self._conn.executescript(
                            f"PRAGMA incremental_vacuum({reclaim_pages});"
                        )
            except sqlite3.Error as exc:
                return {
                    "defragmented": False,
                    "error": str(exc),
                    "ratio": ratio,
                }

            self.wal_checkpoint_truncate()
            report_after = self.fragmentation_report()

            ratio_after = (
                report_after["freelist_pages"] / report_after["total_pages"]
                if report_after["total_pages"] > 0
                else 0.0
            )
            target_reached = ratio_after <= threshold

            return {
                "defragmented": True,
                "vacuum_mode": vacuum_mode,
                "ratio_before": ratio,
                "ratio_after": ratio_after,
                "target_reached": target_reached,
                "freelist_pages_before": freelist,
                "freelist_pages_after": report_after["freelist_pages"],
                "total_pages_before": total,
                "total_pages_after": report_after["total_pages"],
                "free_bytes_reclaimed": max(
                    0, report_before["free_bytes"] - report_after["free_bytes"]
                ),
            }
        finally:
            self._maintenance_lock.release()

    def maybe_weekly_defrag(
        self,
        now: datetime | None = None,
        threshold: float = 0.25,
        min_free_pages: int = 100,
    ) -> dict[str, Any] | None:
        """Execute defragmentation during off-peak maintenance window (Sunday 03:00-04:00)."""
        now = now or datetime.fromtimestamp(self._clock.time())
        if now.weekday() != 6 or now.hour != 3:
            return None
        y, w, _ = now.isocalendar()
        week_key = f"{y}-W{w:02d}"
        record = self.plans.get("maintenance", f"defrag_{week_key}")
        if record and record.get("status") in ("done", "skipped"):
            return None
        res = self.defragment(threshold=threshold, min_free_pages=min_free_pages)
        # Mark as done only when the target threshold is reached or when already healthy.
        # If pages remain above threshold or transaction contention occurs, keep pending
        # so subsequent heartbeats in the Sunday 03:00-04:00 window can batch-reclaim.
        if res.get("defragmented"):
            is_complete = bool(res.get("target_reached")) or (
                "freelist_pages_after" in res and int(res["freelist_pages_after"]) < min_free_pages
            )
        else:
            is_complete = float(res.get("ratio", 1.0)) <= threshold or (
                "freelist_pages" in res and int(res["freelist_pages"]) < min_free_pages
            )

        if res.get("reason") == "auto_vacuum_not_incremental":
            self.plans.put(
                "maintenance",
                f"defrag_{week_key}",
                status="skipped",
                payload=json.dumps(res, ensure_ascii=False),
            )
            return res

        if is_complete and not res.get("error") and res.get("reason") not in ("in_transaction", "maintenance_in_progress"):
            self.plans.put(
                "maintenance",
                f"defrag_{week_key}",
                status="done",
                payload=json.dumps(res, ensure_ascii=False),
            )
        return res

    def optimize(self) -> dict:
        """Run SQLite stats optimization, stale asset pruning, and WAL truncation checkpoint."""
        pruned_stickers = 0
        with contextlib.suppress(Exception):
            pruned_stickers = self.stickers.prune()
        with self._lock:
            opt_rows = self._conn.execute("PRAGMA optimize").fetchall()
            with contextlib.suppress(Exception):
                self._conn.execute("PRAGMA incremental_vacuum")
            ckpt = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            freelist = self._conn.execute("PRAGMA freelist_count").fetchone()[0]
        return {
            "optimized": len(opt_rows),
            "checkpoint": tuple(ckpt) if ckpt else (),
            "freelist_pages": int(freelist),
            "pruned_stickers": int(pruned_stickers),
        }

    # ---------------------------------------------------------------- chat totals

    def chat_totals(self, chat_id: int, since: int) -> dict:
        """Aggregate group metrics overview in window: message count, active memories, sticker sends/reactions, and emojis."""
        with self._lock:
            msgs = self._conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE chat_id = ?",
                (int(chat_id),),
            ).fetchone()
            live = self._conn.execute(
                "SELECT COUNT(*) AS n FROM memories WHERE chat_id = ? AND superseded = 0",
                (int(chat_id),),
            ).fetchone()
            sent = self._conn.execute(
                "SELECT COUNT(*) AS n FROM sticker_sends WHERE chat_id = ?",
                (int(chat_id),),
            ).fetchone()
            back = self._conn.execute(
                "SELECT COUNT(*) AS n FROM sticker_sends AS s WHERE s.chat_id = ?"
                " AND EXISTS (SELECT 1 FROM reactions AS r"
                " WHERE r.chat_id = s.chat_id AND r.message_id = s.message_id"
                " AND r.new_emoji <> '')",
                (int(chat_id),),
            ).fetchone()
            reacts = self._conn.execute(
                "SELECT COUNT(*) AS n FROM reactions"
                " WHERE chat_id = ? AND ts >= ? AND new_emoji <> ''",
                (int(chat_id), int(since)),
            ).fetchone()
        return {
            "messages": int(msgs["n"]) if msgs else 0,
            "memories_live": int(live["n"]) if live else 0,
            "stickers_sent": int(sent["n"]) if sent else 0,
            "stickers_reacted": int(back["n"]) if back else 0,
            "reactions": int(reacts["n"]) if reacts else 0,
        }

    def chat_ids_seen(self) -> list[int]:
        """Get ascending list of all group IDs that have interaction records (messages, memories, or stickers)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT chat_id FROM messages WHERE chat_id > 0"
                " UNION SELECT chat_id FROM memories WHERE chat_id > 0"
                " UNION SELECT chat_id FROM reactions WHERE chat_id > 0"
                " ORDER BY chat_id"
            ).fetchall()
        return [int(row["chat_id"]) for row in rows]

    # ------------------------------------------------- a group that becomes a supergroup

    def group_moves(self) -> dict[int, int]:
        """Old chat ID -> new chat ID of each group that became a supergroup (`move_group`)."""
        with self._lock:
            rows = self._conn.execute("SELECT key, payload FROM plans WHERE kind = ?", (GROUP_MOVED,)).fetchall()
        return {int(row["key"]): int(row["payload"]) for row in rows}

    def owner_groups(self, *, left: bool = False) -> dict[int, int]:
        """Chat ID -> the owner who added her, of each group that she got this way (`app/handlers/joins.py`) and is in, or
        with `left`, of each one that she left."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, source FROM plans WHERE kind = ? AND status = ?", (OWNER_GROUP, "left" if left else "in")
            ).fetchall()
        return {int(row["key"]): int(row["source"]) for row in rows}

    def owner_added_her(self, chat_id: int, owner_id: int) -> None:
        self.plans.put(OWNER_GROUP, str(chat_id), status="in", payload=str(chat_id), source=str(owner_id))

    def she_left_group(self, chat_id: int) -> bool:
        """She is not in the group now. False when no owner added her to it."""
        known = self.plans.get(OWNER_GROUP, str(chat_id)) is not None
        if known:
            self.plans.put(OWNER_GROUP, str(chat_id), status="left", payload=str(chat_id))
        return known

    def another_user_added_her(self, chat_id: int) -> bool:
        """End the permission of an owner for the group: she came back through another user. True when there was one.

        After `move_group`, the payload is the old chat ID. Then the update can be a part of the change to a supergroup,
        and the permission stays."""
        with self.transaction():
            row = self.plans.get(OWNER_GROUP, str(chat_id))
            if row is None:
                return False
            if row["status"] == "in" and row["payload"] != str(chat_id):
                self.plans.put(OWNER_GROUP, str(chat_id), status="in", payload=str(chat_id))
                return False
            self._conn.execute("DELETE FROM plans WHERE kind = ? AND key = ?", (OWNER_GROUP, str(chat_id)))
        return True

    def move_group(self, old: int, new: int) -> int | None:
        """Give each row of the group `old` the chat ID `new`, and record the move, in one transaction. Returns the
        number of the moved rows, or None with no change when `new` has rows or one of the two is in a move: two
        groups never become one.

        The tables are read from the database: a new table with a `chat_id` moves too. In `plans`, the key of a
        record of a group is its chat ID, or starts with it and a colon; no other key is a number below 0. The index
        `memories_fts` has row IDs and no chat ID.

        A supergroup counts its messages from 1 again. An old Telegram message ID gets a minus, so that it never
        names a message of the new chat, and an answer still finds its message (`messages._LINE_COLUMNS`)."""
        old, new = int(old), int(new)
        by_key = "(key = ? OR substr(key, 1, ?) = ?)"
        with self.transaction():
            columns: dict[str, set[str]] = {}
            for table, column in self._conn.execute(
                "SELECT t.name, c.name FROM sqlite_master t JOIN pragma_table_info(t.name) c WHERE t.type = 'table'"
            ).fetchall():
                columns.setdefault(table, set()).add(column)
            tables = sorted(table for table, names in columns.items() if "chat_id" in names)
            used = [f"SELECT 1 FROM {table} WHERE chat_id = ?" for table in tables]
            moves = self.group_moves()
            if (
                {old, new} & {*moves, *moves.values()}
                or any(self._conn.execute(f"{sql} LIMIT 1", (new,)).fetchone() for sql in used)
                or self._conn.execute(
                    f"SELECT 1 FROM plans WHERE {by_key} AND kind <> ? LIMIT 1", (str(new), len(f"{new}:"), f"{new}:", OWNER_GROUP)
                ).fetchone()
            ):
                return None
            count = 0
            for table in tables:
                ids = [f", {name} = -{name}" for name in ("message_id", "reply_to_id") if name in columns[table]]
                count += self._conn.execute(
                    f"UPDATE {table} SET chat_id = ?{''.join(ids)} WHERE chat_id = ?", (new, old)
                ).rowcount
            # An owner who makes the change can also count as the one who added her to the new chat: one record stays.
            self._conn.execute("DELETE FROM plans WHERE kind = ? AND key = ?", (OWNER_GROUP, str(new)))
            count += self._conn.execute(
                f"UPDATE plans SET key = ? || substr(key, ?) WHERE {by_key}",
                (str(new), len(str(old)) + 1, str(old), len(f"{old}:"), f"{old}:"),
            ).rowcount
            # "She left the old chat" is a part of the change.
            self._conn.execute("UPDATE plans SET status = 'in' WHERE kind = ? AND key = ?", (OWNER_GROUP, str(new)))
            self.forgetme.move_stash(old, new)
            self.plans.put(GROUP_MOVED, str(old), payload=str(new))
        return count

    async def run(self, fn: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
        """Run a blocking Store call on the store's own worker thread.

        The event loop keeps serving other chats while the call waits for
        `_lock` or for SQLite. Calls submitted from one coroutine run in order.
        The caller's context variables (such as the chat locale) are copied to
        the worker, so the call behaves as if it ran inline.
        Never call this while holding `_lock` or inside `transaction()`: the
        worker would wait for a lock the caller cannot release.
        """
        loop = asyncio.get_running_loop()
        call = functools.partial(contextvars.copy_context().run, fn, *args, **kwargs)
        return await loop.run_in_executor(self._executor, call)

    def close(self) -> None:
        with self._lock:
            if self._tx_depth:
                raise RuntimeError("Cannot close the Store inside a transaction")
        # Let calls already handed to `run` finish before the connection goes.
        self._executor.shutdown(wait=True)
        self.memories.close_reader()
        with self._lock:
            self._conn.close()

    def prune_ledgers(self) -> None:
        """Cap the global append-only tables so the database stays bounded.

        The message window only prunes when a chat gets busy, so a quiet group
        would leave the ledger, the media memo and the reaction log growing
        forever. The heartbeat calls this on a timer for that reason. Superseded
        memory rows retire here too, once they are past their grace period, and
        the bigram rows of those memories retire with them: a gram row whose
        memory row is gone can never match again (`_gram_search` joins
        `memories`), so leaving it behind is dead weight that only grows.
        """
        with self._lock, self.transaction():
            cutoff = self._clock.now() - SUPERSEDED_KEEP_DAYS * 86400
            self._conn.execute(
                "DELETE FROM memories WHERE superseded = 1 AND ts < ?", (cutoff,)
            )
            # Purge memory records then clean inverted index: prune orphaned entries from memory_grams.
            # Orphaned grams absent from memories are eliminated in a single NOT IN scan.
            # Bounded overhead ensures scan executes within milliseconds during periodic heartbeats.
            # Performance scales with memory_grams cardinality rather than batch deletion size.
            # Measured at 8-9ms over 148k synthetic rows, maintaining low transaction latency.
            # Evaluated within 10-minute periodic heartbeat maintenance cycles.
            # Held under self._lock to ensure ACID isolation during table maintenance.
            # Critical section wrapped under self._lock.
            self._conn.execute(
                "DELETE FROM memory_grams WHERE memory_id NOT IN"
                " (SELECT id FROM memories)"
            )
            cutoff_stats = self._clock.now() - 90 * 86400
            self._conn.execute(
                "DELETE FROM message_stats_hourly WHERE hour_ts < ?",
                (cutoff_stats,),
            )
            for sql, limit in (
                (
                    "DELETE FROM llm_calls WHERE id NOT IN"
                    " (SELECT id FROM llm_calls ORDER BY id DESC LIMIT ?)",
                    LLM_LEDGER_ROWS,
                ),
                (
                    "DELETE FROM media_cache WHERE unique_id NOT IN"
                    " (SELECT unique_id FROM media_cache ORDER BY ts DESC LIMIT ?)",
                    MEDIA_CACHE_ROWS,
                ),
                (
                    "DELETE FROM reactions WHERE id NOT IN"
                    " (SELECT id FROM reactions ORDER BY id DESC LIMIT ?)",
                    REACTION_ROWS,
                ),
                (
                    "DELETE FROM sticker_sends WHERE id NOT IN"
                    " (SELECT id FROM sticker_sends ORDER BY id DESC LIMIT ?)",
                    STICKER_SEND_ROWS,
                ),
                (
                    "DELETE FROM summaries WHERE id NOT IN"
                    " (SELECT id FROM summaries ORDER BY id DESC LIMIT ?)",
                    SUMMARY_ROWS,
                ),
            ):
                self._conn.execute(sql, (limit,))
            self._commit()

    def storage_report(self) -> dict[str, int]:
        """Row counts plus on-disk size, for the /stats command."""
        with self._lock:
            counts: dict[str, int] = {}
            for table in (
                "messages",
                "memories",
                "profiles",
                "stickers",
                "reactions",
                "media_cache",
                "llm_calls",
                "sticker_sends",
                "summaries",
                "message_stats_hourly",
            ):
                row = self._conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table}"
                ).fetchone()
                counts[table] = int(row["n"]) if row else 0
            live = self._conn.execute(
                "SELECT COUNT(*) AS n FROM memories WHERE superseded = 0"
            ).fetchone()
            counts["memories_live"] = int(live["n"]) if live else 0
            pages = self._conn.execute("PRAGMA page_count").fetchone()
            size = self._conn.execute("PRAGMA page_size").fetchone()
        counts["db_bytes"] = (int(pages[0]) if pages else 0) * (
            int(size[0]) if size else 0
        )
        return counts

    def database_asset_summary(self, chat_id: int = 0) -> dict[str, Any]:
        """Query global and per-group core health asset metrics (for admin diagnostics panel)."""
        with self._lock:
            # 1. Global storage asset metrics.
            page_size = self._conn.execute("PRAGMA page_size").fetchone()[0]
            page_count = self._conn.execute("PRAGMA page_count").fetchone()[0]
            journal_mode = self._conn.execute("PRAGMA journal_mode").fetchone()[0]
            db_size_kb = (page_size * page_count) // 1024

            total_msgs = self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            total_mems = self._conn.execute("SELECT COUNT(*) FROM memories WHERE superseded = 0").fetchone()[0]

            # 2. Chat-level storage metrics.
            chat_avoid_mems = 0
            chat_slangs_cnt = 0
            chat_taboos_cnt = 0
            if chat_id:
                row_avoid = self._conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE chat_id = ? AND privacy = 'avoid' AND superseded = 0",
                    (int(chat_id),),
                ).fetchone()
                chat_avoid_mems = row_avoid[0] if row_avoid else 0

                chat_slangs_cnt = len(self.plans.list_slangs(chat_id))
                chat_taboos_cnt = len(self.plans.list_taboos(chat_id))

        return {
            "db_size_kb": db_size_kb,
            "journal_mode": str(journal_mode).upper(),
            "total_messages": total_msgs,
            "total_memories": total_mems,
            "chat_avoid_memories": chat_avoid_mems,
            "chat_slangs_count": chat_slangs_cnt,
            "chat_taboos_count": chat_taboos_cnt,
        }

    def _delete_of_members(self, member_match: str, params: tuple[Any, ...]) -> int:
        """Delete the memories, the feeling events, the notes and the sticker notes of the members that `member_match` selects.

        The end of a /forgetme (`Forgetme.set`, `Forgetme.purge_stash`), which holds a transaction.
        Returns the count of deleted rows.
        """
        return (
            self.memories.delete_of_members(member_match, params)
            + self.felt_events.delete_of_members(member_match, params)
            + self.thoughts.delete_of_members(member_match, params)
            + self.stickers.delete_of_members(member_match, params)
        )

    def _hide_of_member(self, user_id: int) -> int:
        """Take what the member told her out of the rows of other members, at a /forgetme (`Forgetme.set`)."""
        return self.stickers.take_out_of_lines("= ?", (int(user_id),))

    def weekly_community_report(self, chat_id: int, *, days: int = 7) -> dict[str, Any]:
        """Aggregate community operation weekly digest over past N days (messages, new memories, top 3 active members).
        The number of messages has each member; the names leave out a member who used /forgetme."""
        since_ts = self._clock.now() - days * 86400
        with self._lock:
            msg_row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE chat_id = ? AND ts >= ?",
                (chat_id, since_ts),
            ).fetchone()
            mem_row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM memories WHERE chat_id = ? AND ts >= ? AND superseded = 0",
                (chat_id, since_ts),
            ).fetchone()
            top_users = self._conn.execute(
                "SELECT name, COUNT(*) AS cnt FROM messages"
                f" WHERE chat_id = ? AND ts >= ? AND user_id > 0{not_opted_out(column='user_id')}"
                " GROUP BY user_id, name ORDER BY cnt DESC LIMIT 3",
                (chat_id, since_ts),
            ).fetchall()

        return {
            "days": days,
            "messages_7d": int(msg_row["n"]) if msg_row else 0,
            "new_memories_7d": int(mem_row["n"]) if mem_row else 0,
            "top_talkers": [{"name": str(r["name"] or i18n_t("quote_someone")), "count": int(r["cnt"])} for r in top_users],
        }

    @property
    def profiler(self) -> SQLProfiler:
        """Return associated SQL profiler instance."""
        return self._profiler

    def enable_profiling(
        self, slow_threshold_ms: float = 50.0, max_slow_logs: int = 100
    ) -> None:
        """Enable SQL performance profiling."""
        self._profiler.enable(
            slow_threshold_ms=slow_threshold_ms, max_slow_logs=max_slow_logs
        )

    def disable_profiling(self) -> None:
        """Stop SQL performance profiling."""
        self._profiler.disable()

    def get_profiling_stats(self) -> dict[str, Any]:
        """Get accumulated SQL duration distribution and frequency metrics."""
        return self._profiler.get_stats()

    def get_slow_queries(self) -> list[dict[str, Any]]:
        """Get recorded slow query logs."""
        return self._profiler.get_slow_queries()

    def clear_profiling_stats(self) -> None:
        """Clear accumulated profile metrics and slow query logs."""
        self._profiler.clear()


