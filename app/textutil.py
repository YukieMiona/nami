"""Text, length, and timestamp utility functions extracted from handlers for testing and reuse."""

from __future__ import annotations

import random
from datetime import datetime

from aiogram.types import ReactionTypeCustomEmoji, ReactionTypePaid

from .config import Settings
from .local_time import Zone, zone_of


def human_size(num: int) -> str:
    """Rough byte size for the /stats line."""
    size = float(num or 0)
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size:.0f}{unit}"
        size /= 1024
    return f"{size:.1f}GB"


# Punctuation and spacing one transcript line adds around the text:
# 「名字（回复 谁：…）：正文」.
_ROW_OVERHEAD = 16
_SUMMARY_HEADING = "【更早的对话摘要】\n"


def _reaction_overhead(row: dict) -> int:
    """Calculate character overhead of line-level reaction tags if present."""
    items = row.get("reactions")
    if not items or not isinstance(items, list):
        return 0
    formatted = [f"{emoji} {count}" if count > 1 else str(emoji) for emoji, count in items]
    return len(f"（群友点了 {'，'.join(formatted)}）")


def _clock_overhead(row: dict, tz: Zone) -> int:
    """Calculate character overhead of line-level timestamps ([HH:MM] 8 chars, or full [YYYY-MM-DD HH:MM] 19 chars)."""
    if row.get("clock_tag"):
        return len(str(row["clock_tag"]))
    ts_val = row.get("ts")
    if ts_val:
        try:
            ts = int(ts_val)
            if ts > 0:
                zone = zone_of(row["tz"] if row.get("tz") is not None else tz)
                at = datetime.fromtimestamp(ts, zone)
                now_val = row.get("now_ts")
                ref_date = (
                    datetime.fromtimestamp(int(now_val), zone).date()
                    if now_val
                    else datetime.now(zone).date()
                )
                if at.date() == ref_date:
                    return len(f"[{at:%H:%M}] ")  # 8
                return len(f"[{at:%Y-%m-%d %H:%M}] ")  # 19
        except Exception:
            return 20
    day_val = row.get("day") or row.get("date")
    if day_val:
        return len(str(day_val)) + 3
    return 0


def _anchor_overhead(row: dict) -> int:
    """Calculate character overhead of message anchor tags (e.g. `#{mid}) `)."""
    mid_val = row.get("message_id") or row.get("mid")
    if mid_val is not None:
        try:
            mid = int(mid_val)
            if mid > 0:
                return len(f"#{mid}) ")
        except (ValueError, TypeError):
            pass
    if row.get("anchor"):
        anc = str(row["anchor"])
        return len(anc) if anc.endswith(" ") else len(anc) + 1
    return 0


def _calc_row_overhead(row: dict, tz: Zone) -> int:
    """Calculate structural metadata overhead of a single history message line in the prompt (in character units).

    Includes speaker name, reply author and snippet, timestamp/date, reaction tags, anchor tags, and punctuation.
    """
    name = str(row.get("name") or "")
    reply_to_name = str(row.get("reply_to_name") or "")
    reply_to_text = str(row.get("reply_to_text") or "")
    heading = str(row.get("heading") or "")

    ts_overhead = _clock_overhead(row, tz)
    anchor_overhead = _anchor_overhead(row)
    react_overhead = _reaction_overhead(row)

    return (
        len(heading)
        + len(name)
        + len(reply_to_name)
        + len(reply_to_text)
        + ts_overhead
        + anchor_overhead
        + react_overhead
        + _ROW_OVERHEAD
    )


def trim_rows(rows: list[dict], max_chars: int, *, tz: Zone = 8.0) -> list[dict]:
    """Retain the most recent dialogue history lines within hard character budget.

    Budget accounts for all structural overhead: body text, names, reply snippets, timestamps, and punctuation.
    Truncates and appends ellipsis ('…') if the first (newest) line exceeds budget, strictly preserving the ceiling.
    Discards the line if available body character budget is <= 0.
    """
    if max_chars <= 0:
        return rows
    kept: list[dict] = []
    remaining = max_chars
    for row in reversed(rows):
        text = str(row.get("text") or "")
        remaining -= _calc_row_overhead(row, tz)
        if len(text) > remaining:
            if not kept and remaining > 0:
                kept.append(dict(row, text=text[:remaining - 1] + "…"))
            break
        remaining -= len(text)
        kept.append(row)
    kept.reverse()
    return kept


