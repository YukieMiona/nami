"""Lightweight URL title and OpenGraph metadata extractor with SSRF protection."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import html
import ipaddress
import json
import logging
import re
import socket
import sqlite3
import time
from typing import NamedTuple
from urllib.parse import urlparse

import httpx

from . import i18n
from .db import Store
from .i18n import t
from .link_transport import PinnedTransport
from .model_json import get_object, whole_text

log = logging.getLogger(__name__)

# An address in a text: one with a scheme, or the name of a site with or without a path. It ends at a space, a quote or a
# Chinese mark, because the words of the next member can come after them.
GIVEN_ADDRESS_RE = re.compile(
    r"https?://(?:[^\s<>\"'`|\\，。！？；：、（）《》〈〉「」『』【】“”‘’…]|'(?=[a-z0-9]))+"
    r"|(?<![a-z0-9_.@/-])(?:[a-z0-9-]+\.)+[a-z]{2,24}(?![a-z0-9_-])(?::\d+)?(?:[/?][^\s<>\"'`|\\，。！？；：、（）《》〈〉「」『』【】“”‘’…]*)?",
    re.IGNORECASE,
)

_URL_RE = re.compile(r"https?://[^\s<>\"'）)》】]+", re.IGNORECASE)

_MAX_READ_BYTES = 32768
_FETCH_TIMEOUT = 2.5
_CACHE_RETRY_SECONDS = 600
_USER_AGENT = "Mozilla/5.0 (compatible; TelegramBot/1.0)"

_GITHUB_REPO_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/([a-zA-Z0-9_\-\.]+)/([a-zA-Z0-9_\-\.]+)(?:/.*)?$",
    re.IGNORECASE,
)
_BILI_VIDEO_RE = re.compile(
    r"^https?://(?:www\.)?bilibili\.com/video/(BV[a-zA-Z0-9]+|av\d+)(?:/.*)?$",
    re.IGNORECASE,
)
_B23_TV_RE = re.compile(
    r"^https?://(?:www\.)?b23\.tv/([a-zA-Z0-9]+)$",
    re.IGNORECASE,
)
# The last four show a post of X with a better preview: the path is that of the post.
_TWITTER_HOST = r"^https?://(?:www\.|mobile\.)?(?:twitter\.com|x\.com|fxtwitter\.com|vxtwitter\.com|fixupx\.com|fixvx\.com)/"
_X_ONLY_RE = re.compile(r"https?://(?:www\.|mobile\.)?(?:twitter|x)\.com/", re.IGNORECASE)
# A link can name no one (i/status, i/web/status): the name is then "i", and the post ID is enough to read the post.
_TWITTER_STATUS_RE = re.compile(_TWITTER_HOST + r"([a-zA-Z0-9_]+)(?:/web)?/status/(\d+)(?:/.*)?$", re.IGNORECASE)
_TWITTER_USER_RE = re.compile(_TWITTER_HOST + r"([a-zA-Z0-9_]+)/?$", re.IGNORECASE)


def parse_special_platform_url(url: str, *, locale: str | None = None) -> str:
    """Parse recognized public platform URLs into structured summaries without network requests."""
    if not url:
        return ""
    clean = url.split("?")[0].split("#")[0].rstrip("/")
    gh = _GITHUB_REPO_RE.match(clean)
    if gh:
        owner, repo = gh.group(1), gh.group(2)
        if owner.lower() not in ("settings", "features", "explore", "topics", "pulls", "issues"):
            return (
                i18n.t("link_github_repo", owner=owner, repo=repo)
            )
    bv = _BILI_VIDEO_RE.match(clean)
    if bv:
        vid = bv.group(1)
        return i18n.t("link_bili_video", vid=vid, locale=locale)
    b23 = _B23_TV_RE.match(clean)
    if b23:
        # A b23.tv code is not a video id, and the link may not be a video.
        return i18n.t("link_bili_short", locale=locale)
    post = _TWITTER_STATUS_RE.match(clean)
    if post and post.group(1).lower() == "i":
        return i18n.t("link_twitter_post", locale=locale)
    tw = post or _TWITTER_USER_RE.match(clean)
    if tw:
        user = tw.group(1)
        if user.lower() not in ("home", "explore", "notifications", "messages", "search", "settings", "i", "intent", "share"):
            return i18n.t("link_twitter_status", user=user, locale=locale)
    return ""


def extract_urls(text: str, *, limit: int = 2) -> list[str]:
    """Extract up to `limit` clean HTTP/HTTPS URLs from message text."""
    if not text or "http" not in text.lower():
        return []
    found: list[str] = []
    for match in _URL_RE.findall(text):
        clean = match.rstrip(".,;:!?，。；：！？~")
        if clean and clean not in found:
            found.append(clean)
            if len(found) >= limit:
                break
    return found


def _is_public_ip(value: str) -> bool:
    """Reject non-global and IPv6 transition/scoped addresses fail-closed."""
    try:
        addr = ipaddress.ip_address(value)
        if "%" in value or not addr.is_global or addr.is_multicast or addr.is_reserved:
            return False
        if isinstance(addr, ipaddress.IPv6Address):
            if addr.ipv4_mapped is not None or addr.sixtofour is not None or addr.teredo is not None:
                return False
            if addr in ipaddress.ip_network("64:ff9b::/96") or addr in ipaddress.ip_network("64:ff9b:1::/48"):
                return False
        return True
    except ValueError:
        return False


def is_safe_public_url(url: str) -> bool:
    """Syntax/literal guard; DNS approval is also required before every request."""
    try:
        # Avoid disagreements between urllib, httpx and DNS for ambiguous URLs.
        if any(ord(char) <= 32 or ord(char) == 127 for char in url) or "\\" in url:
            return False
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or parsed.username is not None or parsed.password is not None:
            return False
        port = 443 if parsed.scheme == "https" else 80
        if parsed.port not in (None, port):
            return False
        host = (parsed.hostname or "").lower()
        if not host or "%" in host:
            return False
        name = host.rstrip(".")
        if name in ("localhost", "metadata.google.internal") or name.endswith((".localhost", ".local", ".internal", ".lan", ".arpa")):
            return False
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return ":" not in host  # IPv6 must be a valid literal.
        return _is_public_ip(host)
    except (ValueError, TypeError):
        return False


async def _resolve_public_ip(host: str, port: int) -> str:
    """Approve all DNS answers, then pin one; no connect-time hostname lookup."""
    try:
        # Literal IPs need no DNS at all.
        ipaddress.ip_address(host)
    except ValueError:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM,
        )
        if not infos:
            raise ValueError("Empty DNS answer") from None
        addresses = []
        for family, _, _, _, sockaddr in infos:
            if family not in (socket.AF_INET, socket.AF_INET6) or not _is_public_ip(sockaddr[0]):
                raise ValueError("Unsafe DNS answer") from None
            addresses.append(sockaddr[0])
        return addresses[0]
    if not _is_public_ip(host):
        raise ValueError("Unsafe IP literal")
    return host


def _html_tags(snippet: str):
    """Scan once; unfinished quotes/tags never restart a suffix search."""
    i, size = 0, len(snippet)
    while i < size:
        if snippet[i] != "<":
            i += 1
            continue
        start, quote = i, ""
        i += 1
        while i < size:
            char = snippet[i]
            if quote:
                if char == quote:
                    quote = ""
            elif char in ("'", '"'):
                quote = char
            elif char == "<":
                # A malformed unclosed tag cannot consume later valid tags.
                start = i
            elif char == ">":
                yield snippet[start + 1:i], start, i + 1
                break
            i += 1
        i += 1


def _html_attributes(tag: str) -> tuple[str, dict[str, str]]:
    """Parse disjoint attribute spans, including quoted greater-than signs."""
    i, size = 0, len(tag)
    while i < size and not tag[i].isspace():
        i += 1
    name = tag[:i].lower().rstrip("/")
    attrs: dict[str, str] = {}
    while i < size:
        while i < size and (tag[i].isspace() or tag[i] == "/"):
            i += 1
        start = i
        while i < size and not tag[i].isspace() and tag[i] not in "=/":
            i += 1
        key = tag[start:i].lower()
        while i < size and tag[i].isspace():
            i += 1
        if i == size:
            break
        if tag[i] != "=":
            # Boolean attribute, or a malformed delimiter; always advance.
            if i == start:
                i += 1
            continue
        i += 1
        while i < size and tag[i].isspace():
            i += 1
        if i == size:
            break
        quote = tag[i] if tag[i] in ("'", '"') else ""
        if quote:
            i += 1
        start = i
        while i < size and (tag[i] != quote if quote else not tag[i].isspace()):
            i += 1
        attrs.setdefault(key, tag[start:i])
        if quote:
            i += 1
    return name, attrs


def parse_html_title(html_chunk: str) -> str:
    """Extract OG first, then title, in O(n) time over at most 32Ki characters.

    The fetch byte cap also bounds decoded characters. Direct callers receive
    the same bounded work guarantee; attributes/entities are normalized once.
    """
    snippet = html_chunk[:_MAX_READ_BYTES]
    raw_title, title_start, title_found = "", None, False
    for tag, start, end in _html_tags(snippet):
        name, attrs = _html_attributes(tag)
        if name == "meta":
            prop = (attrs.get("property") or attrs.get("name") or "").lower()
            if prop in ("og:title", "twitter:title", "title") and attrs.get("content"):
                raw_title = attrs["content"]
                break
        if name == "title" and title_start is None and not title_found:
            title_start = end
        elif name == "/title" and title_start is not None and not title_found:
            raw_title = snippet[title_start:start]
            title_start, title_found = None, True
    return re.sub(r"\s+", " ", html.unescape(raw_title)).strip()[:120]


_CHARSET_RE = re.compile(r"charset=[\"']?([A-Za-z0-9_.:-]+)", re.I)
# A page names its charset in a <meta> tag in the first bytes of the HTML.
_META_CHARSET_BYTES = 2048
_META_CHARSET_RE = re.compile(rb"<meta\b[^>]{0,200}?charset\s*=\s*[\"']?([A-Za-z0-9_.:-]+)", re.I)


def _charset(content_type: str, head: bytes = b"") -> str:
    """The charset of a Content-Type header if Python can decode it; then the charset
    that a <meta> tag in `head` names (a page in GBK with no charset in the header:
    lol.qq.com, 2026-11-11); else utf-8."""
    names = [match.group(1) for match in [_CHARSET_RE.search(content_type or "")] if match]
    meta = _META_CHARSET_RE.search(head[:_META_CHARSET_BYTES])
    if meta:
        names.append(meta.group(1).decode("ascii", "replace"))
    for name in names:
        try:
            info = codecs.lookup(name)
        except LookupError:
            continue
        # Python counts domain names and escape sequences as text codecs, not HTML character sets.
        if not getattr(info, "_is_text_encoding", True):
            continue
        if info.name not in {"idna", "punycode", "undefined", "unicode-escape", "raw-unicode-escape"}:
            return info.name
    return "utf-8"


async def fetch_url_title(url: str) -> str:
    """The page title from at most 32KiB of HTML (see fetch_public_html)."""
    body = await fetch_public_html(url)
    return parse_html_title(body) if body else ""


_HTML_TYPES = ("text/html", "application/xhtml+xml")


async def fetch_public_html(
    url: str,
    *,
    max_bytes: int = 0,
    timeout: float = 0.0,
    keep_prefix: bool = False,
    content_types: tuple[str, ...] = _HTML_TYPES,
    target_only: bool = False,
) -> str:
    """Fetch at most `max_bytes` of HTML, uncompressed, within one end-to-end deadline.

    `content_types` names the response types that are accepted (HTML by default).

    Defaults: _MAX_READ_BYTES and _FETCH_TIMEOUT. Oversize responses fail, or,
    with `keep_prefix`, are cut at `max_bytes`. The charset of the
    Content-Type header, or of a <meta> tag of the page, is used when Python knows it
    (GBK, Big5, Shift_JIS). Each
    redirect is checked and resolved anew; response bodies are never auto-read.
    With `target_only`, the result is the address that a redirect of `url` names, and
    that address gets no request.
    Returns "" on any failure.
    """
    limit = max_bytes or _MAX_READ_BYTES
    budget = timeout or _FETCH_TIMEOUT
    try:
        async with asyncio.timeout(budget) as deadline:
            if not is_safe_public_url(url):
                return ""
            current = httpx.URL(url).copy_with(fragment=None)
            visited: set[str] = set()
            for hop in range(4):  # Initial request plus at most three redirects.
                if str(current) in visited or not is_safe_public_url(str(current)):
                    return ""
                visited.add(str(current))
                host = current.raw_host.decode("ascii")
                port = current.port or (443 if current.scheme == "https" else 80)
                ip = await _resolve_public_ip(host, port)
                async with (
                    httpx.AsyncClient(
                        transport=PinnedTransport(host, port, ip),
                        timeout=httpx.Timeout(budget, connect=1.5),
                        trust_env=False, follow_redirects=False,
                        headers={"User-Agent": _USER_AGENT, "Accept-Encoding": "identity"},
                    ) as client,
                    client.stream("GET", current) as resp,
                ):
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location", "")
                        if not location or hop == 3:
                            return ""
                        # Reject credentials/control characters before URL normalization.
                        if any(ord(char) <= 32 or ord(char) == 127 for char in location) or "\\" in location:
                            return ""
                        redirect = urlparse(location)
                        if redirect.username is not None or redirect.password is not None:
                            return ""
                        if target_only:
                            return location
                        current = current.join(location).copy_with(fragment=None)
                        continue
                    if resp.status_code != 200 or target_only:
                        return ""
                    ctype = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    if ctype not in content_types:
                        return ""
                    # Reject encoding before iterating raw bytes: no decompression bombs.
                    if resp.headers.get("content-encoding", "identity").strip().lower() != "identity":
                        return ""
                    length = resp.headers.get("content-length")
                    if length is not None and (not length.isascii() or not length.isdecimal()):
                        return ""
                    if length is not None and int(length) > limit and not keep_prefix:
                        return ""
                    body = bytearray()
                    async for chunk in resp.aiter_raw():
                        if len(chunk) > limit - len(body):
                            if not keep_prefix:
                                return ""
                            body.extend(chunk[: limit - len(body)])
                            break
                        body.extend(chunk)
                    text = body.decode(_charset(resp.headers.get("content-type", ""), bytes(body)), errors="replace")
                # A timer cannot interrupt synchronous parsing/context teardown.
                # Check elapsed time before publishing even if no await yielded.
                if asyncio.get_running_loop().time() >= deadline.when():
                    return ""
                return text
    except Exception as exc:
        log.info("Public page fetch unavailable error=%s", type(exc).__name__)
    return ""


# The text of a post on X, from X's own embed endpoint (oEmbed: public, no account, no key).
# Only the post's address is sent, to the site that the link points to. Posts are public.
_TWEET_OEMBED = "https://publish.x.com/oembed?omit_script=1&dnt=1&url=https://x.com/{user}/status/{status_id}"
# The fallback when X gives nothing or only a part, and for the text of a quoted post: the FxEmbed
# project's API (a third party). It gets the ID of the post, nothing else. An article of 3,134 characters was 25 KB.
_TWEET_FALLBACK = "https://api.fxtwitter.com/2/status/{status_id}"
_TWEET_FALLBACK_BYTES = 512 * 1024
_TWEET_TIMEOUT = 4.0
_TWEET_LINK_TIMEOUT = 2.0
_TWEET_CHARS = 1500
_QUOTED_CHARS = 500
# A digest with the label, the note around the post text and the text itself is saved whole: a cut
# would drop the quote mark that ends the post text.
_DIGEST_CHARS = _TWEET_CHARS + _QUOTED_CHARS + 500
# A note with less of the post text than this tells nothing (`digest_note_in`).
_TWEET_MIN_CHARS = 100
# X's endpoint gives a link of its own for a quoted post, a page or an article, at the end.
_TWEET_TAIL_LINKS_RE = re.compile(r"(?:\s*https?://t\.co/\w+)+\s*$", re.I)
# The link of a quoted post is the last one. Only t.co tells if it leads to a post or to a page.
_TWEET_LAST_LINK_RE = re.compile(r"https://t\.co/\w+$", re.I)
_TWEET_NAME_RE = re.compile(r"[a-zA-Z0-9_]{1,15}")
_TWEET_P_RE = re.compile(r"<p\b[^>]*>(.*?)</p>", re.S | re.I)
_TWEET_MEDIA_RE = re.compile(r"\s*(?:https?://)?pic\.(?:twitter|x)\.com/\w+", re.I)
_ANY_TAG_RE = re.compile(r"<[^<>]*>")
# The catalogs put the post text between quote marks. A post cannot close them.
_TWEET_QUOTE_RE = re.compile("[\"\u201c\u201d\u201e\u201f\u00ab\u00bb\u300c\u300d\u300e\u300f\uff02]")
# Posts that could not be read, by status ID, with the time of the try. Such a post is tried
# again only after _CACHE_RETRY_SECONDS, so it does not cost a request and a wait for each reply.
_tweet_misses: dict[str, float] = {}
_TWEET_MISSES_MAX = 500


class Quoted(NamedTuple):
    """The post that a post on X quotes."""

    user: str
    text: str
    has_media: bool


def _cut_post(text: str, limit: int = _TWEET_CHARS) -> str:
    """At most `limit` characters; a cut text ends with an ellipsis, so it does not look complete."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _missed_recently(status_id: str) -> bool:
    at = _tweet_misses.get(status_id)
    return at is not None and time.monotonic() - at < _CACHE_RETRY_SECONDS


