"""Lightweight vector embedding utilities and cosine similarity calculations.

Provides standard OpenAI-compatible /v1/embeddings client integration without heavy
third-party dependencies. The format of a vector in SQLite is app/db/vectors.py.
"""

from __future__ import annotations

import logging
import math
import struct
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .db.vectors import is_finite_vector
from .events import log_refused_key

log = logging.getLogger(__name__)


def cosine_similarity(
    v1: Sequence[float] | bytes,
    v2: Sequence[float] | bytes,
) -> float:
    """Compute cosine similarity between two dense vectors.

    Accepts either float sequences or raw packed float32 byte buffers.
    Returns float in range [-1.0, 1.0], or 0.0 for zero vectors or errors.
    """
    if isinstance(v1, bytes):
        if not v1 or len(v1) < 4 or len(v1) % 4 != 0:
            return 0.0
        try:
            v1 = struct.unpack(f"{len(v1) // 4}f", v1)
        except struct.error:
            return 0.0
    if isinstance(v2, bytes):
        if not v2 or len(v2) < 4 or len(v2) % 4 != 0:
            return 0.0
        try:
            v2 = struct.unpack(f"{len(v2) // 4}f", v2)
        except struct.error:
            return 0.0

    if not v1 or not v2 or len(v1) != len(v2):
        return 0.0

    dot = math.sumprod(v1, v2)
    norm_a = math.sumprod(v1, v1)
    norm_b = math.sumprod(v2, v2)

    if norm_a <= 0.0 or norm_b <= 0.0 or not math.isfinite(norm_a) or not math.isfinite(norm_b):
        return 0.0

    denom = math.sqrt(norm_a) * math.sqrt(norm_b)
    if denom <= 0.0 or not math.isfinite(denom):
        return 0.0

    score = dot / denom
    if not math.isfinite(score):
        return 0.0
    return max(-1.0, min(1.0, score))


def fit_dims(vec: Sequence[float] | None, dims: int) -> list[float] | None:
    """Keep the first `dims` values and scale the result to length 1.

    Qwen3-Embedding is trained so that a prefix of the vector is still a good
    embedding (Matryoshka). 256 of 1,024 values make a recall scan 4 times
    faster. With `dims` 0, or a vector of exactly `dims` values, the vector is
    returned unchanged. A shorter vector gives None: the vector search scores
    a row of another size as 0, so such a vector must not be stored.
    """
    if not vec:
        return None
    if dims <= 0 or len(vec) == dims:
        return list(vec)
    if len(vec) < dims:
        log.warning("Embedding vector refused reason=too_short got=%d want=%d", len(vec), dims)
        return None
    head = list(vec[:dims])
    norm = math.sqrt(math.sumprod(head, head))
    if norm <= 0.0 or not math.isfinite(norm):
        return None
    return [x / norm for x in head]


def cosine_scorer(query: Sequence[float] | bytes) -> Callable[[bytes], float]:
    """Return a scorer computing cosine_similarity(query, row) for packed rows.

    The query vector is unpacked and its norm computed once instead of once per
    row, which roughly halves the work of a full vector scan. Scores are
    bit-identical to cosine_similarity: both use math.sumprod.
    """
    if isinstance(query, bytes):
        if not query or len(query) % 4 != 0:
            return lambda _row: 0.0
        q = struct.unpack(f"{len(query) // 4}f", query)
    else:
        q = tuple(query)
    norm_q = math.sumprod(q, q) if q else 0.0
    q_ok = bool(q) and norm_q > 0.0 and math.isfinite(norm_q)
    sqrt_q = math.sqrt(norm_q) if q_ok else 0.0
    dims = len(q)

    def score(row: bytes) -> float:
        if not q_ok or not row or len(row) != dims * 4:
            return 0.0
        v = struct.unpack(f"{dims}f", row)
        dot = math.sumprod(q, v)
        norm_b = math.sumprod(v, v)
        if norm_b <= 0.0 or not math.isfinite(norm_b):
            return 0.0
        denom = sqrt_q * math.sqrt(norm_b)
        if denom <= 0.0 or not math.isfinite(denom):
            return 0.0
        result = dot / denom
        if not math.isfinite(result):
            return 0.0
        return max(-1.0, min(1.0, result))

    return score