def trim_lines(lines: list[str], max_chars: int) -> list[str]:
    """Truncate line list to fit within hard character budget.

    Truncates and appends ellipsis on the first line if it exceeds budget, discarding subsequent lines.
    """
    if max_chars <= 0:
        return lines
    remaining = max_chars
    for i, line in enumerate(lines):
        remaining -= len(line)
        if remaining < 0:
            return lines[:i] if i else [line[:max_chars - 1] + "…"]
    return lines[:]


def render_summaries(rows: list[dict], max_chars: int) -> str:
    """Combine recent conversation summaries into a prompt block, oldest first (budget in character units).

    Budget accounts for fixed heading, date prefixes, and newline separators.
    Truncates and appends ellipsis ('…') on the first summary if it exceeds remaining budget.
    """
    remaining = max_chars - len(_SUMMARY_HEADING)
    if remaining <= 0:
        return ""
    kept: list[str] = []
    for row in rows:
        text = str(row.get("text") or "").strip()
        if not text:
            continue
        day = str(row.get("day") or "").strip()
        prefix = f"[{day}] " if day else ""
        line = prefix + text
        if len(line) > remaining:
            if not kept:
                # Keep a complete date alone when it leaves less than two characters for the body.
                date_only = prefix and remaining - len(prefix) in (0, 1)
                kept.append(prefix if date_only else line[:remaining - 1] + "…")
            break
        kept.append(line)
        remaining -= len(line) + 1  # Reserve the separator before the next older summary.
    return _SUMMARY_HEADING + "\n".join(reversed(kept)) if kept else ""


def dated_memory(row: dict, tz: Zone) -> str:
    """Stamp a memory with the day it was recorded.

    A memory that says 「明天过生日」 is only true on the day it was written.
    """
    content = str(row.get("content") or "")
    ts = int(row.get("ts") or 0)
    if not ts:
        return content
    day = datetime.fromtimestamp(ts, zone_of(tz)).strftime("%Y-%m-%d")
    return f"[{day}] {content}"


def trim_roster(roster: list[dict], max_chars: int) -> list[dict]:
    """Truncate group member roster to fit within hard character budget.

    Truncates and appends ellipsis on the first item if it exceeds budget, discarding excess items.
    """
    if max_chars <= 0:
        return roster
    remaining = max_chars
    for i, person in enumerate(roster):
        name = str(person.get("name") or "")
        note = str(person.get("note") or "")
        remaining -= len(name) + len(note)
        if remaining < 0:
            if i:
                return roster[:i]
            if len(name) >= max_chars:
                return [{**person, "name": name[:max_chars - 1] + "…", "note": ""}]
            return [{**person, "note": note[:max_chars - len(name) - 1] + "…"}]
    return roster[:]


def first_pause(incoming: str, settings: Settings) -> float:
    """Estimated reading and typing delay before sending the first message.

    Takes incoming message length as input: more characters produce longer typing pauses.
    Clamps result within configured bounds with jitter to prevent robotic fixed delays.
    """
    if not settings.reply_delay_enabled:
        return 0.0
    low = min(settings.reply_delay_min, settings.reply_delay_max)
    high = max(settings.reply_delay_min, settings.reply_delay_max)
    estimate = settings.reply_delay_per_char * float(len(incoming or ""))
    estimate = min(high, max(low, estimate))
    return max(0.0, estimate * random.uniform(0.85, 1.15))


# Custom and paid reactions carry no unicode emoji of their own. They used to
# come back as "", which the ledger read as "no reaction at all" — so swapping a
# 👍 for a custom emoji looked like un-reacting, and the signal vanished. A
# stable label keeps the row honest; the transcript drops it into the same
# `（群友点了 …）` slot, and `_clean_segment` strips that slot if ever copied.
_CUSTOM_REACTION = "自定义表情"
_PAID_REACTION = "付费表情"


def emoji_of(reactions) -> str:
    """Representative reaction text for a reaction list.

    A real emoji always wins: custom and paid labels are only a fallback for
    lists that hold nothing else.
    """
    fallback = ""
    for item in reactions or ():
        emoji = getattr(item, "emoji", "")
        if emoji:
            return emoji
        if not fallback and isinstance(item, ReactionTypeCustomEmoji):
            fallback = _CUSTOM_REACTION
        elif not fallback and isinstance(item, ReactionTypePaid):
            fallback = _PAID_REACTION
    return fallback
