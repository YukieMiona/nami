"""Telemetry, stats rendering, and community interaction metrics.

Modularized sub-component of app.handlers.
"""

from __future__ import annotations

import logging
import time
from decimal import Decimal
from typing import TYPE_CHECKING

from aiogram import Bot, Router
from aiogram.enums import ChatType
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..access import chat_allowed, is_group_chat, is_private_chat
from ..config import local_zone
from ..cost import KIND_LABEL, day_start, format_money
from ..health import HealthWatch
from ..i18n import t as i18n_t
from ..messages import actor_id
from ..textutil import human_size
from ..tg_errors import TELEGRAM_ERRORS
from .commands import Command, owner_report
from .world import cut_utf16

HEALTH = HealthWatch()

if TYPE_CHECKING:
    from ..handlers import AppContext

log = logging.getLogger("tgbot")
router = Router(name="stats")

_DIVIDER = "──────────────────────"


def _hit_rate(usage: dict) -> str:
    cached = usage.get("cached_tokens", 0)
    # Store.llm.usage_since and usage_by_kind return input_tokens as prompt denominator
    inp = usage.get("input_tokens", usage.get("prompt_tokens", 0))
    total = inp if inp > 0 else cached
    if total <= 0:
        return "0%"
    return f"{cached / total * 100:.1f}%"


def _stats_kind_lines(ctx: AppContext, since: int) -> str:
    """Render LLM usage metrics aggregated by task kind. Returns empty string when no records exist."""
    rows = ctx.store.llm.usage_by_kind_since(since)
    if not rows:
        return ""
    parts = []
    for row in rows:
        kind = str(row.get("kind", ""))
        name = i18n_t(KIND_LABEL[kind]) if kind in KIND_LABEL else kind
        reqs = row.get("requests", row.get("calls", 0))
        calls = row.get("calls", 0)
        calls_label = (
            i18n_t("stats_kind_requests_attempts", reqs=reqs, calls=calls)
            if calls > reqs
            else i18n_t("stats_kind_calls", calls=calls)
        )
        parts.append(
            i18n_t("stats_kind_line").format(
                label=name,
                calls_label=calls_label,
                out=row.get("output_tokens", 0),
                hit=_hit_rate(row),
            )
        )
    return i18n_t("stats_kind_prefix") + i18n_t("stats_list_sep").join(parts)


def _stats_group(ctx: AppContext, chat_id: int, since: int) -> str:
    """Render usage metrics for the current group chat."""
    own = ctx.store.chat_totals(chat_id, since)
    usage = ctx.store.llm.usage_since(since, chat_id=chat_id)
    unk = usage.get("unknown_usage", 0)
    unk_str = i18n_t("stats_unknown_usage", n=unk) if unk > 0 else ""
    reqs = usage.get("requests", usage.get("calls", 0))
    calls = usage.get("calls", 0)
    failed = usage.get("failed", 0)
    if calls > reqs or failed > 0:
        failed_str = i18n_t("stats_failed_attempts", n=failed) if failed > 0 else ""
        calls_label = i18n_t("stats_group_requests", reqs=reqs, calls=calls, failed=failed_str)
    else:
        calls_label = i18n_t("stats_group_calls", calls=calls)
    return i18n_t("stats_group_body").format(
        msgs=own["messages"],
        live=own["memories_live"],
        sent=own["stickers_sent"],
        back=own["stickers_reacted"],
        react=own["reactions"],
        calls_label=calls_label,
        inp=usage.get("input_tokens", 0),
        out=usage.get("output_tokens", 0),
        hit=usage.get("cached_tokens", 0),
        hit_pct=_hit_rate(usage),
        unk_str=unk_str,
    )


def _stats_overall(ctx: AppContext, since: int, day_start: float, *, money: str | None = None) -> str:
    """Render aggregated usage metrics across all group chats."""
    usage = ctx.store.llm.usage_since(since)
    top = ctx.store.reactions.totals(since)
    report = ctx.store.storage_report()
    stats = ctx.store.stickers.stats()
    if money is None:
        money = format_money(ctx.store.llm.spend_since(day_start, overrides=ctx.settings.cost_prices))
    line = " ".join(f"{row['emoji']}×{row['n']}" for row in top[:6]) or i18n_t("stats_none_yet")
    body = i18n_t("stats_overall_body").format(
        msgs=report.get("messages", 0),
        live=report.get("memories_live", 0),
        old=max(0, report.get("memories", 0) - report.get("memories_live", 0)),
        sk=ctx.store.stickers.count(),
        calls=usage.get("calls", 0),
        inp=usage.get("input_tokens", 0),
        out=usage.get("output_tokens", 0),
        hit=usage.get("cached_tokens", 0),
        hit_pct=_hit_rate(usage),
        bad=usage.get("failed", 0),
        unk_str=i18n_t("stats_missing_usage", n=usage.get("unknown_usage", 0))
        if usage.get("unknown_usage", 0) > 0
        else "",
        money=money,
        cap=format_money(ctx.settings.cost_budget_daily)
        if ctx.settings.cost_budget_daily
        else i18n_t("stats_budget_off"),
        mode=i18n_t(f"stats_gate_{ctx.settings.cost_gate}")
        if ctx.settings.cost_gate in ("on", "shadow", "off")
        else ctx.settings.cost_gate,
        top=line,
        size=human_size(report.get("db_bytes", 0)),
        tags=ctx.store.stickers.count(tagged_only=True),
        net=ctx.store.stickers.score_total(),
        stk_sent=stats.get("sent", 0),
        stk_back=stats.get("reacted", 0),
    )
    kinds = _stats_kind_lines(ctx, since)
    fb_status = i18n_t(
        "stats_configured" if bool(getattr(ctx.settings, "llm_fallback_model", "")) else "stats_not_configured"
    )
    if HEALTH.failures > 0:
        err = i18n_t("stats_no_money") if HEALTH.no_money else HEALTH.last_error.strip() or i18n_t("stats_unknown_error")
        health_line = i18n_t("stats_health_failing", n=HEALTH.failures, err=err, fallback=fb_status)
    else:
        health_line = i18n_t("stats_health_ok", fallback=fb_status)
    tail_parts = []
    if kinds:
        tail_parts.append(f"• {kinds}")
    tail_parts.append(f"• {health_line}")
    tail = "\n" + "\n".join(tail_parts)
    return body + tail