def _vector_from_answer(data: Any, api_url: str) -> list[float] | None:
    """The first vector of an OpenAI-form answer, or None when the answer has no valid one."""
    items = data.get("data") if isinstance(data, dict) else None
    if items and isinstance(items, list) and isinstance(items[0], dict) and isinstance(items[0].get("embedding"), list):
        raw_vec = items[0]["embedding"]
        if is_finite_vector(raw_vec):
            return raw_vec
        log.warning("Embedding vector refused reason=not_finite url=%s", api_url)
    return None


# Limits of a wait that an HTTP 429 answer can ask for with `Retry-After`.
# With a floor of 1 s, an answer of `Retry-After: 0` gave one 16-text request
# and one WARN line each second; 5 s keeps that to 12 a minute.
RETRY_AFTER_MIN = 5.0
RETRY_AFTER_MAX = 120.0


@dataclass
class EmbeddingBatch:
    """The answer to one batch request: one entry for each text, in the order of the texts.

    An entry is None when the text was empty or the answer had no valid vector
    for it. `retry_after` has the seconds of a `Retry-After` header of an HTTP
    429 answer, from RETRY_AFTER_MIN to RETRY_AFTER_MAX. `answered`: the endpoint
    read the texts (HTTP 200) or refused them (HTTP 400, 413 or 422), so an
    entry with no vector is None again at the next request.
    """

    vectors: list[list[float] | None]
    retry_after: float | None = None
    answered: bool = False


def _api_url(base_url: str) -> str:
    b_url = base_url.rstrip("/")
    if b_url.endswith("/embeddings"):
        return b_url
    if b_url.endswith("/v1"):
        return f"{b_url}/embeddings"
    return f"{b_url}/v1/embeddings"


def _retry_after(value: str | None) -> float | None:
    """Seconds of a `Retry-After` value, from RETRY_AFTER_MIN to RETRY_AFTER_MAX; None for no value or an HTTP date."""
    if not value:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    if not math.isfinite(seconds):
        return None
    return min(max(seconds, RETRY_AFTER_MIN), RETRY_AFTER_MAX)


async def _post(
    payload: dict[str, Any],
    *,
    api_url: str,
    api_key: str,
    timeout: float,
    session: Any | None,
) -> tuple[Any, float | None, int]:
    """POST one embeddings request. Gives (the JSON of a 200 answer or None, the Retry-After of a 429, the status)."""
    import aiohttp

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    timeout_cfg = aiohttp.ClientTimeout(total=timeout, sock_connect=min(3.0, timeout))

    async def read(resp: Any) -> tuple[Any, float | None, int]:
        if resp.status == 200:
            return await resp.json(), None, 200
        err_text = await resp.text()
        wait = _retry_after(resp.headers.get("Retry-After")) if resp.status == 429 else None
        if not log_refused_key(log, "embeddings", resp.status, "memory_search_by_keyword_only"):
            log.warning(
                "Embedding endpoint refused url=%s status=%d body_chars=%d retry_after=%s",
                api_url, resp.status, len(err_text), wait,
            )
        return None, wait, resp.status

    # Re-use caller session when provided, or open an ephemeral context session
    if session is not None and not getattr(session, "closed", True):
        async with session.post(api_url, json=payload, headers=headers, timeout=timeout_cfg) as resp:
            return await read(resp)
    async with (
        aiohttp.ClientSession(timeout=timeout_cfg) as ephem_session,
        ephem_session.post(api_url, json=payload, headers=headers) as resp,
    ):
        return await read(resp)


