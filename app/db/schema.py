"""SQLite persistence schema definitions, DDL constants, and migration tables."""

from __future__ import annotations

import re

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id       INTEGER NOT NULL,
    user_id       INTEGER NOT NULL,
    name          TEXT    NOT NULL DEFAULT '',
    text          TEXT    NOT NULL DEFAULT '',
    kind          TEXT    NOT NULL DEFAULT 'text',
    reply_to_id   INTEGER NOT NULL DEFAULT 0,
    reply_to_name TEXT    NOT NULL DEFAULT '',
    reply_to_text TEXT    NOT NULL DEFAULT '',
    ts            INTEGER NOT NULL,
    message_id    INTEGER NOT NULL DEFAULT 0,
    topic_id      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages (chat_id, id DESC);

CREATE TABLE IF NOT EXISTS message_stats_hourly (
    chat_id   INTEGER NOT NULL,
    user_id   INTEGER NOT NULL,
    hour_ts   INTEGER NOT NULL,
    name      TEXT    NOT NULL DEFAULT '',
    msg_count INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (chat_id, user_id, hour_ts)
);
CREATE INDEX IF NOT EXISTS idx_msg_stats_hourly_lookup ON message_stats_hourly (chat_id, hour_ts);

CREATE TABLE IF NOT EXISTS profiles (
    chat_id    INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    name       TEXT    NOT NULL DEFAULT '',
    username   TEXT    NOT NULL DEFAULT '',
    msg_count  INTEGER NOT NULL DEFAULT 0,
    first_seen INTEGER NOT NULL DEFAULT 0,
    last_seen  INTEGER NOT NULL DEFAULT 0,
    note       TEXT    NOT NULL DEFAULT '',
    hidden_note TEXT   NOT NULL DEFAULT '',
    affinity   INTEGER NOT NULL DEFAULT 50,
    updated_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS memories (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id       INTEGER NOT NULL,
    content       TEXT    NOT NULL,
    weight        INTEGER NOT NULL DEFAULT 0,
    ts            INTEGER NOT NULL,
    hash          TEXT    NOT NULL DEFAULT '',
    valid_from    INTEGER NOT NULL DEFAULT 0,
    invalid_at    INTEGER NOT NULL DEFAULT 0,
    superseded    INTEGER NOT NULL DEFAULT 0,
    superseded_by INTEGER NOT NULL DEFAULT 0,
    privacy       TEXT    NOT NULL DEFAULT 'public',
    embedding     BLOB,
    embedding_model TEXT NOT NULL DEFAULT '',
    -- Sender of the message the memory came from; 0 when unknown.
    source_user_id INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_memories_chat ON memories (chat_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_memories_ts ON memories (chat_id, ts DESC);

-- Two-character bigram inverted index: FTS5 trigram tokenizer requires >=3 characters,
-- so bigrams ensure 2-character keywords remain indexed and searchable.
-- Only indexes live rows (superseded = 0); grams are lowercased for case-insensitive matching.
CREATE TABLE IF NOT EXISTS memory_grams (
    chat_id   INTEGER NOT NULL,
    gram      TEXT    NOT NULL,
    memory_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_grams_lookup ON memory_grams (chat_id, gram, memory_id);
-- Reverse lookup index: speeds up _grams_backfill coverage check and prevents full-table scans.
CREATE INDEX IF NOT EXISTS idx_memory_grams_memory ON memory_grams (memory_id);

-- Unified storage for Telegram stickers and animations, distinguished by kind ('sticker' | 'animation').
CREATE TABLE IF NOT EXISTS stickers (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id   TEXT NOT NULL,
    unique_id TEXT NOT NULL UNIQUE,
    kind      TEXT NOT NULL DEFAULT 'sticker',
    emoji     TEXT NOT NULL DEFAULT '',
    set_name  TEXT NOT NULL DEFAULT '',
    tags      TEXT NOT NULL DEFAULT '',
    use_count INTEGER NOT NULL DEFAULT 0,
    last_used INTEGER NOT NULL DEFAULT 0,
    tag_tries INTEGER NOT NULL DEFAULT 0,
    ts        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stickers_emoji ON stickers (emoji);

-- Each chat where she saw a sticker or GIF. A chat can use only the stickers
-- that have a row for it. chat_id 0 = every chat: the STICKER_SETS stickers, and the
-- rows from before this table (the messages table does not keep the sticker ID).
CREATE TABLE IF NOT EXISTS sticker_chats (
    unique_id TEXT    NOT NULL,
    chat_id   INTEGER NOT NULL,
    PRIMARY KEY (unique_id, chat_id)
);
CREATE INDEX IF NOT EXISTS idx_sticker_chats_chat ON sticker_chats (chat_id);

CREATE TABLE IF NOT EXISTS counters (
    chat_id INTEGER NOT NULL,
    name    TEXT    NOT NULL,
    value   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, name)
);

-- Vision results keyed on the Telegram file id, so a meme that gets reposted or
-- forwarded is described only on its first appearance and reused thereafter.
CREATE TABLE IF NOT EXISTS media_cache (
    unique_id TEXT PRIMARY KEY,
    caption   TEXT NOT NULL DEFAULT '',
    ts        INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS thoughts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id        INTEGER NOT NULL,
    text           TEXT    NOT NULL,
    motivation     INTEGER NOT NULL,
    source_user_id INTEGER NOT NULL DEFAULT 0,
    status         TEXT    NOT NULL DEFAULT 'open',
    passes         INTEGER NOT NULL DEFAULT 0,
    created_at     INTEGER NOT NULL,
    expires_at     INTEGER NOT NULL,
    due_at         INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_thoughts_chat_status ON thoughts (chat_id, status, expires_at);

-- Things she really did in her free time. No member data: the hobby job reads no chat.
CREATE TABLE IF NOT EXISTS activities (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT    NOT NULL,
    source_url TEXT    NOT NULL DEFAULT '',
    observed   TEXT    NOT NULL DEFAULT '',
    felt       TEXT    NOT NULL DEFAULT '',
    started_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_activities_started ON activities (started_at);

CREATE TABLE IF NOT EXISTS felt_events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    felt    TEXT    NOT NULL,
    delta   INTEGER NOT NULL,
    ts      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_felt_events_chat_ts ON felt_events (chat_id, ts);

-- Periodic and daily plans: kind='week' uses ISO week keys, kind='day' uses date keys, payload stores JSON.
CREATE TABLE IF NOT EXISTS plans (
    kind         TEXT    NOT NULL,
    key          TEXT    NOT NULL,
    status       TEXT    NOT NULL DEFAULT 'pending',
    payload      TEXT    NOT NULL DEFAULT '',
    content_hash TEXT    NOT NULL DEFAULT '',
    source       TEXT    NOT NULL DEFAULT '',
    error        TEXT    NOT NULL DEFAULT '',
    created_at   INTEGER NOT NULL DEFAULT 0,
    updated_at   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, key)
);

-- Daily mood curve: baseline stores reference value, events records daily triggers, curve stores 48-slot array.
CREATE TABLE IF NOT EXISTS moods (
    key        TEXT PRIMARY KEY,
    status     TEXT NOT NULL DEFAULT 'pending',
    baseline   REAL NOT NULL DEFAULT 0.0,
    events     TEXT NOT NULL DEFAULT '',
    curve      TEXT NOT NULL DEFAULT '',
    source     TEXT NOT NULL DEFAULT '',
    error      TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0
);

-- One row per model request. Without this there is no way to tell which feature
-- is spending the money or whether the vision calls are silently failing.
CREATE TABLE IF NOT EXISTS llm_calls (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            INTEGER NOT NULL,
    kind          TEXT    NOT NULL DEFAULT 'chat',
    model         TEXT    NOT NULL DEFAULT '',
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    duration_ms   INTEGER NOT NULL DEFAULT 0,
    status        TEXT    NOT NULL DEFAULT 'ok',
    error         TEXT    NOT NULL DEFAULT '',
    chat_id       INTEGER NOT NULL DEFAULT 0,
    usage_known   INTEGER NOT NULL DEFAULT 1,
    request_id    TEXT    NOT NULL DEFAULT '',
    attempt       INTEGER NOT NULL DEFAULT 1,
    retry_reason  TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_llm_calls_ts ON llm_calls (ts DESC);

-- History compression summaries: preserves key context. UNIQUE(chat_id, upto_message_id) ensures idempotency.
CREATE TABLE IF NOT EXISTS summaries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id         INTEGER NOT NULL,
    from_message_id INTEGER NOT NULL DEFAULT 0,
    upto_message_id INTEGER NOT NULL DEFAULT 0,
    day             TEXT    NOT NULL DEFAULT '',
    text            TEXT    NOT NULL DEFAULT '',
    row_count       INTEGER NOT NULL DEFAULT 0,
    source_chars    INTEGER NOT NULL DEFAULT 0,
    ts              INTEGER NOT NULL DEFAULT 0,
    UNIQUE (chat_id, upto_message_id)
);
CREATE INDEX IF NOT EXISTS idx_summaries_chat ON summaries (chat_id, id DESC);

-- Append-only ledger of who reacted to what, including removals. A removal is a
-- row with an empty new_emoji, so nothing ever has to be deleted.
CREATE TABLE IF NOT EXISTS reactions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL DEFAULT 0,
    name       TEXT    NOT NULL DEFAULT '',
    old_emoji  TEXT    NOT NULL DEFAULT '',
    new_emoji  TEXT    NOT NULL DEFAULT '',
    ts         INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reactions_msg ON reactions (chat_id, message_id);
CREATE INDEX IF NOT EXISTS idx_reactions_ts ON reactions (ts DESC);

-- Outbound sticker send mapping: links Telegram message_id to stickers.id for reaction feedback tracking.
CREATE TABLE IF NOT EXISTS sticker_sends (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    sticker_id INTEGER NOT NULL,
    ts         INTEGER NOT NULL
);
"""

# Columns added after the first release. SQLite has no "ADD COLUMN IF NOT
# EXISTS", so each one is checked against PRAGMA table_info and skipped when it
# is already there. Tuple shape: (table, column, statement).
MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    (
        "messages",
        "reply_to_id",
        "ALTER TABLE messages ADD COLUMN reply_to_id INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "messages",
        "reply_to_name",
        "ALTER TABLE messages ADD COLUMN reply_to_name TEXT NOT NULL DEFAULT ''",
    ),
    (
        "messages",
        "reply_to_text",
        "ALTER TABLE messages ADD COLUMN reply_to_text TEXT NOT NULL DEFAULT ''",
    ),
    (
        "messages",
        "message_id",
        "ALTER TABLE messages ADD COLUMN message_id INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "messages",
        "topic_id",
        "ALTER TABLE messages ADD COLUMN topic_id INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "stickers",
        "tag_tries",
        "ALTER TABLE stickers ADD COLUMN tag_tries INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "stickers",
        "kind",
        "ALTER TABLE stickers ADD COLUMN kind TEXT NOT NULL DEFAULT 'sticker'",
    ),
    (
        "memories",
        "hash",
        "ALTER TABLE memories ADD COLUMN hash TEXT NOT NULL DEFAULT ''",
    ),
    (
        "memories",
        "valid_from",
        "ALTER TABLE memories ADD COLUMN valid_from INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "memories",
        "invalid_at",
        "ALTER TABLE memories ADD COLUMN invalid_at INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "memories",
        "superseded",
        "ALTER TABLE memories ADD COLUMN superseded INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "memories",
        "superseded_by",
        "ALTER TABLE memories ADD COLUMN superseded_by INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "memories",
        "source_user_id",
        "ALTER TABLE memories ADD COLUMN source_user_id INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "llm_calls",
        "cached_tokens",
        "ALTER TABLE llm_calls ADD COLUMN cached_tokens INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "llm_calls",
        "chat_id",
        "ALTER TABLE llm_calls ADD COLUMN chat_id INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "llm_calls",
        "usage_known",
        "ALTER TABLE llm_calls ADD COLUMN usage_known INTEGER NOT NULL DEFAULT 1",
    ),
    (
        "llm_calls",
        "request_id",
        "ALTER TABLE llm_calls ADD COLUMN request_id TEXT NOT NULL DEFAULT ''",
    ),
    (
        "llm_calls",
        "attempt",
        "ALTER TABLE llm_calls ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1",
    ),
    (
        "llm_calls",
        "retry_reason",
        "ALTER TABLE llm_calls ADD COLUMN retry_reason TEXT NOT NULL DEFAULT ''",
    ),
    (
        "stickers",
        "score",
        "ALTER TABLE stickers ADD COLUMN score INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "profiles",
        "hidden_note",
        "ALTER TABLE profiles ADD COLUMN hidden_note TEXT NOT NULL DEFAULT ''",
    ),
    (
        "memories",
        "privacy",
        "ALTER TABLE memories ADD COLUMN privacy TEXT NOT NULL DEFAULT 'public'",
    ),
    (
        "profiles",
        "affinity",
        "ALTER TABLE profiles ADD COLUMN affinity INTEGER NOT NULL DEFAULT 50",
    ),
    (
        "memories",
        "embedding",
        "ALTER TABLE memories ADD COLUMN embedding BLOB",
    ),
    (
        "memories",
        "embedding_model",
        "ALTER TABLE memories ADD COLUMN embedding_model TEXT NOT NULL DEFAULT ''",
    ),
    # A note for a later time. 0 = open now, so older rows keep their behavior.
    (
        "thoughts",
        "due_at",
        "ALTER TABLE thoughts ADD COLUMN due_at INTEGER NOT NULL DEFAULT 0",
    ),
)

# Statements that reference a migrated column, so they can only run once the
# ALTER TABLE pass above has finished. A fresh database already has the column,
# and a legacy one gets it from MIGRATIONS, so both end up here.
POST_MIGRATE: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_messages_msg_id ON messages (chat_id, message_id)",
    "CREATE INDEX IF NOT EXISTS idx_stickers_kind_emoji ON stickers (kind, emoji)",
    "CREATE INDEX IF NOT EXISTS idx_memories_hash ON memories (chat_id, hash)",
    "CREATE INDEX IF NOT EXISTS idx_memories_live ON memories (chat_id, superseded)",
    "CREATE INDEX IF NOT EXISTS idx_memories_source ON memories (source_user_id)",
    "CREATE INDEX IF NOT EXISTS idx_profiles_seen ON profiles (chat_id, last_seen DESC)",
    "CREATE INDEX IF NOT EXISTS idx_sticker_sends_msg ON sticker_sends (chat_id, message_id)",
    "CREATE INDEX IF NOT EXISTS idx_llm_calls_chat ON llm_calls (chat_id, ts DESC)",
    "CREATE INDEX IF NOT EXISTS idx_llm_calls_request_id ON llm_calls (request_id, ts DESC)",
    # prune_ledgers keeps the newest media_cache rows by `ORDER BY ts DESC`; this
    # index turns that LIMIT subquery into an ordered index scan.
    "CREATE INDEX IF NOT EXISTS idx_media_cache_ts ON media_cache (ts DESC)",
    # No pick reads it now: a pick starts from the stickers of its chat (`_SAME_ORIGIN` in stickers.py), and this
    # index has the stickers of each chat. It stays, because a schema change needs its own approval. `score` comes
    # from MIGRATIONS, hence the post-migrate placement in POST_MIGRATE.
    "CREATE INDEX IF NOT EXISTS idx_stickers_pick"
    " ON stickers (kind, score DESC, use_count ASC, last_used ASC)",
)

# Relevance index over memories. Only the trigram tokenizer handles Chinese:
# the default unicode61 tokenizer treats a whole run of hanzi as one token, so
# MATCH '生日' would find nothing. Trigram needs three characters, so one and
# two character queries go back to LIKE. This is an external-content table, so
# the text is stored once; the triggers keep the index in step with writes.
FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content,
    content='memories',
    content_rowid='id',
    tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS memories_fts_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER IF NOT EXISTS memories_fts_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content);
END;
CREATE TRIGGER IF NOT EXISTS memories_fts_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content);
    INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content);
END;
"""

# Memory append fill count (MEMORY_RECENT_FILL, defaults in app/config.py), cached in self._recent_fill.

# Retention period in days for superseded memories pruned by prune_ledgers to bound table size.
SUPERSEDED_KEEP_DAYS = 30

# The memory watermark used to be a row count, which the rolling window pinned
# at `retention` forever, so extraction stopped for good. It is now a message
# id. On upgrade the new counter is seeded to the newest id already on disk, so
# the switch costs no extra model call.
MEMORY_MARK_ID = "memory_mark_id"

# How many times the vision tagger may fail on one sticker before it is left
# alone. Kept small: a sticker the model cannot read will not read better later.
STICKER_TAG_MAX_TRIES = 2

# The call ledger is a diagnostic ring, not a permanent record.
LLM_LEDGER_ROWS = 20000

# Kept small on purpose: the group's own sticker vault is what matters, and the
# media cache is only a memo to avoid paying twice for the same picture.
MEDIA_CACHE_ROWS = 2000

# Reactions are cheap rows but arrive constantly in a busy group.
REACTION_ROWS = 20000

# One row per outgoing sticker or GIF. An old row is only needed to resolve a
# late reaction, so this ledger ages out like the others.
STICKER_SEND_ROWS = 20000

# One row per folded stretch of old chat. Each row is small, but a busy group
# produces them forever, so the ledger ages out like the others.
SUMMARY_ROWS = 5000

_CJK = re.compile(r"[\u4e00-\u9fff]")
STOP = {
    "什么", "怎么", "这个", "那个", "我们", "你们", "他们", "现在", "可以",
    "但是", "因为", "所以", "如果", "就是", "还是", "已经", "真的", "感觉",
    "然后", "可是", "这样", "那样", "一个", "没有", "不是", "知道", "时候",
}
# Characters that carry grammatical function with low lexical specificity. A bigram holding one of
# these matches half the table, so it should never crowd out a content word.
STOP_CHARS = frozenset("的是他你我她它在和就都而及与着或个这那么什怎很也还过被把给")

# Batch insert bigrams in chunks to stay well within SQLite host variable limits.
GRAM_INSERT = "INSERT INTO memory_grams (chat_id, gram, memory_id) VALUES (?, ?, ?)"
GRAM_BATCH = 200

# Reciprocal Rank Fusion (RRF) candidate pool amplification factor and base depth.
# Two-way rank 24 yields 2/(60+24)=0.0238, exceeding single-path top 1/(60+1)=0.0164.
RRF_POOL_FACTOR = 3
RRF_POOL_FLOOR = 24


# High frequency term and entity synonym mappings for bi-directional recall expansion without altering ranking.
RECALL_SYNONYMS: tuple[tuple[str, str], ...] = (
    ("大表哥", "荒野大镖客"),
    ("老头环", "艾尔登法环"),
    ("法环", "艾尔登法环"),
    ("怪猎", "怪物猎人"),
    ("博德", "博德之门"),
    ("动森", "动物森友会"),
    ("喷射", "斯普拉遁"),
    ("赛博", "赛博朋克"),
    ("星铁", "崩坏星穹铁道"),
    ("舟游", "明日方舟"),
)

# Ordinary words that contain a short alias above. An alias inside one of these
# is not a mention of the game (魔法环 is not 法环, 喷射器 is not Splatoon).
SYNONYM_BLOCKERS: dict[str, tuple[str, ...]] = {
    "法环": ("魔法环", "法环境"),
    "喷射": ("喷射器", "喷射机", "喷射式", "喷射口", "火箭喷射", "燃料喷射"),
    "赛博": ("赛博坦",),
}