def _text_span(digest: str, key: str = "link_twitter_text") -> tuple[int, int] | None:
    """Where a digest has the text of a post on X, or with the key `link_twitter_quoted_text` the text of the
    post that it quotes, or None. The text has no quote mark, so the first one ends it."""
    for loc in i18n.SUPPORTED_LOCALES:
        head, end = (part.strip() for part in t(key, user="\x01", text="\x00", locale=loc).split("\x00"))
        head = head.split("\x01")[-1].strip()
        if head in digest:
            start = digest.index(head) + len(head)
            stop = digest.find(end, start)
            return start, stop if stop >= 0 else len(digest)
    return None


def _quoted_at(digest: str) -> int:
    """Where a digest starts to tell about a quoted post (its last part), or the length of the digest."""
    after = (_text_span(digest) or (0, 0))[1]
    heads = (t(key, user="\x01", text="", locale=loc).split("\x01")[0].strip()
             for key in ("link_twitter_quoted_text", "link_twitter_quoted_media") for loc in i18n.SUPPORTED_LOCALES)
    return min((at for head in heads if (at := digest.find(head, after)) >= 0), default=len(digest))


def has_post_text(digest: str) -> bool:
    """True when a digest has the text of a post on X: she did read that text."""
    return any(_text_span(digest, key) for key in ("link_twitter_text", "link_twitter_quoted_text"))


