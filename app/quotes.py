"""Reply/quote rendering: what is this message replying to, in words.

Placeholder table, depth limiting and the "try several attribute names" habit
come from AstrBot's ``astrbot/core/utils/quoted_message/chain_parser.py``.
Telegram hands us the whole origin message, so no remote fetch is needed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from . import i18n
from .access import is_group_chat

MAX_DEPTH = 2
SNIPPET_LIMIT = 100
FALLBACK_BODY = "[Unreadable message content]"


@dataclass(frozen=True)
class ReplyTarget:
    """The message answered, the quote on screen and the link in history (0 means none)."""

    answered: int
    shown: int
    stored: int


def quote_target(
    chat_id: int,
    anchor: int,
    *,
    first: bool = True,
    segment: int | None = None,
    seen: set[int] | None = None,
    interrupted: bool = False,
    newest: int = 0,
    newest_in: int = 0,
) -> ReplyTarget:
    """Choose once per send. A segment ID of 0 requests a plain bubble; None means no plan.

    A sticker on its own points at the anchor even without a gap. Text and late voice supply
    the newest message to hide adjacent quotes. A command can arrive without a history row.
    """
    target = segment if segment is not None else (anchor if first else 0)
    if not target and not first and interrupted:
        target = anchor
    if not target or (seen and target in seen and not interrupted):
        return ReplyTarget(0, 0, 0)
    if target == newest and newest_in <= target:
        return ReplyTarget(target, 0, target if is_group_chat(chat_id) else 0)
    return ReplyTarget(target, target, target)


@dataclass(slots=True)
class Quote:
    """One rendered reply target."""

    author: str = ""
    text: str = ""
    is_bot: bool = False
    partial: bool = False
    forwarded_from: str = ""


# --------------------------------------------------------------- small helpers

_CODE_BLOCK_RE = re.compile(r"```(?:[a-zA-Z0-9_-]*\n)?(.*?)```", re.DOTALL)


def fold_long_code_blocks(text: str, max_chars: int = 120) -> str:
    """Fold excessively long code blocks with light summary markers."""
    if not text or "```" not in text:
        return text or ""

    def _replace_block(m: re.Match) -> str:
        code = m.group(1).strip()
        if len(code) <= max_chars:
            return m.group(0)
        lines = code.splitlines()
        head = lines[0][:40].strip() if lines else code[:40].strip()
        tail = lines[-1][:40].strip() if lines else code[-40:].strip()
        folded = i18n.t("quote_code_folded", lines=max(1, len(lines) - 2), chars=len(code))
        return f"```\n{head}\n... {folded} ...\n{tail}\n```"

    return _CODE_BLOCK_RE.sub(_replace_block, text)


def clip(text: str, limit: int = SNIPPET_LIMIT) -> str:
    """Collapse whitespace and cut to `limit` characters."""
    flat = " ".join((text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[:limit].rstrip("，,、 ") + "…"


# The name of a speaker with no stored name, in the chat lines of her own messages (first message,
# follow-up) and in the reaction ledger. No user reads it: model-only text is English (AGENTS.md
# rule 6). The transcript of the reply prompt has its own word (`persona.TRANSCRIPT_NO_NAME`).
NO_NAME = "someone"


def user_name(user: Any) -> str:
    """A person's display name, falling back to their id. "" for no user."""
    if user is None:
        return ""
    return (
        getattr(user, "full_name", "")
        or getattr(user, "username", "")
        or str(getattr(user, "id", "") or "")
    )


def author_of(message: Any) -> str:
    user = getattr(message, "from_user", None)
    if user is not None:
        name = user_name(user)
        if name:
            return name
    sender_chat = getattr(message, "sender_chat", None)
    if sender_chat is not None:
        return getattr(sender_chat, "title", "") or ""
    return ""


def _is_bot(message: Any, bot_id: int) -> bool:
    if not bot_id:
        return False
    user = getattr(message, "from_user", None)
    return bool(user is not None and getattr(user, "id", 0) == bot_id)


# ------------------------------------------------------- placeholder table


