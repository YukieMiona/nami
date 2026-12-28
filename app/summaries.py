"""Condenses dialogues exiting the context window into background notes.

History beyond history_window and history_chars is summarized into third-person notes
persisted in the summaries table, allowing the persona to preserve context over time.
Idempotency is maintained via monotonic watermark counters and schema constraints.
"""

from __future__ import annotations

import logging
from datetime import datetime, tzinfo

from .config import Settings, local_zone
from .db import Store
from .db.messages import forward_kind, member_parts, shared_text
from .i18n import normalize_locale, t, template_variants
from .llm import LLMClient, error_text
from .llm_types import LLMError
from .names import mask_muted, mentions_muted, quoted, unquoted
from .prompt_files import prompt_template, with_output_language

log = logging.getLogger(__name__)

# Watermark key stored in counters table recording highest summarized message ID
SUMMARY_MARK = "summary_mark_id"

_DEFAULT_SUMMARY_SYSTEM_EN = (
    "You are summarizing historical group chat transcripts for an agent. Condense the provided past "
    "dialogue into a concise third-person note: key decisions, events, promises, and overall atmosphere. "
    "Preserve only facts useful for future context, omit boilerplate greetings, and avoid hallucinations. "
    "Output exactly one line under 200 words without headers, dates, or hash symbols."
)


def load_summary_prompt(locale: str | None = None) -> str:
    """Summary system prompt plus the output-language line for the chat's locale."""
    loc = normalize_locale(locale)
    text = prompt_template(loc, "summaries.txt", _DEFAULT_SUMMARY_SYSTEM_EN)
    return with_output_language(text, loc, "the summary", follow_chat=True)


def _transcript(rows: list[dict]) -> str:
    """One line for each message, also for a message with several lines: a member cannot write a line of another one.
    The name is whole and in quotes: a name cannot hold a line of another one, and /forgetme finds a name in the note."""
    lines: list[str] = []
    for row in rows:
        if row.get("kind") in ("voice_pending", "voice_unheard"):
            continue
        text = " ".join(shared_text(row).split())
        if not text:
            continue
        lines.append(f"{quoted(row.get('name'), chars=None)}：{text}")
    return "\n".join(lines)


def _day_of(rows: list[dict], tz: tzinfo) -> str:
    stamps = [int(r.get("ts") or 0) for r in rows if int(r.get("ts") or 0) > 0]
    if not stamps:
        return ""
    observed = min(stamps)
    return datetime.fromtimestamp(observed, tz).strftime("%Y-%m-%d")


async def maybe_summarize(
    store: Store,
    llm: LLMClient,
    settings: Settings,
    chat_id: int,
    rows: list[dict],
    locale: str | None = None,
) -> int:
    """Compress rows into a persisted summary note, advancing the watermark counter."""
    mark = store.counters.get(chat_id, SUMMARY_MARK)
    if not rows or not chat_id:
        return mark
    upto = int(rows[-1].get("id") or 0)
    if upto <= mark:
        return mark
    # The lines of, about or to a /forgetme member stay out of the prompt. The summary still
    # covers the whole range of `rows`, so the watermark passes the dropped lines.
    lines = store.forgetme.drop_lines(rows, read="summary", chat_id=chat_id)
    transcript = _transcript(lines)
    if not transcript:
        # Nothing to summarize (only dropped or empty lines): move the watermark past the chunk with
        # no model call, so that the walk does not stop on it.
        log.info("Summary skipped chat=%s rows=%d upto=%d reason=no_text", chat_id, len(rows), upto)
        return store.counters.advance(chat_id, SUMMARY_MARK, upto)
    day = _day_of(lines, local_zone(settings))
    is_en = normalize_locale(locale) == "en"
    if is_en:
        prompt = (
            f"Date of this chat segment: {day or 'Unknown'}\n"
            f"Total messages: {len(lines)}.\n\n{transcript}"
        )
    else:
        prompt = f"这段聊天发生的日期：{day or '未知'}\n一共 {len(lines)} 条消息。\n\n{transcript}"
    system_prompt = load_summary_prompt(locale)
    try:
        raw = await llm.complete(
            system_prompt,
            prompt,
            max_tokens=400,
            temperature=0.3,
            thinking=False,
            kind="summary",
        )
    except LLMError as exc:
        log.warning("Summary generation failed chat=%s error=%s", chat_id, error_text(exc))
        return mark
    text = unquoted(" ".join(str(raw or "").split()), (row.get("name") for row in lines))
    if not text:
        return mark

    with store.transaction():
        if not store.messages.context_reset_boundary(chat_id).hides(rows[0]):
            # Check only the lines sent to the model. An opt-in cannot offset a new opt-out.
            if len(store.forgetme.drop_lines(lines, read="summary", chat_id=chat_id)) != len(lines):
                log.info("Summary discarded chat=%s upto=%d reason=optout", chat_id, upto)
                return store.counters.get(chat_id, SUMMARY_MARK)
            store.summaries.add(
                chat_id,
                int(rows[0].get("id") or 0),
                upto,
                day,
                text,
                len(rows),
                len(transcript),
            )
        # Advance watermark monotonically
        new_mark = store.counters.advance(chat_id, SUMMARY_MARK, upto)
    return new_mark


