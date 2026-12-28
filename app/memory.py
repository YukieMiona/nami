"""Background jobs that turn raw chat into durable memory and member profiles."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import sqlite3
import time
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

import aiohttp

from . import notes
from .db import Store
from .db.messages import forward_kind, member_parts
from .db.schema import MEMORY_MARK_ID
from .db.vectors import is_finite_vector
from .embedding import EmbeddingBatch, fit_dims, get_embedding, get_embeddings
from .i18n import get_chat_locale, normalize_locale
from .input_checks import SENSITIVE_WORDS, is_injection_memory, thought_text_blocked
from .jev import is_sensitive_note
from .llm import LLMClient, error_text
from .llm_types import LLMError
from .local_time import Zone, zone_of
from .model_json import Refused, get_object, memory_text, parse_extraction, parse_object
from .names import is_member_id, quoted, unquoted
from .prompt_files import prompt_template, with_output_language

log = logging.getLogger(__name__)


def _samples(rows: list[dict], *, events: bool = False) -> list[dict]:
    """Keep only the sender's words in text. Keep the image evidence separate for the two model inputs."""
    samples = []
    for row in rows:
        words, scene = member_parts(row)
        if events and row.get("kind") == "event":
            samples.append(dict(row, text="", sample=row["text"]))
        elif words or scene:
            sample = re.sub(r"\[((?:photo|video|animation) shows:[^\[\]]*)\]", r"\1", words, flags=re.I)
            if scene:
                sample = f"{sample} [{row['kind']} shows: {scene}]".strip()
            samples.append(dict(row, text=words, sample=sample))
    return samples


_MEMORY_SHARD_MARK_ID = "memory_shard_mark_id"
# Failure codes from MemoryWorker._extract_rows. Only malformed answers use up
# a chunk's retry budget: an outage says nothing about the chunk itself.
_EXTRACT_UNAVAILABLE = -1
_EXTRACT_MALFORMED = -2
_EXTRACT_MAX_ATTEMPTS = 3
# Retry delay after the model could not be reached: doubles per failed
# attempt, capped so a long outage costs one call per chat every few minutes.
_OUTAGE_RETRY_BASE = 5.0
_OUTAGE_RETRY_MAX = 300.0
# 5 s * 2**6 already passes the cap; a larger exponent only risks overflow.
_OUTAGE_BACKOFF_STEPS = 6
# Memories re-embedded per extraction tick: small, so the store lock and
# the embedding provider's rate limit are never held for long.
_EMBED_BACKFILL_BATCH = 10
# Memories that one steady-backfill step sends in one request. Each row
# is one fact, so 16 rows are a few KB of JSON. The old step sent 4 single
# requests and got HTTP 429; 16 rows in 1 request are 16 times fewer requests
# for each row. One measured 16-text request to the endpoint: HTTP 200
# in 2.7 s, 16 items with index 0-15, 256 values each. Half of the upper limit of
# 32 rows keeps a margin to BACKFILL_EMBED_TIMEOUT.
EMBED_BATCH_SIZE = 16
# A memory that a working endpoint gives no vector for, alone in a request, this many times is left out until the next
# start: the backfill asks the oldest rows first, so 16 such rows would stop it for all others.
VECTOR_TRIES = 3
# Seconds one steady-backfill embedding may take (a reply query keeps EMBEDDING_TIMEOUT_SECONDS).
BACKFILL_EMBED_TIMEOUT = 20.0
_PROFILE_MARK = "profile_watermark:"
PROFILE_REFRESH_MIN_INTERVAL = (
    300.0  # 单成员画像刷新时间防抖（秒），避免连续发言短时间内重复触发模型提炼
)
_monotonic = time.monotonic

_EMBEDDING_ERRORS = (aiohttp.ClientError, TimeoutError, OSError, RuntimeError, ValueError, TypeError)
_STORE_ERRORS = (sqlite3.Error, OSError)

_MEMORY_SYSTEM_EN = """You are extracting long-term memories for a group chat agent. Input is a real group chat transcript.

Extract only objective facts worth remembering long-term:
- Who likes, dislikes, or specializes in what
- Long-term commitments or promises between members
- Real-life background, profession, location, pets, birthday (if voluntarily shared)
- Strict privacy boundary: Mark topics members explicitly ask to avoid as avoid

Never record transient banter, gaming rounds, or emotional venting.
Must return valid JSON:
{
  "memories": [
    {"text": "Objective fact (third-person, concise)", "msg_id": 12345, "privacy": "public"}
  ],
  "slangs": [
    {"term": "meme/slang", "meaning": "concise explanation"}
  ],
  "thoughts": [
    {"text": "First-person note", "msg_id": 12345, "motivation": 3, "hours": 24}
  ]
}
Thoughts: her own private notes, written as she would think them, in the first person in the chat's language (我, 私, I) and never with her name: her own reason to come back to a topic later, as a friend in the group would: her view on a match, release or event the group is following, a thing she wants to add to a talk, a thing she wants to share with a member, or a question nobody answered. A note says what she thinks or wants to say, not what she wants to ask: write "Lin说周末要去海边，想跟她说记得带外套", not "不知道后来打完没" or "回头问问结果". Her view comes only from the chat lines: never write that she saw, watched, played, ate or did a thing that the chat does not show she did. The members tell the chat how a thing ended when they want to. Set hours to when it stops mattering. msg_id must be the member's message. Never write about health, illness, mood, trauma, family or money. Motivation is 1 to 5, hours is 1 to 72. Never invent facts. Zero to three.
If a fact has temporary validity, add optional field "expires_in_days": 30."""

def _bounded_int(value: Any, low: int, high: int, default: int) -> int:
    """An int from model output, or the default if it is not a finite number in range."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    return min(high, max(low, int(value)))


def _bigrams(text: str) -> set[str]:
    """Character pairs, the unit a memory line and a chat line share."""
    body = "".join(text.split())
    return {body[i : i + 2] for i in range(len(body) - 1)}


def _closest_row(text: str, rows: list[dict]) -> int:
    """Id of the chat line a memory reads most like, or 0 when none fits.

    The id tag in the transcript is the model's own answer. This is the
    fallback for an answer that came back without one, which used to put every
    memory of the batch on the one date.
    """
    mine = _bigrams(text)
    if not mine:
        return 0
    best_id, best_score = 0, 0
    for row in rows:
        score = len(mine & _bigrams(str(row.get("sample") or row.get("text") or "")))
        if score > best_score:
            best_id, best_score = int(row.get("id") or 0), score
    return best_id


def _memory_source(item: object, senders: dict[int, int] | None = None) -> tuple[str, list[int], int]:
    """One model item as (text, cited message IDs, lifetime in days). Reject the item on any invalid citation.

    The lifetime is optional and only meant for facts that stop being true on
    their own. A missing or unusable value means the memory is kept forever,
    which is also what every older item format implies, so both the plain
    string items and the dict items stay readable.
    """
    if isinstance(item, str):
        return item.strip(), [], 0
    if not isinstance(item, dict):
        return "", [], 0
    text = memory_text(item)
    if not text:
        return "", [], 0
    for key in ("msg_id", "message_id", "id"):
        raw = item.get(key)
        if isinstance(raw, bool) or raw not in (None, "", 0):
            break
    ids = []
    for value in raw if isinstance(raw, list) else [raw]:
        if value is None or value == "" or (type(value) in (int, float) and value == 0):
            continue
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        match = re.fullmatch(r"#?([0-9]{1,19})|\[#([0-9]{1,19})\]", str(value).strip())
        if not match or (senders is not None and int(match[1] or match[2]) not in senders):
            return "", [], 0
        ids.append(int(match[1] or match[2]))
    days = item.get("expires_in_days") or item.get("expires_in") or 0
    try:
        days = int(float(days))
    except (TypeError, ValueError, OverflowError):
        days = 0
    if days <= 0 or days > 36500:
        days = 0
    return text.strip(), ids, days


def _one_source(ids: list[int], senders: dict[int, int]) -> int:
    """Only explicit citations from one speaker can support a thought or an exact repeat."""
    return ids[0] if len({senders[mid] for mid in ids}) == 1 else 0


_PROFILE_SYSTEM_EN = """You are maintaining member profile impressions for a group chat bot.

