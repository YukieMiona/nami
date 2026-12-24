"""Database persistence package (app.db).

Modularized architecture:
- app.db.schema: SQLite DDL, tables, and migration constants.
- app.db.search: Bilingual keyword extraction, bigrams, FTS5 terms, and near-duplicate logic.
- app.db.profiler: SQLProfiler, profiled connections/cursors, and lag samplers.
- app.db.store: the Store. It owns the connection, the lock, the transaction, the schema setup and the
  maintenance, and it makes one object of each table group.
- app.db.clock: the clock of the Store, the one source of "now" for its rows.
- app.db.tables: TableGroup, the base of a table group of the Store. The groups: thoughts, activities,
  felt_events, llm_ledger, stickers, media_cache, reactions, counters, moods, plans, forgetme, profiles,
  messages, summaries, memories (one module for each).
- app.db.group_titles: GroupTitles, the titles of her groups in process memory (`Store.group_titles`), not a
  table.
- app.db.vectors: the float32 format of a memory vector in SQLite.

Architecture Overview:
- Two-character bigram inverted index: FTS5 trigram tokenizer requires >=3 characters,
  so bigrams ensure 2-character keywords remain indexed and searchable.
- Reciprocal Rank Fusion (RRF): candidate pool amplification and rank fusion over live memories.
"""

from __future__ import annotations

import time

from .clock import Clock
from .messages import ContextResetBoundary
from .profiler import EventLoopLagSampler, QueryStats, SQLProfiler
from .schema import STICKER_TAG_MAX_TRIES
from .search import expand_query_synonyms
from .store import Store

__all__ = [
    "STICKER_TAG_MAX_TRIES",
    "Clock",
    "ContextResetBoundary",
    "EventLoopLagSampler",
    "QueryStats",
    "SQLProfiler",
    "Store",
    "expand_query_synonyms",
    "time",
]
