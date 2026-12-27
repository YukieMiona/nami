"""Bilingual search, inverted bigram indexing, FTS5 term generation, and near-duplicate detection."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from typing import Any

from .schema import RECALL_SYNONYMS, STOP, STOP_CHARS, SYNONYM_BLOCKERS


def _mentions(query: str, term: str) -> bool:
    """True when term occurs in query outside the ordinary words that contain it."""
    for blocker in SYNONYM_BLOCKERS.get(term, ()):
        query = query.replace(blocker, " ")
    return term in query


def expand_query_synonyms(query: str) -> list[str]:
    """Return expanded synonym terms matched in the query without altering primary keywords."""
    if not query:
        return []
    expanded: list[str] = []
    for left, right in RECALL_SYNONYMS:
        if _mentions(query, left) and right not in query:
            expanded.append(right)
        elif right in query and not _mentions(query, left):
            expanded.append(left)
    return expanded


def extract_keywords(text: str, limit: int = 4) -> list[str]:
    """Cheap bilingual keyword extraction used for memory recall."""
    text = text.strip()
    if not text:
        return []
    words: list[str] = []
    for token in re.findall(r"[A-Za-z][A-Za-z0-9_']{2,}", text):
        words.append(token)
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        if len(run) == 2:
            words.append(run)
            continue
        if len(run) == 3:
            # Three-character segments retain full phrase and extract flanking bigrams to hit subword indices.
            words.append(run)
            grams = [run[:2], run[1:3]]
            grams.sort(key=lambda frag: sum(1 for ch in frag if ch in STOP_CHARS))
            words.extend(grams)
            continue
        frags = [run[i : i + 2] for i in range(len(run) - 1)]
        # Candidate bigrams sorted by stopword frequency to prioritize content words under keyword budget.
        frags.sort(key=lambda frag: sum(1 for ch in frag if ch in STOP_CHARS))
        words.extend(frags)
    seen: set[str] = set()
    out: list[str] = []
    for word in words:
        low = word.lower()
        if low in seen or word in STOP:
            continue
        seen.add(low)
        out.append(word)
        if len(out) >= limit:
            break
    return out


def as_query_text(value: object) -> str:
    """Normalize query input into a string object.

    Safeguards against non-string query inputs (such as Quote dataclass objects),
    gracefully extracting the text attribute to prevent AttributeError.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(getattr(value, "text", "") or "")


def widen_short_query(query: str, expand_with: str) -> str:
    """Prepend replied message text to expand recall when query is short or has no keywords.

    When the current message yields no keywords, introduces context text to expand search.
    Preserves the original query when effective keywords already exist.
    The replied body is prepended to ensure token budgets prioritize core context.
    """
    body = as_query_text(query).strip()
    extra = as_query_text(expand_with).strip()
    if not body or not extra or extract_keywords(body):
        return body
    return f"{extra} {body}"


def mem_hash(content: str) -> str:
    """Fingerprint of a memory with whitespace ignored, for repeat detection."""
    return hashlib.md5(re.sub(r"\s+", "", content).encode("utf-8")).hexdigest()


def fts_terms(query: str, keys: list[str], cap: int = 8) -> list[str]:
    """Terms the trigram index can actually match.

    The trigram tokenizer needs at least three characters, and the keyword
    extractor writes Chinese as two-character bigrams, so those alone would
    never reach the index. Sliding three-character windows over the original
    query hand it something real to rank against.
    """
    out: list[str] = [k for k in keys if len(k) >= 3]
    for run in re.findall(r"[\u4e00-\u9fff]{3,}", query):
        out.extend(run[i : i + 3] for i in range(len(run) - 2))
    seen: set[str] = set()
    uniq: list[str] = []
    for term in out:
        if term in seen:
            continue
        seen.add(term)
        uniq.append(term)
        if len(uniq) >= cap:
            break
    return uniq


def char_bigrams(text: str) -> set[str]:
    body = re.sub(r"\s+", "", text)
    return {body[i : i + 2] for i in range(len(body) - 1)}


def gram_keys(text: str) -> list[str]:
    """Extract bigram keys for inverted indexing across storage and query pipelines:
    - Chinese text is segmented using a 2-character sliding window;
    - English words with 3 or more characters are extracted as lowercase terms;
    Returns a deduplicated, sorted list of lowercase keys.
    """
    grams: set[str] = set()
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        for i in range(len(run) - 1):
            grams.add(run[i : i + 2])
    for word in re.findall(r"[A-Za-z][A-Za-z0-9_']{2,}", text):
        low = word.lower()
        grams.add(low)
        grams.add(low[:2])
    return sorted(g for g in grams if g)


def near_duplicate(left: str, right: str, threshold: float = 0.8) -> bool:
    """Whether two memories say the same thing in slightly different words.

    Character bigrams are enough here because the extractor writes short
    Chinese sentences, where a rewritten but equivalent line keeps most of its
    character pairs. The 0.8 threshold was chosen to reliably detect paraphrased
    duplicates across memory evaluation sets.
    """
    a, b = char_bigrams(left), char_bigrams(right)
    if not a or not b:
        return left.strip() == right.strip()
    return near_grams(a, b, threshold)


def near_grams(a: set[str], b: set[str], threshold: float = 0.8) -> bool:
    """The rule of `near_duplicate` for the bigrams of two texts (`char_bigrams`), for a caller that compares many."""
    both = len(a & b)
    return both > 0 and both / (len(a) + len(b) - both) >= threshold


def copies_last(rows: Iterable[Any], limit: int, shown: Iterable[Any] = (), most: int = 2) -> tuple[list[Any], list[Any]]:
    """(first, copies): the first `limit` rows with at most `most` of one group of near copies, and the copies passed over.

    Each member can have a near copy of one fact (`memories.can_retire`), so one fact could take each place of a list
    with a limit. Two of them stay in front: they can say the opposite. A caller puts `copies` after the other rows.
    The rows of `shown` are in the list already, so they count for each group.
    """
    first: list[Any] = []
    copies: list[Any] = []
    seen = [char_bigrams(str(row["content"])) for row in shown]
    for row in rows:
        if len(first) >= limit:
            break
        own = char_bigrams(str(row["content"]))
        if sum(near_grams(own, other) for other in seen) >= most:
            copies.append(row)
        else:
            first.append(row)
            seen.append(own)
    return first, copies


def avoid_clause(exclude: Iterable[str], prefix: str = "") -> tuple[str, list[str]]:
    """SQL keeping rows that mention none of the banned names.

    Filtering after the fetch wasted slots: rows that name a muted person used up
    the caller's budget, with no way to ask for more.
    """
    names = [name.strip() for name in exclude if name and name.strip()]
    if not names:
        return "", []
    clause = "".join(f" AND {prefix}content NOT LIKE ?" for _ in names)
    return clause, [f"%{name}%" for name in names]



