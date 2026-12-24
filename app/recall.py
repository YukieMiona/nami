"""The recall ranking of the memory layer: the vector leg of a recall.

The Store reads the candidate rows and their vectors (`Store.memories.vectors`), and this module
scores them (`embedding.cosine_scorer`). So the Store does not import the embedding client.

- `vector_search`: the memories of a chat that are nearest to a query vector, best first.
- `recall_dated`: the recall of a reply. It runs the vector leg first, without the store lock,
  and gives its rows to `Store.memories.recall_dated`, which fuses them with the text legs under the
  lock and checks each row again (a /forgetme, a supersede or an expiry in between hides it).
- /forgetme: each page of `Store.memories.vectors` leaves out the members who opted out
  (`not_opted_out()`); this module adds no read of its own.
"""

from __future__ import annotations

import heapq
import logging
import sqlite3
import time
from collections.abc import Iterable, Sequence
from typing import Any

from .db.schema import RRF_POOL_FACTOR, RRF_POOL_FLOOR
from .db.vectors import vector_to_bytes
from .embedding import cosine_scorer

log = logging.getLogger("tgbot")

# A vector scan this slow (ms) is logged with its row count.
VECTOR_SCAN_SLOW_MS = 50.0
# Rows read at a time by the vector scan, through the read-only reader.
VECTOR_CHUNK_ROWS = 1000


def vector_search(
    store: Any,
    chat_id: int,
    query_vec: Sequence[float] | bytes,
    limit: int = 10,
    min_similarity: float = 0.45,
    exclude: Iterable[str] = (),
    model: str = "",
    candidate_limit: int | None = None,
) -> list[dict]:
    """Dense vector similarity search against the live memories of a chat.

    It reads the rows in pages of VECTOR_CHUNK_ROWS (`Store.memories.vectors`, without the store
    lock when the read-only reader works) and scores them without a lock. The caller must
    not hold the store lock. `candidate_limit` caps the rows that are scored (the newest first).
    Each result has the memory ``id``, ``content`` and ``ts``. Ties keep the newest row first.
    Raises ValueError for a `candidate_limit` that is not a positive integer, and sqlite3.Error.
    """
    if candidate_limit is not None and (
        isinstance(candidate_limit, bool) or not isinstance(candidate_limit, int) or candidate_limit <= 0
    ):
        raise ValueError("candidate_limit must be a positive integer")
    if not query_vec or limit <= 0:
        return []
    q_bytes = (
        vector_to_bytes(query_vec)
        if isinstance(query_vec, (list, tuple))
        else query_vec
    )

    if not q_bytes or len(q_bytes) < 4 or len(q_bytes) % 4 != 0:
        return []

    q_len = len(q_bytes)
    exclude = tuple(exclude)
    now = store.clock.now()

    # A bounded min-heap of size <= limit keeps memory small.
    top_heap: list[tuple[float, int, dict]] = []
    score = cosine_scorer(q_bytes)
    started = time.perf_counter()
    locked_s = 0.0
    reader_s = 0.0
    scanned = 0
    last_id = 2**63 - 1
    left = candidate_limit if candidate_limit is not None else -1
    while left != 0:
        take = VECTOR_CHUNK_ROWS if left < 0 else min(VECTOR_CHUNK_ROWS, left)
        page = store.memories.vectors(
            chat_id, q_len, model=model, exclude=exclude, before_id=last_id, limit=take, now=now
        )
        reader_s += page.read_s
        locked_s += page.locked_s
        rows = page.rows
        for row_id, content, ts, raw_emb in rows:
            if not raw_emb:
                continue
            scanned += 1
            sim = score(raw_emb)
            if sim >= min_similarity:
                row_id = int(row_id)
                item = {"id": row_id, "content": str(content), "ts": int(ts or 0)}
                if len(top_heap) < limit:
                    heapq.heappush(top_heap, (sim, row_id, item))
                elif (sim, row_id) > (top_heap[0][0], top_heap[0][1]):
                    heapq.heapreplace(top_heap, (sim, row_id, item))
        if len(rows) < take:
            break
        last_id = int(rows[-1][0])
        if left > 0:
            left -= len(rows)

    elapsed_ms = (time.perf_counter() - started) * 1000
    if elapsed_ms >= VECTOR_SCAN_SLOW_MS:
        log.warning(
            "Slow vector scan: chat=%s rows=%d dims=%d took %.0f ms (reads %.0f ms, store lock held %.0f ms)",
            chat_id,
            scanned,
            q_len // 4,
            elapsed_ms,
            reader_s * 1000,
            locked_s * 1000,
        )

    # Preserve recency (row_id DESC) on similarity ties
    top_heap.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [c[2] for c in top_heap]


def recall_dated(
    store: Any,
    chat_id: int,
    query: str,
    limit: int,
    exclude: Iterable[str] = (),
    expand_with: str = "",
    allow_avoid: bool = False,
    query_vec: Sequence[float] | bytes | None = None,
    embedding_model: str = "",
) -> list[dict]:
    """`Store.memories.recall_dated` with the vector leg of `query_vec` (None or empty: the text legs only).

    The vector scan takes the lock per page only, so it runs before `Store.memories.recall_dated` takes
    the lock. A vector scan that fails gives a WARN line and an empty vector leg; the text
    legs still run. The caller must not hold the store lock (it runs on the store's worker thread).
    """
    exclude = tuple(exclude)
    vector_rows: list[dict] | None = None
    if query_vec:
        try:
            vector_rows = vector_search(
                store,
                chat_id,
                query_vec,
                limit=max(limit * RRF_POOL_FACTOR, RRF_POOL_FLOOR),
                exclude=exclude,
                model=embedding_model,
            )
        except (sqlite3.Error, ValueError) as exc:
            log.warning("Vector search failed error=%s; recall goes on without it", type(exc).__name__)
            vector_rows = []
    return store.memories.recall_dated(
        chat_id, query, limit, exclude=exclude, expand_with=expand_with, allow_avoid=allow_avoid, vector_rows=vector_rows
    )
