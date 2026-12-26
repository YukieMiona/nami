"""Quote text helpers, and the reply target of one bubble, shared by compose and stream.

The decision writer is the only handler dependency. The stream can import these helpers directly.
"""

from __future__ import annotations

import functools
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from aiogram.types import ReplyParameters

from ..access import is_group_chat
from ..i18n import MEDIA_TAG_KEYS, bare_media_tags, media_tag_prefixes, template_variants
from .reply_trace import Decision
from .reply_trace import note as note_decision

if TYPE_CHECKING:
    from ..db import Store

_STORE_READ_ERRORS = (sqlite3.Error, OSError)

QUOTE_LIMIT = 60


@functools.lru_cache(maxsize=1)
def _synthetic_tag_matchers() -> tuple[frozenset[str], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Build exact bare tags, parameterized tag prefixes, and forward label bounds across all loaded locales."""
    bare_inners = frozenset(t.strip("[]") for t in bare_media_tags())

    param_prefixes: list[str] = []
    for k in MEDIA_TAG_KEYS:
        for tpl in template_variants(k):
            if "{" in tpl:
                head = tpl.split("{", 1)[0].lstrip("[")
                if head and head not in param_prefixes:
                    param_prefixes.append(head)
                base = head.rstrip(":： ")
                if base:
                    for sep in (": ", ":", "：", " "):
                        cand = f"{base}{sep}"
                        if cand not in param_prefixes:
                            param_prefixes.append(cand)

    fwd_prefixes: list[str] = []
    fwd_suffixes: list[str] = []
    for tpl in template_variants("quote_forwarded_from"):
        cleaned = tpl.strip("（()） ")
        if "{source}" in cleaned:
            pfx, sfx = cleaned.split("{source}", 1)
            pfx = pfx.strip()
            sfx = sfx.strip()
            if pfx and pfx not in fwd_prefixes:
                fwd_prefixes.append(pfx)
            if sfx and sfx not in fwd_suffixes:
                fwd_suffixes.append(sfx)

    return bare_inners, tuple(param_prefixes), tuple(fwd_prefixes), tuple(fwd_suffixes)


def strip_synthetic_tags(text: str) -> str:
    """Strip multimodal synthesis tags and forwarded labels across all supported locales."""
    bare_inners, param_prefixes, fwd_prefixes, fwd_suffixes = _synthetic_tag_matchers()
    res = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "[":
            end = text.find("]", i + 1)
            if end != -1:
                inner = text[i + 1 : end]
                # Exact match for bare media tags (preventing false positives like [图书推荐]),
                # or prefix match for parameterized tags with colon/space separators.
                if inner in bare_inners or any(inner.startswith(pfx) for pfx in param_prefixes):
                    i = end + 1
                    continue
        elif text[i] in ("（", "("):
            close = "）" if text[i] == "（" else ")"
            end = text.find(close, i + 1)
            if end != -1:
                inner = text[i + 1 : end].strip()
                inner_l = inner.lower()
                if any(inner_l.startswith(pfx.lower()) for pfx in fwd_prefixes) or any(
                    inner_l.endswith(sfx.lower()) for sfx in fwd_suffixes
                ):
                    i = end + 1
                    continue
        res.append(text[i])
        i += 1
    return "".join(res).strip()


def synthetic_quote_prefixes() -> tuple[str, ...]:
    """Media placeholder prefixes for every loaded locale (built from the catalogs)."""
    return media_tag_prefixes()


def is_synthetic_quote_label(quote: str | None) -> bool:
    """判定引用文本是否属于多模态媒体合成占位标签。"""
    if not quote:
        return False
    return quote.strip().startswith(synthetic_quote_prefixes())


def clean_quote_snippet(raw: str, limit: int = QUOTE_LIMIT) -> str:
    """对局部引用文本进行规范化、合成标签剥离与自然断句对齐，确保符合 Telegram ReplyParameters 严格匹配要求。"""
    if not raw:
        return ""
    cleaned = raw.replace("\u200b", "").replace("\ufeff", "").strip()
    if not cleaned:
        return ""
    # Strip multimodal synthesis tags ([Photo], [Voice], [Forwarded]) to prevent quote verification failures.
    cleaned = strip_synthetic_tags(cleaned)
    if not cleaned:
        return ""
    paragraphs = [p.strip() for p in cleaned.split("\n") if p.strip()]
    target = paragraphs[0] if paragraphs else cleaned
    target = target.strip()
    if len(target) <= limit:
        return target
    sub = target[:limit]
    for punct in ("，", "。", "！", "？", ",", ".", "!", "?", " "):
        r_idx = sub.rfind(punct)
        if r_idx >= 20:
            return sub[: r_idx + 1].strip()
    return sub.strip()


def quote_text(quote: object) -> str:
    """安全提取 quote 的文本内容，兼容 Quote 数据类与原生字符串。"""
    if quote is None:
        return ""
    if isinstance(quote, str):
        return quote
    return str(getattr(quote, "text", "") or "")


def _answers_newest(store: Store, chat_id: int, target_mid: int | None) -> bool:
    """True when a bubble would quote the newest message in the chat.

    That quote says nothing: her bubble comes right below the message. She quotes only
    when it is needed (2026-11-10): an older message, or a message that is no
    longer the newest because someone, or she herself, wrote after it. A private chat
    has worked this way since 11-08; groups do now too.
    """
    if not target_mid:
        return False
    try:
        for r in reversed(store.messages.recent(chat_id, 20) or ()):
            mid = int(r.get("message_id") or 0)
            if mid > 0:
                return mid == int(target_mid)
    except _STORE_READ_ERRORS as exc:
        note_decision(Decision("anchor", "go", "quote_read_error", "Quote kept", {"error": type(exc).__name__}), chat_id=chat_id)
    return False


@dataclass(frozen=True)
class ReplyTarget:
    """The message that one bubble answers.

    `shown` is the message that the bubble replies to on the screen (0: no reply).
    `stored` is the target that her row records. They differ when the target is
    the newest message: the bubble shows no reply, and a group row still records
    whom she answered (a private chat has one other person, so its row records 0).
    """

    shown: int
    stored: int


def reply_target(store: Store, chat_id: int, target: int | None) -> ReplyTarget:
    """Choose the shown and the stored target of one bubble."""
    target = int(target or 0)
    if _answers_newest(store, chat_id, target):
        note_decision(Decision("anchor", "change", "newest_unquoted", "Newest quote hidden", {"mid": target}), chat_id=chat_id)
        return ReplyTarget(shown=0, stored=target if is_group_chat(chat_id) else 0)
    return ReplyTarget(shown=target, stored=target)


def reply_kwargs(shown: int | None, quote: str | None, **extra: Any) -> dict[str, Any]:
    """The reply arguments of `send_message` for one bubble.

    `quote=None` gives a plain reply to `shown` (no reply when `shown` is 0).
    A string gives `reply_parameters`; the text is quoted when it is not empty.
    `extra` (the thread, the notification flag) goes after the reply keys.
    """
    payload: dict[str, Any] = {
        "reply_to_message_id": shown or None,
        "allow_sending_without_reply": True,
        **extra,
    }
    if quote is None:
        return payload
    # The top-level flags and reply_parameters cannot be sent together.
    payload.pop("reply_to_message_id")
    payload.pop("allow_sending_without_reply")
    rp_kwargs: dict[str, Any] = {"message_id": shown, "allow_sending_without_reply": True}
    if quote:
        rp_kwargs["quote"] = quote
        rp_kwargs["quote_parse_mode"] = None
    payload["reply_parameters"] = ReplyParameters(**rp_kwargs)
    return payload