def _vectors_from_answer(data: Any, count: int, api_url: str) -> list[list[float] | None]:
    """`count` vectors of an OpenAI-form batch answer, in the order of the texts (rule 4).

    When each item has an integer `index`, the index gives its text, and a text
    with no item gets None. With no `index`, the order of the items gives the
    text, so a list of another length gives None for each text. A duplicate or
    an out-of-range index, or a mix of the two forms, gives None for each text.
    A vector that is not a list of finite float32 numbers gives None for its text.
    """
    out: list[list[float] | None] = [None] * count
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list) or not all(isinstance(it, dict) for it in items):
        log.warning("Embedding batch refused reason=no_data url=%s texts=%d", api_url, count)
        return out
    indexes = [it.get("index") for it in items]
    if items and all(isinstance(i, int) and not isinstance(i, bool) for i in indexes):
        if len(set(indexes)) != len(indexes) or not all(0 <= i < count for i in indexes):
            log.warning("Embedding batch refused reason=bad_index url=%s texts=%d items=%d", api_url, count, len(items))
            return out
        slots = indexes
    elif len(items) == count and all(i is None for i in indexes):
        slots = list(range(count))
    else:
        log.warning("Embedding batch refused reason=count_mismatch url=%s texts=%d items=%d", api_url, count, len(items))
        return out
    bad = 0
    for slot, item in zip(slots, items, strict=True):
        vec = item.get("embedding")
        if isinstance(vec, list) and is_finite_vector(vec):
            out[slot] = vec
        else:
            bad += 1
    missing = count - len(items)
    if bad or missing:
        log.warning(
            "Embedding batch rows refused url=%s texts=%d not_finite=%d missing=%d", api_url, count, bad, missing
        )
    return out


async def get_embeddings(
    texts: Sequence[str],
    *,
    base_url: str,
    api_key: str = "",
    model: str = "bge-small-zh-v1.5",
    timeout: float = 10.0,
    session: Any | None = None,
    dimensions: int = 0,
) -> EmbeddingBatch:
    """Embed several texts in one request (OpenAI `input` list).

    Empty texts are not sent and get None. A failed request gives None for each
    text, and on HTTP 429 the `Retry-After` seconds. The caller gives each
    vector to `fit_dims`, as with `get_embedding`.
    """
    vectors: list[list[float] | None] = [None] * len(texts)
    sent = [i for i, t in enumerate(texts) if t.strip()]
    if not sent or not base_url:
        return EmbeddingBatch(vectors)
    api_url = _api_url(base_url)
    payload: dict[str, Any] = {"model": model, "input": [texts[i].strip() for i in sent]}
    if dimensions > 0:
        payload["dimensions"] = dimensions
    try:
        import aiohttp
    except ImportError:
        log.warning("Embedding unavailable reason=aiohttp_not_installed")
        return EmbeddingBatch(vectors)
    try:
        data, wait, status = await _post(payload, api_url=api_url, api_key=api_key, timeout=timeout, session=session)
    except (aiohttp.ClientError, OSError, TimeoutError, ValueError) as exc:
        # ValueError: a body that is not JSON.
        log.warning("Embedding batch request failed texts=%d error=%s", len(sent), type(exc).__name__)
        return EmbeddingBatch(vectors)
    if data is None:
        return EmbeddingBatch(vectors, retry_after=wait, answered=status in (400, 413, 422))
    for i, vec in zip(sent, _vectors_from_answer(data, len(sent), api_url), strict=True):
        vectors[i] = vec
    return EmbeddingBatch(vectors, answered=True)


async def get_embedding(
    text: str,
    *,
    base_url: str,
    api_key: str = "",
    model: str = "bge-small-zh-v1.5",
    timeout: float = 10.0,
    session: Any | None = None,
    dimensions: int = 0,
) -> list[float] | None:
    """Fetch text embedding from standard OpenAI-compatible /v1/embeddings endpoint.

    Gracefully returns None on network failures, timeouts, or unconfigured endpoints.
    Accepts an optional reusable aiohttp.ClientSession to eliminate per-request connection overhead.
    With `dimensions` above 0 the request asks for that size (OpenAI `dimensions`).
    An endpoint that does not know the field can ignore it and give the full
    vector, so the caller still gives the answer to `fit_dims`.
    """
    try:
        cleaned = text.strip()
        if not cleaned or not base_url:
            return None
        api_url = _api_url(base_url)
        payload: dict[str, Any] = {
            "model": model,
            "input": cleaned,
        }
        if dimensions > 0:
            payload["dimensions"] = dimensions
        data, _wait, _status = await _post(payload, api_url=api_url, api_key=api_key, timeout=timeout, session=session)
        if data is not None:
            return _vector_from_answer(data, api_url)
    except ImportError:
        log.warning("Embedding unavailable reason=aiohttp_not_installed")
    except Exception as exc:
        log.warning("Embedding request failed error=%s", type(exc).__name__)

    return None