def build_group_digest(
    store: Store,
    chat_id: int,
    chat_title: str = "",
    locale: str | None = None,
    *, muted: tuple[str, ...] = (),
) -> str:
    """Build recent topic trace card from local summaries and active sliding window."""
    import html
    from collections import Counter

    fallback_title = t("digest_group_fallback", locale=locale, chat_id=chat_id)
    title_str = html.escape(mask_muted(chat_title, muted) or fallback_title)
    card_title = t("summary_trace_title", locale=locale, title=title_str)
    lines = [
        card_title,
        "────────────────",
    ]

    # 1. Recent historical summaries (Top 3)
    sum_rows = store.summaries.latest(chat_id, limit=3, muted=muted)
    history_header = t("summary_trace_history", locale=locale)
    if sum_rows:
        lines.append(history_header)
        for idx, sr in enumerate(sum_rows, start=1):
            recent_label = t("digest_recent_period", locale=locale)
            day_str = html.escape(str(sr.get("day") or recent_label))
            txt_str = html.escape(str(sr.get("text") or "").strip())
            lines.append(f"{idx}. <code>[{day_str}]</code> {txt_str}")
    else:
        empty_note = t("summary_trace_empty", locale=locale)
        is_en = normalize_locale(locale) == "en"
        bracket_open, bracket_close = ("(", ")") if is_en else ("（", "）")
        lines.append(f"{history_header}\n<i>{bracket_open}{empty_note}{bracket_close}</i>")

    # 2. Live sliding window recent focus
    recent = [r for r in store.messages.visible(chat_id, 30, read="digest")
              if not mentions_muted(r.get("name") or "", muted)]
    if recent:
        is_en = normalize_locale(locale) == "en"
        speakers = Counter(
            str(r.get("name") or "").strip()
            for r in recent
            if (r.get("name") or "").strip() and (r.get("text") or "").strip()
        )
        item_unit = t("digest_item_unit", locale=locale)
        top_speakers = [f"{html.escape(k)}({v}{item_unit})" for k, v in speakers.most_common(3)]
        latest_sample = []
        actions = {}
        for r in reversed(recent):
            msg_txt, _ = member_parts(r)
            sender_name = str(r.get("name") or "").strip()
            kind = r.get("kind")
            if kind == "poll":
                for template in template_variants("poll_line"):
                    prefix = template.partition("{question}")[0]
                    if r["text"].startswith(prefix):
                        line = r["text"][len(prefix):]
                        msg_txt = line.partition("] 1. ")[0] if "] 1. " in line else line.rpartition("]")[0]
                        break
            if not msg_txt:
                action = "shared_forward" if forward_kind(kind) else {
                    "photo": "shared_photo", "video": "shared_video", "animation": "shared_animation",
                    "media": "shared_file", "document": "shared_file", "sticker": "quote_sticker", "poll": "quote_poll",
                }.get(kind)
                if action:
                    gap = "" if normalize_locale(locale) == "ja" else " "
                    actions.setdefault(r.get("user_id"), f"• {html.escape(sender_name)}{gap}{t(action, locale=locale)}")
            elif (len(msg_txt) >= 4 or kind in ("photo", "video", "animation", "poll")) and not msg_txt.startswith("/"):
                msg_txt = mask_muted(msg_txt, muted)
                snippet = msg_txt[:36] + ("…" if len(msg_txt) > 36 else "")
                if is_en:
                    latest_sample.append(f'• {html.escape(sender_name)}: "{html.escape(snippet)}"')
                else:
                    latest_sample.append(
                        f"• {html.escape(sender_name)}：「{html.escape(snippet)}」"
                    )
            if len(latest_sample) >= 3:
                break
        lines.append("────────────────")
        speakers_header = t("digest_active_speakers", locale=locale)
        none_label = t("digest_none", locale=locale)
        sep = ", " if is_en else "、"
        colon = ": " if is_en else "："
        lines.append(
            f"🔥 <b>{speakers_header}</b>{colon}{sep.join(top_speakers) if top_speakers else none_label}"
        )
        if latest_sample or actions:
            lines.append(t("summary_trace_recent", locale=locale))
            lines.extend(reversed(latest_sample))
            lines.extend(list(actions.values())[:3 - len(latest_sample)])

    return "\n".join(lines)
