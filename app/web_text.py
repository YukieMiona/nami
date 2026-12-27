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
import time
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx

from .i18n import normalize_locale
from .link_digest import fetch_public_html
from .model_json import get_list, whole_text

log = logging.getLogger(__name__)

SEARCH_TIMEOUT = 8.0
PAGE_TIMEOUT = 6.0
PAGE_MAX_BYTES = 256 * 1024
SEARCH_RESULTS = 5
PAGE_CHARS = 2500
# The box beside the results: the summary of Wikipedia when the query is the name of an article. A shorter one says less
# than the title of a result ("Meteorological body").
BOX_CHARS = 400
BOX_MIN_CHARS = 40
# The backup search: the API of Keenable, a company. It needs no account and no key, only the name of the app. It logs
# the search words with no fixed end date, and its terms let it use them, also for AI models. So it is off by default.
_BACKUP_SEARCH = "https://api.keenable.ai/v1/search/public"
# The measured answers took 0.3 to 3.4 seconds. The two searches together end in BOTH_TIMEOUT, so two lookups of one
# reply stay below its limit (`tools.TOOLS_DEADLINE`).
# `timeout` of httpx is for each read, so each search also has a limit in total.
BACKUP_TIMEOUT = 5.0
BOTH_TIMEOUT = 9.5


def one_line(text: Any, limit: int) -> str:
    """`text` as one line: each run of white space is one space, at most `limit` characters."""
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def _has_host(url: Any) -> bool:
    """False for an address that nobody can open: an engine of SearXNG gave `http:///go/v1/...` for each result."""
    try:
        return bool(urlsplit(str(url or "")).hostname)
    except ValueError:
        return False


def _only_wiki(item: dict[str, Any]) -> bool:
    """True for a result that only Wikipedia or Wikidata gave: a page that lists the things with one name. An article
    comes as a box, or as a result that a search engine found too."""
    engines = get_list(item, "engines")
    return bool(engines) and all(name in ("wikipedia", "wikidata") for name in engines)


def _items(data: Any, text_key: str) -> list[dict[str, str]] | None:
    """The top SEARCH_RESULTS results of a search answer (title, url, content), or None for an answer with no list of
    results. `text_key` names the text of a result."""
    results = get_list(whole_text(data), "results")
    if results is None:
        return None
    usable = [item for item in results if isinstance(item, dict) and _has_host(item.get("url")) and not _only_wiki(item)]
    return [
        {
            "title": one_line(item.get("title"), 100),
            "url": one_line(item.get("url"), 400),
            "content": one_line(item.get(text_key), 200),
        }
        for item in usable[:SEARCH_RESULTS]
    ]


def _box(data: Any) -> dict[str, str] | None:
    """The first box of a SearXNG answer with a text of Wikipedia and an address, as a result. A box of Wikidata alone
    does not count: Wikidata searches, so it can be a thing that the query does not name."""
    for box in get_list(whole_text(data), "infoboxes") or ():
        if isinstance(box, dict) and _has_host(box.get("id")) and "wikipedia" in (get_list(box, "engines") or ()):
            text = one_line(box.get("content"), BOX_CHARS)
            if len(text) >= BOX_MIN_CHARS:
                return {"title": one_line(box.get("infobox"), 100), "url": one_line(box["id"], 400), "content": text}
    return None


def _with_box(items: list[dict[str, str]], box: dict[str, str]) -> list[dict[str, str]]:
    """The box first, then the results with another address, at most SEARCH_RESULTS in all."""
    address = unquote(box["url"])
    return [box, *(item for item in items if unquote(item["url"]) != address)][:SEARCH_RESULTS]


def _language(query: str) -> str:
    """The language that SearXNG needs to find the article of a name: with none it reads the English Wikipedia.

    Han characters alone are Chinese, or Japanese when the bot speaks Japanese. The middle dot is no kana: Chinese
    names have it too."""
    if re.search(r"[\u3041-\u3096\u30a1-\u30fa]", query):
        return "ja"
    if not re.search(r"[\u4e00-\u9fff]", query):
        return ""
    return "ja" if normalize_locale() == "ja" else "zh"


async def _backup_items(query: str, *, news: bool, seconds: float) -> list[dict[str, str]] | None:
    """The results of the backup search, or None when it gives no list of results in `seconds`."""
    body: dict[str, Any] = {"query": query, "max_results": SEARCH_RESULTS, "moderation": "moderate"}
    if news:
        body["published_after"] = "30d"
    status = 0
    try:
        async with asyncio.timeout(seconds), httpx.AsyncClient(timeout=BACKUP_TIMEOUT) as client:
            resp = await client.post(_BACKUP_SEARCH, json=body, headers={"X-Keenable-Title": "Nami"})
            status = resp.status_code
            resp.raise_for_status()
            items = _items(resp.json(), "snippet")
            if items is None:
                raise ValueError("no list of results")
    except (httpx.HTTPError, TimeoutError, ValueError, RecursionError) as exc:
        log.warning("Backup search unavailable error=%s status=%d", type(exc).__name__, status)
        return None
    log.info("Backup search used results=%d", len(items))
    return items


async def search_items(
    base_url: str, query: str, *, news: bool = False, backup: bool = False, box: bool = False,
) -> list[dict[str, str]] | None:
    """The top SEARCH_RESULTS results (title, url, content), or None when the search is unavailable.

    SearXNG is asked first. Only when it gives no result, and only with `backup` (SEARCH_BACKUP_ENABLED), the query goes
    to the backup search.
    `box`: the summary of an encyclopedia comes first, when SearXNG has one. A box with no result beside it does not count.
    `news`: only the news engines and the last month, so a result is an article and not the front page of a site.
    The values are untrusted web text, cut to one line each. A result with no host in its address is left out.
    """
    started = time.monotonic()
    items, summary = await _searxng_items(base_url, query, news=news, box=box)
    if not items and backup:
        left = BOTH_TIMEOUT - (time.monotonic() - started)
        found = await _backup_items(query, news=news, seconds=min(BACKUP_TIMEOUT, left))
        items = items if found is None else found
    return _with_box(items, summary) if items and summary else items


async def _searxng_items(
    base_url: str, query: str, *, news: bool, box: bool,
) -> tuple[list[dict[str, str]] | None, dict[str, str] | None]:
    """The results (None when the search is unavailable), and the box when `box` asks for it and there is one."""
    params: dict[str, Any] = {"q": query, "format": "json", "safesearch": 1}
    if box and (language := _language(query)):
        params["language"] = language
    if news:
        params |= {"categories": "news", "time_range": "month"}
    try:
        async with asyncio.timeout(SEARCH_TIMEOUT), httpx.AsyncClient(timeout=SEARCH_TIMEOUT, trust_env=False) as client:
            resp = await client.get(f"{base_url}/search", params=params)
            resp.raise_for_status()
            answer = resp.json()
            return _items(answer, "content") or [], _box(answer) if box else None
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, RecursionError) as exc:
        log.info("Web search unavailable: %s", type(exc).__name__)
        return None, None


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