def digest_note(digest: str, *, tail: str = "") -> str:
    """The prompt note of a link digest: what she read of the link. `tail` ends the note.

    A digest with the text of a post on X says that she read that text, and only that.
    Any other digest is a preview: without that note she said she "watched" a video 19 s
    after it was posted (2026-11-05).
    """
    if _text_span(digest, "link_twitter_quoted_text"):
        return (
            f"（{digest}）(You read the text of this post and of the post that it quotes, shown here, and nothing"
            f" more: not their replies, pictures or video. The quoted text is by its own author, not by the author"
            f" of this post and not by the person who shared the link. You can talk about what the texts say; do"
            f" not guess the rest.{tail})"
        )
    if has_post_text(digest):
        return (
            f"（{digest}）(You read the text of this post, shown here, and nothing more: not its"
            f" replies, pictures or video. You can talk about what the text says; do not guess the rest.{tail})"
        )
    return (
        f"（{digest}）(Link preview only: you have not opened, read or watched this link."
        f" Do not say you watched or read it, and do not guess what it shows.{tail})"
    )


def digest_note_in(digest: str, room: int) -> str:
    """`digest_note` in at most `room` characters, or "" when that does not fit.

    The text of a quoted post is cut first, and then the text of the post, each down to `_TWEET_MIN_CHARS`. When that
    is not sufficient, or when only a picture of the quoted post is told, the part about the quoted post goes, and the text
    of the post is cut again from its full length."""
    note = digest_note(digest) if digest else ""
    if len(note) <= room:
        return note
    at = _quoted_at(digest)
    quoted = _text_span(digest[at:], "link_twitter_quoted_text")
    spans = [(at + quoted[0], at + quoted[1])] if quoted else []
    if quoted or at == len(digest):
        spans.append(_text_span(digest) or (0, 0))
    # The quoted text is behind the text of the post, so its cut does not move the second span.
    cut = digest
    for start, stop in spans:
        keep = max(_TWEET_MIN_CHARS, stop - start - (len(note) - room))
        cut = cut[:start] + _cut_post(cut[start:stop], keep) + cut[stop:]
        note = digest_note(cut)
        if len(note) <= room:
            return note
    return digest_note_in(digest[:at].rstrip(), room) if at < len(digest) else ""