def _describe_media_attachment(message: Any) -> str | None:
    """Label audio, video, photo, voice, or document attachments."""
    sticker = getattr(message, "sticker", None)
    if sticker is not None:
        emoji = (getattr(sticker, "emoji", "") or "").strip()
        return (
            i18n.t("quote_sticker_emoji", emoji=emoji)
            if emoji
            else i18n.t("quote_sticker")
        )
    if getattr(message, "photo", None):
        caption = getattr(message, "caption", "") or ""
        return (
            i18n.t("quote_photo_caption", caption=clip(caption, 30))
            if caption
            else i18n.t("quote_photo")
        )
    if getattr(message, "video", None) is not None:
        return i18n.t("quote_video")
    if getattr(message, "animation", None) is not None:
        return i18n.t("quote_animation")
    voice = getattr(message, "voice", None)
    if voice is not None:
        dur = int(getattr(voice, "duration", 0) or 0)
        if dur > 0:
            return i18n.t("quote_voice_dur", dur=dur)
        return i18n.t("quote_voice")
    video_note = getattr(message, "video_note", None)
    if video_note is not None:
        dur = int(getattr(video_note, "duration", 0) or 0)
        if dur > 0:
            return i18n.t("quote_video_note_dur", dur=dur)
        return i18n.t("quote_video_note")
    audio = getattr(message, "audio", None)
    if audio is not None:
        title = (getattr(audio, "title", "") or "").strip()
        performer = (getattr(audio, "performer", "") or "").strip()
        info = f"{performer} - {title}".strip(" -")
        if info:
            return i18n.t("quote_audio_info", info=clip(info, 30))
        return i18n.t("quote_audio")
    document = getattr(message, "document", None)
    if document is not None:
        name = (getattr(document, "file_name", "") or "").strip()
        if name:
            return i18n.t("quote_file_name", name=name)
        return i18n.t("quote_file")
    return None


def _describe_interactive_attachment(message: Any) -> str | None:
    """Label polls, venues, locations, contacts, or dice widgets."""
    poll = getattr(message, "poll", None)
    if poll is not None:
        q = (getattr(poll, "question", "") or "").strip()
        opts = getattr(poll, "options", None) or ()
        opt_texts = [str(getattr(o, "text", "") or "").strip() for o in opts[:6]]
        opt_texts = [t for t in opt_texts if t]
        if q and opt_texts:
            opt_str = " / ".join(opt_texts)
            return (
                i18n.t("quote_poll_full", question=clip(q, 40), options=opt_str)
            )
        if q:
            return i18n.t("quote_poll_q", question=clip(q, 40))
        return i18n.t("quote_poll")
    venue = getattr(message, "venue", None)
    if venue is not None:
        v_title = (getattr(venue, "title", "") or "").strip()
        v_addr = (getattr(venue, "address", "") or "").strip()
        if v_title and v_addr:
            return (
                i18n.t("quote_venue_full", title=clip(v_title, 25), address=clip(v_addr, 25))
            )
        if v_title:
            return i18n.t("quote_venue_title", title=clip(v_title, 30))
        return i18n.t("quote_location")
    if getattr(message, "location", None) is not None:
        return i18n.t("quote_location")
    contact = getattr(message, "contact", None)
    if contact is not None:
        c_first = (getattr(contact, "first_name", "") or "").strip()
        c_last = (getattr(contact, "last_name", "") or "").strip()
        c_name = f"{c_first} {c_last}".strip()
        if c_name:
            return (
                i18n.t("quote_contact_name", name=clip(c_name, 25))
            )
        return i18n.t("quote_contact")
    dice = getattr(message, "dice", None)
    if dice is not None:
        d_emoji = (getattr(dice, "emoji", "") or "🎲").strip()
        d_val = int(getattr(dice, "value", 0) or 0)
        if d_val > 0:
            return (
                i18n.t("quote_dice_val", emoji=d_emoji, value=d_val)
            )
        return i18n.t("quote_dice")
    return None


