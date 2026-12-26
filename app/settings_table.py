"""The settings that the owner can change while the bot runs.

`TABLE` is the one list of these settings. Each row tells the name (the name of the environment
variable, which is also a name of `config.ALLOWED_CONFIG_KEYS`), the type, the limits or the
choices, the group for a panel, and if a change is live. A panel (the inline panel, the control
app) draws its controls from this list and changes a setting only with `change()` and `reset()`.

- A change is stored in `env_override.json` in the data folder, the file that `Settings.load()`
  reads at each start. So a change stays after a restart. The file is the one store of a setting,
  and this module is its one writer (the setup program calls `drop_overrides()`). The old config page of
  `/panel` kept 4 values as `config_override` rows of the database: `move_old_rows()` moves them into the
  file one time.
- The new value goes through `Settings.load()` and `Settings.validate()`, the same code as the
  start of the bot. A value that they refuse changes nothing: the file gets its old content again.
- A live setting also changes the running settings (`ctx.settings`) at once. A setting that is not
  live is stored, and it is in effect after the next start: many parts of the bot keep the settings
  object that they got at the start.
- The table has no secret (a key or a token), no list of IDs and no folder: a panel does not show
  or change them. The keys of the model providers that the owner sets in the control app are in their
  own file (`app/provider_keys.py`): `change_key()` sets or removes one, with the same start check,
  and the change is live.

The text that a person reads about a setting (its label and its one line) is not here: it is in
the locale catalogs.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import sqlite3
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

from . import model_settings, provider_keys
from .config import (
    ALLOWED_CONFIG_KEYS,
    INTERJECT_PACE_DEFAULT,
    JA_STYLES,
    LLM_MAX_TOKENS_MAX,
    LLM_MAX_TOKENS_MIN,
    MEMORY_RECENT_FILL_MAX,
    REPLY_MODEL_STYLES,
    Settings,
    env_before_override,
    forget_env_before_override,
)
from .cost import COST_REPLY_RESERVE_MAX
from .events import log_event
from .local_time import named_zone
from .trace import ALL as ALL_TOPICS
from .trace import TOPICS

log = logging.getLogger(__name__)

OVERRIDE_FILE = "env_override.json"
#: The problems of a `Change` when the file cannot be read or written (a refused value has others).
FILE_UNREADABLE = "the override file cannot be read"
FILE_UNWRITTEN = "the override file cannot be written"
GROUPS = ("conversation", "proactive", "stickers", "abilities", "models", "cost", "logging")
_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


@dataclass(frozen=True)
class Setting:
    """One row of the table.

    `kind` is `bool`, `int`, `float`, `choice`, `text` (a zone name) or `topics` (a list of debug topics, `trace.TOPICS`). `low` and `high` are the limits of a
    number (None: no limit on that side). `choices` are the values of a `choice`. `live`: a change
    is in effect at once; else after the next start. The field of `Settings` is the name in
    lower case. `part`: the part of the group that a page puts the row in (its title is the text
    `setpart_<part>`), "" for a group with no parts. `under`: the row, before this one in the same part,
    that must be on (or more than 0) for this one to have an effect.
    """

    key: str
    kind: str
    group: str
    low: float | None = None
    high: float | None = None
    choices: tuple[str, ...] = ()
    live: bool = False
    part: str = ""
    under: str = ""

    @property
    def field(self) -> str:
        return self.key.lower()


def _b(key: str, group: str, *, part: str = "", under: str = "") -> Setting:
    return Setting(key, "bool", group, part=part, under=under)


TABLE: tuple[Setting, ...] = (
    # How she talks in a chat.
    Setting("PERSONA_TONE", "choice", "conversation", choices=("normal", "savage", "mild"), part="style"),
    _b("OWNER_CLOSENESS", "conversation", part="style"),
    _b("REPLY_DELAY_ENABLED", "conversation", part="style"),
    Setting("REPLY_SEGMENTS_MAX", "int", "conversation", 1, 10, part="length"),
    Setting("REPLY_SEGMENTS_HARD_MAX", "int", "conversation", 1, 10, part="length"),
    Setting("REPLY_MAX_SENTENCES", "int", "conversation", 0, 10, part="length"),
    Setting("LLM_MAX_TOKENS", "int", "conversation", LLM_MAX_TOKENS_MIN, LLM_MAX_TOKENS_MAX, live=True, part="length"),
    Setting("DIRECT_COOLDOWN", "int", "conversation", 0, 3600, part="rate"),
    Setting("DIRECT_HOURLY_CAP", "int", "conversation", 1, 1000, part="rate"),
    Setting("INTERJECT_HOURLY_CAP", "int", "conversation", 0, 500, part="rate"),
    # What she starts herself.
    _b("PROACTIVE_ENABLED", "proactive"),
    Setting("PROACTIVE_DAILY_CAP", "int", "proactive", 0, 10, under="PROACTIVE_ENABLED"),
    Setting("PROACTIVE_IDLE_SECONDS", "int", "proactive", 600, 86400, under="PROACTIVE_ENABLED"),
    _b("PROACTIVE_JEV_GATE", "proactive", under="PROACTIVE_ENABLED"),
    _b("PROACTIVE_DM_FOLLOW_UP", "proactive", under="PROACTIVE_ENABLED"),
    # Not under the row above: a visit to her world reads it too (`world_gates.can_tell`).
    _b("PROACTIVE_OWNER_DM", "proactive"),
    # Stickers and reactions.
    _b("STICKER_ENABLED", "stickers"),
    Setting("STICKER_AUTO_CHANCE", "float", "stickers", 0.0, 1.0, under="STICKER_ENABLED"),
    _b("REACTION_ENABLED", "stickers"),
    # What she can do.
    _b("VISION_ENABLED", "abilities", part="senses"),
    _b("WATCH_LINKS_ENABLED", "abilities", part="senses", under="VISION_ENABLED"),
    _b("VOICE_REPLY_ENABLED", "abilities", part="senses"),
    Setting("TTS_JA_VOICE", "choice", "abilities", choices=tuple(JA_STYLES), live=True, part="senses"),
    _b("SUMMARY_ENABLED", "abilities", part="memory"),
    Setting("MEMORY_RECENT_FILL", "int", "abilities", 0, MEMORY_RECENT_FILL_MAX, live=True, part="memory"),
    _b("SELF_ACROSS_CHATS", "abilities", part="memory"),
    Setting("TZ_NAME", "text", "abilities", part="days"),
    _b("PLANNER_ENABLED", "abilities", part="days"),
    _b("DIARY_ENABLED", "abilities", part="days"),
    _b("DIARY_EVENING_ENABLED", "abilities", part="days", under="DIARY_ENABLED"),
    _b("HOBBY_ENABLED", "abilities", part="days"),
    Setting("HOBBY_PER_DAY", "int", "abilities", 1, 6, part="days", under="HOBBY_ENABLED"),
    _b("COCOA_ENABLED", "abilities", part="days"),
    _b("TOOLS_ENABLED", "abilities", part="tools"),
    _b("REMINDERS_ENABLED", "abilities", part="tools"),
    _b("REPORT_BUG_ENABLED", "abilities", part="tools"),
    # The model that writes the replies.
    Setting("REPLY_MODEL_FOR", "choice", "models", choices=("direct", "all")),
    Setting("REPLY_MODEL_ORDER", "choice", "models", choices=("first", "second")),
    Setting("REPLY_MODEL_STYLE", "choice", "models", choices=REPLY_MODEL_STYLES),
    Setting("REPLY_EFFORT", "choice", "models", choices=("low", "medium", "high", "xhigh", "max")),
    # Cost.
    Setting("COST_BUDGET_DAILY", "float", "cost", 0.0, 1000.0, live=True),
    Setting("COST_REPLY_RESERVE", "float", "cost", 0.0, COST_REPLY_RESERVE_MAX, live=True, under="COST_BUDGET_DAILY"),
    # Logs.
    Setting("LOG_LEVEL", "choice", "logging", choices=("ERROR", "WARN", "INFO", "DEBUG", "NONE")),
    Setting("DEBUG_TOPICS", "topics", "logging"),
    _b("DEBUG_TEXT", "logging"),
)
#: The settings of the model providers and of the models of each use (`app/model_settings.py`). They
#: are not rows of `TABLE`: a value is a list, and a panel has its own page for them. `change_models()`
#: changes one. A change is live: the model client gets the new plans at once (`_go_live`).
#: MODEL_PROVIDERS is not one of them: the endpoints of the environment come from the environment only
#:. The providers that the owner adds in the control app (MODEL_PROVIDERS_APP) change
#: through `change_provider()`, with their keys.
MODEL_SETTINGS: tuple[Setting, ...] = tuple(Setting(key, "models", "models", live=True) for key in model_settings.USE_KEYS)
MODEL_BY_KEY: dict[str, Setting] = {row.key: row for row in MODEL_SETTINGS}
#: The value of a `topics` row that selects no topic. The override file drops an empty text, so
#: "no topic" needs a word; `trace.parse_topics` reads a word that is not a topic as no topic.
NO_TOPICS = "none"
BY_KEY: dict[str, Setting] = {row.key: row for row in TABLE}
#: A `choice` row whose values are the words that the log lines have: a panel shows each value as it is.
#: (DEBUG_TOPICS is a `topics` row: its names are those words too.)
LITERAL_CHOICES = frozenset({"LOG_LEVEL"})


def choice_key(row: Setting, value: str) -> str:
    """The catalog key of the label of `value` of a `choice` row, or "" when a panel shows the value itself:
    a word of the logs, or a value of .env that is not one of the choices."""
    if row.kind != "choice" or row.key in LITERAL_CHOICES or value not in row.choices:
        return ""
    return f"choice_{row.key}_{value}"


@dataclass(frozen=True)
class Change:
    """The result of `change()` or `reset()`.

    `ok` False: nothing changed, and `problem` tells why (English, for a log line; a panel has its
    own text). `value` is the value of the setting after the call, as `Settings` has it. `live`:
    the running settings have it now; else it is in effect after the next start.
    """

    ok: bool
    key: str
    value: Any = None
    live: bool = False
    problem: str = ""


def value_text(row: Setting, raw: Any) -> str | None:
    """`raw` as the text for the override file, or None when it is not a value of the row."""
    if raw is None or isinstance(raw, (dict, list, tuple, set)):
        return None
    if isinstance(raw, bool):
        raw = "true" if raw else "false"
    text = str(raw).strip()
    if row.kind == "text":
        return text if isinstance(raw, str) and (not text or named_zone(text) is not None) else None
    if row.kind == "bool":
        low = text.lower()
        return "true" if low in _TRUE else "false" if low in _FALSE else None
    if row.kind in ("int", "float"):
        try:
            number = float(text)
        except ValueError:
            return None
        if not math.isfinite(number) or (row.kind == "int" and number != int(number)):
            return None
        if (row.low is not None and number < row.low) or (row.high is not None and number > row.high):
            return None
        return str(int(number)) if row.kind == "int" else repr(number)
    if row.kind == "choice":
        found = [choice for choice in row.choices if choice.lower() == text.lower()]
        return found[0] if found else None
    if row.kind == "topics":
        # Each word is a topic of the debug log, or `all`. A word that is not one turns the log off
        # with no line (`trace.parse_topics` drops it), so it is refused here.
        words = [word.strip().lower() for word in text.split(",")]
        if words == [NO_TOPICS]:
            return NO_TOPICS
        if not words or any(word not in TOPICS and word != ALL_TOPICS for word in words) or len(set(words)) != len(words):
            return None
        return ",".join(words)
    return None


def _typed(row: Setting, text: str) -> Any:
    """The value that `Settings` has for the file text `text` of the row."""
    if row.kind == "bool":
        return text == "true"
    if row.kind == "int":
        return int(text)
    if row.kind == "float":
        return float(text)
    if row.kind == "topics":
        return tuple(text.split(","))
    return text


def _path(settings: Any) -> str:
    return os.path.join(str(settings.data_dir), OVERRIDE_FILE)


def _read(path: str) -> dict[str, Any]:
    """The content of the override file; an empty dict when there is no file. A file that is not a
    JSON object raises ValueError: a change must not write over a file that it cannot read."""
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("the override file is not a JSON object")
    return data


def _write(path: str, data: dict[str, Any]) -> None:
    """Write the file through a temporary file in the same folder, so that a reader never gets a part.

    A file that exists keeps its mode (a maintainer can edit it as a different user), and its owner when root
    writes it (the setup program): the bot has another user and must read it. A new file
    has the mode 600: the file can also hold a key that the maintainer put there.
    """
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    old = None
    with contextlib.suppress(OSError):
        old = os.stat(path)
    handle, temp = tempfile.mkstemp(prefix=".env_override.", dir=folder)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, indent=2, sort_keys=True)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        if old is not None:
            if hasattr(os, "chown"):
                with contextlib.suppress(OSError):
                    os.chown(temp, old.st_uid, old.st_gid)
            os.chmod(temp, old.st_mode & 0o777)
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def overrides(data_dir: str) -> dict[str, str]:
    """The settings that the override file in `data_dir` gives the bot (`Settings.load`), as texts. Raises OSError,
    ValueError or RecursionError for a file that is no JSON object: the bot does not use such a file."""
    return {
        name: str(value).strip()
        for name, value in _read(os.path.join(data_dir, OVERRIDE_FILE)).items()
        if name in ALLOWED_CONFIG_KEYS and value is not None and not isinstance(value, (dict, list))
        and (str(value).strip() or name == "TZ_NAME")
    }


def drop_overrides(data_dir: str, values: Mapping[str, str]) -> None:
    """Remove each setting of `values` that the override file has with another value, so that the value in the
    environment is in effect. For the setup program, which runs while the bot does not. Raises as `overrides()`."""
    stored = overrides(data_dir)
    old = {name for name, value in values.items() if stored.get(name, value) != value}
    if old:
        path = os.path.join(data_dir, OVERRIDE_FILE)
        _write(path, {name: value for name, value in _read(path).items() if name not in old})


def follow_primary(data_dir: str) -> None:
    """In each order of models of the override file (MODEL_USE_*), the entry `primary` uses LLM_MODEL again, with no
    model name of its own. For the setup program: such a name is a model of the company that the owner had before."""
    path = os.path.join(data_dir, OVERRIDE_FILE)
    stored, changed = overrides(data_dir), {}
    for use in model_settings.USES:
        name = model_settings.use_key(use)
        with contextlib.suppress(model_settings.NotValid):
            order = model_settings.parse_order(stored.get(name, ""), use)
            text = model_settings.order_text([replace(e, model="") if e.provider == model_settings.PRIMARY else e for e in order])
            if text != model_settings.order_text(order):
                changed[name] = text
    if changed:
        _write(path, {**_read(path), **changed})


def drop_key(data_dir: str, provider: str) -> None:
    """Remove the stored key of `provider`, so that the key in the environment is in effect. For the setup program:
    root cannot read the file through `provider_keys`, which refuses the file of another user. Raises as `overrides()`."""
    path = provider_keys.path(data_dir)
    if os.path.islink(path):
        return  # the bot does not use a link
    stored = _read(path)
    if provider in stored:
        _write(path, {name: entry for name, entry in stored.items() if name != provider})


def _undo(path: str, existed: bool, before: dict[str, Any]) -> bool:
    """Give the override file its content of before the call. False when that did not work."""
    try:
        if existed:
            _write(path, before)
        else:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
    except OSError:
        return False
    return True


def _loaded(data_dir: str, stored_keys: dict[str, str] | None = None, stored_hosts: dict[str, str] | None = None) -> Settings:
    """`Settings.load()` with the data folder of the running settings (and `stored_keys`, `stored_hosts`, see there)."""
    had = os.environ.get("DATA_DIR")
    os.environ["DATA_DIR"] = data_dir
    try:
        return Settings.load(stored_keys=stored_keys, stored_hosts=stored_hosts)
    finally:
        if had is None:
            os.environ.pop("DATA_DIR", None)
        else:
            os.environ["DATA_DIR"] = had


#: The kind of the rows of the old config page of `/panel` (before 2026-11-29), and the key of the row
#: that tells that `move_old_rows()` moved them.
OLD_ROW_KIND = "config_override"
OLD_ROWS_MOVED = "moved_to_override_file"
# The keys of the old rows of each setting: the long key, then the short key of older versions.
# The old start read both, in this order, so the short key won.
_OLD_ROWS: dict[str, tuple[str, str]] = {
    "LLM_MAX_TOKENS": ("llm_max_tokens", "tokens"),
    "INTERJECT_PROBABILITY": ("interject_probability", "interject"),
    "MEMORY_RECENT_FILL": ("memory_recent_fill", "fill"),
    "COST_BUDGET_DAILY": ("cost_budget_daily", "budget"),
}

#: The chance that she joins a talk, as the config page of `/panel` sets it. It is not a row of
#: `TABLE`: `Settings.interject_probability` is `INTERJECT_PROBABILITY` times `INTERJECT_PACE`, so
#: the value of the file is not the value that the bot uses (`change_join_chance()`).
JOIN_CHANCE = Setting("INTERJECT_PROBABILITY", "float", "conversation", 0.0, None, live=True)


def _go_live(ctx: Any, row: Setting, value: Any) -> None:
    """Put `value` into the running settings, with the parts of the bot that keep a copy of it.

    `ctx` is the context of the app (`handlers.core.AppContext`): `llm` (the model client, with its public
    `max_tokens`), `store`, and the workers `proactive` and `follow_up`. A part is None when it does not run.
    """
    ctx.settings = replace(ctx.settings, **{row.field: value})
    if row.key == "LLM_MAX_TOKENS" and ctx.llm is not None:
        ctx.llm.max_tokens = value
    if row.key == "MEMORY_RECENT_FILL" and ctx.store is not None:
        ctx.store.memories.set_recent_fill(value)
    if row.kind == "models" and ctx.llm is not None:
        # The model client builds the models of the new settings; the next call uses them.
        apply = getattr(ctx.llm, "apply_model_settings", None)
        if callable(apply):
            apply(ctx.settings)
    share_settings(ctx)


def share_settings(ctx: Any) -> None:
    """Give the running settings to the workers of her own messages, which keep a copy of them."""
    for worker in (ctx.proactive, ctx.follow_up):
        if worker is not None:
            worker.settings = ctx.settings


def _store(ctx: Any, row: Setting, text: str | None, by: int, expect: Any = None) -> Change:
    """Set (`text`) or remove (None) the override of `row`, then load and check the settings.
    `expect` is the value that the loader must give for `text` (None: the value of `text`)."""
    path = _path(ctx.settings)
    current = getattr(ctx.settings, row.field, None)
    existed = os.path.isfile(path)
    try:
        before = _read(path)
    except (OSError, ValueError) as exc:
        log.warning("Setting not changed key=%s reason=override_file_unreadable error=%s", row.key, type(exc).__name__)
        return Change(False, row.key, current, problem=FILE_UNREADABLE)
    if text is None and row.key not in before:
        # No override to remove: nothing is written, and the running value stays.
        return Change(True, row.key, current, False)
    after = dict(before)
    had_env = os.environ.get(row.key)
    if text is None:
        after.pop(row.key, None)
    else:
        after[row.key] = text
    try:
        _write(path, after)
    except OSError as exc:
        log.warning("Setting not changed key=%s reason=override_file_not_written error=%s", row.key, type(exc).__name__)
        return Change(False, row.key, current, problem=FILE_UNWRITTEN)
    if text is None:
        # The value of the environment from before the file changed this name in this process. With
        # no record the file did not change it (a null in the file, or a name added by hand after
        # the start), and the environment keeps its value.
        base = env_before_override(row.key, had_env)
        if base is None:
            os.environ.pop(row.key, None)
        else:
            os.environ[row.key] = base
    new = _loaded(str(ctx.settings.data_dir))
    value = getattr(new, row.field)
    # A problem that the running settings have also is not from this change (a test environment
    # has no bot token, for example).
    known = set(ctx.settings.validate())
    problems = [problem for problem in new.validate() if problem not in known]
    if not problems and text is not None and value != (_typed(row, text) if expect is None else expect):
        # The loader did not take the value (its own limit is narrower than the limit of the row).
        problems = ["the loader did not take the value"]
    if problems:
        # The same check as the start of the bot: with this value the bot does not start. Undo: the
        # environment first, then the file.
        if had_env is None:
            os.environ.pop(row.key, None)
        else:
            os.environ[row.key] = had_env
        if text is not None and row.key not in before:
            # This call made the override, so its record ends. A removal that is undone keeps the
            # record: the override is in the file again.
            forget_env_before_override(row.key)
        if not _undo(path, existed, before):
            # The file has a value that the start refuses, and it was not put back: a person must look.
            log.error("Setting undo not written key=%s; the override file has a value that the start check refuses", row.key)
            return Change(False, row.key, current, problem="the change was refused, and the override file was not put back")
        log.warning("Setting not changed key=%s reason=not_valid problems=%d", row.key, len(problems))
        return Change(False, row.key, current, problem=problems[0])
    if text is None:
        forget_env_before_override(row.key)
    if row.live:
        _go_live(ctx, row, value)
    # A value of the table is a number, a switch, a choice of the table or a list of topic names:
    # it is not chat text, not free text and not a secret.
    # A model setting has a base URL: the line has only its length.
    log_event(
        log, "Setting changed key=%s value=%s live=%s override=%s by=%s",
        row.key, f"{len(str(value))}_chars" if row.kind in ("models", "text") else value, row.live,
        "set" if text is not None else "removed", by,
    )
    return Change(True, row.key, value, row.live)


def change(ctx: Any, key: str, raw: Any, *, by: int = 0) -> Change:
    """Change the setting `key` to `raw`. `ctx` has `settings`, `llm`, `store`, `proactive` and `follow_up`
    (see `_go_live`). `by` is the user ID of the owner, for the log line."""
    row = BY_KEY.get(str(key).upper())
    if row is None:
        return Change(False, str(key), problem="not a setting of the table")
    text = value_text(row, raw)
    if text is None:
        return Change(False, row.key, getattr(ctx.settings, row.field, None), problem="not a value of this setting")
    return _store(ctx, row, text, by)


#: The problems of `change_key()` that are not from the start check.
NOT_A_PROVIDER = "not a provider"
KEY_FILE_UNREADABLE = "the provider key file cannot be read"
KEY_FILE_UNWRITTEN = "the provider key file cannot be written"


def key_providers(settings: Any) -> tuple[str, ...]:
    """The names of the providers that can have a key from the control app: the providers of the old
    settings (`model_settings.BUILT_IN`), of MODEL_PROVIDERS and of the control app (MODEL_PROVIDERS_APP).
    A text that is not valid gives no provider (`Settings.validate` tells it); the built-in providers can
    still get a key."""
    return (*model_settings.BUILT_IN, *(spec.name for spec in model_settings.provider_specs(settings)))


def change_key(ctx: Any, provider: str, key: str | None, *, by: int = 0) -> Change:
    """Set (`key`) or remove (None) the key of the model provider `provider` in the provider key file