def parse_tweet_oembed(raw: str) -> tuple[str, bool]:
    """(post text, has media) from an oEmbed answer. ("", False) for anything unexpected."""
    try:
        data = whole_text(json.loads(raw))
    except (ValueError, RecursionError):
        return "", False
    html_part = data.get("html") if isinstance(data, dict) else None
    if not isinstance(html_part, str):
        return "", False
    # Each paragraph of the block is text of the post. The line with the author and the date is in none.
    paragraphs = _TWEET_P_RE.findall(html_part[:20_000])
    body = re.sub(r"<br\s*/?>", " ", " ".join(paragraphs), flags=re.I)
    text = html.unescape(_ANY_TAG_RE.sub("", body))
    has_media = bool(_TWEET_MEDIA_RE.search(text))
    text = " ".join(_TWEET_MEDIA_RE.sub("", text).split())
    return _cut_post(text), has_media


def _is_part(text: str) -> bool:
    """True when X's endpoint gave only a part of a post: a long post ends with an ellipsis, and of an
    article it gives no word, only a link. A whole post can also end so. The length does not tell which it
    is: X gave 31 characters of a post of 233."""
    body = _TWEET_TAIL_LINKS_RE.sub("", text)
    return bool(text) and (not body or body.endswith("…"))


def _article_text(article: object) -> str:
    """The title and the paragraphs of an article on X, as one line. "" for anything unexpected."""
    if not isinstance(article, dict):
        return ""
    content = article.get("content")
    blocks = content.get("blocks") if isinstance(content, dict) else None
    parts = [article.get("title"), *(b.get("text") for b in (blocks if isinstance(blocks, list) else ()) if isinstance(b, dict))]
    return " ".join(" ".join(part.split()) for part in parts if isinstance(part, str) and part.strip())


