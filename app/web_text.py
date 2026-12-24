"""Text from the web: the results of a search and the visible text of a public page.

The tools of a reply (`tools.web_search`, `tools.read_page`) and her hobby job read the web through
this module. Each value is untrusted web text. This module does not import the tools, so a job of her
own time can read a page with no import of the reply tools.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from .link_digest import fetch_public_html

log = logging.getLogger(__name__)

SEARCH_TIMEOUT = 8.0
PAGE_TIMEOUT = 6.0
PAGE_MAX_BYTES = 256 * 1024
SEARCH_RESULTS = 5
PAGE_CHARS = 2500


def one_line(text: Any, limit: int) -> str:
    """`text` as one line: each run of white space is one space, at most `limit` characters."""
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def _has_host(url: Any) -> bool:
    """False for an address that nobody can open: an engine of SearXNG gave `http:///go/v1/...` for each result."""
    try:
        return bool(urlsplit(str(url or "")).hostname)
    except ValueError:
        return False


async def search_items(base_url: str, query: str, *, news: bool = False) -> list[dict[str, str]] | None:
    """The top SEARCH_RESULTS results from SearXNG (title, url, content), or None when it is unavailable.

    `news`: only the news engines and the last month, so a result is an article and not the front page of a site.
    The values are untrusted web text, cut to one line each. A result with no host in its address is left out.
    """
    params: dict[str, Any] = {"q": query, "format": "json", "safesearch": 1}
    if news:
        params |= {"categories": "news", "time_range": "month"}
    try:
        async with httpx.AsyncClient(timeout=SEARCH_TIMEOUT, trust_env=False) as client:
            resp = await client.get(f"{base_url}/search", params=params)
            resp.raise_for_status()
            data = resp.json()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        log.info("Web search unavailable: %s", type(exc).__name__)
        return None
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        return []
    return [
        {
            "title": one_line(item.get("title"), 100),
            "url": one_line(item.get("url"), 400),
            "content": one_line(item.get("content"), 200),
        }
        for item in [item for item in results if isinstance(item, dict) and _has_host(item.get("url"))][:SEARCH_RESULTS]
    ]


_BLOCK_OPEN_RE = re.compile(r"<(script|style|noscript|svg|head)\b", re.I)


_TAG_RE = re.compile(r"<[^<>]*>")


# Text before this point is enough for PAGE_CHARS of visible text.
_HTML_SCAN_CHARS = 200_000


def _drop_blocks(page: str) -> str:
    """The page without script, style, noscript, svg and head blocks.

    One forward scan: find the next opener, then its closer. A block with no
    closer drops the rest of the page. A backtracking regex was quadratic on
    a page of unclosed openers.
    """
    lower = page.lower()
    parts: list[str] = []
    index = 0
    while True:
        match = _BLOCK_OPEN_RE.search(page, index)
        if not match:
            parts.append(page[index:])
            break
        parts.append(page[index : match.start()])
        close = lower.find(f"</{match.group(1).lower()}", match.end())
        if close < 0:
            break
        end = lower.find(">", close)
        index = len(page) if end < 0 else end + 1
    return " ".join(parts)


def html_to_text(page: str) -> str:
    """Visible text of an HTML page, one line, without scripts and styles."""
    text = _TAG_RE.sub(" ", _drop_blocks(page[:_HTML_SCAN_CHARS]))
    return one_line(html.unescape(text), 20_000)


# A page with a larger part of characters that could not be decoded is not read.
UNREADABLE_PART = 0.02


async def fetched_text(url: str) -> str | None:
    """The first PAGE_CHARS of a page's visible text; None when the page cannot be read."""
    page = await fetch_public_html(url, max_bytes=PAGE_MAX_BYTES, timeout=PAGE_TIMEOUT, keep_prefix=True)
    if not page:
        return None
    # The regex work runs in a thread, so a large page cannot stall the loop.
    text = (await asyncio.to_thread(html_to_text, page))[:PAGE_CHARS]
    # Text in a charset that was not found is full of U+FFFD. The model makes a "fact" from the
    # digits that are left (her free-time job, 2026-11-11), so such a page counts as not read.
    if text.count("\ufffd") > len(text) * UNREADABLE_PART:
        log.info("Page not readable undecoded=%d chars=%d", text.count("\ufffd"), len(text))
        return None
    return text


async def page_text(url: str) -> str:
    """The first PAGE_CHARS of a public page's visible text, or "" when it cannot be read.

    For code that reads a page itself (the hobby job). The text is untrusted web text.
    """
    return await fetched_text(url) or ""
