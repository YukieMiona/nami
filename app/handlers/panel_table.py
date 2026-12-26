"""The pages "all settings" of the inline panel.

The pages are drawn from `settings_table.TABLE`: the groups, the settings of a group, and one
setting with its buttons. A change goes only through `settings_table.change()` and `reset()`.
The pages are for an owner in a private chat: the caller (`panel.on_panel_callback`) checks the
owner, and `handle()` checks the chat.

Callback data, each with the chat ID as its third part:

- `pnl:tb:<chat>`: the groups.
- `pnl:tg:<chat>:<group>`: one group, by its name in `settings_table.GROUPS`.
- `pnl:ts:<chat>:<code>`: one setting. The code is 5 hex characters from the name of the setting
  (`code()`), not its position: a page from before a deploy must not change a different setting.
- `pnl:tv:<chat>:<code>:<value>`: change the setting to the value. A list of debug topics that does not
  fit is `~<hex>` (`topics_code()`): one bit for each topic of `trace.TOPICS`.
- `pnl:tr:<chat>:<code>`: remove the override of the setting.
- `pnl:trs:<chat>`: ask for a restart; `pnl:trs2:<chat>`: restart.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import logging
import math
from typing import Any

from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from .. import settings_table as table
from ..access import is_private_chat
from ..control_api import RESTART_DELAY, stop_process
from ..events import log_event
from ..i18n import t as i18n_t
from ..tg_errors import TELEGRAM_ERRORS
from ..trace import TOPICS, parse_topics

log = logging.getLogger("tgbot")

ACTIONS = frozenset({"tb", "tg", "ts", "tv", "tr", "trs", "trs2"})
_PER_ROW = 2
_VALUES_PER_ROW = 4


def code(key: str) -> str:
    """The name of a setting as 5 hex characters, for callback data (64 bytes for all of it)."""
    return hashlib.sha1(key.encode()).hexdigest()[:5]


_BY_CODE: dict[str, table.Setting] = {code(row.key): row for row in table.TABLE}
if len(_BY_CODE) != len(table.TABLE):  # 2 names with one code: make the code longer
    raise RuntimeError("panel_table: 2 settings have the same code")


#: The most bytes of callback data that Telegram takes.
DATA_BYTES = 64


def topics_code(topics: list[str]) -> str:
    """A list of debug topics as `~<hex>`: bit n is `trace.TOPICS[n]`. For callback data that is too long."""
    return "~" + format(sum(1 << TOPICS.index(topic) for topic in topics if topic in TOPICS), "x")


def topics_from_code(value: str) -> str:
    """The list of topics of a `~<hex>` value, with commas (`none` for no topic); `value` itself when it is
    not one (the settings table then refuses it)."""
    if not value.startswith("~") or not 1 < len(value) <= 6:
        return value
    try:
        mask = int(value[1:], 16)
    except ValueError:
        return value
    if mask >> len(TOPICS):
        return value
    return ",".join(topic for n, topic in enumerate(TOPICS) if mask >> n & 1) or table.NO_TOPICS


def _shown(value: Any) -> str:
    """A value of a setting as text for a person."""
    if isinstance(value, bool):
        return i18n_t("btn_value_on") if value else i18n_t("btn_value_off")
    if isinstance(value, (tuple, list, frozenset, set)):
        return ", ".join(str(item) for item in value) or "—"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value) or "—"


def _row_value(row: table.Setting, value: Any) -> str:
    """A value of the row `row` as text for a person: the label of a choice, as the control app shows it."""
    key = table.choice_key(row, str(value))
    return i18n_t(key) if key else _shown(value)


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _rows(buttons: list[InlineKeyboardButton], per_row: int) -> list[list[InlineKeyboardButton]]:
    return [buttons[at:at + per_row] for at in range(0, len(buttons), per_row)]


def _pending_line(ctx: Any, new: Any) -> str:
    waiting = table.pending(ctx, new)
    if not waiting:
        return ""
    names = ", ".join(i18n_t(f"set_{row.key}") for row in waiting)
    return i18n_t("panel_table_pending", count=len(waiting), names=html.escape(names))


def entry_row(ctx: Any, chat_id: int, locale: str | None = None) -> list[InlineKeyboardButton]:
    """The buttons that lead to the settings from the first page of /panel: the app (when its
    server runs) and the pages "All settings". Empty for a group: the pages and a Mini App button
    are for a private chat only."""
    if not is_private_chat(chat_id):
        return []
    row = []
    app_url = str(getattr(ctx, "panel_app_url", "") or "")
    if app_url:
        row.append(InlineKeyboardButton(text=i18n_t("btn_open_app", locale=locale), web_app=WebAppInfo(url=app_url)))
    row.append(_button(i18n_t("btn_all_settings", locale=locale), f"pnl:tb:{chat_id}"))
    return row


def build_home(ctx: Any, chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """The groups, with the count of settings and of overrides of each. (Each page loads the
    stored settings one time, with `table.stored()`; a tap that changes a value gives its page
    the settings that it loaded.)"""
    changed = table.overridden(ctx.settings)
    lines = [i18n_t("panel_table_title"), ""]
    buttons = []
    for group in table.GROUPS:
        rows = [row for row in table.TABLE if row.group == group]
        name = i18n_t(f"setgroup_{group}")
        lines.append(i18n_t(
            "panel_table_group_line", name=html.escape(name), count=len(rows),
            changed=sum(1 for row in rows if row.key in changed),
        ))
        buttons.append(_button(name, f"pnl:tg:{chat_id}:{group}"))
    keyboard = _rows(buttons, _PER_ROW)
    # Set by `control_api.start()`: PANEL_URL, and only when the server of the app runs.
    app_url = str(getattr(ctx, "panel_app_url", "") or "")
    if app_url:
        # The same settings as a page. Telegram opens a Mini App from a button only in
        # a private chat, and these pages are for the private chat only.
        keyboard.insert(0, [InlineKeyboardButton(text=i18n_t("btn_open_app"), web_app=WebAppInfo(url=app_url))])
    waiting = _pending_line(ctx, table.stored(ctx))
    if waiting:
        lines += ["", waiting]
        keyboard.append([_button(i18n_t("btn_restart_her"), f"pnl:trs:{chat_id}")])
    keyboard.append([
        _button(i18n_t("btn_back_to_group"), f"pnl:page:{chat_id}:config"),
        _button(i18n_t("btn_close"), f"pnl:close:{chat_id}"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=keyboard)


def build_group(ctx: Any, chat_id: int, group: str) -> tuple[str, InlineKeyboardMarkup]:
    """The settings of one group, each with its running value."""
    changed = table.overridden(ctx.settings)
    lines = [i18n_t("panel_table_group_title", name=html.escape(i18n_t(f"setgroup_{group}"))), ""]
    buttons = []
    for row in table.TABLE:
        if row.group != group:
            continue
        name = i18n_t(f"set_{row.key}")
        value = _row_value(row, getattr(ctx.settings, row.field, None))
        lines.append(i18n_t(
            "panel_table_setting_line", mark="• " if row.key in changed else "", name=html.escape(name),
            value=html.escape(value),
        ))
        buttons.append(_button(name, f"pnl:ts:{chat_id}:{code(row.key)}"))
    waiting = _pending_line(ctx, table.stored(ctx))
    if waiting:
        lines += ["", waiting]
    keyboard = _rows(buttons, _PER_ROW)
    keyboard.append([_button(i18n_t("btn_back_to_groups"), f"pnl:tb:{chat_id}")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=keyboard)


def _steps(row: table.Setting) -> list[float]:
    """The steps of the buttons of a number row: powers of 10 below the range. An int row has the
    step 1, so each value can be reached; a float row has 3 steps (0.001 to 0.1 for a range of 1)."""
    span = row.high - row.low
    if row.kind == "int":
        return [float(step) for step in (1, 10, 100, 1000, 10000) if step < span]
    top = 10.0 ** math.floor(math.log10(span))
    return [step for step in (top / 1000, top / 100, top / 10, top) if step < span]


def _number_buttons(row: table.Setting, now: Any) -> list[list[tuple[str, float]]]:
    """The buttons of a number row as lines of (label, value): each value of a short int range;
    else the 2 limits, a line of steps down and a line of steps up from `now`. A value is in the
    limits of the row, also when `now` (from the environment) is not."""
    low, high = row.low, row.high
    if row.kind == "int" and high - low <= 11:
        values = [(f"{value:d}", float(value)) for value in range(int(low), int(high) + 1)]
        return [values[at:at + _VALUES_PER_ROW] for at in range(0, len(values), _VALUES_PER_ROW)]
    if not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now):
        now = low
    steps = _steps(row)

    def moved(step: float) -> float:
        return round(min(high, max(low, now + step)), 6)

    # A step that reaches a limit is not shown: the line of the limits has that value.
    down = [(f"−{step:g}", moved(-step)) for step in reversed(steps) if low < moved(-step) != now]
    up = [(f"+{step:g}", moved(step)) for step in steps if high > moved(step) != now]
    return [line for line in ([(f"{low:g}", float(low)), (f"{high:g}", float(high))], down, up) if line]


def _value_buttons(chat_id: int, row: table.Setting, now: Any) -> list[list[InlineKeyboardButton]]:
    at = f"pnl:tv:{chat_id}:{code(row.key)}"

    def one(label: str, value: str, on: bool) -> InlineKeyboardButton:
        return _button(f"{'✅ ' if on else ''}{label}", f"{at}:{value}")

    if row.kind == "text":
        # Telegram buttons have no text field. The stored value can still be reset here.
        return []
    if row.kind == "bool":
        return [[one(i18n_t("btn_value_on"), "true", now is True), one(i18n_t("btn_value_off"), "false", now is False)]]
    if row.kind == "choice":
        return _rows([one(_row_value(row, choice), choice, str(now).lower() == choice.lower()) for choice in row.choices], _VALUES_PER_ROW)
    if row.kind in ("int", "float"):
        return [[one(label, f"{value:.10g}", value == now) for label, value in line] for line in _number_buttons(row, now)]
    # topics: a tap on a topic puts it in the list or takes it out. `all` in the value is each
    # topic, and a word that is not a topic is no topic (`trace.parse_topics`).
    have = set(parse_topics(now))
    buttons = []
    for topic in TOPICS:
        after = sorted((have - {topic}) if topic in have else (have | {topic}), key=TOPICS.index)
        # Each topic is `all`: the short word keeps the data below the 64 bytes of Telegram. No
        # topic is a value too: with no override, the value of the environment is back.
        value = "all" if len(after) == len(TOPICS) else ",".join(after) or table.NO_TOPICS
        if len(f"{at}:{value}".encode()) > DATA_BYTES:
            value = topics_code(after)
        buttons.append(one(topic, value, topic in have))
    buttons.append(one("all", "all", have == set(TOPICS)))
    return _rows(buttons, _VALUES_PER_ROW)


def build_setting(
    ctx: Any, chat_id: int, row: table.Setting, note: str = "", new: Any = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """One setting: its name, what it does, its value, its limits, and the buttons that change it.
    `new` is the result of `table.stored()` when the caller has it."""
    now = getattr(ctx.settings, row.field, None)
    lines = [
        f"<b>{html.escape(i18n_t(f'set_{row.key}'))}</b>  <code>{row.key}</code>",
        *([] if row.kind == "text" else [html.escape(i18n_t(f"set_{row.key}_about"))]),
        "",
        i18n_t("panel_table_value_now", value=html.escape(_row_value(row, now))),
    ]
    stored = table.stored_value(ctx, row, new if new is not None else table.stored(ctx))
    if stored != now:
        lines.append(i18n_t("panel_table_value_stored", value=html.escape(_row_value(row, stored))))
    if row.kind in ("int", "float"):
        lines.append(i18n_t("panel_table_limits", low=f"{row.low:g}", high=f"{row.high:g}"))
    lines.append(i18n_t("panel_table_live") if row.live else i18n_t("panel_table_needs_restart"))
    if row.key in table.overridden(ctx.settings):
        lines.append(i18n_t("panel_table_overridden"))
    by = table.replaced(ctx.settings).get(row.key)
    if by:
        lines.append(i18n_t("panel_table_replaced", by=by))
    if note:
        lines += ["", html.escape(note)]
    # The buttons show the stored value as the selected one: it is the value that a tap changes.
    keyboard = _value_buttons(chat_id, row, stored)
    keyboard.append([
        _button(i18n_t("btn_reset_setting"), f"pnl:tr:{chat_id}:{code(row.key)}"),
        _button(i18n_t("btn_back_to_group"), f"pnl:tg:{chat_id}:{row.group}"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=keyboard)


# The app and these pages stop the process in the same way (`control_api.stop_process`).
_restart_now = stop_process


async def _show(query: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup, toast: str = "", alert: bool = False) -> None:
    message = query.message
    if message is not None and hasattr(message, "edit_text"):
        try:
            await message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
        except TELEGRAM_ERRORS as exc:
            # A page with the same content gives "message is not modified": that is not a problem.
            # The text of a Telegram error has no chat text here: the page has only catalog texts.
            if "message is not modified" not in str(exc):
                log.warning(
                    "Panel page not shown chat=%s data=%s error=%s",
                    getattr(getattr(message, "chat", None), "id", None), query.data, type(exc).__name__,
                )
    with contextlib.suppress(*TELEGRAM_ERRORS):
        await query.answer(toast or None, show_alert=alert)




async def handle(query: CallbackQuery, ctx: Any, parts: list[str], chat_id: int, user_id: int) -> None:
    """One tap on a page of the settings table. The caller checked that the user is an owner."""
    action = parts[1]
    chat = getattr(query.message, "chat", None)
    if not is_private_chat(chat_id) or getattr(chat, "id", None) != chat_id:
        # A group can read the values and the taps of the page, so it is for the private chat only.
        # A tap with no message (a message from inline mode) has no chat to check: it gets no page.
        with contextlib.suppress(*TELEGRAM_ERRORS):
            await query.answer(i18n_t("toast_private_only"), show_alert=True)
        return
    if action == "tb":
        await _show(query, *build_home(ctx, chat_id))
        return
    name = parts[3] if len(parts) > 3 else ""
    if action == "tg":
        await _show(query, *(build_group(ctx, chat_id, name) if name in table.GROUPS else build_home(ctx, chat_id)))
        return
    if action == "trs":
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            _button(i18n_t("btn_restart_confirm"), f"pnl:trs2:{chat_id}"),
            _button(i18n_t("btn_back_to_groups"), f"pnl:tb:{chat_id}"),
        ]])
        await _show(query, i18n_t("panel_table_restart_ask"), keyboard)
        return
    if action == "trs2":
        log_event(log, "Restart asked by=%s waiting=%d", user_id, len(table.pending(ctx, table.stored(ctx))))
        await _show(query, i18n_t("toast_restarting"), InlineKeyboardMarkup(inline_keyboard=[]), i18n_t("toast_restarting"))
        asyncio.get_running_loop().call_later(RESTART_DELAY, _restart_now)
        return
    row = _BY_CODE.get(name)
    if row is None:
        # A page from before a deploy, with a setting that the table does not have now.
        await _show(query, *build_home(ctx, chat_id))
        return
    if action == "ts":
        await _show(query, *build_setting(ctx, chat_id, row))
        return
    # tr removes the override; tv changes the value.
    value = ":".join(parts[4:])
    if row.kind == "topics":
        value = topics_from_code(value)
    applied = table.apply(ctx, row.key, value, remove=action == "tr", by=user_id)
    done, new = applied.change, applied.new
    if not done.ok:
        # `done.problem` is English for the log (the table wrote it there); the page has catalog text.
        note = i18n_t("panel_table_refused")
        await _show(query, *build_setting(ctx, chat_id, row, note, new=new), i18n_t("toast_setting_refused"), alert=True)
        return
    if applied.waits:
        # Also for a removal: the running value stays until the restart.
        toast = i18n_t("toast_setting_restart")
    else:
        toast = i18n_t("toast_setting_reset") if action == "tr" else i18n_t("toast_setting_changed")
    await _show(query, *build_setting(ctx, chat_id, row, new=new), toast)
