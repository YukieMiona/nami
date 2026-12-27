"""System diagnostics, health probes, Prometheus metrics, and maintenance handlers.

Modularized sub-component of app.handlers decoupling operational and observability commands.
"""
from __future__ import annotations

import contextlib
import html
import logging
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING

try:
    from datetime import UTC
except ImportError:
    UTC = timezone.utc  # noqa: UP017 - Python 3.10 compatibility

from aiogram.types import Message

from ..canned import pick as canned_pick
from ..config import local_zone
from ..health import render_prometheus_metrics
from ..i18n import t as i18n_t
from ..messages import actor_id
from ..planner import sleep_state
from .stats import HEALTH

if TYPE_CHECKING:
    from ..handlers import AppContext

log = logging.getLogger("tgbot")

_START_TIME: float = time.time()


async def on_ping(message: Message, ctx: AppContext) -> None:
    """Report bot alive status, respecting circadian sleep state.

    Switches to sleepy phrases if current time falls in a quiet slot or night hours.
    """
    now_dt = datetime.now(UTC)
    try:
        asleep = sleep_state(
            ctx.store,
            now=now_dt,
            tz=local_zone(ctx.settings),
            hour=ctx.settings.planner_hour,
            schedule=ctx.settings.planner_schedule,
        )
    except Exception as exc:
        log.info("/ping schedule read unavailable error=%s; awake is used", type(exc).__name__)
        asleep = False
    await message.reply(canned_pick("ping_sleepy" if asleep else "ping_awake"))


async def on_id(message: Message) -> None:
    """Report current chat ID and actor user ID."""
    await message.reply(f"chat_id={message.chat.id}\nuser_id={actor_id(message)}")


async def on_metrics(message: Message, ctx: AppContext) -> None:
    """Render Prometheus formatted monitoring metrics card (owner only)."""
    is_owner = actor_id(message) in ctx.settings.owner_ids
    if not is_owner:
        await message.reply(canned_pick("not_owner"))
        return

    metrics_text = render_prometheus_metrics(
        ctx.store,
        HEALTH,
        llm=getattr(ctx, "llm", None),
        start_time=_START_TIME,
    )
    safe_text = html.escape(metrics_text.strip())
    await message.reply(i18n_t("metrics_sampling_card", safe_text=safe_text), parse_mode="HTML")


async def on_probe(message: Message, ctx: AppContext) -> None:
    """Proactively probe LLM primary and fallback provider endpoint latency (owner only)."""
    if actor_id(message) not in ctx.settings.owner_ids:
        await message.reply(canned_pick("not_owner"))
        return

    llm = ctx.llm
    if llm is None or not hasattr(llm, "ping_provider"):
        await message.reply(i18n_t("probe_not_supported"))
        return

    status = llm.provider_status() if hasattr(llm, "provider_status") else {}
    wait_msg = await message.reply(i18n_t("probe_waiting"))

    success, rtt_ms, err = await llm.ping_provider()
    fb_configured = status.get("fallback_configured", False)
    fb_model_none = i18n_t("probe_fallback_model_none")
    fb_success, fb_rtt_ms, fb_err = (False, 0.0, fb_model_none)
    if fb_configured:
        fb_success, fb_rtt_ms, fb_err = await llm.ping_provider(use_fallback=True)

    status_icon = "🟢" if success else "🔴"
    prim_label = i18n_t("probe_primary_label")
    model_unknown = i18n_t("probe_model_unknown")
    primary_desc = f"{status_icon} {prim_label} ({html.escape(str(status.get('probe_model') or status.get('model', model_unknown)))}): "
    if success:
        primary_desc += i18n_t("probe_status_healthy", rtt_ms=rtt_ms)
    else:
        primary_desc += i18n_t("probe_status_error", err=html.escape(err or ""))

    fb_icon = "🟢" if fb_success else ("⚪" if not fb_configured else "🔴")
    fb_label = i18n_t("probe_fallback_label")
    fallback_desc = f"{fb_icon} {fb_label} ({html.escape(str(status.get('probe_fallback_model') or status.get('fallback_model') or fb_model_none))}): "
    if fb_configured:
        if fb_success:
            fallback_desc += i18n_t("probe_status_healthy", rtt_ms=fb_rtt_ms)
        else:
            fallback_desc += i18n_t("probe_status_error", err=html.escape(fb_err or ""))
    else:
        fallback_desc += i18n_t("probe_fallback_not_configured")

    active_model = status.get("active_model", status.get("model", model_unknown))
    in_cd = status.get("primary_in_cooldown", False)
    cd_left = status.get("cooldown_remaining_seconds", 0.0)
    cd_desc = (
        i18n_t("probe_cooldown_active", cd_left=cd_left)
        if in_cd
        else i18n_t("probe_cooldown_normal")
    )

    lines = [
        i18n_t("probe_report_title"),
        i18n_t("probe_active_route", model=html.escape(str(active_model))),
        "• " + cd_desc,
        "",
        primary_desc,
        fallback_desc,
    ]
    with contextlib.suppress(Exception):
        await wait_msg.delete()
    await message.reply("\n".join(lines), parse_mode="HTML")


async def on_optimize(message: Message, ctx: AppContext) -> None:
    """Run SQLite database adaptive vacuum and WAL truncation optimization (owner only)."""
    if actor_id(message) not in ctx.settings.owner_ids:
        await message.reply(canned_pick("not_owner"))
        return

    ctx.store.optimize()
    frag = ctx.store.fragmentation_report()
    msg_txt = i18n_t(
        "optimize_done_info",
        freelist=frag.get("freelist_pages", 0),
        total=frag.get("total_pages", 0),
        free_kb=frag.get("free_bytes", 0) / 1024,
    )
    await message.reply(msg_txt, parse_mode="HTML")