. With no stored key, the provider has the key of the environment again.

    First the checks, and nothing changes: the new settings (`Settings.load()` with the new keys),
    `Settings.validate()` and the plans of the model client with the new key (`build_model_plans`). A change
    that the start check refuses (a removal that leaves no LLM_API_KEY, a fallback key with no
    LLM_FALLBACK_BASE_URL) is not written. Then the commit: the file, the plans, the keys of the client, the
    running settings. An exception in the commit undoes each step (`_undo_key`) and is raised again.
    `value` of the result is None: no result, problem or log line has the key."""
    name = str(provider).lower()
    if name not in key_providers(ctx.settings):
        return Change(False, name[:40], problem=NOT_A_PROVIDER)
    if key is not None:
        problem = provider_keys.key_problem(key)
        if problem:
            return Change(False, name, problem=problem)
    data_dir = str(ctx.settings.data_dir)
    # A key is bound to the host of the base URL of its provider of now.
    now = model_settings.provider_hosts(ctx.settings)
    if key is not None and name not in now:
        return Change(False, name, problem=f"the provider {name} has no base URL, so its key cannot be bound to a host")
    try:
        before, hosts_read, _problems = provider_keys.load_entries(data_dir)
    except provider_keys.NotRead:
        log.warning("Provider key not changed provider=%s reason=key_file_unreadable", name)
        return Change(False, name, problem=KEY_FILE_UNREADABLE)
    if key is None and name not in before:
        # No stored key to remove: nothing is written.
        return Change(True, name, None, False)
    after, hosts = dict(before), provider_keys.bound(before, hosts_read, now)
    if key is None:
        after.pop(name)
        hosts.pop(name, None)
    else:
        after[name] = key
        hosts[name] = now[name]
    # Each check first, with nothing changed: the new settings, the start check and the plans of the new key.
    new = _loaded(data_dir, after, hosts)
    known = set(ctx.settings.validate())
    problems = [problem for problem in new.validate() if problem not in known]
    if problems:
        log.warning("Provider key not changed provider=%s reason=not_valid problems=%d", name, len(problems))
        return Change(False, name, problem=problems[0])
    old = ctx.settings
    settings = replace(
        old, llm_api_key=new.llm_api_key, llm_fallback_api_key=new.llm_fallback_api_key,
        anthropic_api_key=new.anthropic_api_key, provider_keys=new.provider_keys,
    )
    llm = ctx.llm
    build = getattr(llm, "build_model_plans", None)
    install = getattr(llm, "install_model_plans", None)
    set_keys = getattr(llm, "set_keys", None)
    has_plans = callable(build) and callable(install)
    built = build(settings) if has_plans else None
    plans_before = dict(llm.plans) if has_plans else {}
    cache_before = dict(llm.model_cache) if has_plans else {}
    # Then the commit. On an exception, each step goes back on its own, and the exception goes on to the one
    # catch of the request (`control_api.serve`).
    try:
        provider_keys.write(data_dir, after, hosts)
        if has_plans:
            install(settings, built)
        if callable(set_keys):
            set_keys(primary=settings.llm_api_key, fallback=settings.llm_fallback_api_key)
        ctx.settings = settings
        share_settings(ctx)
    except provider_keys.NotWritten as exc:
        _undo_key(ctx, old, data_dir, before, name, exc, plans_before, cache_before, hosts_read)
        log.warning("Provider key not changed provider=%s reason=key_file_not_written error=%s", name, exc)
        return Change(False, name, problem=KEY_FILE_UNWRITTEN)
    except BaseException as exc:
        _undo_key(ctx, old, data_dir, before, name, exc, plans_before, cache_before, hosts_read)
        raise
    log_event(log, "Provider key changed provider=%s key=%s by=%s", name, "set" if key is not None else "removed", by)
    return Change(True, name, None, True)


def _undo_key(
    ctx: Any, old: Any, data_dir: str, before: dict[str, str], name: str, exc: BaseException,
    plans_before: dict[str, Any], cache_before: dict[Any, Any], hosts_before: dict[str, str] | None = None,
) -> None:
    """Put back the state of before a key change that raised `exc` in its commit (`change_key`). Each step
    runs on its own: a step that raises does not stop the others, and its line has only the type of its
    exception. The plans go back when the client has other plan objects than before (by identity).

    The catches of the steps 2 to 4 are broad, by design: they call parts of other objects (the workers, the
    model client) whose errors this module cannot list, and a cleanup must not stop before its last step.
    The exception of the change is raised after this function (`change_key`)."""
    log.error("Provider key not applied provider=%s error=%s; the change is undone", name, type(exc).__name__)
    try:
        provider_keys.write(data_dir, before, hosts_before)
    except provider_keys.NotWritten as err:
        log.error("Provider key undo failed provider=%s step=file error=%s", name, type(err).__name__)
    ctx.settings = old
    try:
        share_settings(ctx)
    except Exception as err:  # a cleanup step, see the docstring
        log.error("Provider key undo failed provider=%s step=share_settings error=%s", name, type(err).__name__)
    set_keys = getattr(ctx.llm, "set_keys", None)
    if callable(set_keys):
        try:
            set_keys(primary=old.llm_api_key, fallback=old.llm_fallback_api_key)
        except Exception as err:  # a cleanup step, see the docstring
            log.error("Provider key undo failed provider=%s step=set_keys error=%s", name, type(err).__name__)
    llm = ctx.llm
    if callable(getattr(llm, "install_model_plans", None)):
        now = llm.plans
        if now.keys() != plans_before.keys() or any(now[use] is not plan for use, plan in plans_before.items()):
            try:
                llm.set_plans(plans_before)
                llm.model_cache = cache_before
            except Exception as err:  # a cleanup step, see the docstring
                log.error("Provider key undo failed provider=%s step=plans error=%s", name, type(err).__name__)


def ordered_in(settings: Any, name: str) -> list[str]:
    """The MODEL_USE_* settings whose order names the provider `name`."""
    found = []
    for key, use in model_settings.USE_KEYS.items():
        # An order that is not valid names no provider (`Settings.validate` tells it).
        with contextlib.suppress(model_settings.NotValid):
            if any(entry.provider == name for entry in model_settings.parse_order(getattr(settings, key.lower(), ""), use)):
                found.append(key)
    return found


def change_provider(
    ctx: Any, name: str, spec: model_settings.ProviderSpec | None, key: str | None = None, *, by: int = 0,
) -> Change:
    """Add or change (`spec`) or remove (None) a provider of the control app (MODEL_PROVIDERS_APP), live.
    `key`: a key to store for it in the provider key file (None: the stored key stays). A removal also removes
    its stored key. `value` of the result is None: no result, problem or log line has the key.

    Refused, with nothing changed: a provider of the environment (MODEL_PROVIDERS; the control app cannot
    change or remove one), a removal while an order names the provider, a new provider over the most
    providers (`model_settings.PROVIDERS_MAX`), and a change that the start check refuses.

    The steps: the override file, then the check of the new settings (`Settings.load()` with the new keys,
    `Settings.validate()`, the plans of the model client), which puts the file back when it refuses. Then the
    commit: the key file, the plans, the running settings. An exception in the commit undoes each step and is
    raised again."""
    try:
        name = model_settings.check_name(str(name))
    except model_settings.NotValid as exc:
        return Change(False, str(name)[:40], problem=str(exc))
    from_env, from_app, problems = model_settings.provider_lists(ctx.settings)
    if problems:
        return Change(False, name, problem=problems[0])
    if any(item.name == name for item in from_env):
        return Change(False, name, problem=f"the provider {name} comes from the environment (MODEL_PROVIDERS); the control app cannot change it")
    current = next((item for item in from_app if item.name == name), None)
    if spec is None:
        if current is None:
            return Change(False, name, problem=NOT_A_PROVIDER)
        users = ordered_in(ctx.settings, name)
        if users:
            return Change(False, name, problem=f"the provider {name} is in the order of {', '.join(users)}; remove it from the order first")
        new_list = [item for item in from_app if item.name != name]
    else:
        if spec.name != name or spec.key_env:
            return Change(False, name, problem="a provider of the control app has its own name and no key_env")
        if current is None and len(model_settings.all_providers(from_env, from_app)) >= model_settings.PROVIDERS_MAX:
            return Change(False, name, problem=f"there are {model_settings.PROVIDERS_MAX} providers; remove one first")
        new_list = [spec if item.name == name else item for item in from_app] + ([spec] if current is None else [])
    if key is not None:
        problem = provider_keys.key_problem(key)
        if problem:
            return Change(False, name, problem=problem)
    text = model_settings.providers_text(new_list)
    data_dir = str(ctx.settings.data_dir)
    path = _path(ctx.settings)
    existed = os.path.isfile(path)
    try:
        before = _read(path)
    except (OSError, ValueError) as exc:
        log.warning("Model provider not changed provider=%s reason=override_file_unreadable error=%s", name, type(exc).__name__)
        return Change(False, name, problem=FILE_UNREADABLE)
    try:
        keys_before, hosts_read, _problems = provider_keys.load_entries(data_dir)
    except provider_keys.NotRead:
        log.warning("Model provider not changed provider=%s reason=key_file_unreadable", name)
        return Change(False, name, problem=KEY_FILE_UNREADABLE)
    keys_after = dict(keys_before)
    hosts_after = provider_keys.bound(keys_before, hosts_read, model_settings.provider_hosts(ctx.settings))
    new_host = model_settings.host_of(spec.base_url, spec.format) if spec is not None else ""
    dropped = False
    if spec is None:
        keys_after.pop(name, None)
        hosts_after.pop(name, None)
    elif key is not None:
        keys_after[name] = key
        hosts_after[name] = new_host
    elif name in keys_after and hosts_after.get(name) != new_host:
        # A base URL on another host does not get the key of the old host: the provider has no key until
        # the owner gives one for the new host.
        keys_after.pop(name)
        hosts_after.pop(name, None)
        dropped = True
    after = dict(before)
    if text:
        after[model_settings.APP_PROVIDERS_KEY] = text
    else:
        after.pop(model_settings.APP_PROVIDERS_KEY, None)
    try:
        _write(path, after)
    except OSError as exc:
        log.warning("Model provider not changed provider=%s reason=override_file_not_written error=%s", name, type(exc).__name__)
        return Change(False, name, problem=FILE_UNWRITTEN)
    # The check, with the new override file and the new keys (the key file is not written yet).
    try:
        new = _loaded(data_dir, keys_after, hosts_after)
        known = set(ctx.settings.validate())
        problems = [problem for problem in new.validate() if problem not in known]
        if not problems and new.model_providers_app != text:
            problems = ["the loader did not take the value"]
    except BaseException:
        _undo(path, existed, before)
        raise
    if problems:
        if not _undo(path, existed, before):
            log.error("Model provider undo not written provider=%s; the override file has a value that the start check refuses", name)
        log.warning("Model provider not changed provider=%s reason=not_valid problems=%d", name, len(problems))
        return Change(False, name, problem=problems[0])
    old = ctx.settings
    settings = replace(old, model_providers_app=new.model_providers_app, provider_keys=new.provider_keys)
    llm = ctx.llm
    build = getattr(llm, "build_model_plans", None)
    install = getattr(llm, "install_model_plans", None)
    has_plans = callable(build) and callable(install)
    plans_before = dict(llm.plans) if has_plans else {}
    cache_before = dict(llm.model_cache) if has_plans else {}
    try:
        built = build(settings) if has_plans else None
        if keys_after != keys_before or hosts_after != hosts_read:
            provider_keys.write(data_dir, keys_after, hosts_after)
        if has_plans:
            install(settings, built)
        ctx.settings = settings
        share_settings(ctx)
    except provider_keys.NotWritten as exc:
        _undo_key(ctx, old, data_dir, keys_before, name, exc, plans_before, cache_before, hosts_read)
        _undo(path, existed, before)
        log.warning("Model provider not changed provider=%s reason=key_file_not_written error=%s", name, exc)
        return Change(False, name, problem=KEY_FILE_UNWRITTEN)
    except BaseException as exc:
        _undo_key(ctx, old, data_dir, keys_before, name, exc, plans_before, cache_before, hosts_read)
        if not _undo(path, existed, before):
            log.error("Model provider undo failed provider=%s step=override_file", name)
        raise
    shown = spec or current
    host = (urlsplit(shown.base_url).hostname or "") if shown.base_url else "default"
    log_event(
        log, "Model provider changed provider=%s action=%s format=%s host=%s headers=%s key=%s by=%s",
        name, "removed" if spec is None else "changed" if current is not None else "added", shown.format, host,
        ",".join(header for header, _value in shown.headers) or "none",
        "removed" if (spec is None and name in keys_before) or dropped else "set" if key is not None else "kept", by,
    )
    return Change(True, name, None, True)


def change_models(ctx: Any, key: str, raw: Any, *, by: int = 0) -> Change:
    """Change a model setting (`MODEL_SETTINGS`) to `raw`: a list of objects or its JSON text, in the form of
    `app/model_settings.py`. None, an empty text or an empty list removes the override: the setting gets the
    value of the environment, and a use with no value has the order of the old settings. The change is
    refused when an order names a provider that is not configured (`Settings.validate`)."""
    row = MODEL_BY_KEY.get(str(key).upper())
    if row is None:
        return Change(False, str(key), problem="not a model setting")
    if raw is None or raw == "" or raw == []:
        return _store(ctx, row, None, by)
    text = model_settings.canonical(row.key, raw)
    if not text:
        return Change(False, row.key, getattr(ctx.settings, row.field, None), problem="not a value of this setting")
    return _store(ctx, row, text, by)


def reset(ctx: Any, key: str, *, by: int = 0) -> Change:
    """Remove the override of `key`: the setting gets the value of the environment, or its default."""
    row = BY_KEY.get(str(key).upper())
    if row is None:
        return Change(False, str(key), problem="not a setting of the table")
    return _store(ctx, row, None, by)


def _join_close(got: float, chance: float) -> bool:
    """True when the loader gives `chance` up to the rounding of a float (a relative 1e-9)."""
    return math.isclose(got, chance, rel_tol=1e-9, abs_tol=1e-12)


def _join_text(chance: float, pace: float) -> tuple[str, float]:
    """The text of `INTERJECT_PROBABILITY` that gives the join chance `chance` with the pace
    `pace`, and the chance that the loader makes from it: the shortest text that gives `chance`
    exactly, else the shortest that gives it up to the rounding of a float (`_join_close`)."""
    if pace <= 0.0:
        return repr(chance), 0.0
    close = None
    for digits in range(1, 18):
        text = f"{chance / pace:.{digits}g}"
        got = min(1.0, float(text) * pace)
        if got == chance:
            return text, got
        if close is None and _join_close(got, chance):
            close = (text, got)
    if close is not None:
        return close
    text = repr(chance / pace)
    return text, min(1.0, float(text) * pace)


def change_join_chance(ctx: Any, chance: float, *, by: int = 0) -> Change:
    """Set the chance that she joins a talk (`Settings.interject_probability`, 0 to 1) as the config
    page of `/panel` gives it. The file gets the `INTERJECT_PROBABILITY` that gives this chance with
    the `INTERJECT_PACE` of now. With a pace of 0 the chance is always 0, so only 0 is taken."""
    if not isinstance(chance, (int, float)) or isinstance(chance, bool) or not 0.0 <= chance <= 1.0:
        return Change(False, JOIN_CHANCE.key, ctx.settings.interject_probability, problem="not a value of this setting")
    pace = float(getattr(ctx.settings, "interject_pace", INTERJECT_PACE_DEFAULT))
    pace = max(0.0, pace if math.isfinite(pace) else INTERJECT_PACE_DEFAULT)
    text, expect = _join_text(float(chance), pace)
    if not _join_close(expect, float(chance)):
        return Change(False, JOIN_CHANCE.key, ctx.settings.interject_probability, problem="the pace does not allow the value")
    return _store(ctx, JOIN_CHANCE, text, by, expect=expect)


def reset_join_chance(ctx: Any, *, by: int = 0) -> Change:
    """Remove the `INTERJECT_PROBABILITY` of the file: the chance of the environment is back."""
    return _store(ctx, JOIN_CHANCE, None, by)


def _old_value(name: str, payload: str) -> float | int:
    """The value of an old row, with the limits that the old start used. Raises ValueError."""
    if name == "LLM_MAX_TOKENS":
        return max(LLM_MAX_TOKENS_MIN, min(LLM_MAX_TOKENS_MAX, int(payload)))
    if name == "MEMORY_RECENT_FILL":
        return max(0, min(MEMORY_RECENT_FILL_MAX, int(payload)))
    value = float(payload)
    if not math.isfinite(value):
        raise ValueError("not a finite number")
    return max(0.0, min(1.0, value)) if name == "INTERJECT_PROBABILITY" else max(0.0, value)


def move_old_rows(store: Any, settings: Settings) -> Settings:
    """At the start: move the values of the `config_override` rows of the old config page into the
    override file, one time. Returns the settings with the moved values.

    A name that the file sets keeps the value of the file (the old start did the same). A value
    that the table refuses stays only in its row. When each row is moved or refused, the row
    `OLD_ROWS_MOVED` is written, and the next start reads no old row again: a later reset in the
    panel stays a reset. If a write fails, nothing marks the move, and the next start tries again.
    The old rows are not deleted."""
    try:
        if store.plans.get(OLD_ROW_KIND, OLD_ROWS_MOVED):
            return settings
        rows = {}
        for name, keys in _OLD_ROWS.items():
            payloads = [str((store.plans.get(OLD_ROW_KIND, key) or {}).get("payload") or "") for key in keys]
            if any(payloads):
                rows[name] = [payload for payload in payloads if payload][-1]
    except sqlite3.Error as exc:
        log.warning("Old setting rows not read error=%s; the next start tries again", type(exc).__name__)
        return settings
    try:
        in_file = set(_read(_path(settings)))
    except (OSError, ValueError) as exc:
        log.warning("Old setting rows not moved reason=override_file_unreadable error=%s", type(exc).__name__)
        return settings
    ctx = SimpleNamespace(settings=settings, store=store, llm=None, proactive=None, follow_up=None)
    moved, kept, refused, failed = [], [], [], []
    for name, payload in rows.items():
        if name in in_file:
            kept.append(name)
            continue
        try:
            value = _old_value(name, payload)
        except ValueError:
            refused.append(name)
            continue
        done = change_join_chance(ctx, value) if name == JOIN_CHANCE.key else change(ctx, name, value)
        if done.ok:
            moved.append(name)
        elif done.problem in (FILE_UNREADABLE, FILE_UNWRITTEN):
            failed.append(name)
        else:
            refused.append(name)
    if not failed:
        try:
            store.plans.put(OLD_ROW_KIND, OLD_ROWS_MOVED, status="done", payload=",".join(moved) or "none")
        except sqlite3.Error as exc:
            log.warning("Old setting rows not marked as moved error=%s; the next start tries again", type(exc).__name__)
    if rows:
        log.info(
            "Old setting rows moved to the override file moved=%s kept_file=%s refused=%s failed=%s",
            ",".join(moved) or "none", ",".join(kept) or "none", ",".join(refused) or "none", ",".join(failed) or "none",
        )
    return ctx.settings


def stored(ctx: Any) -> Settings | None:
    """What `Settings.load()` gives now (the environment and the override file): the settings of
    the next start. None when they cannot be loaded. A page loads them one time and gives the
    result to `pending()` and `stored_value()`."""
    try:
        return _loaded(str(ctx.settings.data_dir))
    except (OSError, ValueError) as exc:
        log.warning("Stored settings not read error=%s", type(exc).__name__)
        return None


def pending(ctx: Any, new: Settings | None) -> tuple[Setting, ...]:
    """The rows whose stored value (`new`, from `stored()`) is not the running value: they wait
    for a restart. Empty when `new` is None."""
    if new is None:
        return ()
    return tuple(
        row for row in TABLE
        if not row.live and getattr(new, row.field) != getattr(ctx.settings, row.field, None)
    )


def stored_value(ctx: Any, row: Setting, new: Settings | None) -> Any:
    """The value of the row after the next start. A live row has its running value: a change of it
    is in effect at once."""
    if row.live or new is None:
        return getattr(ctx.settings, row.field, None)
    return getattr(new, row.field)


@dataclass(frozen=True)
class Applied:
    """A change or a removal for a caller that shows it: the inline pages and the control API.

    `new` is the stored settings after it (from `stored()`; None when they cannot be loaded), so
    the caller does not load them again. `waits` is True when the setting has a stored value that
    is not the running value: it needs a restart."""

    change: Change
    new: Settings | None
    waits: bool


def apply(ctx: Any, key: str, raw: Any = None, *, remove: bool = False, by: int = 0) -> Applied:
    """`change()` (or `reset()` with `remove`), then tell if the setting waits for a restart."""
    done = reset(ctx, key, by=by) if remove else change(ctx, key, raw, by=by)
    new = stored(ctx)
    row = BY_KEY.get(done.key)
    waits = done.ok and row is not None and row in pending(ctx, new)
    return Applied(done, new, waits)


def plain(value: Any) -> Any:
    """A value of a setting for JSON: a list for a tuple, and a sorted list for a set."""
    if isinstance(value, (set, frozenset)):
        return sorted(str(item) for item in value)
    if isinstance(value, (tuple, list)):
        return [str(item) for item in value]
    return value


def fixed_clock(settings: Any) -> str:
    """TZ_OFFSET as a person reads it: UTC+8, UTC-3:30, UTC."""
    minutes = round(float(settings.tz_offset) * 60)
    hours, rest = divmod(abs(minutes), 60)
    return "UTC" + (("+" if minutes > 0 else "-") + str(hours) + (f":{rest:02d}" if rest else "") if minutes else "")


def describe(ctx: Any) -> dict[str, Any]:
    """The table with the values of now, as plain data for JSON: the groups in the order of
    `GROUPS`, each with its rows. A value of the table is a number, a switch, a zone name, a choice or a list of
    topic names: no chat text and no secret."""
    new = stored(ctx)
    in_file = overridden(ctx.settings)
    waiting = {row.key for row in pending(ctx, new)}
    no_effect = replaced(ctx.settings)
    groups = []
    for group in GROUPS:
        rows = []
        for row in TABLE:
            if row.group != group:
                continue
            rows.append({
                "key": row.key, "kind": row.kind, "low": row.low, "high": row.high,
                # The names that a list of a `topics` row can have, as the choices of that row.
                "choices": list(TOPICS) if row.kind == "topics" else list(row.choices),
                "live": row.live, "value": plain(getattr(ctx.settings, row.field, None)),
                "stored": plain(stored_value(ctx, row, new)), "overridden": row.key in in_file,
                "waits": row.key in waiting,
                # The model setting that gives the order now, so this row has no effect; "" for none.
                "replaced_by": no_effect.get(row.key, ""),
                "part": row.part, "under": row.under,
                # What applies while the time zone has no name.
                "fixed": fixed_clock(new or ctx.settings) if row.kind == "text" else "",
            })
        groups.append({"name": group, "settings": rows})
    return {"groups": groups, "waiting": sorted(waiting)}


def replaced(settings: Any) -> dict[str, str]:
    """The rows of the table that have no effect now, each with the model setting that replaces it:
    REPLY_MODEL_ORDER when MODEL_USE_REPLY gives the order of the replies. A panel tells it at the row."""
    return {"REPLY_MODEL_ORDER": "MODEL_USE_REPLY"} if getattr(settings, "model_use_reply", "") else {}


def overridden(settings: Any) -> frozenset[str]:
    """The names of the table that the override file sets now. Empty when the file cannot be read."""
    try:
        data = _read(_path(settings))
    except (OSError, ValueError):
        return frozenset()
    return frozenset(key for key in data if key in BY_KEY)


# Each row must be a name that the override file can set.
assert all(row.key in ALLOWED_CONFIG_KEYS and row.group in GROUPS for row in (*TABLE, *MODEL_SETTINGS))