def _fx_post(status: object, limit: int) -> tuple[str, bool]:
    """(post text, has media) of one post in an api.fxtwitter.com answer. ("", False) for anything unexpected.

    The text of a post with an article is only a link, so the article is its text."""
    if not isinstance(status, dict):
        return "", False
    text = status.get("text")
    text = _article_text(status.get("article")) or (" ".join(text.split()) if isinstance(text, str) else "")
    media = status.get("media")
    has_media = isinstance(media, dict) and any(isinstance(v, list) and v for v in media.values())
    return _cut_post(text, limit), has_media


def parse_fxtwitter(raw: str) -> tuple[str, bool, Quoted | None]:
    """(post text, has media, quoted post) from an api.fxtwitter.com answer. ("", False, None) for anything
    unexpected. A quoted post with no text and no media gives None. A quote inside a quote is not read."""
    try:
        data = whole_text(json.loads(raw))
    except (ValueError, RecursionError):
        return "", False, None
    status = get_object(data, "status")
    quote = get_object(status, "quote")
    text, has_media = _fx_post(quote, _QUOTED_CHARS)
    name = (get_object(quote, "author") or {}).get("screen_name")
    user = name if isinstance(name, str) and _TWEET_NAME_RE.fullmatch(name) else "?"
    return *_fx_post(status, _TWEET_CHARS), Quoted(user, text, has_media) if text or has_media else None


