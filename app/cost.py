"""Translate token usage into monetary costs for accounting without blocking.

Pricing is sourced from the official DeepSeek pricing schedule in CNY per million tokens,
structured as (cached_input, uncached_input, output). Off-peak hours are priced at half rate.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .i18n import t as i18n_t
from .local_time import Zone, start_on, zone_of

# The kind of a model request (`llm_calls.kind`) -> the catalog key of its label. /stats and the
# control app use it; a kind with no entry is shown with its own name.
KIND_LABEL: dict[str, str] = {
    "chat": "stats_kind_chat",
    "reply": "stats_kind_chat",
    "vision": "stats_kind_vision",
    "summary": "stats_kind_summary",
    "memory": "stats_kind_memory",
    "sticker": "stats_kind_sticker",
    "tagger": "stats_kind_sticker",
    "proactive": "stats_kind_proactive",
    "world": "stats_kind_world",
    "profile": "stats_kind_profile",
    "hobby": "stats_kind_hobby",
    "followup": "stats_kind_followup",
    "planner": "stats_kind_planner",
    "diary": "stats_kind_diary",
    "stt": "stats_kind_stt",
    "voice": "stats_kind_voice",
    "remold": "stats_kind_remold",
    "animation": "stats_kind_animation",
}

# The kinds of `llm_calls` that a person waits for: a reply, the sticker pick of a reply, a
# profile remold that a member asked for, the transcript of a voice message, and the caption of a
# voice message of hers. Each other kind
# is background work (memory, summary, planner, hobby, diary, world, phone, vision, and the
# messages that she starts herself). The model client gives these kinds their own primary
# cooldown, and the daily cost gate keeps COST_REPLY_RESERVE of COST_BUDGET_DAILY for them.
REPLY_KINDS: frozenset[str] = frozenset({"chat", "sticker", "remold", "stt", "voice"})
# The highest COST_REPLY_RESERVE: the background jobs always keep a part of the budget.
COST_REPLY_RESERVE_MAX = 0.9


def background_limit(budget: float, reserve: float) -> float:
    """The spend of one day at which the background jobs stop: the budget less the reply reserve."""
    return budget * (1.0 - min(max(reserve, 0.0), COST_REPLY_RESERVE_MAX))


def background_over_budget(store: Any, settings: Any, since: int, *, job: str, logger: Any) -> bool:
    """Whether a background job must stop: with COST_GATE=on, the spend since `since` reached `background_limit`.

    Each background job that checks the budget uses this function. `job` starts the log line of a failed read, and a failed read
    counts as over the budget."""
    budget = float(getattr(settings, "cost_budget_daily", 0) or 0)
    if getattr(settings, "cost_gate", "off") != "on" or budget <= 0:
        return False
    try:
        spent = store.llm.spend_since(since, overrides=getattr(settings, "cost_prices", None))
    except (sqlite3.Error, OSError) as exc:
        logger.warning("%s cost read unavailable error=%s; over budget is assumed", job, type(exc).__name__)
        return True
    return spent >= background_limit(budget, float(getattr(settings, "cost_reply_reserve", 0.0)))


@dataclass(frozen=True)
class DaySpend:
    """The model spend of one day, split by `REPLY_KINDS`."""

    reply: float
    background: float

    @property
    def total(self) -> float:
        return self.reply + self.background

    def for_replies(self, budget: float, reserve: float) -> float:
        """The spend that the reply gate compares with the budget: the background spend counts only up to
        `background_limit`. So a background job that does not stop at its limit cannot use the reserve."""
        return self.reply + min(self.background, background_limit(budget, reserve))


def day_start(ts: float, tz_offset: Zone) -> int:
    """The unix time of the local midnight of the day of `ts`: the start of the day for the budgets and the stats."""
    zone = zone_of(tz_offset)
    return int(start_on(datetime.fromtimestamp(ts, zone).date(), zone))


def day_spend(store: Any, since: int, overrides: dict[str, tuple[float, float, float]] | None = None) -> DaySpend:
    """The spend since `since` (`Store.llm.spend_since`), split into replies and background."""
    total = store.llm.spend_since(since, overrides=overrides)
    reply = store.llm.spend_since(since, overrides=overrides, kinds=REPLY_KINDS)
    return DaySpend(reply=reply, background=max(0.0, total - reply))


# CNY / million tokens
DEFAULT_PRICES: dict[str, tuple[float, float, float]] = {
    "deepseek-flash": (0.02, 1.0, 4.0),
    "deepseek-v4-flash": (0.02, 1.0, 4.0),
    "deepseek-v4-flash-vision-exp": (0.02, 1.0, 4.0),
    "deepseek-chat": (0.02, 1.0, 4.0),
    "deepseek-reasoner": (0.02, 1.0, 4.0),
    "deepseek-v4-pro": (0.15, 4.5, 13.5),
}

PEAK_MULTIPLIER = 2.0

_CN = timezone(timedelta(hours=8))
_PEAK_HOURS = ((9, 12), (14, 18))


def is_peak(moment: datetime | None = None) -> bool:
    """Working hours in Beijing time are peak hours; weekends and holidays are off-peak.

    Statutory holidays are not queried against a local calendar; determined by Monday-Friday.
    """
    now = (moment or datetime.now(_CN)).astimezone(_CN)
    if now.weekday() >= 5:
        return False
    return any(start <= now.hour < end for start, end in _PEAK_HOURS)


def parse_prices(raw: str) -> dict[str, tuple[float, float, float]]:
    """Parse pricing overrides formatted as `model:cached/uncached/output` in CNY per million tokens.

    Multiple items are separated by commas; unparseable items are skipped and fall back to defaults.
    """
    table: dict[str, tuple[float, float, float]] = {}
    for chunk in (raw or "").split(","):
        item = chunk.strip()
        if not item or ":" not in item:
            continue
        name, _, numbers = item.partition(":")
        parts = numbers.split("/")
        if len(parts) != 3:
            continue
        try:
            triple = (float(parts[0]), float(parts[1]), float(parts[2]))
        except ValueError:
            continue
        table[name.strip().lower()] = triple
    return table


def prices_for(
    model: str,
    overrides: dict[str, tuple[float, float, float]] | None = None,
) -> tuple[float, float, float]:
    """Fetch three-tier unit prices for a model; falls back to Flash pricing if unrecognized."""
    key = (model or "").strip().lower()
    if overrides and key in overrides:
        return overrides[key]
    return DEFAULT_PRICES.get(key, DEFAULT_PRICES["deepseek-flash"])


def cost_of(
    *,
    model: str,
    input_tokens: int,
    cached_tokens: int = 0,
    output_tokens: int = 0,
    peak: bool | None = None,
    overrides: dict[str, tuple[float, float, float]] | None = None,
) -> float:
    """Calculate total monetary cost in CNY for a call, separating cached and uncached inputs."""
    hit_price, miss_price, out_price = prices_for(model, overrides)
    if peak is None:
        peak = is_peak()
    factor = PEAK_MULTIPLIER if peak else 1.0
    hit = max(0, min(int(cached_tokens or 0), int(input_tokens or 0)))
    miss = max(0, int(input_tokens or 0) - hit)
    tokens = hit * hit_price + miss * miss_price
    tokens += max(0, int(output_tokens or 0)) * out_price
    return tokens * factor / 1_000_000


def format_money(amount: float) -> str:
    """Format short monetary display string for /stats, retaining additional decimals under one cent."""
    if amount <= 0:
        return "0"
    if amount < 0.01:
        return f"{amount:.4f}"
    return f"{amount:.2f}"


# ---- Cost budget alerts --------------------------------------------------------
# Evaluate budget exhaustion and build private owner alerts and chat warnings.

# The default minimum time in seconds between two alerts in the same chat (COST_ALERT_WINDOW_SECONDS).
COST_ALERT_WINDOW_SECONDS = 3600.0


def cost_alert_plan(
    mode: str,
    *,
    last_at: float,
    now: float,
    window: float = COST_ALERT_WINDOW_SECONDS,
    enabled: bool = True,
) -> tuple[bool, bool]:
    """计算超预算提醒目标 (私聊 owner, 群内说明)；支持窗口限频与门禁模式分流。"""
    if not enabled:
        return (False, False)
    if window > 0 and now - last_at < window:
        return (False, False)
    return (True, (mode or "").strip().lower() == "on")


def cost_alert_owner_text(spent: float, budget: float, blocked: bool, *, locale: str | None = None) -> str:
    """The private warning for an owner. `blocked`: COST_GATE=on stopped the reply."""
    return i18n_t("cost_alert_owner_blocked" if blocked else "cost_alert_owner", locale=locale, spent=spent, budget=budget)