Based on the provided information, synthesize the member profile:
1. notes: Public impression in 1-2 concise sentences outlining persona or representative traits (under 40 words);
2. hidden_notes: Private internal notes recording declared sensitivities, boundaries, or trauma topics that must NEVER be revealed publicly (under 60 words, empty if none).

Must return valid JSON:
{
  "notes": {"Username or ID": "Public impression"},
  "hidden_notes": {"Username or ID": "Private internal note"}
}"""

# The English text of each memory prompt when its file is missing or empty.
_MEMORY_DEFAULTS_EN = {
    "memory_extract": _MEMORY_SYSTEM_EN,
    "memory_profile": _PROFILE_SYSTEM_EN,
}

_MEMORY_OUTPUT_SUBJECTS = {
    "memory_extract": "the memory statements and slang definitions",
    "memory_profile": "the public and hidden impression notes",
}


def load_memory_prompt(name: str, locale: str | None = None) -> str:
    """Memory prompt template plus the output-language line for the chat's locale."""
    loc = normalize_locale(locale)
    subject = _MEMORY_OUTPUT_SUBJECTS.get(name)
    text = prompt_template(loc, f"{name}.txt", _MEMORY_DEFAULTS_EN.get(name, ""))
    return with_output_language(text, loc, subject, follow_chat=True) if subject else text


# Profile notes that mean "nothing known yet" in every locale; never feed one
# back to the model as a prior impression.
def _strip_member_id(text: str, user_id: int) -> str:
    """Remove a member's own user ID from a saved note before it goes back
    into a prompt. Notes written before can hold it ("(用户ID 123)");
    model output is untrusted input."""
    if not text or not user_id:
        return text
    uid = re.escape(str(int(user_id)))
    label = r"(?:user\s*id|uid|id|用户\s*ID|用戶\s*ID|ユーザー\s*ID)"
    text = re.sub(rf"[(（\[]\s*(?:{label}\s*[:：]?\s*)?{uid}\s*[)）\]]", "", text, flags=re.I)
    text = re.sub(rf"(?:{label}\s*[:：]?\s*)?(?<!\d){uid}(?!\d)", "", text, flags=re.I)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


_PLACEHOLDER_NOTES = frozenset(
    ("还没摸透", "還沒摸透", "Still getting acquainted", "まだよく知らない")
)

# Per-locale wording of the profile-refresh prompt. Each value is a
# str.format template; the structure of the prompt is the same everywhere.
_PROFILE_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "date": "Current Baseline Date: {today}",
        "member": "Member: {name}",
        "hidden": "\n[Private Note]: {hidden}",
        "prior": "\n[Prior Impression Baseline]:\n{prior}",
        "long": (
            "\n[Historical Long-term Memories (Uniform sampling from early to recent, "
            "treat as 75% primary backbone; verify [YYYY-MM] dates to avoid presenting "
            "past years as recent)]:\n{mems}"
        ),
        "recent": (
            "\n[Recent Message Samples (Treat as 25% recent dynamic context, "
            "do not overwrite long-term backbone)]:\n{sample}"
        ),
    },
    "ja": {
        "date": "現在の基準日: {today}",
        "member": "メンバー: {name}",
        "hidden": "\n[非公開メモ]: {hidden}",
        "prior": "\n【これまでの印象ベースライン】:\n{prior}",
        "long": (
            "\n【過去の長期記憶（初期から最近まで均等サンプリング。75%の主軸として扱い、"
            "[YYYY-MM]の日付を確認して過去の出来事を最近のことと混同しないこと）】:\n{mems}"
        ),
        "recent": (
            "\n【直近の発言サンプル（25%の補足的なニュアンスとして扱い、"
            "長期主軸を上書きしないこと）】:\n{sample}"
        ),
    },
    "zh-tw": {
        "date": "當前基準日期：{today}",
        "member": "羣友：{name}",
        "hidden": "\n[心底備忘]：{hidden}",
        "prior": "\n【既往印象基準】：\n{prior}",
        "long": (
            "\n【跨期歷史長期記憶（早期至近期均勻抽樣，請作為 75% 主幹，"
            "注意覈對每條記憶的 [YYYY-MM] 年月，勿將往年事件寫成近期）】：\n{mems}"
        ),
        "recent": "\n【他最近的發言（僅作 25% 近期動態點綴，勿覆蓋長期主幹）】：\n{sample}",
    },
    "zh": {
        "date": "当前基准日期：{today}",
        "member": "群友：{name}",
        "hidden": "\n[心底备忘]：{hidden}",
        "prior": "\n【既往印象基准】：\n{prior}",
        "long": (
            "\n【跨期历史长期记忆（早期至近期均匀抽样，请作为 75% 主干，"
            "注意核对每条记忆的 [YYYY-MM] 年月，勿将往年事件写成近期）】：\n{mems}"
        ),
        "recent": "\n【他最近的发言（仅作 25% 近期动态点缀，勿覆盖长期主干）】：\n{sample}",
    },
}