async def _quotes_a_post(text: str) -> bool:
    """True when the last link in a text from X's endpoint leads to a post. t.co is asked, the target is not.
    X writes a quote with its own address, so a link to a preview site is an ordinary link."""
    link = _TWEET_LAST_LINK_RE.search(text)
    target = await fetch_public_html(link.group(), timeout=_TWEET_LINK_TIMEOUT, target_only=True) if link else ""
    return bool(_X_ONLY_RE.match(target) and _TWITTER_STATUS_RE.match(target.split("?")[0]))


async def fetch_tweet_text(user: str, status_id: str, *, fallback: bool = False) -> tuple[str, bool, Quoted | None]:
    """(post text, has media, quoted post) for a post on X, or ("", False, None) when it cannot be read.

    X's own endpoint is asked first. Only when it gives nothing, a part (`_is_part`) or a post that quotes
    another one (`_quotes_a_post`), and only with `fallback`, the ID of the post goes to api.fxtwitter.com.
    With no answer from there, the text from X stays.
    """
    raw = await fetch_public_html(
        _TWEET_OEMBED.format(user=user, status_id=status_id),
        timeout=_TWEET_TIMEOUT,
        content_types=("application/json",),
    )
    post = parse_tweet_oembed(raw) if raw else ("", False)
    if not fallback or (post != ("", False) and not _is_part(post[0]) and not await _quotes_a_post(post[0])):
        return *post, None
    raw = await fetch_public_html(
        _TWEET_FALLBACK.format(status_id=status_id),
        timeout=_TWEET_TIMEOUT,
        max_bytes=_TWEET_FALLBACK_BYTES,
        content_types=("application/json",),
    )
    text, has_media, quoted = parse_fxtwitter(raw) if raw else ("", False, None)
    return text or post[0], has_media or post[1], quoted