# Rows of `/stats all` with a name of their own, and the UTF-16 units of a title in a row. With these values the
# longest report (each task kind, a failing model, large counts) stays below the 4,096 units of one message.
_GROUP_ROWS = 12
_TITLE_CHARS = 40


def _breakdown(ctx: AppContext, since: int, today: int) -> tuple[str, dict[int, dict]]:
    """Keep one snapshot for the totals and the rows. Only allowed groups get a title lookup."""
    with ctx.store.transaction():
        activity = ctx.store.activity_by_chat()
        usage = ctx.store.llm.calls_by_chat(since, today, ctx.settings.cost_prices)
        rows: dict[int, dict] = {}
        for cid in sorted(activity.keys() | usage.keys()):
            # The two non-group keys represent all private chats, and everything else (including background calls).
            key = 1 if is_private_chat(cid) else 0
            if is_group_chat(cid) and chat_allowed(ctx.settings, cid, is_private=False):
                key = cid
            row = rows.setdefault(key, {"msgs": 0, "live": 0, "sent": 0, "back": 0, "calls": 0, "money": 0.0})
            for field, count in activity.get(cid, {}).items():
                row[field] += count
            calls, spent = usage.get(cid, (0, 0.0))
            row["calls"] += calls
            row["money"] += spent
        # The busiest groups keep a row, the rest go under Other.
        groups = sorted(filter(is_group_chat, rows), key=lambda k: (rows[k]["calls"], rows[k]["msgs"]), reverse=True)
        for key in groups[_GROUP_ROWS:]:
            extra = rows.pop(key)
            other = rows.setdefault(0, dict.fromkeys(extra, 0))
            for field, count in extra.items():
                other[field] += count
        # Keep fractions of a cent in this view. The displayed total is the sum of the displayed rows.
        total = Decimal(0)
        for row in rows.values():
            row["money"] = f"{row['money']:.4f}"
            total += Decimal(row["money"])
        return _stats_overall(ctx, since, today, money=format(total, "f")), rows


async def _stats_all(ctx: AppContext, bot: Bot, since: int, today: int) -> str:
    overall, rows = _breakdown(ctx, since, today)
    lines = [overall]
    for key in sorted(rows, key=lambda k: (k >= 0, -k)):
        if is_group_chat(key):
            name = str(key)
            try:
                chat = await bot.get_chat(key)
                name = cut_utf16(getattr(chat, "title", "") or name, _TITLE_CHARS)
            except TELEGRAM_ERRORS as exc:
                log.info("Chat title unavailable chat=%s error=%s", key, type(exc).__name__)
        else:
            name = i18n_t("stats_private_chats" if key else "stats_other")
        lines.append(i18n_t("stats_chat_row", name=name, **rows[key]))
    return "\n".join(lines)


@router.message(Command("stats"))
async def on_stats(message: Message, bot: Bot, ctx: AppContext) -> None:
    now = time.time()
    since = int(now) - 86400
    today = day_start(now, local_zone(ctx.settings))
    words = (message.text or "").split()
    if len(words) > 1 and words[1].lower() in ("all", "全部", "总体"):
        await owner_report(message, ctx, lambda: _stats_all(ctx, bot, since, today), bot=bot)
        return
    close_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=i18n_t("btn_collapse_card"), callback_data=f"pnl:close:{message.chat.id}"
                )
            ]
        ]
    )
    content = _stats_group(ctx, message.chat.id, since)
    if (
        message.chat.type == ChatType.PRIVATE
        and message.chat.id == actor_id(message)
        and message.chat.id in ctx.settings.owner_ids
    ):
        spent = ctx.store.llm.spend_since(today, overrides=ctx.settings.cost_prices, chat_id=message.chat.id)
        content += "\n" + i18n_t("stats_local_cost", money=format_money(spent))
        content += f"\n{_DIVIDER}\n" + _stats_overall(ctx, since, today)
    await message.reply(content, reply_markup=close_kb)
