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

from aiogram.enums import ChatType
from aiogram.types import Message

from ..canned import pick as canned_pick
from ..config import local_zone
from ..health import render_prometheus_metrics
from ..i18n import t as i18n_t
from ..messages import actor_id
from ..planner import sleep_state
from .commands import owner_report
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
    await owner_report(message, ctx, lambda: _metrics(ctx), parse_mode="HTML")


async def _metrics(ctx: AppContext) -> str:
    metrics_text = render_prometheus_metrics(
        ctx.store,
        HEALTH,
        llm=getattr(ctx, "llm", None),
        start_time=_START_TIME,
    )
    safe_text = html.escape(metrics_text.strip())
    return i18n_t("metrics_sampling_card", safe_text=safe_text)


async def on_probe(message: Message, ctx: AppContext) -> None:
    await owner_report(message, ctx, lambda: _probe(message, ctx), parse_mode="HTML")


async def _probe(message: Message, ctx: AppContext) -> str:
    llm = ctx.llm
    if llm is None or not hasattr(llm, "ping_provider"):
        return i18n_t("probe_not_supported")

    status = llm.provider_status() if hasattr(llm, "provider_status") else {}
    wait_msg = await message.reply(i18n_t("probe_waiting")) if message.chat.type == ChatType.PRIVATE else None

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
    if wait_msg is not None:
        with contextlib.suppress(Exception):
            await wait_msg.delete()
    return "\n".join(lines)


async def on_optimize(message: Message, ctx: AppContext) -> None:
    await owner_report(message, ctx, lambda: _optimize(ctx), parse_mode="HTML")


async def _optimize(ctx: AppContext) -> str:
    ctx.store.optimize()
    frag = ctx.store.fragmentation_report()
    return i18n_t(
        "optimize_done_info",
        freelist=frag.get("freelist_pages", 0),
        total=frag.get("total_pages", 0),
        free_kb=frag.get("free_bytes", 0) / 1024,
    )