# One lookup per link. They share the watch step's one-at-a-time lock, so at
# most one yt-dlp session talks to Bilibili, and a lookup gives up after
# BILIBILI_TITLE_TIMEOUT so a stuck one cannot hold the lock.
_title_tasks: dict[str, asyncio.Task] = {}
BILIBILI_TITLE_TIMEOUT = 30.0


def _is_bilibili(url: str) -> bool:
    clean = url.split("?")[0].split("#")[0].rstrip("/")
    return bool(_BILI_VIDEO_RE.match(clean) or _B23_TV_RE.match(clean))


def _bilibili_metadata(url: str) -> dict:
    """yt-dlp's page metadata, with no format work (process=False). Runs in a thread."""
    import yt_dlp

    from .watch import YTDLP, video_page

    with yt_dlp.YoutubeDL(YTDLP) as ydl:
        info = ydl.extract_info(video_page(url), download=False, process=False) or {}
        if info.get("_type") == "url":  # a video page can lead to the page of a series, which has the title
            info = ydl.extract_info(info["url"], download=False, process=False) or {}
        return info


def _clean_title(title: object) -> str:
    """One line of at most 80 characters: the uploader controls this text."""
    return re.sub(r"\s+", " ", str(title or "")).strip()[:80]


def start_bilibili_title(store: Store, url: str, cache_key: str, label: str, locale: str) -> None:
    """Look up a Bilibili title in the background and cache the digest with it.

    Bilibili answers a plain page or API request with HTTP 412, so the page
    title is empty (2026-11-07: she replied "标题都没说" to a link). yt-dlp
    reads the page the way a browser does. The reply does not wait: this turn
    gets the label, a later turn the title.
    """
    if cache_key in _title_tasks:
        return

    async def run() -> None:
        from .watch import cached_watch_title, one_at_a_time

        digest = ""
        try:
            async with one_at_a_time:
                # A watch ahead of us can supply the title while we wait for the lock.
                title = cached_watch_title(store, url, locale)
                if title is None:
                    info = await asyncio.wait_for(asyncio.to_thread(_bilibili_metadata, url), BILIBILI_TITLE_TIMEOUT)
                    title = _clean_title(info.get("title"))
            if title:
                title_part = t("link_title_wrap", title=title, locale=locale)
                digest = i18n.t("link_info_format", label=label, title_part=f" {title_part}", locale=locale).strip()
            # No title: an empty tombstone, so the link is tried again only later.
            store.media.put_caption(cache_key, digest)
        except Exception as exc:
            # The one catch-all of this background task (AGENTS.md rule 3): a
            # missing yt-dlp, a block, a timeout or a bad page leaves the label
            # untitled; an empty tombstone makes it try again only later.
            log.info("Bilibili title unavailable: %s", type(exc).__name__)
            # sqlite3.Error: the store closed at shutdown.
            with contextlib.suppress(sqlite3.Error):
                store.media.put_caption(cache_key, "")
        finally:
            _title_tasks.pop(cache_key, None)

    _title_tasks[cache_key] = asyncio.create_task(run(), name="bili-title")