def _describe_group_event_attachment(message: Any) -> str | None:
    """Label system service events (member joins/leaves, title updates, pins)."""
    newcomers = getattr(message, "new_chat_members", None)
    if newcomers:
        names = "、".join(filter(None, (user_name(u) for u in newcomers[:4])))
        who = names or i18n.t("quote_someone")
        return i18n.t("quote_event_join", names=who)
    left = getattr(message, "left_chat_member", None)
    if left is not None:
        who = user_name(left) or i18n.t("quote_someone")
        return i18n.t("quote_event_leave", name=who)
    title = (getattr(message, "new_chat_title", "") or "").strip()
    if title:
        short_title = clip(title, 30)
        return i18n.t("quote_event_title", title=short_title)
    pinned = getattr(message, "pinned_message", None)
    if pinned is not None:
        who = author_of(pinned) or i18n.t("quote_someone")
        body = (
            getattr(pinned, "text", "") or getattr(pinned, "caption", "") or ""
        ).strip()
        body_label = clip(body, 30) if body else (i18n.t("quote_a_message"))
        return i18n.t("quote_event_pin", author=who, body=body_label)
    return None


# Telegram limits: a question has 300 characters, an option 100, a poll 12 options.
POLL_QUESTION_LIMIT = 300
POLL_OPTION_LIMIT = 100
POLL_OPTIONS_MAX = 12


def _poll_text(value: Any, limit: int) -> str:
    """A poll string on one line, or "" when it is not a string."""
    return clip(value, limit) if isinstance(value, str) else ""


