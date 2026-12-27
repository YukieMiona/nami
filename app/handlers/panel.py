"""Interactive administrative control panel, dynamic settings, and inline callbacks.

Modularized component of the handlers package.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

try:
    from datetime import UTC
except ImportError:
    UTC = timezone.utc  # noqa: UP017 - Python 3.10 compatibility
from typing import TYPE_CHECKING, Any

from aiogram import Bot, F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .. import chat_settings, settings_table
from ..access import is_private_chat
from ..canned import pick as canned_pick
from ..config import (
    LLM_MAX_TOKENS_MAX,
    LLM_MAX_TOKENS_MIN,
    MEMORY_RECENT_FILL_MAX,
    local_zone,
)
from ..cost import day_start, format_money
from ..db import Store
from ..events import log_event
from ..i18n import (
    LOCALE_LABELS,
    SUPPORTED_LOCALES,
    get_context_locale,
    set_context_locale,
)
from ..i18n import t as i18n_t
from ..messages import actor_id
from ..planner import render_status
from ..proactive import daily_outcome_counters
from . import panel_table
from .cards import card_html, card_names
from .commands import Command
from .topic import reset_topic

if TYPE_CHECKING:
    from ..handlers import AppContext

log = logging.getLogger("tgbot")
router = Router(name="panel")

_DIVIDER = "──────────────────────"

class _DynamicToneDisplay(dict):
    """Dynamically route tone descriptions through i18n localization catalog."""

    def get(self, key: Any, default: Any = None) -> Any:
        desc_key = f"tone_desc_{key}"
        val = i18n_t(desc_key)
        if val and val != desc_key:
            return val
        return super().get(key, default if default is not None else f"{key} ({key})")

    def __getitem__(self, key: Any) -> Any:
        return self.get(key)


_VIBE_KEY_MAP: dict[str, str] = {
    "兴致高昂": "panel_vibe_high",
    "精神活跃": "panel_vibe_lively",
    "平静日常": "panel_vibe_calm",
    "慵懒安静": "panel_vibe_quiet",
}

_TONE_DISPLAY: dict[str, str] = _DynamicToneDisplay(
    {
        "normal": "日常傲娇 (normal)",
        "savage": "犀利毒舌 (savage)",
        "mild": "温柔体贴 (mild)",
    }
)


def _hit_rate(usage: dict) -> str:
    cached = usage.get("cached_tokens", 0)
    # Store.llm.usage_since and usage_by_kind return input_tokens as prompt denominator
    inp = usage.get("input_tokens", usage.get("prompt_tokens", 0))
    total = inp if inp > 0 else cached
    if total <= 0:
        return "0%"
    return f"{cached / total * 100:.1f}%"


def _apply_panel_config(ctx: AppContext, key: str, val_str: str) -> tuple[str, str]:
    """A button of the config page: the change goes through the settings table, the one store of
    a setting. The control app removes this page."""
    try:
        if key == "tokens":
            val = max(LLM_MAX_TOKENS_MIN, min(LLM_MAX_TOKENS_MAX, int(val_str)))
            if _config_stored(settings_table.change(ctx, "LLM_MAX_TOKENS", val)):
                return i18n_t("cfg_toast_tokens", val=val), i18n_t("cfg_probe_tokens", val=val)
        elif key == "interject":
            val = max(0.0, min(1.0, float(val_str)))
            if _config_stored(settings_table.change_join_chance(ctx, val)):
                return i18n_t("cfg_toast_interject", val=int(val * 100)), i18n_t(
                    "cfg_probe_interject", val=int(val * 100)
                )
        elif key == "fill":
            val = max(0, min(MEMORY_RECENT_FILL_MAX, int(val_str)))
            if _config_stored(settings_table.change(ctx, "MEMORY_RECENT_FILL", val)):
                return i18n_t("cfg_toast_fill", val=val), i18n_t("cfg_probe_fill", val=val)
        elif key == "budget":
            val = max(0.0, float(val_str))
            if _config_stored(settings_table.change(ctx, "COST_BUDGET_DAILY", val)):
                tag = (
                    i18n_t("panel_cfg_budget_val", budget=val)
                    if val > 0
                    else i18n_t("panel_cfg_budget_disabled")
                )
                return i18n_t("cfg_toast_budget", tag=tag), i18n_t("cfg_probe_budget", tag=tag)
        else:
            return i18n_t("cfg_toast_unknown"), i18n_t("cfg_probe_unknown")
    except (ValueError, TypeError) as exc:
        log.warning("Panel setting value not parsed error=%s", type(exc).__name__)
    return i18n_t("cfg_toast_err"), i18n_t("cfg_probe_err")


def _config_stored(done: settings_table.Change) -> bool:
    """True when the settings table took the value of a button of the config page."""
    if not done.ok:
        log.warning("Config page value not stored key=%s problem=%s", done.key, done.problem)
    return done.ok


def _reset_panel_config(ctx: AppContext) -> tuple[str, str]:
    """The reset button of the config page: the 4 values of the page get the values of the
    environment again (the settings table removes their overrides)."""
    for name in ("LLM_MAX_TOKENS", "MEMORY_RECENT_FILL", "COST_BUDGET_DAILY"):
        _config_stored(settings_table.reset(ctx, name))
    _config_stored(settings_table.reset_join_chance(ctx))
    return i18n_t("cfg_reset_toast"), i18n_t("cfg_reset_probe")


def model_lines(status: dict[str, Any], base_key: str, base_model: str, loc: str | None = None) -> list[str]:
    """The model line of a status text. With a reply model on: its line, and the line of the
    other model (the active one; the backup in the cooldown of the primary)."""
    base_model = html.escape(str(base_model))
    reply_model = status.get("reply_model") if isinstance(status, dict) else ""
    if not reply_model or not isinstance(reply_model, str):
        return [i18n_t(base_key, model=base_model, locale=loc)]
    return [
        i18n_t("model_line_direct", model=html.escape(reply_model), locale=loc),
        i18n_t("model_line_other", model=base_model, locale=loc),
    ]


def saved_chat_locale(store: Store, chat_id: int) -> str | None:
    """The language chosen for this chat in the panel, or None if never set."""
    try:
        return chat_settings.locale_of(store, chat_id)
    except Exception:
        return None


class ChatLocaleMiddleware:
    """Run every handler in the language chosen for its chat.

    Without this only handlers that remembered to call set_context_locale
    answered in the panel language; the rest (/forgetme, /rememberme, ...)
    fell back to BOT_LOCALE. The client's own language is deliberately not
    used here: in a group it would switch Nami's language per sender.
    """

    def __init__(self, store: Store) -> None:
        self._store = store

    async def __call__(self, handler, event, data):
        chat = getattr(event, "chat", None) or getattr(getattr(event, "message", None), "chat", None)
        locale = saved_chat_locale(self._store, int(getattr(chat, "id", 0) or 0)) if chat else None
        if not locale:
            return await handler(event, data)
        previous = get_context_locale()
        set_context_locale(locale)
        try:
            return await handler(event, data)
        finally:
            set_context_locale(previous)


_FELT_EMOJI = {"warm": "💗", "tease": "😜", "rude": "😠", "hurt": "💔"}


def _build_feelings_page(
    ctx: AppContext, chat_id: int, title_str: str, loc: str
) -> tuple[str, InlineKeyboardMarkup]:
    """Owner view of how members have made her feel, with a per-member undo."""
    # The same read as the page of the app: chat_settings.feelings (with its /forgetme filter).
    felt = chat_settings.feelings(ctx.store, chat_id, muted=card_names(ctx))
    lines = [i18n_t("panel_title_feelings", title=title_str, locale=loc), ""]
    if felt["events"]:
        lines.append(i18n_t("panel_feelings_recent", locale=loc))
        for e in felt["events"]:
            lines.append(i18n_t(
                "panel_feelings_event",
                locale=loc,
                emoji=_FELT_EMOJI.get(e["felt"], "•"),
                name=html.escape(e["name"]),
                delta=e["delta"],
                affinity=e["affinity"],
                ago=_format_ago(e["minutes"], loc),
            ))
    else:
        lines.append(i18n_t("panel_feelings_none", locale=loc))
    cool = felt["cool"]
    lines.append("")
    if cool:
        lines.append(i18n_t("panel_feelings_cool", locale=loc))
        for m in cool:
            lines.append(f"• {html.escape(m['name'])}: {m['affinity']}")
    else:
        lines.append(i18n_t("panel_feelings_no_cool", locale=loc))
    rows = [
        [InlineKeyboardButton(
            text=i18n_t("btn_feelings_reset", name=html.escape(m["name"]), locale=loc),
            callback_data=f"pnl:felt_reset:{chat_id}:{m['user_id']}",
        )]
        for m in cool
    ]
    rows.append([
        InlineKeyboardButton(
            text=i18n_t("btn_tab_status", locale=loc), callback_data=f"pnl:page:{chat_id}:status"
        ),
        InlineKeyboardButton(text=i18n_t("btn_close", locale=loc), callback_data=f"pnl:close:{chat_id}"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def _format_ago(minutes: int, loc: str) -> str:
    return chat_settings.ago(minutes, loc)


def _build_status_page(
    *,
    ctx: AppContext,
    chat_id: int,
    probe_info: str,
    show_roster: bool,
    counts: bool,
    current_pacing: float,
    loc: str,
    tone_desc: str,
    title_str: str,
) -> tuple[str, InlineKeyboardMarkup]:
    """The page `status` of `build_panel_content`."""
    store = ctx.store
    settings = ctx.settings
    self_title = ""
    vibe_badge = i18n_t("panel_vibe_default", locale=loc)
    if hasattr(ctx, "state") and callable(ctx.state):
        with contextlib.suppress(Exception):
            st = ctx.state(chat_id)
            self_title = getattr(st, "self_title", "") or ""
            if hasattr(st, "arousal_tracker"):
                vibe_raw, _ = st.arousal_tracker.describe_vibe(time.time())
                vibe_badge = vibe_raw
                for zh_k, cat_key in _VIBE_KEY_MAP.items():
                    if zh_k in vibe_raw:
                        localized_name = i18n_t(cat_key, locale=loc)
                        paren_idx = vibe_raw.find("(")
                        if paren_idx != -1:
                            vibe_badge = f"{localized_name} {vibe_raw[paren_idx:]}"
                        else:
                            vibe_badge = localized_name
                        break
    title_tag = (
        i18n_t("panel_group_title", title=card_html(ctx, self_title), locale=loc)
        if self_title
        else i18n_t("panel_no_group_title", locale=loc)
    )
    raw_status = render_status(
        ctx.store,
        now=datetime.now(UTC),
        tz=local_zone(settings),
        bot_name=ctx.bot_name or i18n_t("bot_name_fallback"),
        hour=settings.planner_hour,
        schedule_enabled=settings.planner_schedule,
        mood_enabled=settings.planner_mood,
        visual=True,
        muted=card_names(ctx),
        locale=loc,
    )
    text_lines = [
        i18n_t("panel_title_status", title=title_str, locale=loc),
        _DIVIDER,
        raw_status.strip(),
        i18n_t("panel_vibe_arousal", vibe=vibe_badge, locale=loc),
        _DIVIDER,
        i18n_t(
            "panel_status_line",
            tone=tone_desc,
            pacing=f"{current_pacing * 100:.0f}",
            title_tag=title_tag,
            locale=loc,
        ),
    ]
    proactive_state = chat_settings.panel_state(settings, store, chat_id)
    text_lines.append(i18n_t(f"panel_proactive_{proactive_state}"))
    if counts:
        today = daily_outcome_counters(store, chat_id, time.time(), local_zone(settings))
        open_thoughts = len(store.thoughts.open(chat_id))
        text_lines.append(
            i18n_t(
                "panel_proactive_metrics",
                sent=today["sent"],
                passed=today["passed"],
                dropped=today["dropped"],
                failed=today["failed"],
                thoughts=open_thoughts,
                locale=loc,
            )
        )
    if probe_info:
        text_lines.append(i18n_t("panel_op_feedback", info=probe_info))

    if show_roster:
        roster = store.profiles.ranked(chat_id, 5)
        text_lines.extend(
            [
                _DIVIDER,
                # Her impressions of the members stay out of a group, as the memories do.
                i18n_t("panel_roster_title" if counts else "panel_roster_title_group"),
            ]
        )
        if not roster:
            text_lines.append(i18n_t("panel_roster_empty"))
        else:
            for person in roster:
                name = card_html(ctx, person.get("name") or i18n_t("quote_someone"))
                cnt = int(person.get("msg_count") or 0)
                if not counts:
                    text_lines.append(i18n_t("panel_roster_item_group", name=name, count=cnt))
                    continue
                p_note = (person.get("note") or "").strip()
                desc = card_html(ctx, p_note) if p_note else i18n_t("panel_roster_no_note")
                text_lines.append(i18n_t("panel_roster_item", name=name, count=cnt, desc=desc))

    text = "\n".join(text_lines)

    roster_btn_text = (
        i18n_t("btn_roster_collapse") if show_roster else i18n_t("btn_roster_expand")
    )
    roster_next_val = "0" if show_roster else "1"
    row1 = [
        InlineKeyboardButton(
            text=i18n_t("btn_refresh_status"), callback_data=f"pnl:refresh:{chat_id}"
        ),
    ]
    if counts:
        row1.append(InlineKeyboardButton(text=i18n_t("btn_probe_latency"), callback_data=f"pnl:probe:{chat_id}"))
    row2 = [
        InlineKeyboardButton(
            text=roster_btn_text, callback_data=f"pnl:roster:{chat_id}:{roster_next_val}"
        ),
    ]
    row2.append(
        InlineKeyboardButton(
            text=i18n_t("btn_feelings", locale=loc), callback_data=f"pnl:page:{chat_id}:feelings"
        )
    )
    if proactive_state in ("on", "paused"):
        resume = proactive_state == "paused"
        row2.append(
            InlineKeyboardButton(
                text=i18n_t("btn_proactive_resume" if resume else "btn_proactive_pause"),
                callback_data=f"pnl:proactive:{chat_id}:{'1' if resume else '0'}",
            )
        )
    row3 = [
        InlineKeyboardButton(
            text=i18n_t("btn_back_to_hub", locale=loc), callback_data=f"hub:home:{chat_id}"
        ),
        InlineKeyboardButton(
            text=i18n_t("btn_tab_persona_prev", locale=loc), callback_data=f"pnl:page:{chat_id}:settings"
        ),
        InlineKeyboardButton(
            text=i18n_t("btn_tab_status_active", locale=loc), callback_data=f"pnl:page:{chat_id}:status"
        ),
        *_ops_tab(chat_id, loc),
        InlineKeyboardButton(text=i18n_t("btn_close", locale=loc), callback_data=f"pnl:close:{chat_id}"),
    ]
    rows = (row1, row2, _weekly_row(chat_id, loc), row3)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[row for row in rows if row])
    return text, keyboard


def _ops_tab(chat_id: int, loc: str) -> list[InlineKeyboardButton]:
    """The button of the page `ops`. Not in a group: each member can read a panel that is open there."""
    if not is_private_chat(chat_id):
        return []
    return [InlineKeyboardButton(text=i18n_t("btn_tab_ops_next", locale=loc), callback_data=f"pnl:page:{chat_id}:ops")]


def _weekly_row(chat_id: int, loc: str) -> list[InlineKeyboardButton]:
    """The weekly report on the page `status` of a group: counts and names only. In a private chat it is on the page `ops`."""
    if is_private_chat(chat_id):
        return []
    return [InlineKeyboardButton(text=i18n_t("btn_weekly_report", locale=loc), callback_data=f"pnl:weekly:{chat_id}")]


def _build_ops_page(
    *,
    ctx: AppContext,
    chat_id: int,
    probe_info: str,
    show_stats: bool,
    show_memories: bool,
    current_pacing: float,
    status: dict,
    active_model: str,
    loc: str,
    tone_desc: str,
    title_str: str,
) -> tuple[str, InlineKeyboardMarkup]:
    """The page `ops` of `build_panel_content`."""
    store = ctx.store
    settings = ctx.settings
    can_read = getattr(ctx, "can_read_all_group_messages", True)
    bot_user = getattr(ctx, "bot_username", "bot") or "bot"
    privacy_text = (
        i18n_t("panel_privacy_ok")
        if can_read
        else i18n_t("panel_privacy_restricted", bot=bot_user)
    )
    text_lines = [
        i18n_t("panel_title_ops", title=title_str),
        _DIVIDER,
        privacy_text,
        *model_lines(status, "panel_ops_base_model", active_model, loc),
        i18n_t("panel_ops_active_tone", tone=tone_desc, pacing=f"{current_pacing * 100:.0f}"),
    ]
    if probe_info:
        text_lines.append(i18n_t("panel_probe_result", info=probe_info))

    if show_stats:
        since = int(time.time()) - 86400
        today = day_start(time.time(), local_zone(settings))
        own = store.chat_totals(chat_id, since)
        usage = store.llm.usage_since(since, chat_id=chat_id)
        spent = store.llm.spend_since(
            today, overrides=settings.cost_prices, chat_id=chat_id
        )
        asset = store.database_asset_summary(chat_id)
        text_lines.extend(
            [
                _DIVIDER,
                i18n_t("panel_ops_24h_overview"),
                i18n_t(
                    "panel_ops_stat_msgs",
                    msgs=own.get("messages", 0),
                    mems=own.get("memories_live", 0),
                ),
                i18n_t(
                    "panel_ops_stat_stickers",
                    sent=own.get("stickers_sent", 0),
                    reacted=own.get("stickers_reacted", 0),
                ),
                i18n_t(
                    "panel_ops_stat_calls", calls=usage.get("calls", 0), rate=_hit_rate(usage)
                ),
                i18n_t("panel_ops_stat_spent", spent=format_money(spent)),
            ]
        )
        if asset:
            text_lines.extend(
                [
                    _DIVIDER,
                    i18n_t("panel_ops_db_asset_title"),
                    i18n_t(
                        "panel_ops_db_size_mode",
                        size=f"{asset.get('db_size_kb', 0):,}",
                        mode=asset.get("journal_mode", "WAL"),
                    ),
                    i18n_t(
                        "panel_ops_db_global_accum",
                        msgs=f"{asset.get('total_messages', 0):,}",
                        mems=f"{asset.get('total_memories', 0):,}",
                    ),
                    i18n_t(
                        "panel_ops_db_group_custom",
                        slangs=asset.get("chat_slangs_count", 0),
                        taboos=asset.get("chat_taboos_count", 0),
                        avoid=asset.get("chat_avoid_memories", 0),
                    ),
                ]
            )

    if show_memories:
        mems = store.memories.list_admin(chat_id, limit=5)
        text_lines.extend(
            [
                _DIVIDER,
                i18n_t("panel_ops_mems_top5"),
            ]
        )
        if not mems:
            text_lines.append(i18n_t("panel_ops_mems_empty"))
        else:
            for m in mems:
                mid = m.get("id", 0)
                content = html.escape(str(m.get("content") or ""))
                text_lines.append(f"• <b>#{mid}</b> {content}")

    text = "\n".join(text_lines)

    stats_btn_text = i18n_t("btn_stats_collapse") if show_stats else i18n_t("btn_stats_expand")
    stats_next_val = "0" if show_stats else "1"
    mems_btn_text = i18n_t("btn_mems_collapse") if show_memories else i18n_t("btn_mems_expand")
    mems_next_val = "0" if show_memories else "1"
    row1 = [
        InlineKeyboardButton(
            text=i18n_t("btn_probe_endpoint"), callback_data=f"pnl:probe:{chat_id}"
        ),
        InlineKeyboardButton(
            text=i18n_t("btn_db_wal_optimize"), callback_data=f"pnl:optimize:{chat_id}"
        ),
    ]
    row2 = [
        InlineKeyboardButton(
            text=stats_btn_text, callback_data=f"pnl:stats:{chat_id}:{stats_next_val}"
        ),
        InlineKeyboardButton(
            text=mems_btn_text, callback_data=f"pnl:mems:{chat_id}:{mems_next_val}"
        ),
    ]
    row3 = [
        InlineKeyboardButton(
            text=i18n_t("btn_weekly_report"), callback_data=f"pnl:weekly:{chat_id}"
        ),
        InlineKeyboardButton(
            text=i18n_t("btn_refresh_panel"), callback_data=f"pnl:refresh:{chat_id}"
        ),
    ]
    row3b = [
        InlineKeyboardButton(
            text=i18n_t("btn_sys_config"), callback_data=f"pnl:page:{chat_id}:config"
        ),
    ]
    row4 = [
        InlineKeyboardButton(
            text=i18n_t("btn_back_to_hub"), callback_data=f"hub:home:{chat_id}"
        ),
        InlineKeyboardButton(
            text=i18n_t("btn_tab_persona_prev"), callback_data=f"pnl:page:{chat_id}:settings"
        ),
        InlineKeyboardButton(
            text=i18n_t("btn_tab_status_next"), callback_data=f"pnl:page:{chat_id}:status"
        ),
        InlineKeyboardButton(
            text=i18n_t("btn_tab_ops_active"), callback_data=f"pnl:page:{chat_id}:ops"
        ),
        InlineKeyboardButton(text=i18n_t("btn_close"), callback_data=f"pnl:close:{chat_id}"),
    ]
    keyboard = InlineKeyboardMarkup(inline_keyboard=[row1, row2, row3, row3b, row4])
    return text, keyboard


def _build_config_page(
    *,
    ctx: AppContext,
    chat_id: int,
    probe_info: str,
    status: dict,
    active_model: str,
    loc: str,
    title_str: str,
) -> tuple[str, InlineKeyboardMarkup]:
    """The page `config` of `build_panel_content`."""
    max_tokens = ctx.settings.llm_max_tokens
    interject_prob = ctx.settings.interject_probability
    recent_fill = ctx.settings.memory_recent_fill
    cost_budget = ctx.settings.cost_budget_daily
    budget_str = (
        i18n_t("panel_cfg_budget_val", budget=cost_budget)
        if cost_budget > 0
        else i18n_t("panel_cfg_budget_disabled")
    )

    text_lines = [
        i18n_t("panel_title_config", title=title_str),
        _DIVIDER,
        *model_lines(status, "panel_ops_base_model", active_model, loc),
        i18n_t("panel_cfg_max_tokens", tokens=max_tokens),
        i18n_t("panel_cfg_interject", prob=round(interject_prob * 100), val=interject_prob),
        i18n_t("panel_cfg_recent_fill", fill=recent_fill),
        i18n_t("panel_cfg_budget", budget=budget_str),
    ]
    if probe_info:
        text_lines.append(i18n_t("panel_op_feedback", info=probe_info))

    text = "\n".join(text_lines)

    row1 = [
        InlineKeyboardButton(
            text=f"{'✅ ' if max_tokens == v else ''}{v}",
            callback_data=f"pnl:cfg:{chat_id}:tokens:{v}",
        )
        for v in (512, 1024, 2048, 4096)
    ]
    row2 = [
        InlineKeyboardButton(
            text=f"{'✅ ' if abs(interject_prob - v) < 0.02 else ''}{int(v * 100)}%",
            callback_data=f"pnl:cfg:{chat_id}:interject:{v:.2f}",
        )
        for v in (0.10, 0.20, 0.25, 0.40)
    ]
    row3 = [
        InlineKeyboardButton(
            text=f"{'✅ ' if recent_fill == v else ''}{v}{i18n_t('proactive_units_item')}",
            callback_data=f"pnl:cfg:{chat_id}:fill:{v}",
        )
        for v in (0, 1, 3, 5)
    ]
    row4 = [
        InlineKeyboardButton(
            text=f"{'✅ ' if abs(cost_budget - v) < 0.01 else ''}{label}",
            callback_data=f"pnl:cfg:{chat_id}:budget:{v:.2f}",
        )
        for v, label in (
            (2.0, i18n_t("btn_budget_2")),
            (5.0, i18n_t("btn_budget_5")),
            (10.0, i18n_t("btn_budget_10")),
            (0.0, i18n_t("btn_budget_off")),
        )
    ]

    row5 = [
        InlineKeyboardButton(text=i18n_t("btn_all_settings"), callback_data=f"pnl:tb:{chat_id}"),
        InlineKeyboardButton(
            text=i18n_t("btn_restore_default_cfg"), callback_data=f"pnl:cfg_reset:{chat_id}"
        ),
        InlineKeyboardButton(
            text=i18n_t("btn_refresh_panel"), callback_data=f"pnl:refresh:{chat_id}"
        ),
    ]

    row6 = [
        InlineKeyboardButton(
            text=i18n_t("btn_back_to_hub", locale=loc), callback_data=f"hub:home:{chat_id}"
        ),
        InlineKeyboardButton(
            text=i18n_t("btn_tab_persona_prev", locale=loc), callback_data=f"pnl:page:{chat_id}:settings"
        ),
        InlineKeyboardButton(
            text=i18n_t("btn_tab_status", locale=loc), callback_data=f"pnl:page:{chat_id}:status"
        ),
        *_ops_tab(chat_id, loc),
        InlineKeyboardButton(text=i18n_t("btn_close", locale=loc), callback_data=f"pnl:close:{chat_id}"),
    ]

    keyboard = InlineKeyboardMarkup(inline_keyboard=[row1, row2, row3, row4, row5, row6])
    return text, keyboard



def _build_settings_page(
    *,
    ctx: AppContext,
    chat_id: int,
    current_tone: str,
    current_pacing: float,
    status: dict,
    active_model: str,
    loc: str,
    tone_desc: str,
    level_name: str,
    title_str: str,
) -> tuple[str, InlineKeyboardMarkup]:
    """The page `settings` of `build_panel_content`."""
    loc_name = LOCALE_LABELS.get(loc, loc)
    text_lines = [
        i18n_t("panel_title_settings", title=title_str, locale=loc),
        _DIVIDER,
        i18n_t("panel_settings_current_tone", tone=tone_desc, locale=loc),
        i18n_t("panel_settings_pacing", pacing=f"{current_pacing * 100:.0f}", level=level_name, locale=loc),
        *model_lines(status, "panel_settings_active_model", active_model, loc),
        f"🌐 语言/Language: {loc_name}",
    ]
    text = "\n".join(text_lines)

    # Row 1: Tone selection buttons (3 columns).
    def _t_btn(k: str, label: str) -> InlineKeyboardButton:
        prefix = "✅ " if current_tone == k else ""
        return InlineKeyboardButton(
            text=f"{prefix}{label}", callback_data=f"pnl:tone:{chat_id}:{k}"
        )

    row1 = [
        _t_btn("normal", i18n_t("btn_tone_normal", locale=loc)),
        _t_btn("savage", i18n_t("btn_tone_savage", locale=loc)),
        _t_btn("mild", i18n_t("btn_tone_mild", locale=loc)),
    ]

    # Row 2 & 3: Pacing controls (2x2 layout including 15% default).
    def _p_btn(v: float, label: str) -> InlineKeyboardButton:
        prefix = "✅ " if abs(current_pacing - v) < 0.02 else ""
        return InlineKeyboardButton(
            text=f"{prefix}{label}", callback_data=f"pnl:pacing:{chat_id}:{v:.2f}"
        )

    row2 = [
        _p_btn(0.30, i18n_t("btn_pacing_30", locale=loc)),
        _p_btn(0.15, i18n_t("btn_pacing_15", locale=loc)),
    ]
    row3 = [
        _p_btn(0.05, i18n_t("btn_pacing_5", locale=loc)),
        _p_btn(0.00, i18n_t("btn_pacing_0", locale=loc)),
    ]

    # Row 4: Reset and new topic actions.
    row4 = [
        InlineKeyboardButton(
            text=i18n_t("btn_new_topic", locale=loc), callback_data=f"pnl:new_topic:{chat_id}"
        ),
        InlineKeyboardButton(
            text=i18n_t("btn_reset_default", locale=loc), callback_data=f"pnl:reset:{chat_id}"
        ),
    ]
    row_lang = [
        InlineKeyboardButton(
            text=i18n_t("btn_switch_language", label=loc_name, locale=loc),
            callback_data=f"pnl:lang_toggle:{chat_id}",
        ),
    ]

    row5 = [
        InlineKeyboardButton(text=i18n_t("btn_back_to_hub", locale=loc), callback_data=f"hub:home:{chat_id}"),
        InlineKeyboardButton(
            text=i18n_t("btn_tab_persona_active", locale=loc), callback_data=f"pnl:page:{chat_id}:settings"
        ),
        InlineKeyboardButton(
            text=i18n_t("btn_tab_status_next", locale=loc), callback_data=f"pnl:page:{chat_id}:status"
        ),
        *_ops_tab(chat_id, loc),
        InlineKeyboardButton(text=i18n_t("btn_close", locale=loc), callback_data=f"pnl:close:{chat_id}"),
    ]

    # In a private chat: the app and "All settings" first (2026-11-20: the app was hard to find).
    row_app = panel_table.entry_row(ctx, chat_id, loc)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[row for row in (row_app, row1, row2, row3, row4, row_lang, row5) if row])
    return text, keyboard



def _in_private(message: Any) -> bool:
    """Whether the panel of `message` is in a private chat (the ID of a group is negative)."""
    return (getattr(getattr(message, "chat", None), "id", None) or 0) > 0


def build_panel_content(
    ctx: AppContext,
    chat_id: int,
    chat_title: str = "",
    *,
    probe_info: str = "",
    show_stats: bool = False,
    show_memories: bool = False,
    show_roster: bool = False,
    page: str = "settings",
    counts: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    """Construct Telegram Inline control panel markup and paginated button grid.

    Pages:
    - page="settings" (persona & pacing): tone switching, interjection pacing, reset;
    - page="status" (status & schedule): biological rhythm, mood, daily schedule, active roster;
    - page="ops" (ops & data): endpoint latency probes, defragmentation, data overview, memories. Only for a panel in a private chat:
      the callers check it;
    - page="config" (config & parameters): configuration inspection and dynamic tuning.

    `counts`: the page "status" tells how many times she spoke first today, and how many notes she has open. Only for an
    owner in a private chat: each member of a group can read a panel that is open there.
    """
    store = ctx.store
    settings = ctx.settings

    # Read chat tone configuration with 4am pin TTL eviction.
    current_tone = chat_settings.get_chat_effective_tone(
        store,
        chat_id,
        default_tone=getattr(settings, "persona_tone", "normal"),
    )

    # Read chat pacing configuration.
    current_pacing, _ = chat_settings.pacing_of(store, chat_id, settings.interject_probability)

    # Model and provider runtime status.
    llm = getattr(ctx, "llm", None)
    status = llm.provider_status() if (llm and hasattr(llm, "provider_status")) else {}
    active_model = status.get("active_model", settings.llm_model)

    loc = chat_settings.effective_locale(ctx.store, chat_id)
    tone_desc_key = f"tone_desc_{current_tone}"
    tone_desc = i18n_t(tone_desc_key, locale=loc)
    if tone_desc == tone_desc_key:
        tone_desc = _TONE_DISPLAY.get(current_tone, current_tone)

    if current_pacing <= 0.0:
        level_name = i18n_t("pacing_level_mute", locale=loc)
    elif current_pacing >= 0.25:
        level_name = i18n_t("pacing_level_active", locale=loc)
    elif current_pacing <= 0.08:
        level_name = i18n_t("pacing_level_quiet", locale=loc)
    else:
        level_name = i18n_t("pacing_level_normal", locale=loc)

    title_str = card_html(ctx, chat_title or str(chat_id))

    if page == "feelings":
        return _build_feelings_page(ctx, chat_id, title_str, loc)

    if page == "status":
        return _build_status_page(
            ctx=ctx,
            chat_id=chat_id,
            probe_info=probe_info,
            show_roster=show_roster,
            counts=counts,
            current_pacing=current_pacing,
            loc=loc,
            tone_desc=tone_desc,
            title_str=title_str,
        )

    if page == "ops":
        return _build_ops_page(
            ctx=ctx,
            chat_id=chat_id,
            probe_info=probe_info,
            show_stats=show_stats,
            show_memories=show_memories,
            current_pacing=current_pacing,
            status=status,
            active_model=active_model,
            loc=loc,
            tone_desc=tone_desc,
            title_str=title_str,
        )

    if page == "config":
        return _build_config_page(
            ctx=ctx,
            chat_id=chat_id,
            probe_info=probe_info,
            status=status,
            active_model=active_model,
            loc=loc,
            title_str=title_str,
        )

    # Default page 1: basic persona settings (page == "settings").
    return _build_settings_page(
        ctx=ctx,
        chat_id=chat_id,
        current_tone=current_tone,
        current_pacing=current_pacing,
        status=status,
        active_model=active_model,
        loc=loc,
        tone_desc=tone_desc,
        level_name=level_name,
        title_str=title_str,
    )


# Track active control panels per chat: chat_id -> (message_id, timer_task).
# Guarantees single active panel per chat, auto-dismissed after 5 minutes.
_ACTIVE_PANELS: dict[int, tuple[int, asyncio.Task | None]] = {}
_PANEL_AUTO_DISMISS_SECONDS = 300


async def _auto_dismiss_panel(bot: Bot, chat_id: int, message_id: int) -> None:
    """Silently delete control panel message upon idle timeout."""
    try:
        await asyncio.sleep(_PANEL_AUTO_DISMISS_SECONDS)
        with contextlib.suppress(Exception):
            await bot.delete_message(chat_id, message_id)
    except asyncio.CancelledError:
        pass
    finally:
        current = _ACTIVE_PANELS.get(chat_id)
        if current and current[0] == message_id:
            _ACTIVE_PANELS.pop(chat_id, None)


@router.message(Command("panel", "settings"))
async def on_panel(message: Message, ctx: AppContext, bot: Bot | None = None) -> None:
    """Open interactive control panel (owner-only, singleton anti-spam with auto-destruction)."""
    if actor_id(message) not in ctx.settings.owner_ids:
        await message.reply(canned_pick("not_owner"))
        return

    chat_id = message.chat.id
    chat_title = message.chat.title or message.chat.full_name or ""
    user_lang = getattr(message.from_user, "language_code", None) if message.from_user else None
    set_context_locale(chat_settings.effective_locale(ctx.store, chat_id, user_lang))

    args = (getattr(message, "text", "") or "").split()
    target_page = (
        "config" if (len(args) > 1 and args[1].lower() in ("config", "cfg", "conf")) else "settings"
    )
    if target_page == "config" and not _in_private(message):
        await message.reply(i18n_t("toast_private_only"))
        return

    # 1. Singleton replacement: dismiss previous active panel if present.
    old_panel = _ACTIVE_PANELS.pop(chat_id, None)
    if old_panel:
        old_mid, old_task = old_panel
        if old_task and not old_task.done():
            old_task.cancel()
        if bot and hasattr(bot, "delete_message"):
            with contextlib.suppress(Exception):
                await bot.delete_message(chat_id, old_mid)

    text, keyboard = build_panel_content(ctx, chat_id, chat_title, page=target_page)
    sent_msg = await message.reply(text, reply_markup=keyboard, parse_mode="HTML")

    # 2. Register new panel and schedule auto-dismiss timer.
    target_mid = getattr(sent_msg, "message_id", None)
    if target_mid is not None:
        timer_task = (
            asyncio.create_task(_auto_dismiss_panel(bot, chat_id, target_mid)) if bot else None
        )
        _ACTIVE_PANELS[chat_id] = (target_mid, timer_task)


async def _apply_setting_action(
    ctx: AppContext, chat_id: int, action: str, parts: list[str], toast_msg: str, probe_info: str
) -> tuple[str, str]:
    """The taps of the panel that change a setting or read a value, and then show the main page.

    Returns the toast and the probe line of the page; an action that is not one of these
    returns them unchanged.
    """
    if action == "tone" and len(parts) >= 4:
        new_tone = parts[3]
        try:
            chat_settings.set_tone(ctx.store, chat_id, new_tone, tz_offset=local_zone(ctx.settings))
            toast_msg = i18n_t("toast_tone_switched", tone=new_tone)
        except ValueError:
            log.warning("Panel tone not stored chat=%s reason=not_a_tone", chat_id)
    elif action == "pacing" and len(parts) >= 4:
        try:
            p_val = float(chat_settings.set_pacing(ctx.store, chat_id, float(parts[3]))) * 100
            toast_msg = i18n_t("toast_pacing_switched", pacing=f"{p_val:.0f}")
        except ValueError:
            log.warning("Panel pacing not stored chat=%s reason=not_a_pacing", chat_id)
    elif action == "probe":
        llm = getattr(ctx, "llm", None)
        if llm and hasattr(llm, "ping_provider"):
            ok, rtt, err = await llm.ping_provider()
            if ok:
                probe_info = i18n_t("panel_probe_ok", rtt=f"{rtt:.1f}")
                toast_msg = i18n_t("toast_probe_ok", rtt=rtt)
            else:
                probe_info = i18n_t("panel_probe_failed", err=err)
                toast_msg = i18n_t("toast_probe_err")
        else:
            probe_info = i18n_t("panel_probe_unsupported")
            toast_msg = i18n_t("toast_probe_unsupported")
    elif action == "optimize":
        res = ctx.store.optimize()
        freelist = res.get("freelist_pages", 0)
        pruned_stk = res.get("pruned_stickers", 0)
        probe_info = i18n_t(
            "panel_probe_optimize_done", freelist=freelist, pruned_stk=pruned_stk
        )
        toast_msg = i18n_t(
            "panel_toast_optimize_done", freelist=freelist, pruned_stk=pruned_stk
        )
    elif action == "reset":
        chat_settings.set_tone(ctx.store, chat_id, chat_settings.DEFAULT)
        chat_settings.set_pacing(ctx.store, chat_id, chat_settings.DEFAULT)
        toast_msg = i18n_t("toast_tone_pacing_reset")
    elif action == "lang_toggle":
        curr_loc = chat_settings.effective_locale(ctx.store, chat_id)
        order = list(SUPPORTED_LOCALES)
        next_loc = order[(order.index(curr_loc) + 1) % len(order)] if curr_loc in order else order[0]
        chat_settings.set_chat_locale(ctx.store, chat_id, next_loc)
        set_context_locale(next_loc)
        toast_msg = i18n_t("lang_changed_toast", locale=next_loc)
    elif action == "new_topic":
        reset_topic(ctx, chat_id)
        toast_msg = i18n_t("toast_topic_reset")
    elif action == "refresh":
        if hasattr(ctx, "state") and callable(ctx.state):
            with contextlib.suppress(Exception):
                state = ctx.state(chat_id)
                state.self_title_at = 0.0
        toast_msg = i18n_t("toast_panel_refreshed")
    return toast_msg, probe_info


@dataclass(frozen=True)
class _Redraw:
    """What a tap that shows one page asks for: the page, its probe line, its open views and the toast.

    `page` None: the tap gets no page and no answer (a feeling reset with a member ID that is not a number).
    """

    page: str | None
    toast: str = ""
    probe_info: str = ""
    # `show_stats`, `show_memories` or `show_roster` of `build_panel_content`.
    show: dict[str, bool] = field(default_factory=dict)


_PAGE_TITLE_KEYS = {
    "settings": "panel_tab_settings",
    "status": "panel_tab_status",
    "ops": "panel_tab_ops",
    "config": "panel_tab_config",
    "feelings": "panel_tab_feelings",
}

# A tap that opens or closes a view of a page: the argument of `build_panel_content`, the page, and the two toasts.
_VIEW_TAPS = {
    "stats": ("show_stats", "ops", "toast_stats_shown", "toast_stats_hidden"),
    "mems": ("show_memories", "ops", "toast_mems_shown", "toast_mems_hidden"),
    "roster": ("show_roster", "status", "toast_roster_shown", "toast_roster_hidden"),
}


def _private_action(action: str, parts: list[str]) -> bool:
    """Global settings, diagnostics and operations stay private, including taps on old buttons."""
    if action in ("probe", "optimize", "cfg", "cfg_reset"):
        return True
    if action == "page":
        return len(parts) >= 4 and parts[3] in ("ops", "config")
    return action in _VIEW_TAPS and _VIEW_TAPS[action][1] == "ops"


def _redraw_tap(ctx: AppContext, chat_id: int, action: str, parts: list[str], *, private: bool = False) -> _Redraw | None:
    """The taps of the panel that show one page: do the change of the tap, and tell which page to draw.

    None: the action is not one of these (`on_panel_callback` then shows the main page). The
    caller builds the page after this, so the page has the change.
    """
    if action == "cfg" and len(parts) >= 5:
        toast, probe_info = _apply_panel_config(ctx, parts[3], parts[4])
        return _Redraw("config", toast, probe_info)
    if action == "cfg_reset":
        toast, probe_info = _reset_panel_config(ctx)
        return _Redraw("config", toast, probe_info)
    if action == "page" and len(parts) >= 4:
        t_key = _PAGE_TITLE_KEYS.get(parts[3])
        return _Redraw(parts[3], i18n_t("toast_switched_to", name=i18n_t(t_key) if t_key else parts[3]))
    if action in _VIEW_TAPS:
        shown = bool(len(parts) >= 4 and parts[3] == "1")
        view, page, toast_shown, toast_hidden = _VIEW_TAPS[action]
        return _Redraw(page, i18n_t(toast_shown) if shown else i18n_t(toast_hidden), show={view: shown})
    if action == "felt_reset" and len(parts) >= 4:
        try:
            member_id = int(parts[3])
        except ValueError:
            return _Redraw(None)
        old = ctx.store.profiles.reset_affinity(chat_id, member_id)
        log_event(
            log,
            "Feeling reset by owner chat=%s user=%s affinity=%s->%s",
            chat_id,
            member_id,
            old,
            ctx.store.profiles.AFFINITY_NEUTRAL,
        )
        return _Redraw("feelings", i18n_t("toast_feelings_reset"))
    if action == "proactive" and len(parts) >= 4:
        resume = parts[3] == "1"
        chat_settings.set_paused(ctx.store, chat_id, not resume)
        return _Redraw("status", i18n_t("toast_proactive_resumed" if resume else "toast_proactive_paused"))
    if action == "weekly":
        rep = ctx.store.weekly_community_report(chat_id)
        talkers = rep.get("top_talkers", [])
        t_str = (
            i18n_t("stats_list_sep").join(
                i18n_t("panel_talker", name=card_html(ctx, t["name"]), count=t["count"]) for t in talkers
            )
            if talkers
            else i18n_t("panel_no_talkers")
        )
        probe_info = i18n_t(
            "panel_week_summary", msgs=rep.get("messages_7d", 0), mems=rep.get("new_memories_7d", 0), talkers=t_str,
        )
        toast = i18n_t("toast_weekly_generated")
        if not private:
            return _Redraw("status", toast, probe_info)
        return _Redraw("ops", toast, probe_info, {"show_stats": True})
    return None


async def _show_page(
    query: CallbackQuery, target_msg: Any, new_text: str, new_kb: InlineKeyboardMarkup, toast: str
) -> None:
    """Show the new page of the panel in its message, then the toast of the tap."""
    if target_msg and hasattr(target_msg, "edit_text"):
        with contextlib.suppress(Exception):
            await target_msg.edit_text(new_text, reply_markup=new_kb, parse_mode="HTML")
    with contextlib.suppress(Exception):
        await query.answer(toast)


@router.callback_query(F.data.startswith("pnl:"))
async def on_panel_callback(query: CallbackQuery, ctx: AppContext, bot: Bot | None = None) -> None:
    """Handle inline control panel callback queries (resets idle destruction timer upon interaction)."""
    parts = (query.data or "").split(":")
    if len(parts) < 3:
        await query.answer(i18n_t("toast_invalid_callback"))
        return

    user_id = query.from_user.id if query.from_user else 0
    is_owner = user_id in ctx.settings.owner_ids
    action = parts[1]
    try:
        chat_id = int(parts[2])
    except ValueError:
        chat_id = query.message.chat.id if query.message else 0

    target_msg = query.message
    chat_title = ""
    if target_msg and hasattr(target_msg, "chat") and target_msg.chat:
        chat_title = getattr(target_msg.chat, "title", "") or ""
    user_lang = getattr(query.from_user, "language_code", None) if query.from_user else None
    set_context_locale(chat_settings.effective_locale(ctx.store, chat_id, user_lang))
    # Allow any member to collapse panel cards while restricting settings to owner.
    if action != "close" and not is_owner:
        await query.answer(i18n_t("toast_admin_required"), show_alert=True)
        return

    # Reset idle auto-dismiss timer for chat panel.
    if target_msg and hasattr(target_msg, "message_id"):
        cur_mid = target_msg.message_id
        old_p = _ACTIVE_PANELS.get(chat_id)
        if old_p and old_p[1] and not old_p[1].done():
            old_p[1].cancel()
        new_task = asyncio.create_task(_auto_dismiss_panel(bot, chat_id, cur_mid)) if bot else None
        _ACTIVE_PANELS[chat_id] = (cur_mid, new_task)

    if action == "close":
        tracked = _ACTIVE_PANELS.pop(chat_id, None)
        if tracked and tracked[1] and not tracked[1].done():
            tracked[1].cancel()
        if target_msg and hasattr(target_msg, "delete"):
            with contextlib.suppress(Exception):
                await target_msg.delete()
        await query.answer(i18n_t("toast_panel_closed"))
        return

    if action in panel_table.ACTIONS:
        # The pages "all settings". The owner check is above.
        await panel_table.handle(query, ctx, parts, chat_id, user_id)
        return

    if _private_action(action, parts) and not _in_private(target_msg):
        # A panel from before this rule can still have the button.
        with contextlib.suppress(Exception):
            await query.answer(i18n_t("toast_private_only"), show_alert=True)
        return

    probe_info = ""
    toast_msg = i18n_t("toast_updated")

    try:
        toast_msg, probe_info = await _apply_setting_action(
            ctx, chat_id, action, parts, toast_msg, probe_info,
        )
        tap = _redraw_tap(ctx, chat_id, action, parts, private=_in_private(target_msg))
        if tap is not None:
            if tap.page is None:
                return
            # The probe line stays for the main page after an error of the page below.
            probe_info = tap.probe_info
            new_text, new_kb = build_panel_content(
                ctx, chat_id, chat_title, probe_info=probe_info, page=tap.page, counts=_in_private(target_msg), **tap.show,
            )
            await _show_page(query, target_msg, new_text, new_kb, tap.toast)
            return
    except Exception as exc:
        log.error("Panel callback failed chat=%s error=%s", chat_id, type(exc).__name__)
        toast_msg = i18n_t("toast_op_exception")

    if target_msg and hasattr(target_msg, "edit_text"):
        new_text, new_kb = build_panel_content(ctx, chat_id, chat_title, probe_info=probe_info)
        with contextlib.suppress(Exception):
            await target_msg.edit_text(new_text, reply_markup=new_kb, parse_mode="HTML")

    with contextlib.suppress(Exception):
        await query.answer(toast_msg)
