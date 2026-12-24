"""Model availability monitoring and alerts: rate limits, pure predicates, and notifications.

In unattended operation, consecutive model failures will degrade into canned replies without
the owner knowing that authentication, quota, or network connectivity has failed.
This module maintains in-memory rate-limiting state, alerting owners when consecutive failures
cross the threshold and notifying them once normal service recovers.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .i18n import t as i18n_t
from .llm import error_text
from .llm_types import NoMoney

# Consecutive failures before an alert.
HEALTH_ALERT_AFTER = 3
# Alert cooldown window (seconds).
HEALTH_ALERT_WINDOW_SECONDS = 1800.0
# Maximum characters kept from an error summary.
HEALTH_ERROR_KEEP = 200


@dataclass
class HealthWatch:
    """In-memory health monitoring state; not persisted. Resets naturally on restart."""

    failures: int = 0
    last_ok_at: float = 0.0
    last_error: str = ""
    # The model whose account had no money at the last failure, else "".
    no_money: str = ""
    last_alert_at: float = 0.0
    alerted: bool = False

    def note_failure(self, exc: object, now: float | None = None) -> None:
        """Record one failure, increment consecutive failure counter, and update recent error.

        /stats shows the error to each member of a chat. The text of an exception can quote the answer of the provider,
        and that can echo the prompt of another chat. So only a text that `error_text` knows is kept."""
        self.failures += 1
        self.last_error = (error_text(exc) if isinstance(exc, BaseException) else str(exc))[:HEALTH_ERROR_KEEP]
        self.no_money = _model_with_no_money(exc)

    def note_success(self, now: float | None = None) -> bool:
        """Record one success. Returns True if just recovered from alert state, and resets counter."""
        self.last_ok_at = time.time() if now is None else float(now)
        was = self.alerted
        self._last_recovered_failures = self.failures
        self.failures = 0
        self.alerted = False
        return was


def _model_with_no_money(exc: object) -> str:
    """The model whose account has no money, or "". The error of the last model that was asked is `exc`; the error of
    a model before it is its context: when the fallback fails too, a top-up of the primary still helps. An error can
    have a cause (a refused connection) and a context, so each one is read."""
    left, seen = [exc], set()
    while left:
        error = left.pop(0)
        if isinstance(error, NoMoney):
            return error.model
        if isinstance(error, BaseException) and id(error) not in seen:
            seen.add(id(error))
            left += [error.__cause__, error.__context__]
    return ""


def health_alert_plan(
    failures: int,
    last_alert_at: float,
    now: float,
    *,
    threshold: int = HEALTH_ALERT_AFTER,
    window: float = HEALTH_ALERT_WINDOW_SECONDS,
) -> bool:
    """Determine whether an alert should be triggered.

    Pure predicate: returns True if consecutive failures reached threshold and elapsed time
    since last alert exceeds window seconds (window <= 0 indicates unthrottled).
    """
    return failures >= threshold and (window <= 0 or now - last_alert_at >= window)


def health_alert_text(
    failures: int, error: str, *, fallback_configured: bool, no_money: str = "", locale: str | None = None,
) -> str:
    """Generate model failure alert text for the owner. `no_money`: the model whose account has no money."""
    if no_money:
        return i18n_t("health_no_money", locale=locale, model=no_money)
    fb_text = i18n_t("stats_configured" if fallback_configured else "health_fallback_missing", locale=locale)
    err = error.strip() or i18n_t("stats_unknown_error", locale=locale)
    return i18n_t("health_alert", locale=locale, failures=failures, err=err, fallback=fb_text)


def health_recovered_text(failures: int, minutes: float, locale: str | None = None) -> str:
    """Generate model recovery notification text for the owner."""
    return i18n_t("health_recovered", locale=locale, failures=failures, minutes=f"{minutes:.1f}")


def render_prometheus_metrics(
    store: object,
    health: HealthWatch,
    *,
    llm: object | None = None,
    start_time: float = 0.0,
    now: float | None = None,
) -> str:
    """Generate standard Prometheus text metric format (text/plain; version=0.0.4)."""
    current = time.time() if now is None else float(now)
    uptime = max(0.0, current - start_time) if start_time > 0 else 0.0
    report = store.storage_report()
    stickers_count = store.stickers.count()

    lines = [
        "# HELP tgbot_uptime_seconds Process uptime in seconds",
        "# TYPE tgbot_uptime_seconds gauge",
        f"tgbot_uptime_seconds {uptime:.1f}",
        "",
        "# HELP tgbot_health_status Model health status (1=healthy, 0=failing)",
        "# TYPE tgbot_health_status gauge",
        f"tgbot_health_status {0 if health.failures >= HEALTH_ALERT_AFTER else 1}",
        "",
        "# HELP tgbot_model_consecutive_failures Consecutive model call failures",
        "# TYPE tgbot_model_consecutive_failures gauge",
        f"tgbot_model_consecutive_failures {health.failures}",
        "",
        "# HELP tgbot_messages_total Total messages stored in database",
        "# TYPE tgbot_messages_total gauge",
        f"tgbot_messages_total {report.get('messages', 0)}",
        "",
        "# HELP tgbot_memories_total Total memories in database",
        "# TYPE tgbot_memories_total gauge",
        f'tgbot_memories_total{{status="live"}} {report.get("memories_live", 0)}',
        f'tgbot_memories_total{{status="sealed"}} {max(0, report.get("memories", 0) - report.get("memories_live", 0))}',
        "",
        "# HELP tgbot_stickers_total Total stickers in catalog",
        "# TYPE tgbot_stickers_total gauge",
        f"tgbot_stickers_total {stickers_count}",
    ]

    if llm is not None and hasattr(llm, "provider_status"):
        p_status = llm.provider_status()
        lines.extend([
            "",
            "# HELP tgbot_primary_in_cooldown Whether primary LLM provider is in cooldown (1=yes, 0=no)",
            "# TYPE tgbot_primary_in_cooldown gauge",
            f"tgbot_primary_in_cooldown {1 if p_status.get('primary_in_cooldown') else 0}",
            "",
            "# HELP tgbot_fallback_configured Whether fallback provider is configured (1=yes, 0=no)",
            "# TYPE tgbot_fallback_configured gauge",
            f"tgbot_fallback_configured {1 if p_status.get('fallback_configured') else 0}",
        ])

    since_24h = int(current - 86400)
    usage = store.llm.usage_since(since_24h)
    lines.extend([
        "",
        "# HELP tgbot_llm_calls_total_24h Model calls in the last 24 hours",
        "# TYPE tgbot_llm_calls_total_24h gauge",
        f"tgbot_llm_calls_total_24h {usage.get('calls', 0)}",
        "",
        "# HELP tgbot_llm_tokens_total_24h Token throughput in the last 24 hours",
        "# TYPE tgbot_llm_tokens_total_24h gauge",
        f'tgbot_llm_tokens_total_24h{{type="input"}} {usage.get("input_tokens", 0)}',
        f'tgbot_llm_tokens_total_24h{{type="cached"}} {usage.get("cached_tokens", 0)}',
        f'tgbot_llm_tokens_total_24h{{type="output"}} {usage.get("output_tokens", 0)}',
        "",
        "# HELP tgbot_llm_unknown_usage_total_24h Model calls with omitted or unknown stream usage in 24 hours",
        "# TYPE tgbot_llm_unknown_usage_total_24h gauge",
        f"tgbot_llm_unknown_usage_total_24h {usage.get('unknown_usage', 0)}",
    ])

    return "\n".join(lines) + "\n"