async def digest_urls_cached(
    store: Store, text: str, *, locale: str | None = None, bilibili_titles: bool = False, tweet_text: bool = False,
    tweet_fallback: bool = False,
) -> str:
    """Extract URLs from text, resolve their titles via cache or HTTP, and format a digest."""
    digest, _ = await _digest(store, text, locale=locale, bilibili_titles=bilibili_titles, tweet_text=tweet_text,
                              tweet_fallback=tweet_fallback, fetch=True)
    return digest


async def digest_without_request(
    store: Store, text: str, *, locale: str | None = None, bilibili_titles: bool = False, tweet_text: bool = False,
) -> tuple[str, str]:
    """`(digest, "")` when the digest of `text` needs no request now (the cache, a label, no URL),
    or `("", url)` when `digest_urls_cached` with the same arguments waits for a request for `url`."""
    return await _digest(store, text, locale=locale, bilibili_titles=bilibili_titles, tweet_text=tweet_text,
                         tweet_fallback=False, fetch=False)


async def _digest(
    store: Store, text: str, *, locale: str | None, bilibili_titles: bool, tweet_text: bool, tweet_fallback: bool,
    fetch: bool,
) -> tuple[str, str]:
    urls = extract_urls(text, limit=1)
    if not urls:
        return "", ""
    url = urls[0]
    from .i18n import normalize_locale
    loc = normalize_locale(locale)

    # Platform-specific static parsing without network requests.
    special_label = parse_special_platform_url(url, locale=loc)

    # Version cache key with locale to isolate per-chat translations and avoid cross-locale leakage.
    cache_key = f"url:{loc}:{url[:230]}"
    cached = store.media.caption(cache_key, retry_after=_CACHE_RETRY_SECONDS)
    is_bili = bool(special_label) and _is_bilibili(url)
    label_only = i18n.t("link_info_format", label=special_label, title_part="", locale=loc).strip() if special_label else ""
    if cached and is_bili and bilibili_titles and cached == label_only:
        # A label cached before titles were looked up: look the title up now.
        cached = None
    tweet = _TWITTER_STATUS_RE.match(url.split("?")[0].split("#")[0].rstrip("/")) if tweet_text and special_label else None
    if tweet and _missed_recently(tweet.group(2)):
        # It could not be read a short time ago: the label only, and no new request yet.
        tweet = None
    if cached and tweet and cached == label_only:
        # Only the label is cached (the post could not be read then): try again.
        cached = None
    if cached is not None:
        if cached:
            return cached, ""
        # Empty tombstone from earlier failure
        return label_only, ""
    if not fetch and (tweet or not special_label):
        return "", url

    if is_bili and bilibili_titles:
        # With link watching on, yt-dlp reads Bilibili titles.
        start_bilibili_title(store, url, cache_key, special_label, loc)
    title = "" if special_label else await fetch_url_title(url)
    title_part = t("link_title_wrap", title=title, locale=loc) if title else ""
    if tweet:
        post, has_media, quoted = await fetch_tweet_text(tweet.group(1), tweet.group(2), fallback=tweet_fallback)
        if post or has_media or quoted:
            title_part = (t("link_twitter_text", text=_TWEET_QUOTE_RE.sub("'", post), locale=loc) if post else "") + (
                t("link_twitter_media", locale=loc) if has_media else ""
            )
            if quoted and quoted.text:
                quoted_text = _TWEET_QUOTE_RE.sub("'", quoted.text)
                title_part += t("link_twitter_quoted_text", user=quoted.user, text=quoted_text, locale=loc)
            if quoted and quoted.has_media:
                title_part += t("link_twitter_quoted_media", user=quoted.user, locale=loc)
            title_part = title_part.strip()
        else:
            if len(_tweet_misses) >= _TWEET_MISSES_MAX:
                _tweet_misses.clear()
            _tweet_misses[tweet.group(2)] = time.monotonic()
    if special_label:
        digest = (
            i18n.t(
                "link_info_format",
                label=special_label,
                title_part=f" {title_part}" if title_part else "",
                locale=loc,
            )
        ).strip()
    else:
        digest = i18n.t("link_title_format", title=title, locale=loc) if title else ""

    # Cache the localized digest (or empty tombstone) under the locale-versioned
    # key. A Bilibili label is not cached: the title task writes the entry.
    if not (is_bili and bilibili_titles):
        store.media.put_caption(cache_key, digest, max_chars=_DIGEST_CHARS)
    return digest, ""