class MemoryWorker:
    """Runs on a counter trigger; never blocks the reply path."""

    def __init__(
        self,
        *,
        store: Store,
        llm: LLMClient,
        extract_every: int,
        profile_every: int,
        tz: Zone = 8.0,
        quiet_seconds: int = 240,
        max_batch: int = 80,
        clock: Callable[[], float] | None = None,
        embedding_base_url: str = "",
        embedding_api_key: str = "",
        embedding_model: str = "bge-small-zh-v1.5",
        embedding_func: Callable[[str], object] | None = None,
        embedding_session: object | None = None,
        embedding_timeout: float = 2.0,
        jev_settings: Any = None,
        embedding_dims: int = 0,
    ) -> None:
        self.bot_id = 0  # main sets this after get_me
        self.jev_settings = jev_settings
        self._store = store
        self._llm = llm
        self._extract_every = max(10, extract_every)
        self._profile_every = max(5, profile_every)
        self._tz = zone_of(tz)
        self._quiet_seconds = max(0, int(quiet_seconds))
        self._max_batch = max(self._extract_every, int(max_batch))
        self._locks: dict[int, asyncio.Lock] = {}
        self._last_profile_refresh: dict[tuple[int, int], float] = {}
        self._quiet_timers: dict[int, asyncio.TimerHandle] = {}
        self._quiet_tasks: set[asyncio.Task] = set()
        # Malformed-JSON attempts per (chat_id, chunk start). In memory on
        # purpose: a restart gives each chunk a fresh budget.
        self._extract_retries: dict[tuple[int, int], int] = {}
        # Consecutive provider outages per chat. While a chat is listed, a timer
        # retries its tail with backoff, so a short tail is not left waiting for
        # new traffic.
        self._outage_retries: dict[int, int] = {}
        # chat_id -> monotonic time before which no outage retry may call the model.
        self._outage_retry_at: dict[int, float] = {}
        self._clock = clock
        self._embedding_base_url = embedding_base_url
        self._embedding_api_key = embedding_api_key
        self._embedding_model = embedding_model
        self._embedding_func = embedding_func
        # Seconds that an HTTP 429 of the last backfill step asked for.
        self.backfill_retry_after: float | None = None
        # The backfill (`_learn_from`): the tries of each row with no vector, and the most rows of one request for each
        # queue: the one of a chat (its ID), and the steady one of all chats (None).
        self._vector_tries: dict[int, int] = {}
        self._embed_rows: dict[int | None, int] = {}
        self._embedding_session = embedding_session
        self._embedding_timeout = max(0.1, float(embedding_timeout))
        self._embedding_dims = max(0, int(embedding_dims))

    def _clock_now(self) -> float:
        clock_fn = self._clock if self._clock is not None else _monotonic
        return clock_fn()

    def _lock(self, chat_id: int) -> asyncio.Lock:
        """One memory job per chat, so two messages never fire LLM calls at once."""
        lock = self._locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[chat_id] = lock
        return lock

    def _chat_locale(self, chat_id: int) -> str:
        """Locale saved for this chat by /lang, else the process default."""
        return get_chat_locale(self._store, chat_id)

    def cancel_quiet_timers(self) -> None:
        """Cancel all pending quiet-lull delayed check timers upon shutdown."""
        for timer in list(self._quiet_timers.values()):
            timer.cancel()
        self._quiet_timers.clear()
        self._outage_retries.clear()
        self._outage_retry_at.clear()

    async def drain_quiet_work(self, timeout: float = 5.0) -> None:
        """Cancel all pending quiet timers and let active quiet tasks finish before shutdown."""
        self.cancel_quiet_timers()
        tasks = [t for t in self._quiet_tasks if not t.done()]
        if not tasks:
            return
        _, still_running = await asyncio.wait(tasks, timeout=timeout)
        for t in still_running:
            t.cancel()
        if still_running:
            await asyncio.gather(*still_running, return_exceptions=True)

    def _schedule_quiet_check(self, chat_id: int, chat_title: str, delay: float) -> None:
        """Schedule a delayed extraction check when quiet seconds expire."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        old_timer = self._quiet_timers.pop(chat_id, None)
        if old_timer is not None:
            old_timer.cancel()

        def _on_quiet_lull() -> None:
            self._quiet_timers.pop(chat_id, None)

            async def _run_quiet() -> None:
                try:
                    await self.maybe_extract_memories(chat_id, chat_title)
                except Exception as exc:  # a background task must never die silently
                    log.error("Quiet extraction task failed chat=%s error=%s", chat_id, type(exc).__name__)

            task = asyncio.create_task(_run_quiet())
            self._quiet_tasks.add(task)
            task.add_done_callback(self._quiet_tasks.discard)

        self._quiet_timers[chat_id] = loop.call_later(max(0.1, delay), _on_quiet_lull)

    def _pending_count(self, chat_id: int, newest: int, mark: int) -> int:
        """Count actual messages stored for this chat above watermark."""
        if newest <= mark:
            return 0
        return self._store.messages.count_since(chat_id, mark, newest)

    def _has_pending_retry(self, chat_id: int) -> bool:
        """True while a chunk of this chat waits for a malformed-JSON or outage retry."""
        return chat_id in self._outage_retries or any(
            cid == chat_id for cid, _ in self._extract_retries
        )

    def _should_wait(self, chat_id: int, newest: int, chat_title: str = "") -> bool:
        """True while the pile is small and the group is still mid-conversation.

        Firing on a bare message count cut live conversations in half, because
        the batch ended wherever the counter happened to cross the line.
        Waiting for a lull keeps one exchange inside one batch. A pile that
        grew past `max_batch` is taken as it stands, so a busy group that
        never goes quiet still gets its memories written.
        """
        if newest <= 0:
            return True
        if self._has_pending_retry(chat_id):
            # A chunk is waiting for its retry (malformed JSON or provider outage).
            # Its turn must not depend on the pile size or the quiet window, or a short
            # tail never retries.
            return False
        mark = self._store.counters.get(chat_id, MEMORY_MARK_ID)
        pending = self._pending_count(chat_id, newest, mark)
        if pending < self._extract_every:
            old_timer = self._quiet_timers.pop(chat_id, None)
            if old_timer is not None:
                old_timer.cancel()
            return True

        # Cap forced-extraction threshold by retention window so that a busy chat
        # that never pauses for _quiet_seconds still triggers extraction before
        # retention pruning begins discarding unextracted messages.
        retention = getattr(getattr(self._store, "messages", None), "retention", 0)
        forced_threshold = self._max_batch
        if retention > 0:
            slack = max(20, retention // 10)
            forced_threshold = min(self._max_batch, max(self._extract_every, retention - slack))

        if pending >= forced_threshold:
            return False

        # If retention pruning has already started discarding messages above the watermark,
        # force extraction immediately so surviving unextracted messages are not lost.
        if mark > 0:
            oldest_retained = self._store.messages.min_id(chat_id)
            if oldest_retained > mark:
                return False

        newest_ts = self._store.messages.ts_of(newest)
        if newest_ts <= 0:
            return False
        elapsed = time.time() - newest_ts
        if elapsed < self._quiet_seconds:
            # Group is still actively chatting within quiet window; schedule delayed re-check
            remaining = self._quiet_seconds - elapsed + 0.5
            self._schedule_quiet_check(chat_id, chat_title, remaining)
            return True
        return False

    async def maybe_extract_memories(self, chat_id: int, chat_title: str) -> int:
        """Extract long-term memories once enough new messages have piled up.

        The watermark is the newest message id, so it keeps advancing after the
        rolling window starts deleting old rows. A row count would be pinned at
        `retention` and stall extraction for good.

        Everything above the watermark is walked from its oldest end in chunks,
        so a stop long enough to outgrow one chunk cannot hide the messages in
        between. The watermark moves past each chunk as soon as that chunk is
        done. A chunk the model cannot reach stays put for the next tick. A
        chunk that comes back as malformed JSON is retried on a short timer,
        up to _EXTRACT_MAX_ATTEMPTS times, and then skipped so one bad
        stretch cannot stall the chat for good.

        The one hook into memory housekeeping: once this tick has actually
        stored something (`added > 0`), `memories.dedupe` runs once to fold
        near-duplicates. That count is the whole throttle — a tick that wrote
        nothing costs no scan. Dedupe is best-effort and never changes the
        value this method returns.
        """
        retry_at = self._outage_retry_at.get(chat_id)
        if retry_at is not None and time.monotonic() < retry_at:
            # Provider outage backoff: new messages must not re-poll the model
            # before the timer scheduled for retry_at fires.
            return 0
        lock = self._lock(chat_id)
        if lock.locked():
            # If the per-chat lock is busy, reschedule so extraction or retry is not lost
            mark = self._store.counters.get(chat_id, MEMORY_MARK_ID)
            newest = self._store.messages.max_id(chat_id)
            if self._has_pending_retry(chat_id) or self._pending_count(chat_id, newest, mark) >= self._extract_every:
                self._schedule_quiet_check(chat_id, chat_title, 1.0)
            return 0
        if self._should_wait(chat_id, self._store.messages.max_id(chat_id), chat_title):
            return 0

        async with lock:
            newest = self._store.messages.max_id(chat_id)
            if self._should_wait(chat_id, newest, chat_title):
                return 0
            mark = self._store.counters.get(chat_id, MEMORY_MARK_ID)
            shard_mark = max(self._store.counters.get(chat_id, _MEMORY_SHARD_MARK_ID), mark)
            # A budget whose chunk now lies behind the watermark can never be
            # used again; left behind, it would keep bypassing the quiet gate.
            self._extract_retries = {
                (cid, c): n
                for (cid, c), n in self._extract_retries.items()
                if cid != chat_id or c >= mark
            }
            chunk = max(40, self._extract_every)
            added = 0
            cursor = mark
            while True:
                rows = self._store.messages.after(chat_id, cursor, chunk)
                if not rows:
                    break
                max_row_id = int(rows[-1]["id"])
                count = await self._extract_rows(
                    chat_id,
                    chat_title,
                    rows,
                    is_replay=max_row_id <= shard_mark,
                    shard_mark=shard_mark,
                    initial_mark=mark,
                )
                if count == _EXTRACT_UNAVAILABLE:
                    # The model could not be reached. Nothing is wrong with
                    # this chunk, so it keeps its place and its retry budget.
                    # A timer retries it with backoff, so a short tail does
                    # not wait for new messages.
                    outages = min(self._outage_retries.get(chat_id, 0) + 1, _OUTAGE_BACKOFF_STEPS + 1)
                    self._outage_retries[chat_id] = outages
                    delay = min(_OUTAGE_RETRY_BASE * 2 ** (outages - 1), _OUTAGE_RETRY_MAX)
                    # A small slack so the timer firing at the deadline is let through.
                    self._outage_retry_at[chat_id] = time.monotonic() + delay - 0.5
                    self._schedule_quiet_check(chat_id, chat_title, delay)
                    break
                # The model answered, so any outage streak is over.
                self._outage_retries.pop(chat_id, None)
                self._outage_retry_at.pop(chat_id, None)
                key = (chat_id, cursor)
                if count == _EXTRACT_MALFORMED:
                    retries = self._extract_retries.get(key, 0) + 1
                    if retries < _EXTRACT_MAX_ATTEMPTS:
                        self._extract_retries[key] = retries
                        log.warning(
                            "Memory extraction answer not parsed chat=%s cursor=%s"
                            " attempt=%d/%d retry_in=%.0fs",
                            chat_id,
                            cursor,
                            retries,
                            _EXTRACT_MAX_ATTEMPTS,
                            2.0 * retries,
                        )
                        self._schedule_quiet_check(chat_id, chat_title, 2.0 * retries)
                        break
                    log.error(
                        "Memory extraction stopped chat=%s cursor=%s malformed_answers=%d;"
                        " the chunk is skipped",
                        chat_id,
                        cursor,
                        retries,
                    )
                else:
                    added += count
                self._extract_retries.pop(key, None)
                # The chunk is finished, either extracted or given up on. Commit
                # the watermark now, so a later chunk's failure cannot send the
                # walk back over it and spend a fresh retry budget there.
                cursor = max_row_id
                self._store.counters.set(chat_id, MEMORY_MARK_ID, cursor)
                if cursor > shard_mark:
                    shard_mark = cursor
                    self._store.counters.advance(chat_id, _MEMORY_SHARD_MARK_ID, shard_mark)
                if cursor >= newest:
                    break
            await self._dedupe_after_extract(chat_id, added)
            await self._backfill_embeddings(chat_id)
            return added

    async def _embed(self, text: str, *, timeout: float | None = None) -> object | None:
        """Embedding for one memory text, or None when no vector engine is set or it fails."""
        if self._embedding_func is not None:
            try:
                res_v = self._embedding_func(text)
                if asyncio.iscoroutine(res_v) or isinstance(res_v, asyncio.Future):
                    res_v = await (asyncio.wait_for(res_v, timeout) if timeout is not None else res_v)
                return fit_dims(res_v, self._embedding_dims) if isinstance(res_v, (list, tuple)) else res_v
            except _EMBEDDING_ERRORS as exc:
                log.warning("Memory embedding failed chars=%d error=%s", len(text), type(exc).__name__)
                return None
        if not self._embedding_base_url:
            return None
        try:
            return fit_dims(
                await get_embedding(
                    text,
                    base_url=self._embedding_base_url,
                    api_key=self._embedding_api_key,
                    model=self._embedding_model,
                    timeout=self._embedding_timeout if timeout is None else timeout,
                    session=self._embedding_session,
                    dimensions=self._embedding_dims,
                ),
                self._embedding_dims,
            )
        except _EMBEDDING_ERRORS as exc:
            log.warning("Memory embedding failed chars=%d error=%s", len(text), type(exc).__name__)
            return None

    async def _backfill_embeddings(self, chat_id: int) -> int:
        """Embed a few memories stored without a vector, or with another model's.

        A memory keeps a NULL embedding when the provider was down at extraction
        time. Each finished extraction tick retries up to _EMBED_BACKFILL_BATCH
        of them, oldest first, in one request, so an outage costs one call.
        Best-effort: never raises.
        """
        return await self._backfill(chat_id, _EMBED_BACKFILL_BATCH)

    def _backfill_timeout(self) -> float:
        """A backfill call may wait longer than a reply query: nobody waits on it.

        With the reply limit (2 s) a loaded host or a model that wakes from
        sleep (3.4 s) failed most backfill calls (2026-11-06).
        """
        return max(self._embedding_timeout, BACKFILL_EMBED_TIMEOUT)

    def _vector_queue(self, chat_id: int | None, limit: int) -> list[dict]:
        """The oldest memories with no vector, without the rows that get none (`_learn_from`). Blocking."""
        skip = [row_id for row_id, tries in list(self._vector_tries.items()) if tries >= VECTOR_TRIES]
        limit = min(limit, self._embed_rows.get(chat_id, limit))
        return self._store.memories.unembedded(chat_id, self._embedding_model, limit, skip)

    async def _learn_from(self, chat_id: int | None, rows: list[dict], batch: EmbeddingBatch) -> None:
        """After a request for the queue of `chat_id`: find the rows that never get a vector, so that they do not stop the queue.

        An answer with no vector at all (`EmbeddingBatch.answered`) does not tell which text is the reason: the next request
        has half of the rows, down to one row. Then a request with one plain word tells if that row is the reason, or if the
        endpoint has no vector for any text (a wrong model name): in that case all rows stay in the queue."""
        if any(vec is not None for vec in batch.vectors):
            self._embed_rows[chat_id] = min(EMBED_BATCH_SIZE, self._embed_rows.get(chat_id, EMBED_BATCH_SIZE) * 2)
        elif batch.answered and len(rows) > 1:
            self._embed_rows[chat_id] = len(rows) // 2
        elif batch.answered and rows and (await self._embed_many(["hello"], timeout=self._backfill_timeout())).vectors[0] is not None:
            row_id = int(rows[0]["id"])
            self._vector_tries[row_id] = self._vector_tries.get(row_id, 0) + 1
            if self._vector_tries[row_id] == VECTOR_TRIES:
                log.warning("Memory left out of the vector index until the next start id=%d; keyword search finds it", row_id)

    async def _embed_many(self, texts: list[str], *, timeout: float, changes: int | None = None) -> EmbeddingBatch:
        """Vectors for `texts` in order (None for a failed text), as `embedding.get_embeddings` gives them.

        The endpoint gets one request for all texts. An `embedding_func`
        gets one call for each text and stops at the first failure.
        """
        if self._embedding_func is not None:
            found: list[object | None] = [None] * len(texts)
            for i, text in enumerate(texts):
                if changes is not None and self._store.forgetme.changes != changes:
                    break
                vec = await self._embed(text, timeout=timeout)
                if not vec or not is_finite_vector(vec):
                    break
                found[i] = vec
            return EmbeddingBatch(found)
        if not self._embedding_base_url or not texts or (changes is not None and self._store.forgetme.changes != changes):
            return EmbeddingBatch([None] * len(texts))
        batch = await get_embeddings(
            texts,
            base_url=self._embedding_base_url,
            api_key=self._embedding_api_key,
            model=self._embedding_model,
            timeout=timeout,
            session=self._embedding_session,
            dimensions=self._embedding_dims,
        )
        batch.vectors[:] = [fit_dims(vec, self._embedding_dims) for vec in batch.vectors]
        return batch

    async def backfill_step(self, limit: int = EMBED_BATCH_SIZE) -> int:
        """Embed up to `limit` memories without a vector, from any chat, in one request.

        The per-extraction backfill takes 10 rows of one chat, so 8,772 old rows
        would wait for weeks. The steady loop in main calls this every few
        seconds. Store reads and writes run off the event loop. A sleeping or
        absent service costs one call of at most BACKFILL_EMBED_TIMEOUT seconds.
        After an HTTP 429 with `Retry-After`, `backfill_retry_after` has its
        seconds until the next step; else it is None.
        Never raises.
        """
        self.backfill_retry_after = None
        return await self._backfill(None, limit)

    async def _backfill(self, chat_id: int | None, limit: int) -> int:
        """Each queue uses one consent snapshot, from before the read to the last write."""
        if self._embedding_func is None and not self._embedding_base_url:
            return 0
        try:
            changes = self._store.forgetme.changes
            rows = await asyncio.to_thread(self._vector_queue, chat_id, limit)
            batch = await self._embed_many(
                [row["content"] for row in rows], timeout=self._backfill_timeout(), changes=changes,
            )
            if chat_id is None:
                self.backfill_retry_after = batch.retry_after
            await self._learn_from(chat_id, rows, batch)
            by_chat: dict[int, dict[int, object]] = {}
            for row, vec in zip(rows, batch.vectors, strict=True):
                if vec is not None:
                    by_chat.setdefault(int(row["chat_id"]), {})[int(row["id"])] = vec
            if not by_chat:
                return 0

            def save() -> int:
                with self._store.transaction():
                    if self._store.forgetme.changes != changes:
                        return 0
                    return sum(
                        self._store.memories.backfill_embeddings(cid, vectors, self._embedding_model)
                        for cid, vectors in by_chat.items()
                    )

            return await asyncio.to_thread(save)
        except (*_STORE_ERRORS, *_EMBEDDING_ERRORS) as exc:
            log.warning("Embedding backfill failed chat=%s error=%s", chat_id, type(exc).__name__)
            return 0

    async def _dedupe_after_extract(self, chat_id: int, added: int) -> None:
        """Fold near-duplicate memories right after a batch actually wrote some.

        The extractor keeps restating known facts in fresh words, and recall
        then spends its budget on the same fact twice. Collapsing them on the
        spot removes the need for a separate scheduled pass.

        Trigger: `added > 0`, the number of rows this tick stored. That single
        gate is the whole throttle, so an idle group, an empty batch and a
        failed call with nothing written before it all pay no full-table scan.
        A tick that wrote rows and then hit a later failed chunk still
        deduplicates, because those rows really are in the table.

        The scan takes seconds on a large table, so it gets its own thread: the
        store's one worker also records every message. Any failure is logged and swallowed:
        housekeeping must never break memory extraction or change its result.
        """
        if added <= 0:
            return
        try:
            result = await asyncio.to_thread(
                self._store.memories.dedupe, threshold=0.8, apply=True, chat_id=chat_id, bot_id=self.bot_id
            )
            dropped = int((result or {}).get("superseded") or 0)
        except _STORE_ERRORS as exc:  # 辅助去重异常不中断记忆抽取主流程
            log.warning("Memory dedupe skipped chat=%s: %s", chat_id, exc)
            return
        if dropped:
            log.info("Memory dedupe merged chat=%s duplicates=%d", chat_id, dropped)

    async def _extract_rows(
        self,
        chat_id: int,
        chat_title: str,
        rows: list[dict],
        *,
        is_replay: bool = False,
        shard_mark: int = 0,
        initial_mark: int = 0,
    ) -> int:
        """Return how many memories were stored, or a negative failure code.

        _EXTRACT_UNAVAILABLE: the model call itself failed (outage, timeout).
        _EXTRACT_MALFORMED: the model answered, but not with usable JSON.
        """
        changes = self._store.forgetme.changes
        rows = [row for row in rows if not forward_kind(row.get("kind"))]
        opted_out = {
            uid
            for uid in {int(r.get("user_id") or 0) for r in rows}
            if uid and self._store.forgetme.opted_out(uid)
        }
        lines = [
            r
            for r in rows
            if (r.get("text") or "").strip()
            and int(r.get("user_id") or 0) not in opted_out
            # A poll line holds options, not the words of the member who sent it.
            and r.get("kind") != "poll"
        ]
        # A line of another member that names a /forgetme member (the name matcher of the profile
        # path), or that answers a message of one, does not go to the prompt either.
        visible = self._store.forgetme.drop_lines(lines, read="memory_extract", chat_id=chat_id)
        lines = _samples(visible, events=True)
        # One line for each message: with its own line ends, a message could have a line of another member in it.
        # The whole name: the model copies it into a fact, and /forgetme finds the member by it.
        transcript = "\n".join(f"[#{int(r['id'])}] {quoted(r['name'], chars=None)}：{' '.join(r['sample'].split())}" for r in lines)
        if len(transcript) < 80:
            return 0

        # Anchor relative words to the oldest moment of this chunk, not to the
        # day this job runs. A row reading 「明天过生日」 was written near the
        # date it was sent, so the newest stamp would read it against a day
        # that has already moved past the fact.
        stamps = [int(r.get("ts") or 0) for r in rows if int(r.get("ts") or 0) > 0]
        observed = min(stamps) if stamps else int(time.time())
        day = datetime.fromtimestamp(observed, self._tz).strftime(
            "%Y-%m-%d"
        )

        chat_loc = self._chat_locale(chat_id)

        if chat_loc == "en":
            extract_prompt = f"Group: {chat_title}\nDate of this chat segment: {day or 'Unknown'}\n\nRecent chat transcript:\n{transcript}"
        elif chat_loc == "ja":
            extract_prompt = f"グループ名: {chat_title}\nこのチャットの日付: {day or 'Unknown'}\n\n最近のチャット履歴:\n{transcript}"
        elif chat_loc == "zh-tw":
            extract_prompt = (
                f"羣名：{chat_title}\n這段聊天發生的日期：{day}\n\n最近聊天記錄：\n{transcript}"
            )
        else:
            extract_prompt = (
                f"群名：{chat_title}\n这段聊天发生的日期：{day}\n\n最近聊天记录：\n{transcript}"
            )
        fallback_sys = _MEMORY_SYSTEM_EN
        try:
            raw = await self._llm.complete(
                load_memory_prompt("memory_extract", locale=chat_loc) or fallback_sys,
                extract_prompt,
                max_tokens=800,
                json_mode=True,
                thinking=False,
                kind="memory",
            )
        except LLMError as exc:
            log.warning("Memory extraction call failed chat=%s error=%s", chat_id, error_text(exc))
            return _EXTRACT_UNAVAILABLE

        # One date per batch is what made every memory of a slow pass claim the
        # same day. Each line is stamped with the message it came from instead.
        by_id = {int(r["id"]): int(r.get("ts") or 0) for r in lines}
        sender_of = {int(r["id"]): int(r.get("user_id") or 0) for r in lines}

        # An answer that does not parse, or parses into something other
        # than the expected schema, is malformed and spends retry budget.
        parsed = parse_extraction(raw)
        if isinstance(parsed, Refused):
            log.warning("Memory extraction answer refused chat=%s chars=%d reason=%s", chat_id, len((raw or "").strip()), parsed.reason)
            return _EXTRACT_MALFORMED
        items, slangs = parsed.memories, parsed.slangs
        if parsed.dropped or parsed.restricted:
            log.warning("Memory extraction repaired chat=%s kept=%d dropped=%d fields=%s restricted=%d reason=invalid_fields",
                        chat_id, len(items) + len(slangs) + len(parsed.thoughts), parsed.dropped,
                        ",".join(parsed.dropped_fields) or "privacy", parsed.restricted)
        speakers = {int(r.get("user_id") or 0) for r in rows} - opted_out - {0}

        def stale() -> bool:
            """A /forgetme since the start: the prompt had a line of, about or to that member, who can be no speaker."""
            return self._store.forgetme.changes != changes and (
                self._any_opted_out(speakers)
                or len(self._store.forgetme.drop_lines(visible, read="memory_extract", chat_id=chat_id)) != len(visible)
            )

        if stale():
            # Someone opted out while the model was answering. Redo the chunk
            # without their lines; the excluded set only grows, so this ends.
            log.info("Re-extracting chat=%s: a member opted out mid-call", chat_id)
            return await self._extract_rows(
                chat_id,
                chat_title,
                rows,
                is_replay=is_replay,
                shard_mark=shard_mark,
                initial_mark=initial_mark,
            )
        names = {str(r["name"]) for r in lines}
        candidates: list[tuple[str, dict]] = []
        shown = tuple((uid, " ".join(str(r["name"]).split()).casefold()) for r in lines
                      if is_member_id(uid := sender_of[int(r["id"])], self.bot_id))
        ambiguous = 0
        for item in items:
            text, ids, expires_in = _memory_source(item, sender_of)
            text = unquoted(text, names)
            if not 4 <= len(text) <= 120 or is_injection_memory(text):
                continue
            source = _one_source(ids, sender_of)
            sender = sender_of.get(source, 0)
            named = False
            if not source:
                # Only the cited rows count when present. Similarity can date a fact but cannot identify its author.
                humans = {sender_of[mid] for mid in ids or sender_of if is_member_id(sender_of[mid], self.bot_id)}
                named = len(humans) != 1
                sender = self._store.memories.named_member(
                    chat_id, text, bot_id=self.bot_id, shown=shown,
                ) if named else humans.pop()
            # An explicit citation can identify a channel. Only inference needs a human member.
            if not sender:
                ambiguous += 1
                continue
            inferred = not source
            if inferred:
                # A member named in a fact can opt out during embedding without having spoken in this batch.
                speakers.add(sender)
                source = _closest_row(text, lines)
            # Privacy tier determination: honor model's privacy tag while preserving keyword avoidance fallback.
            raw_priv = str(item.get("privacy") if isinstance(item, dict) else "").strip().lower()
            if raw_priv in ("avoid", "private"):
                privacy = "avoid"
            else:
                privacy = "public"
                lower_text = text.lower()
                if any(
                    k in lower_text
                    for k in SENSITIVE_WORDS
                ):
                    privacy = "avoid"

            # Weighted check:
            # 若整片属于重放分片 (is_replay 为 True) 或该记忆的来源落在已抽取分片水位线内 (source <= shard_mark)，
            # 说明属于下游分片失败后的重放重试，抑制重复加权 (reweight=False)。
            # 来自全新消息 (source > shard_mark 且非重放分片) 的提炼，保留加权自增 (reweight=True)。
            effective_mark = shard_mark or initial_mark
            item_is_replay = is_replay or (effective_mark > 0 and 0 < source <= effective_mark)
            reweight = not item_is_replay

            candidates.append(
                (
                    text,
                    {
                        "observed": by_id.get(source, observed),
                        "source_user_id": sender,
                        "inferred": inferred,
                        "named": named,
                        "expires_in": expires_in,
                        "privacy": privacy,
                        "reweight": reweight,
                    },
                )
            )

        # Embed everything before writing anything, so the consent check below
        # follows the last await and a redo never meets half-stored facts.
        # No text of the chunk goes to the embedding service after a /forgetme: the chunk is redone.
        vectors = [None if stale() else await self._embed(text) for text, _ in candidates]
        if candidates and stale():
            log.info("Re-extracting chat=%s: a member opted out while embedding", chat_id)
            return await self._extract_rows(
                chat_id,
                chat_title,
                rows,
                is_replay=is_replay,
                shard_mark=shard_mark,
                initial_mark=initial_mark,
            )
        if ambiguous:
            log.info("Memories skipped chat=%s reason=ambiguous_author count=%d", chat_id, ambiguous)
        added = 0
        for (text, fields), vec in zip(candidates, vectors, strict=True):
            added += self._store.memories.add(
                chat_id,
                text,
                embedding=vec, bot_id=self.bot_id,
                embedding_model=self._embedding_model if vec is not None else "",
                **fields,
            )
        if added < len(candidates):
            # The words have no known speaker, and the member has other words on the fact.
            log.info("Memories skipped chat=%s reason=no_known_speaker count=%d", chat_id, len(candidates) - added)

        if slangs:
            # Only the body of one visible member line can attest a term. Names and bot replies cannot.
            bodies = [" ".join(r["text"].split()) for r in lines
                      if (sender := sender_of[int(r["id"])]) > 0 and sender != self.bot_id]
            existing_slangs = {word.casefold() for word in self._store.plans.list_slangs(chat_id)}
            slang_added = 0
            for term, meaning in slangs:
                if not (2 <= len(term) <= 16 and 2 <= len(meaning) <= 80) or term.casefold() in existing_slangs:
                    continue
                word = re.escape(term.casefold())
                left = r"(?<![a-z0-9])" if term[0].isascii() and term[0].isalnum() else ""
                right = r"(?![a-z0-9])" if term[-1].isascii() and term[-1].isalnum() else ""
                pattern = left + word + right
                for body in bodies:
                    if match := re.search(pattern, body.casefold()):
                        positions = [i for i, ch in enumerate(body) for _ in ch.casefold()]
                        shown = body[positions[match.start()]:positions[match.end() - 1] + 1]
                        if shown.casefold() == term.casefold():
                            self._store.plans.set_slang(chat_id, shown, meaning)
                            existing_slangs.add(shown.casefold())
                            slang_added += 1
                            break
            if slang_added:
                log.info("Slang learned chat=%s added=%d", chat_id, slang_added)

        if parsed.thoughts and not is_replay:
            mark = shard_mark or initial_mark
            fresh = {mid: uid for mid, uid in sender_of.items() if mid > mark}
            try:
                await self._save_thoughts(chat_id, parsed.thoughts, fresh, by_id, names)
            except _STORE_ERRORS as exc:
                log.error("Thoughts not saved chat=%s: %s", chat_id, exc)

        if items:
            log.info("Memories added chat=%s added=%d refused=%d", chat_id, added, len(items) - added)
        return added

    async def _save_thoughts(
        self, chat_id: int, items: Any, sender_of: dict[int, int], sent_at: dict[int, int], names: Iterable[str] = (),
    ) -> None:
        """Keep what she may want to bring up. The model read member text, so check each field."""
        if not isinstance(items, list):
            return
        now = time.time()
        boundary = self._store.messages.context_reset_boundary(chat_id)

        changes = self._store.forgetme.changes

        def forgotten_since() -> bool:
            """A member used /forgetme during this save. A thought can be about each member of the chat, by name or not, so
            no other thought is kept."""
            return self._store.forgetme.changes != changes

        for item in items[:3]:
            if not isinstance(item, dict):
                continue
            text, ids, _ = _memory_source(item, sender_of)
            text = unquoted(text, names)
            # Without a known message, /forgetme could not find this thought later.
            source = _one_source(ids, sender_of)
            sender = sender_of.get(source, 0)
            if not 4 <= len(text) <= 120 or sender in (0, self.bot_id) or is_injection_memory(text):
                continue
            # The model did not read a line of such a member, but it can give the ID of one.
            if self._store.forgetme.opted_out(sender):
                continue
            if str(item.get("privacy") or "").strip().lower() in ("avoid", "private"):
                continue
            # She says a thought in front of the group, so this list is the last gate.
            if thought_text_blocked(text):
                continue
            said_at = sent_at.get(source, 0)
            # Both tests: a thought on the old topic must not outlive a reset.
            if boundary.hides({"id": source, "ts": said_at}) or said_at <= boundary.ts:
                continue
            # A backlog chunk is old news: the clock starts when the member spoke.
            hours = _bounded_int(item.get("hours"), 1, 72, 24)
            hours_left = hours - int((now - said_at) // 3600)
            if hours_left <= 0:
                continue
            # Last, so a note that would be dropped anyway never leaves. A /forgetme can land during each
            # await of this loop: no note leaves after it (`jev.ask` examines its own wait).
            if forgotten_since():
                return
            if await is_sensitive_note(text, self.jev_settings, chat_id, store=self._store):
                continue
            # A topic of this member that she said in the last 24 hours. Before the checks below: no
            # await may come between them and the save.
            if forgotten_since():
                return
            if await notes.topic_said(self._store, self.jev_settings, chat_id, text, sender):
                continue
            # A reset or /forgetme can land during the Jev calls.
            boundary = self._store.messages.context_reset_boundary(chat_id)
            if boundary.hides({"id": source, "ts": said_at}) or said_at <= boundary.ts:
                continue
            if forgotten_since():
                return
            motivation = _bounded_int(item.get("motivation"), 1, 5, 3)
            notes.add(
                self._store, chat_id, text, motivation=motivation, source_user_id=sender, hours=hours_left,
                source="memory",
            )

    def _any_opted_out(self, user_ids: set[int]) -> bool:
        """Whether any of these speakers has opted out of being noted."""
        return any(self._store.forgetme.opted_out(uid) for uid in user_ids)

    async def maybe_refresh_profile(self, chat_id: int, user_id: int, name: str) -> None:
        """Update the robot's private impression of one member with debounce protection."""
        now = self._clock_now()
        last_time = self._last_profile_refresh.get((chat_id, user_id))
        if last_time is not None and now - last_time < PROFILE_REFRESH_MIN_INTERVAL:
            return
        if self._store.forgetme.opted_out(user_id):
            return

        mark = f"{_PROFILE_MARK}{user_id}"
        # The store reads run on the store thread, so the loop serves the chats meanwhile.
        if not await self._store.run(self._profile_due, chat_id, user_id, mark):
            return

        async with self._lock(chat_id):
            now = self._clock_now()
            last_time = self._last_profile_refresh.get((chat_id, user_id))
            if last_time is not None and now - last_time < PROFILE_REFRESH_MIN_INTERVAL:
                return

            count = await self._store.run(self._profile_due, chat_id, user_id, mark)
            if not count:
                return
            rows = await self._store.run(self._store.messages.recent, chat_id, 60)
            if await self._refresh_from_rows(chat_id, user_id, name, rows):
                self._last_profile_refresh[(chat_id, user_id)] = self._clock_now()
                self._store.counters.set(chat_id, mark, count)

    def _profile_due(self, chat_id: int, user_id: int, mark: str) -> int:
        """The message count of the member when a profile refresh is due, else 0. Blocking: use Store.run."""
        profile = self._store.profiles.get(chat_id, user_id)
        count = int((profile or {}).get("msg_count") or 0)
        if count == 0 or count - self._store.counters.get(chat_id, mark) < self._profile_every:
            return 0
        return count

    def _profile_inputs(
        self, chat_id: int, user_id: int, name: str, rows: list[dict], reset_prior: bool
    ) -> tuple[list[dict], list[str], str, str] | None:
        """The member's texts, long memories and prior notes for a profile prompt, or None when there are none.

        Blocking: use Store.run.
        """
        for_trace = {"read": "profile_refresh", "chat_id": chat_id}

        def usable(found: list[dict]) -> list[dict]:
            # A message that names or answers a /forgetme member does not go to the prompt. A poll line holds
            # options, not the words of the member who sent it.
            texts = [r for r in found if (r.get("text") or "").strip() and r.get("kind") != "poll"]
            return _samples(self._store.forgetme.drop_lines(texts, **for_trace))

        mine = usable([r for r in rows if r["user_id"] == user_id])
        if len(mine) < 5:
            user_rows = usable(self._store.messages.recent_of_user(chat_id, user_id, 12))
            if len(user_rows) > len(mine):
                mine = user_rows
        long_mems = self._store.memories.sample_of_member(
            chat_id, name, limit=28, user_id=user_id, bot_id=self.bot_id
        )
        if not mine and not long_mems:
            return None

        profile = self._store.profiles.get(chat_id, user_id) or {}
        old_note = "" if reset_prior else _strip_member_id(str(profile.get("note") or "").strip(), user_id)
        old_hidden = "" if reset_prior else _strip_member_id(str(profile.get("hidden_note") or "").strip(), user_id)
        # A prior note that names a /forgetme member does not go to the prompt again, so the new
        # note is written without it. The roster does not show such a note either.
        old_note = "" if self._store.forgetme.names_member(old_note, **for_trace) else old_note
        old_hidden = "" if self._store.forgetme.names_member(old_hidden, **for_trace) else old_hidden
        return mine, long_mems, old_note, old_hidden

    async def _refresh_from_rows(
        self,
        chat_id: int,
        user_id: int,
        name: str,
        rows: list[dict],
        *,
        reset_prior: bool = False,
        kind: str = "profile",
    ) -> bool:
        """融合既往印象、跨期历史长期记忆与最近发言更新群友印象。"""
        # A /forgetme member gets no new note: the owner's remold in /whoami also comes here.
        if self._store.forgetme.opted_out(user_id):
            log.info("Profile update skipped chat=%s user=%s kind=%s reason=opted_out", chat_id, user_id, kind)
            return False
        # The reads and the MMR ranking of memories.sample_of_member took 0.4 s to 0.9 s with 2,000
        # memories of one member on a 2-core host: they run on the store thread, not on the loop.
        inputs = await self._store.run(self._profile_inputs, chat_id, user_id, name, rows, reset_prior)
        # The hop yields the loop: a /forgetme during the read must stop the prompt with the member's texts.
        if self._store.forgetme.opted_out(user_id):
            log.info("Profile update skipped chat=%s user=%s kind=%s reason=opted_out_during_read", chat_id, user_id, kind)
            return False
        if inputs is None:
            return False
        mine, long_mems, old_note, old_hidden = inputs
        today_str = datetime.now(self._tz).strftime("%Y-%m-%d")

        chat_loc = self._chat_locale(chat_id)

        labels = _PROFILE_LABELS.get(chat_loc, _PROFILE_LABELS["zh"])
        prompt_parts = [
            labels["date"].format(today=today_str),
            # No user ID: the model needs the name only, and an ID in a prompt can
            # leak into the note.
            labels["member"].format(name=name),
        ]
        if old_note and old_note not in _PLACEHOLDER_NOTES:
            prior_block = old_note
            if old_hidden:
                prior_block += labels["hidden"].format(hidden=old_hidden)
            prompt_parts.append(labels["prior"].format(prior=prior_block))
        if long_mems:
            mem_block = "\n".join(f"- {m}" for m in long_mems)
            prompt_parts.append(labels["long"].format(mems=mem_block))
        if mine:
            sample = "\n".join(r["sample"] for r in mine[-12:])
            prompt_parts.append(labels["recent"].format(sample=sample))

        fallback_sys = _PROFILE_SYSTEM_EN
        try:
            raw = await self._llm.complete(
                load_memory_prompt("memory_profile", locale=chat_loc) or fallback_sys,
                "\n".join(prompt_parts),
                max_tokens=320,
                json_mode=True,
                thinking=False,
                kind=kind,
            )
        except LLMError as exc:
            log.warning("Profile update failed chat=%s user=%s error=%s", chat_id, user_id, error_text(exc))
            return False

        # A value that is not an object counts as no note (a text here raised AttributeError).
        parsed = parse_object(raw)
        notes = get_object(parsed, "notes") or {}
        hidden_notes = get_object(parsed, "hidden_notes") or {}
        note = notes.get(str(user_id)) or notes.get(name)
        hidden = hidden_notes.get(str(user_id)) or hidden_notes.get(name)
        if isinstance(note, dict):
            hidden = hidden or note.get("hidden_note") or note.get("hidden") or ""
            note = note.get("note") or note.get("public") or ""
        hidden_str = str(hidden).strip() if isinstance(hidden, str) else ""
        if not hidden_str and old_hidden and not reset_prior:
            hidden_str = old_hidden
        if self._store.forgetme.opted_out(user_id):
            # The user opted out while the model call was in flight.
            return True
        if isinstance(note, str) and note.strip():
            self._store.profiles.set_note(chat_id, user_id, note.strip(), hidden_note=hidden_str)
            log.info("Profile updated chat=%s user=%s chars=%d", chat_id, user_id, len(note.strip()))
        # The call was paid for even when the model returned no usable note, so
        # report it as done: the periodic refresh advances its counter and does
        # not re-run the same request on the next message.
        return True

    async def synthesize_profile_deep(
        self,
        chat_id: int,
        user_id: int,
        name: str,
    ) -> bool:
        """主动结合全历史跨期长期记忆与近期发言深度重塑群友印象，返回是否成功更新。"""
        async with self._lock(chat_id):
            rows = await self._store.run(self._store.messages.recent, chat_id, 60)
            return await self._refresh_from_rows(
                chat_id, user_id, name, rows, reset_prior=True, kind="remold"
            )