def _poll_count(value: Any) -> int | None:
    """A vote count from Telegram, or None when it is not a count."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def poll_line(poll: Any) -> str:
    """A poll as one line: the question, the numbered options and the flags.

    A closed poll also gives the vote count of each option. Each field is checked,
    because a fake or partial update can hold None or a wrong type. "" when the poll
    has no question and no option.
    """
    if poll is None:
        return ""
    question = _poll_text(getattr(poll, "question", None), POLL_QUESTION_LIMIT)
    raw_options = getattr(poll, "options", None)
    if not isinstance(raw_options, (list, tuple)):
        raw_options = ()
    closed = getattr(poll, "is_closed", None) is True
    options: list[str] = []
    for option in raw_options[:POLL_OPTIONS_MAX]:
        label = _poll_text(getattr(option, "text", None), POLL_OPTION_LIMIT)
        if not label:
            continue
        count = _poll_count(getattr(option, "voter_count", None)) if closed else None
        if count is not None:
            label = i18n.t("poll_option_votes", option=label, count=count)
        options.append(f"{len(options) + 1}. {label}")
    if not question and not options:
        return ""
    flags: list[str] = []
    if closed:
        flags.append(i18n.t("poll_closed"))
    anonymous = getattr(poll, "is_anonymous", None)
    if isinstance(anonymous, bool):
        flags.append(i18n.t("poll_anonymous" if anonymous else "poll_public"))
    multiple = getattr(poll, "allows_multiple_answers", None)
    if isinstance(multiple, bool):
        flags.append(i18n.t("poll_multiple" if multiple else "poll_single"))
    flag_text = i18n.t("poll_flags", flags=" / ".join(flags)) if flags else ""
    return i18n.t(
        "poll_line", question=question or "…", options=" / ".join(options), flags=flag_text
    ).strip()


def describe_attachment(message: Any) -> str | None:
    """A short label for a message that carries no usable text."""
    if message is None:
        return None
    return (
        _describe_media_attachment(message)
        or _describe_interactive_attachment(message)
        or _describe_group_event_attachment(message)
    )


def body_of(message: Any) -> str:
    """The readable text of one message, placeholders included."""
    for attr in ("text", "caption"):
        raw = getattr(message, attr, None)
        if isinstance(raw, str) and raw.strip():
            return fold_long_code_blocks(raw.strip())
    return describe_attachment(message) or i18n.t("quote_fallback_body") or FALLBACK_BODY


# ------------------------------------------------------------------ forwarding


def forward_label(message: Any) -> str:
    """Where a forwarded message originally came from, if Telegram told us."""
    origin = getattr(message, "forward_origin", None)
    if origin is None:
        legacy = getattr(message, "forward_from", None)
        if legacy is not None:
            return author_of(legacy) if not isinstance(legacy, str) else legacy
        return ""
    for attr, key in (
        ("sender_user", "full_name"),
        ("sender_user_name", None),
        ("sender_chat", "title"),
        ("chat", "title"),
    ):
        holder = getattr(origin, attr, None)
        if holder is None:
            continue
        if key is None:
            if isinstance(holder, str) and holder.strip():
                return holder.strip()
            continue
        name = getattr(holder, key, "") or ""
        if name:
            return name
        username = getattr(holder, "username", "") or ""
        if username:
            return username
    return ""


# ------------------------------------------------------------------- the chain


def _render_chain(message: Any, depth: int) -> tuple[str, str]:
    """Walk ``reply_to_message`` up to `depth` levels and return (author, body)."""
    body = body_of(message)
    if depth > 1:
        parent = getattr(message, "reply_to_message", None)
        if parent is not None:
            parent_author, parent_body = _render_chain(parent, depth - 1)
            target = parent_author or i18n.t("quote_someone")
            arrow_reply = (
                i18n.t("quote_chain_reply", author=target, body=parent_body)
            )
            body = f"{body} {arrow_reply}"
    return author_of(message), body


def _from_origin(origin: Any, bot_id: int, depth: int) -> Quote:
    author, text = _render_chain(origin, depth)
    return Quote(
        author=author,
        text=clip(text, 2 * SNIPPET_LIMIT),
        is_bot=_is_bot(origin, bot_id),
        forwarded_from=forward_label(origin),
    )


def build_quote(
    message: Any, *, bot_id: int = 0, depth: int = MAX_DEPTH
) -> Quote | None:
    """Structured view of the message ``message`` replies to, or None.

    Handles three Telegram shapes: a full reply (``reply_to_message``), a
    partial selection (``quote``), and a reply that points into another chat
    (``external_reply``).
    """
    quote = getattr(message, "quote", None)
    partial = clip(getattr(quote, "text", "") or "")

    origin = getattr(message, "reply_to_message", None)
    if origin is None:
        external = getattr(message, "external_reply", None)
        if external is None:
            if partial:
                return Quote(author="", text=partial, partial=True)
            return None
        fallback = partial or clip(body_of(external), 2 * SNIPPET_LIMIT)
        entry = _from_origin(external, bot_id, max(1, depth - 1))
        entry.text = fallback
        entry.partial = bool(partial)
        return entry

    if partial:
        # Context unwrap when replying to quoted snippet
        rendered_text = partial
        if depth > 1:
            parent = getattr(origin, "reply_to_message", None)
            if parent is not None:
                parent_author, parent_body = _render_chain(parent, depth - 1)
                if parent_body:
                    target = parent_author or i18n.t("quote_someone")
                    arrow_quote = (
                        i18n.t("quote_chain_quote_from", author=target, body=parent_body)
                    )
                    rendered_text = f"{partial} {arrow_quote}"
        return Quote(
            author=author_of(origin),
            text=clip(rendered_text, 2 * SNIPPET_LIMIT),
            is_bot=_is_bot(origin, bot_id),
            partial=True,
            forwarded_from=forward_label(origin),
        )
    return _from_origin(origin, bot_id, depth)


def render_flag(quote: Quote | None, bot_label: str | None = None) -> str:
    """One short localized phrase describing the reply target for the prompt."""
    if quote is None:
        return ""
    if bot_label is None:
        bot_label = i18n.t("quote_you")
    if quote.is_bot:
        verb = i18n.t("quote_flag_bot", bot=bot_label)
    elif quote.author:
        verb = i18n.t("quote_flag_author", author=quote.author)
    elif quote.partial:
        verb = i18n.t("quote_flag_partial")
    else:
        verb = i18n.t("quote_flag_someone")
    body = quote.text or (i18n.t("quote_fallback_body") or FALLBACK_BODY)
    if quote.forwarded_from:
        forward_tag = (
            i18n.t("quote_forwarded_from", source=quote.forwarded_from)
        )
        body = f"{body}{forward_tag}"
    return (
        i18n.t("quote_replying_to", verb=verb, body=body)
    )


def build_user_message(
    *,
    speaker: str,
    text: str,
    chat_title: str,
    is_direct: bool,
    reply: Quote | None = None,
    has_photo: bool = False,
    forwarded_from: str = "",
) -> str:
    """Render one incoming event as a compact line the model can act on."""
    flags: list[str] = []
    if is_direct:
        flags.append("正在叫你")
    if forwarded_from:
        flags.append(f"转发自 {forwarded_from}")
    flag = render_flag(reply)
    if flag:
        flags.append(flag)
    if has_photo:
        flags.append("发了张图")
    suffix = f"（{'，'.join(flags)}）" if flags else ""
    return f"[{chat_title}] {speaker}{suffix}：{text}"
