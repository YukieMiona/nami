"""Runtime configuration, loaded from environment variables."""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import math
import os
import re
import sys
from dataclasses import dataclass
from datetime import tzinfo
from functools import cached_property
from typing import Any
from urllib.parse import urlsplit

from . import model_settings, provider_keys
from .cost import COST_ALERT_WINDOW_SECONDS, COST_REPLY_RESERVE_MAX, REPLY_KINDS, parse_prices
from .local_time import named_zone, zone_of
from .persona_text import DEFAULT_REACT_LIST, DEFAULT_SELF_LOOK

ALLOWED_CONFIG_KEYS = frozenset({
    # TG_BOT_TOKEN is strictly excluded from persistent override files to guarantee single-source-of-truth Bot ID identity
    "LLM_API_KEY",
    "LLM_API_KEY_REPLY",
    "LLM_API_KEY_VISION",
    "LLM_API_KEY_BACKGROUND",
    "LLM_API_KEY_WORLD",
    "JEV_API_KEY",
    # Active runtime environment keys outside Settings dataclass
    "BOT_LOCALE",
    "UID_ALIASES",
    "HARDWARE_BENCHMARKS_JSON",
    "LOG_DIR",
    "SQL_PROFILE",
    "SQL_PROFILE_SLOW_MS",
    "LLM_BASE_URL",
    "LLM_MODEL",
    "LLM_EFFORT",
    "LLM_REASONING_FIELDS",
    "LLM_TIMEOUT",
    "LLM_TOTAL_TIMEOUT",
    "LLM_IMAGE_TIMEOUT",
    "LLM_MAX_TOKENS",
    "LLM_PENALTY",
    "LLM_THINKING_COOLDOWN",
    "LLM_FALLBACK_BASE_URL",
    "LLM_FALLBACK_MODEL",
    "LLM_FALLBACK_API_KEY",
    "LLM_FALLBACK_COOLDOWN",
    "LLM_PRIMARY_WAIT",
    "BOT_NAMES",
    "SELF_ALIASES",
    "MUTED_NAMES",
    "MUTED_NAMES_ALLOW_SHORT",
    "SELF_LOOK",
    "PERSONA_TONE",
    "OWNER_IDS",
    "ALLOWED_CHAT_IDS",
    "DATA_DIR",
    "HISTORY_WINDOW",
    "HISTORY_CHARS",
    "MEMORY_CHARS",
    "ROSTER_CHARS",
    "MESSAGE_RETENTION",
    "TZ_OFFSET",
    "TZ_NAME",
    "SUMMARY_ENABLED",
    "SUMMARY_CHARS",
    "SUMMARY_KEEP",
    "SUMMARY_MIN_ROWS",
    "SUMMARY_MAX_ROWS",
    "PLANNER_ENABLED",
    "PLANNER_SCHEDULE",
    "PLANNER_MOOD",
    "PLANNER_HOUR",
    "PLANNER_MAX_TOKENS",
    "PLANNER_TICK_SECONDS",
    "PLANNER_DRIFT",
    "PROACTIVE_ENABLED",
    "PROACTIVE_TICK_SECONDS",
    "PROACTIVE_IDLE_SECONDS",
    "PROACTIVE_SELF_COOLDOWN",
    "PROACTIVE_DAILY_CAP",
    "PROACTIVE_THINK_CAP",
    "PROACTIVE_PASS_WAIT",
    "JEV_BASE_URL",
    "CLOSURE_TIMEOUT",
    "CLOSURE_COOLDOWN",
    "CLOSURE_MIN_CONFIDENCE",
    "PROACTIVE_STALE_SECONDS",
    "PROACTIVE_MAX_TOKENS",
    "PROACTIVE_MAX_SEGMENTS",
    "PROACTIVE_CHAT_IDS",
    "PROACTIVE_KIND",
    "PROACTIVE_ALLOW_ANY_CHAT",
    "PROACTIVE_OWNER_DM",
    "PROACTIVE_DM_FOLLOW_UP",
    "PROACTIVE_JEV_GATE",
    "PROACTIVE_OWNER_DM_DAILY_CAP",
    "MEMORY_RECALL",
    "MEMORY_RECENT_FILL",
    "MEMORY_EXTRACT_EVERY",
    "MEMORY_QUIET_SECONDS",
    "MEMORY_MAX_BATCH",
    "PROFILE_REFRESH_EVERY",
    "INTERJECT_PACE",
    "INTERJECT_PROBABILITY",
    "INTERJECT_COOLDOWN",
    "INTERJECT_HOURLY_CAP",
    "INTERJECT_DECAY_STEP",
    "INTERJECT_SEGMENTS_MAX",
    "CHAT_VELOCITY_BURST",
    "REPLY_NECESSITY_ENABLED",
    "REPLY_NECESSITY_SCORE",
    "REPLY_NECESSITY_SOFT_HI",
    "REPLY_PRESSURE_PENDING",
    "FOCUS_WINDOW",
    "AGGREGATE_DELAY",
    "AGGREGATE_MAX",
    "AGGREGATE_MAX_WAIT",
    "DIRECT_COOLDOWN",
    "DIRECT_HOURLY_CAP",
    "VISION_ENABLED",
    "STICKER_ENABLED",
    "STICKER_ANIMATION_CANDIDATES",
    "STICKER_AUTO_CHANCE",
    "STICKER_PICK_LLM",
    "REACTION_ENABLED",
    "REACTION_EMOJI",
    "ACK_REACTION",
    "ACK_REACTIONS",
    "ACK_RULE_EXCLUDE_LAST",
    "ACK_RULE_TYPE_PRIORITY",
    "ACK_RULE_USER_DEDUP",
    "ACK_USER_DEDUP_SECONDS",
    "REPLY_SEGMENTS_MAX",
    "REPLY_SEGMENTS_HARD_MAX",
    "REPLY_MAX_SENTENCES",
    "REPLY_DELAY_ENABLED",
    "REPLY_DELAY_MIN",
    "REPLY_DELAY_MAX",
    "REPLY_DELAY_PER_CHAR",
    "PRE_ACK_TYPING",
    "SEGMENT_DELAY_MIN",
    "SEGMENT_DELAY_MAX",
    "REPLY_WINDOW_SHORT",
    "REPLY_WINDOW_SHORT_CAP",
    "REPLY_WINDOW_LONG",
    "REPLY_WINDOW_LONG_CAP",
    "WELCOME_ENABLED",
    "WELCOME_COOLDOWN",
    "AUTO_UNPIN_ENABLED",
    "AUTO_UNPIN_CHAT_IDS",
    "AUTO_UNPIN_CHANNEL_IDS",
    "AUTO_UNPIN_SWEEP_ON_START",
    "STREAM_ENABLED",
    "STREAM_INTERVAL",
    "COST_PRICES",
    "COST_BUDGET_DAILY",
    "COST_REPLY_RESERVE",
    "COST_GATE",
    "COST_ALERT_ENABLED",
    "COST_ALERT_WINDOW_SECONDS",
    "COST_ALERT_GROUP_TEXT",
    "LOG_LEVEL",
    "FORTUNE_SEED_VERSION",
    "STT_BASE_URL",
    "STT_API_KEY",
    "STT_MODEL",
    "STT_FALLBACK_BASE_URL",
    "STT_FALLBACK_API_KEY",
    "STT_FALLBACK_MODEL",
    "STT_CONNECT_TIMEOUT",
    "STT_TIMEOUT",
    "STT_LANGUAGE",
    "STT_PROMPT",
    "TTS_BASE_URL",
    "TTS_API_KEY",
    "TTS_MODEL",
    "TTS_VOICE",
    "TTS_SSML",
    "TTS_RATE",
    "TTS_PITCH",
    "TTS_JA_BASE_URL",
    "TTS_JA_VOICE",
    "TTS_JA_CUTE",
    "TTS_JA_CALM",
    "VOICE_REPLY_ENABLED",
    "MEMORY_VECTOR_ENABLED",
    "EMBEDDING_BASE_URL",
    "EMBEDDING_API_KEY",
    "EMBEDDING_MODEL",
    "EMBEDDING_TIMEOUT_SECONDS",
    "WATCH_LINKS_ENABLED",
    "TWEET_TEXT_ENABLED",
    "TWEET_TEXT_FALLBACK_ENABLED",
    "REPLY_PROVIDER",
    "REPLY_MODEL_FOR",
    "REPLY_MODEL_ORDER",
    "REPLY_MODEL_STYLE",
    "WORLD_MODEL_PROVIDER",
    "WORLD_MODEL_ORDER",
    "REPLY_MODEL",
    "REPLY_EFFORT",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_WORKSPACE_ID",
    # MODEL_PROVIDERS is not here: the endpoints and the names of their key variables come from the
    # environment only, so the override file cannot send a key to another address.
    "MODEL_USE_REPLY",
    "MODEL_USE_BACKGROUND",
    "MODEL_USE_WORLD",
    "MODEL_USE_VISION",
    "TOOLS_ENABLED",
    "SEARXNG_BASE_URL",
    "SEARCH_BACKUP_ENABLED",
    "DIARY_ENABLED",
    "DIARY_EVENING_ENABLED",
    "REMINDERS_ENABLED",
    "HOBBY_ENABLED",
    "HOBBY_PER_DAY",
    "OWNER_CLOSENESS",
    "COCOA_ENABLED",
    "REPORT_BUG_ENABLED",
    "SELF_ACROSS_CHATS",
    "DEBUG_TOPICS",
    "DEBUG_TEXT",
    "DIARY_DIR",
    "EMBEDDING_DIMS",
    "EMBEDDING_QUERY_PREFIX",
    "EMBEDDING_BACKFILL_INTERVAL",
})


def extract_bot_id(token: str) -> int | None:
    """Extract numeric bot ID prefix from Telegram bot token (e.g. '123456789:ABC...')."""
    if not token or ":" not in token:
        return None
    prefix = token.split(":", 1)[0].strip()
    try:
        val = int(prefix)
        return val if val > 0 else None
    except ValueError:
        return None


def _str(name: str, default: str = "", *, allow_empty: bool = False) -> str:
    raw = os.environ.get(name)
    if raw is None:
        return default
    val = raw.strip()
    if not val and not allow_empty:
        return default
    return val


log = logging.getLogger(__name__)


def default_stt_model(base_url: str) -> str:
    """The speech-to-text model for an endpoint when the owner set none. OpenAI itself has no `whisper-large-v3`, and it
    stops `whisper-1` on 2027-02-26."""
    try:
        host = urlsplit(base_url.strip()).hostname
    except ValueError:
        host = None
    return "gpt-transcribe" if host == "api.openai.com" else "whisper-large-v3"


#: The model of a bot with no LLM_BASE_URL and no LLM_MODEL.
DEFAULT_LLM_BASE_URL = "https://api.deepseek.com"
DEFAULT_LLM_MODEL = "deepseek-flash"


class EnvFileNotRead(ValueError):
    """The env file cannot be read. The message has no value of the file."""


def _quoted_value(value: str) -> tuple[str, str] | None:
    """The text in the quotes at the start of `value`, and the text after the closing quote. In double quotes, a
    backslash escapes `"` and `\\`, as in Docker Compose. None: no quote at the start, or no closing quote."""
    if value[:1] == "'":
        end = value.find("'", 1)
        return (value[1:end], value[end + 1:]) if end > 0 else None
    if value[:1] != '"':
        return None
    out: list[str] = []
    k = 1
    while k < len(value):
        char = value[k]
        if char == "\\" and value[k + 1:k + 2] in ('"', "\\"):
            out.append(value[k + 1])
            k += 2
            continue
        if char == '"':
            return "".join(out), value[k + 1:]
        out.append(char)
        k += 1
    return None


def read_env_file(path: str) -> dict[str, str]:
    """The `NAME=value` lines of an env file, in the format of `.env.example` and of Docker Compose: one
    setting on a line, `#` starts a comment line, and `export` and blanks in front of a name are accepted. A
    value in matching single or double quotes loses the quotes and the text after the closing quote (a
    ` # comment`); in double quotes, `\\"` and `\\\\` are a quote and a backslash. Other text after the closing quote
    raises EnvFileNotRead with the name only. In a value with no quotes, ` #` starts a comment. Unlike Docker
    Compose, the bot does not expand `\\n` or `${VAR}`. A line with no `=` or with a name that is
    not a variable name is left out. No file: an empty dict. Raises EnvFileNotRead when the file is not UTF-8
    text (PowerShell `Out-File` writes UTF-16) or cannot be read."""
    values: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8-sig") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return values
    except UnicodeDecodeError:
        raise EnvFileNotRead(f"{os.path.basename(path)} is not UTF-8 text; save it as UTF-8") from None
    except OSError as exc:
        raise EnvFileNotRead(f"{os.path.basename(path)} cannot be read ({type(exc).__name__})") from None
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        name, _, value = text.partition("=")
        name = re.sub(r"^export\s+", "", name.strip())
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            continue
        quoted = _quoted_value(value.strip())
        if quoted is None:
            values[name] = re.split(r"\s+#", value.strip(), maxsplit=1)[0].strip()
            continue
        inner, rest = quoted
        if rest.strip() and not rest.strip().startswith("#"):
            # The key only: the value can be a secret.
            raise EnvFileNotRead(f"{os.path.basename(path)}: the value of {name} has text after its closing quote")
        values[name] = inner
    return values


def load_env_file(path: str = ".env") -> tuple[list[str], list[str]]:
    """Put each setting of the env file at `path` into the environment of the process, only when the
    environment does not have that name: a variable of the environment wins over the file. A start with
    no Docker then needs no shell step to read `.env`. The Docker image has no `.env` (`.dockerignore`), so a
    container gets its settings from `env_file` as before. Gives the names that the file set, and the problems
    of the file (texts with no value): the start logs each one as a `Configuration error` and exits with 2."""
    try:
        values = read_env_file(path)
    except EnvFileNotRead as exc:
        return [], [str(exc)]
    added = []
    for name, value in values.items():
        if name not in os.environ:
            os.environ[name] = value
            added.append(name)
    return added, []


# The override file writes its values into the environment of the process (`Settings.load`). For
# each name, this keeps the value that the environment had before the first override (None: the
# name was not set), so that the removal of an override can give the name that value again.
_ENV_BEFORE_OVERRIDE: dict[str, str | None] = {}


def env_before_override(name: str, now: str | None) -> str | None:
    """The value of `name` in the environment from before the override file changed it. A name that
    the file did not change in this process has the value of now (`now`)."""
    return _ENV_BEFORE_OVERRIDE.get(name, now)


def forget_env_before_override(name: str) -> None:
    """End the record of `name`: its override is gone, and the environment has its own value again."""
    _ENV_BEFORE_OVERRIDE.pop(name, None)


# Settings are read before logging is set up. A rejected number is kept here, and
# `Settings.log_rejected()` writes one WARN line for each after `setup_logging`.
# Only number settings call `_rejected`, so the given value is no secret.
_REJECTED: list[tuple[str, str, object, str]] = []
_REJECTED_MAX = 256


def _rejected(name: str, raw: str, default: object, reason: str) -> None:
    if len(_REJECTED) < _REJECTED_MAX:
        _REJECTED.append((name, raw, default, reason))


# The start of the example values that people leave in a copied settings file.
# A real Telegram token or API key never starts with one of these.
_PLACEHOLDER_STARTS = ("123456:abc-def", "sk-xxxx", "sk-...", "xxxx", "your_", "your-", "changeme", "<")


def _is_placeholder(value: str) -> bool:
    """True if a secret still has a known example shape. The value is never logged."""
    return value.strip().lower().startswith(_PLACEHOLDER_STARTS)


def _bounds(min_val: object, max_val: object) -> str:
    lo = "-inf" if min_val is None else min_val
    hi = "inf" if max_val is None else max_val
    return f"allowed {lo}..{hi}"


def _int(
    name: str,
    default: int,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    raw = _str(name)
    if not raw:
        return default
    try:
        val = int(raw)
    except (ValueError, TypeError):
        _rejected(name, raw, default, "not an integer")
        return default
    if (min_val is not None and val < min_val) or (max_val is not None and val > max_val):
        _rejected(name, raw, default, _bounds(min_val, max_val))
        return default
    return val


def _float(
    name: str,
    default: float,
    *,
    min_val: float | None = None,
    max_val: float | None = None,
    allow_non_finite: bool = False,
) -> float:
    raw = _str(name)
    if not raw:
        return default
    try:
        val = float(raw)
    except (ValueError, TypeError):
        _rejected(name, raw, default, "not a number")
        return default
    # Reject nan, inf and -inf unless explicitly allowed.
    if not allow_non_finite and not math.isfinite(val):
        _rejected(name, raw, default, "not finite")
        return default
    if (min_val is not None and val < min_val) or (max_val is not None and val > max_val):
        _rejected(name, raw, default, _bounds(min_val, max_val))
        return default
    return val


def _bool(name: str, default: bool) -> bool:
    raw = _str(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _csv(name: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in _str(name).split(",") if p.strip())


def _emoji_list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """A list of emojis, accepted with either commas or spaces as separators."""
    raw = _str(name)
    if not raw:
        return default
    parts = [p for chunk in raw.split(",") for p in chunk.split()]
    return tuple(p for p in parts if p)


# Automatic ACK reaction on a mention or reply, sent before the model runs.
# Off by default (2026-11-08): she reacts only when she chooses to, with
# [[react:...]] in her reply; the typing indicator shows that she is answering.
# ACK_REACTION (space- or comma-separated emojis from REACTION_EMOJI) turns it on.
ACK_REACTIONS_DEFAULT: tuple[str, ...] = ()

# ACK emoji selection rule flags: falls back to random selection if all are disabled.
# Cooldown window in seconds before repeating the same ACK for a user; 0 disables deduplication.
ACK_USER_DEDUP_SECONDS_DEFAULT = 60
ACK_USER_DEDUP_SECONDS_MAX = 3600

# LLM single generation token upper bounds and operational ranges.
LLM_MAX_TOKENS_DEFAULT = 1024
LLM_MAX_TOKENS_MIN = 64
LLM_MAX_TOKENS_MAX = 16384
LLM_EFFORT_DEFAULT = "low"
LLM_PENALTY_DEFAULT = 0.4

# The values of REPLY_MODEL_STYLE. "off" (also an empty value): no style prompt. Each other
# name is the file prompts/en/reply_style_<name>.txt.
#: The styles of her Japanese voice, each with the words that select it in `/say`. The first is the default.
JA_STYLES: dict[str, tuple[str, ...]] = {"cute": ("cute", "可爱"), "calm": ("calm", "平静")}
REPLY_MODEL_STYLES = ("off", "examples")

# Cooldown triggered when model yields reasoning without response body, temporarily suppressing thinking tokens.
LLM_THINKING_COOLDOWN_MAX = 3600

# The cooldown in seconds in which requests go to the fallback first. 0, the
# default: no cooldown; each request tries the primary first (2026-11-13).
LLM_FALLBACK_COOLDOWN_DEFAULT = 0
LLM_FALLBACK_COOLDOWN_MAX = 3600
# LLM_PRIMARY_WAIT: the seconds that the primary has to start its answer when the
# fallback can be used. Range: this minimum to LLM_TIMEOUT; default: LLM_TIMEOUT.
LLM_PRIMARY_WAIT_MIN = 3.0

# Welcome message template. Only the first newcomer is welcomed within cooldown window.
WELCOME_COOLDOWN_MAX = 86400

# Maximum candidate pool size for animation replies; 0 disables animation sending.
STICKER_ANIMATION_CANDIDATES_MAX = 10

# Autonomous sticker probability (0.0 to 1.0); 0 sends stickers only on explicit prompt directive.
STICKER_AUTO_CHANCE_DEFAULT = 0.15

# Pacing tuning multiplier (节奏总闸调谐系数): scales interjection probability, segments, and cooldown intervals (1.0 leaves default untouched).
INTERJECT_PACE_DEFAULT = 0.6

# Cost limit alert: dispatches private notifications to owners; warns in chat when COST_GATE=on.
# Rate limiting cooldown window per group in seconds; 0 disables rate limiting.
COST_ALERT_WINDOW_SECONDS_MAX = 86400
# The default window (COST_ALERT_WINDOW_SECONDS) is in app/cost.py, with the alert.


def _name_list(name: str) -> tuple[str, ...]:
    """A list of names, accepted with either commas or spaces as separators.

    Names shorter than two characters are dropped unless the list opts in
    through MUTED_NAMES_ALLOW_SHORT. In Chinese one character sits inside far
    more words than it names people, and a muted name removes whole memories
    and whole members from the prompt, so a single character does far more
    harm than the person it was meant for.
    """
    raw = _str(name)
    parts = [p for chunk in raw.split(",") for p in chunk.split()]
    names = tuple(p for p in parts if p)
    if _bool("MUTED_NAMES_ALLOW_SHORT", False):
        return names
    short = [p for p in names if len(p) < 2]
    if short:
        print(
            "MUTED_NAMES 忽略了单字名："
            + "、".join(short)
            + "。中文单字会连带屏蔽大量无关记忆与群友，确需使用时设 MUTED_NAMES_ALLOW_SHORT=1",
            file=sys.stderr,
        )
    return tuple(p for p in names if len(p) >= 2)


def _ids(name: str) -> frozenset[int]:
    out: set[int] = set()
    for chunk in _csv(name):
        try:
            out.add(int(chunk))
        except ValueError:
            continue
    return frozenset(out)


# Admission wildcard flag. Set to * to permit all group chats for diagnostic needs.
ALLOWED_CHAT_IDS_WILDCARD = "*"


def _allow_any(name: str) -> bool:
    """Check whether configuration contains admission wildcard '*'."""
    return ALLOWED_CHAT_IDS_WILDCARD in _csv(name)


# Fallback fill count for zero-correlation queries, bounded between 1 and 20.
MEMORY_RECENT_FILL_DEFAULT = 1
MEMORY_RECENT_FILL_MAX = 20


def recent_fill_from_env() -> int:
    """MEMORY_RECENT_FILL, the one reader of it: `Settings.load` and a Store built with no value
    (scripts, tests). A value outside 0 to MEMORY_RECENT_FILL_MAX is rejected, and the default is
    used (one WARN line at the start, `Settings.log_rejected`)."""
    return _int("MEMORY_RECENT_FILL", MEMORY_RECENT_FILL_DEFAULT, min_val=0, max_val=MEMORY_RECENT_FILL_MAX)


@dataclass(frozen=True)
class Settings:
    """Immutable snapshot of the process configuration."""

    tg_bot_token: str = dataclasses.field(repr=False)
    llm_api_key: str = dataclasses.field(repr=False)
    llm_base_url: str
    llm_model: str
    llm_effort: str
    # False: the primary sends no `effort` and no `thinking` field, for an endpoint that refuses them
    # with HTTP 400 (an OpenCode model such as muse).
    llm_reasoning_fields: bool
    llm_timeout: float
    llm_total_timeout: float
    # Generation token upper bound reserving adequate budget for reasoning thinking phases.
    llm_max_tokens: int
    llm_penalty: float
    # Thinking cooldown in seconds after empty response from budget exhaustion.
    llm_thinking_cooldown: int
    # Secondary provider failover target invoked when primary provider encounters repeated errors.
    # Secondary provider is considered unconfigured if any of the three settings is empty.
    llm_fallback_base_url: str
    llm_fallback_model: str
    llm_fallback_api_key: str = dataclasses.field(repr=False)
    # Seconds in which requests go to the fallback first; 0: none, each request tries the primary first.
    llm_fallback_cooldown: int
    # A key for each use of the primary model (empty: LLM_API_KEY). The groups are in app/llm.py USE_GROUPS.
    llm_api_key_reply: str = dataclasses.field(repr=False)
    llm_api_key_vision: str = dataclasses.field(repr=False)
    llm_api_key_background: str = dataclasses.field(repr=False)
    llm_api_key_world: str = dataclasses.field(repr=False)

    bot_names: tuple[str, ...]
    self_names: tuple[str, ...]
    muted_names: tuple[str, ...]
    self_look: str
    persona_tone: str
    owner_ids: frozenset[int]
    # Allowed group chat IDs. Empty set rejects all group events fail-closed.
    allowed_chat_ids: frozenset[int]
    # All group chats are admitted when ALLOWED_CHAT_IDS equals "*".
    allow_any_chat: bool
    data_dir: str

    history_window: int
    memory_recall: int
    memory_recent_fill: int
    memory_extract_every: int
    memory_quiet_seconds: int
    memory_max_batch: int
    profile_refresh_every: int

    interject_pace: float
    interject_probability: float
    interject_cooldown: int
    interject_hourly_cap: int
    interject_decay_step: int
    interject_segments_max: int
    chat_velocity_burst: int
    reply_necessity_enabled: bool
    reply_necessity_score: int
    reply_necessity_soft_hi: int
    reply_pressure_pending: int
    focus_window: float
    aggregate_delay: float
    aggregate_max: int
    aggregate_max_wait: float
    direct_cooldown: int
    direct_hourly_cap: int

    history_chars: int
    memory_chars: int
    roster_chars: int
    retention: int
    tz_offset: float
    tz_name: str

    # Flag controlling whether trimmed historical dialogue is condensed into prompt summaries.
    summary_enabled: bool
    summary_chars: int
    summary_keep: int
    summary_min_rows: int
    summary_max_rows: int

    # Switch governing schedule and mood curve generation workers.
    planner_enabled: bool
    planner_schedule: bool
    planner_mood: bool
    # Daily schedule planning hour in local time, defaulting to 04:00.
    planner_hour: int
    planner_max_tokens: int
    # Interval in seconds between periodic schedule inspection ticks.
    planner_tick_seconds: int
    # Probability of drift variation applied to planned daily schedules.
    planner_drift: float

    # Proactive engagement switch enabling autonomous messages during silence; defaults to off.
    proactive_enabled: bool
    # Polling interval in seconds between proactive engagement ticks.
    proactive_tick_seconds: int
    # Silence threshold in seconds required to trigger autonomous message generation.
    proactive_idle_seconds: int
    # Minimum cooldown in seconds since the bot's most recent outbound utterance.
    proactive_self_cooldown: int
    # Jev gives the hint that an exchange ended. Empty key: local rules give it.
    jev_api_key: str = dataclasses.field(repr=False)
    jev_base_url: str
    closure_timeout: float
    # How long she keeps the hint, and the confidence that it needs.
    closure_cooldown: int
    closure_min_confidence: float
    # Daily cap on autonomous messages per group; 0 indicates unlimited.
    proactive_daily_cap: int
    # Model calls per chat per day to think about speaking; most end in [[pass]].
    proactive_think_cap: int
    # Seconds to wait after she chooses not to speak, before she looks again.
    proactive_pass_wait: int
    # Inactivity timeout in seconds beyond which proactive messages are withheld.
    proactive_stale_seconds: int
    # Maximum token budget allocated to proactive message generation.
    proactive_max_tokens: int
    # Maximum message segment count produced by proactive generation.
    proactive_max_segments: int
    # Whitelisted chat ID set permitted for proactive engagement; empty matches allowed chats.
    proactive_chat_ids: frozenset[int]
    # LLM call categorization label utilized in telemetry accounting tables.
    proactive_kind: str
    # Flag permitting proactive messages when ALLOWED_CHAT_IDS equals wildcard "*".
    proactive_allow_any_chat: bool

    vision_enabled: bool
    sticker_enabled: bool
    sticker_animation_candidates: int
    sticker_auto_chance: float
    # Flag enabling LLM sticker selection; False utilizes local scoring rules.
    sticker_pick_llm: bool
    reaction_enabled: bool
    reaction_emoji: tuple[str, ...]
    ack_reactions: tuple[str, ...]
    ack_rule_exclude_last: bool
    ack_rule_type_priority: bool
    ack_rule_user_dedup: bool
    ack_user_dedup_seconds: int
    reply_segments_max: int
    # Hard cap on outbound message count per response turn, including stickers.
    reply_segments_hard_max: int
    # Maximum sentence count per outbound segment; 0 indicates no restriction.
    reply_max_sentences: int
    # Simulated typing delay computed proportionally from text length and clamped within [min, max].
    reply_delay_enabled: bool
    reply_delay_min: float
    reply_delay_max: float
    reply_delay_per_char: float
    # Immediate typing status dispatched upon mention without waiting for queue flush.
    pre_ack_typing: bool
    # Delay interval range in seconds between sequential outbound segment transmissions.
    segment_delay_min: float
    segment_delay_max: float
    # Rate limiting thresholds capping message frequencies over short and long windows.
    reply_window_short: int
    reply_window_short_cap: int
    reply_window_long: int
    reply_window_long_cap: int
    welcome_enabled: bool
    welcome_cooldown: int

    auto_unpin_enabled: bool
    auto_unpin_chat_ids: frozenset[int]
    auto_unpin_channel_ids: frozenset[int]
    auto_unpin_sweep_on_start: bool

    stream_enabled: bool
    stream_interval: float

    cost_prices: dict[str, tuple[float, float, float]]
    cost_budget_daily: float
    # The share of cost_budget_daily that only replies can use; the background jobs stop at the rest.
    cost_reply_reserve: float
    cost_gate: str
    cost_alert_enabled: bool
    cost_alert_window_seconds: int
    # "": the text of the locale catalog (`cost_alert_group`) in the language of the chat.
    cost_alert_group_text: str

    log_level: str
    log_dir: str
    fortune_seed_version: str

    # Speech-to-Text (STT) and Text-to-Speech (TTS) configuration
    stt_base_url: str = ""
    stt_api_key: str = dataclasses.field(default="", repr=False)
    stt_model: str = "whisper-large-v3"
    stt_fallback_base_url: str = ""
    stt_fallback_api_key: str = dataclasses.field(default="", repr=False)
    stt_fallback_model: str = ""
    stt_connect_timeout: float = 3.0
    stt_timeout: float = 15.0
    stt_language: str = ""
    stt_prompt: str = ""
    tts_base_url: str = ""
    tts_api_key: str = dataclasses.field(default="", repr=False)
    tts_model: str = "tts-1"
    tts_voice: str = "alloy"
    tts_ssml: bool = False
    tts_rate: str = ""
    tts_pitch: str = ""
    # The engine of her Japanese voice (`speech.synthesize_ja`), its default style and the voice of each style.
    tts_ja_base_url: str = ""
    tts_ja_voice: str = "cute"
    tts_ja_cute: str = "nami-cute [lively, playful, natural conversation]"
    tts_ja_calm: str = "nami-cute 静かに、やさしく、落ち着いて、友だちに話すように。"
    # She can answer with a voice message, or start one, when she wants to (app/voice.py).
    voice_reply_enabled: bool = False
    # Seconds that the primary has to start its answer when the fallback can be used.
    llm_primary_wait: float = 60.0
    # Seconds that one attempt of a request with an image part may take (LLM_IMAGE_TIMEOUT).
    llm_image_timeout: float = 60.0

    # Vector embedding memory retrieval
    memory_vector_enabled: bool = False
    embedding_base_url: str = ""
    embedding_api_key: str = dataclasses.field(default="", repr=False)
    embedding_model: str = "bge-small-zh-v1.5"
    embedding_timeout_seconds: float = 2.0
    # Download and watch the start of a shared Bilibili video before commenting.
    watch_links_enabled: bool = False
    # Read the text of a shared post on X from X's own embed endpoint (publish.x.com).
    tweet_text_enabled: bool = False
    # When X gives nothing, ask api.fxtwitter.com (a third party; it gets the address of the post).
    tweet_text_fallback_enabled: bool = False
    # The model of the direct replies. "": the primary. "anthropic": the Anthropic
    # Messages API answers a direct reply first; on a failure the primary answers it.
    reply_provider: str = ""
    # What the reply model writes. "direct": the direct replies only. "all": also the
    # replies where she joins and the messages that she starts herself; then the lines of a chat go
    # to that provider also when no member called her.
    reply_model_for: str = "direct"
    # first: the reply model writes, and the primary answers when it fails. second: the primary
    # writes, and the reply model answers when the primary fails (before the fallback).
    reply_model_order: str = "first"
    # A style prompt that the Anthropic reply model adds to the system prompt of a reply.
    # "off": none. Another name of REPLY_MODEL_STYLES: the file prompts/en/reply_style_<name>.txt.
    reply_model_style: str = "off"
    # The model of her world visits. "": the primary. "anthropic": the reply model
    # (REPLY_MODEL, ANTHROPIC_API_KEY) answers each world call first; on a failure the primary does.
    world_model_provider: str = ""
    # WORLD_MODEL_ORDER=second: the primary answers each call of a visit first, and the reply model only when
    # the primary fails or is in its cooldown (before the fallback). first: the reply model first.
    world_model_order: str = "first"
    # The model of REPLY_PROVIDER. Empty: claude-haiku-5-5 (2026-11-16).
    reply_model: str = ""
    # The effort of the reply model: low, medium, high, xhigh or max.
    reply_effort: str = "low"
    anthropic_api_key: str = dataclasses.field(default="", repr=False)
    # The workspace of a key that is not scoped to one (header anthropic-workspace-id).
    anthropic_workspace_id: str = ""
    # The model providers and the models of each use (`app/model_settings.py`): JSON texts.
    # MODEL_PROVIDERS: the endpoints that are not from the old settings, each with the NAME of the
    # variable that holds its key; from the environment only, not from the override file.
    # MODEL_USE_*: the models of one use in their order; empty: the
    # order of the old settings (REPLY_PROVIDER, REPLY_MODEL_ORDER, WORLD_MODEL_PROVIDER, WORLD_MODEL_ORDER).
    model_providers: str = ""
    # MODEL_PROVIDERS_APP: the providers that the owner added in the control app, with no key_env;
    # from the override file only (`Settings.load`), so that the variable of the environment cannot add one.
    model_providers_app: str = ""
    model_use_reply: str = ""
    model_use_background: str = ""
    model_use_world: str = ""
    model_use_vision: str = ""
    # Model tools in a reply: web_search and read_page (2026-11-07).
    tools_enabled: bool = False
    # Self-hosted SearXNG with JSON output (ops/searxng). Empty: no web_search.
    searxng_base_url: str = ""
    # When SearXNG gives no result, ask api.keenable.ai (a third party; it gets and logs the search words).
    search_backup_enabled: bool = False
    # Her diary: a write_diary tool she uses when she wants to (2026-11-07).
    diary_enabled: bool = False
    # With the diary on: one time each evening, in her own time, she can write the day's entry.
    diary_evening_enabled: bool = True
    # Her own notes for a later time: a set_reminder tool.
    reminders_enabled: bool = False
    # Her free-time job: one small real activity, a few times a day.
    hobby_enabled: bool = False
    hobby_per_day: int = 3
    # The control app: a JSON API for an owner on a local port. 0: no server.
    panel_port: int = 0
    # The address that the server listens on. In a container, 0.0.0.0 lets a tunnel container reach it.
    panel_host: str = "127.0.0.1"
    # The companion API (app/handlers/companion.py): an owner talks to her in another app. 0: off.
    companion_port: int = 0
    companion_host: str = "127.0.0.1"
    companion_key: str = dataclasses.field(default="", repr=False)
    companion_mark: str = dataclasses.field(default="", repr=False)
    companion_owner_id: int = 0
    # The public HTTPS address of the control app (a tunnel or a reverse proxy leads to PANEL_PORT).
    panel_url: str = ""
    # In an owner's private chat she is closer and more at ease (2026-11-10).
    owner_closeness: bool = False
    # A make_cocoa tool; she makes herself a cup of hot cocoa when she wants one.
    cocoa_enabled: bool = False
    # A report_bug tool: she tells the owners about a bug in a direct message.
    report_bug_enabled: bool = False
    # One Nami across her chats: a reply also gets what she saw and said in her
    # other allowed chats in the last 24 hours (2026-11-10).
    self_across_chats: bool = False
    # Folder for the diary files; empty: <DATA_DIR>/diary.
    diary_dir: str = ""
    # Names of the sticker sets that she uses; empty: each sticker that she collected.
    sticker_sets: tuple[str, ...] = ()
    # The debug log (app/trace.py): the topics that write DEBUG lines, and if a line can hold chat text
    # (2026-11-11: a DEBUG line shows the text by default).
    debug_topics: tuple[str, ...] = ()
    debug_text: bool = True
    # (old chat ID, new chat ID) of each group that became a supergroup, from the database
    # (`group_moves.with_moves`), not from the environment.
    moved_groups: tuple[tuple[int, int], ...] = ()
    # The groups of `allowed_chat_ids` that an owner added her to and that ALLOWED_CHAT_IDS does not name. They come
    # from the database (`group_moves.with_added`).
    added_groups: frozenset[int] = frozenset()
    # Her own room: the tools room_look and room_change.
    room_enabled: bool = False
    # Folder for the room file; empty: <DATA_DIR>/room.
    room_dir: str = ""
    # Her own time in her world of blocks: visits that she makes by her own
    # choice, in her waking hours. The gap is the least time between two visits (a random part
    # of up to half of it is added), and each visit has at most the given number of actions.
    world_enabled: bool = False
    # Folder for the visit record and terrain; empty: <DATA_DIR>/world.
    world_dir: str = ""
    # Not empty: her visits go to a real game, through the socket of `ops/world-body/supervisor.py`, to the world with this name
    # (the `generation` of its config). Only the environment sets them.
    world_body_socket: str = ""
    world_body_generation: str = ""
    world_gap_minutes: int = 30
    world_visits_per_day: int = 24
    world_steps_per_visit: int = 12
    # Her own phone: turns on the phone through ADB and the Portal app. Off by default; an
    # empty serial is off too. Each turn has at most `phone_steps` actions. The packages that she must not
    # have in front (empty: app.phone_time.DEFAULT_BLOCKED_PACKAGES).
    phone_enabled: bool = False
    phone_adb_serial: str = ""
    phone_steps: int = 12
    phone_blocked_packages: tuple[str, ...] = ()
    # Keep the first N values of each vector (0 = all). Qwen3-Embedding: 256.
    embedding_dims: int = 0
    # Text put before a query, not before a stored memory. Qwen3-Embedding needs
    # an instruction; "\n" in the setting becomes a line break.
    embedding_query_prefix: str = ""
    # Seconds between steady backfill steps for memories without a vector (0 = off).
    embedding_backfill_interval: float = 0.0
    # She may write first in an owner's private chat. Off by default.
    proactive_owner_dm: bool = False
    # In an active private conversation, one more line 30 to 90 seconds after her reply.
    proactive_dm_follow_up: bool = False
    # Jev reads the end of a group before the model call of her own message there.
    proactive_jev_gate: bool = False
    # Her first messages in each owner's private chat per day (1 ~ 5).
    proactive_owner_dm_daily_cap: int = 1

    # The keys of `<DATA_DIR>/provider_keys.json` by provider name (`app/provider_keys.py`). The keys
    # of `primary`, `fallback` and `anthropic` are also in their fields above. Not in the repr.
    provider_keys: tuple[tuple[str, str], ...] = dataclasses.field(default=(), repr=False)

    # Configuration provenance tracking (OPT-05)
    config_sources: dict[str, str] = dataclasses.field(default_factory=dict)
    config_warnings: tuple[str, ...] = ()
    bot_id: int | None = None

    @staticmethod
    def log_rejected() -> int:
        """Write one WARN line for each number setting that the last `load` rejected."""
        rejected = list(_REJECTED)
        _REJECTED.clear()
        for name, raw, default, reason in rejected:
            log.warning(
                "Setting ignored name=%s given=%r reason=%s; the default %r is used",
                name,
                raw[:40],
                reason,
                default,
            )
        return len(rejected)

    def warnings(self) -> list[str]:
        """The setting problems that do not stop the start: the override file (`config_warnings`) and settings
        that have no effect. `app/main.py` writes one WARN line for each."""
        out = list(self.config_warnings)
        if self.proactive_owner_dm and not self.owner_ids:
            out.append("PROACTIVE_OWNER_DM=true has no effect: OWNER_IDS is empty, so no private chat of an owner is known")
        if self.phone_adb_serial and not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", self.phone_adb_serial):
            out.append("PHONE_ADB_SERIAL has a character that is not a letter, a digit or . _ : -, so the phone is off")
        bad = [p for p in self.phone_blocked_packages if not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", p)]
        if bad:
            out.append(f"PHONE_BLOCKED_PACKAGES has {len(bad)} value(s) that are not package names; they are not used")
        return out

    def feature_names(self) -> tuple[list[str], list[str]]:
        """Short names of the features that are on and off, from the loaded settings."""
        states = (
            ("web_search", bool(self.tools_enabled and self.searxng_base_url)),
            ("speech_to_text", bool(self.stt_base_url)),
            ("embeddings", bool(self.memory_vector_enabled and self.embedding_base_url)),
            ("vision", bool(self.vision_enabled)),
            ("stickers", bool(self.sticker_enabled)),
            ("planner", bool(self.planner_enabled)),
            ("diary", bool(self.diary_enabled)),
            ("cocoa", bool(self.cocoa_enabled)),
            ("report_bug", bool(self.report_bug_enabled)),
            ("voice_reply", bool(self.voice_reply_enabled and self.tts_ja_base_url)),
            ("room", bool(self.room_enabled)),
            ("world", bool(self.world_enabled)),
            ("hobby", bool(self.hobby_enabled and self.searxng_base_url)),
            ("proactive", bool(self.proactive_enabled)),
        )
        return [n for n, on in states if on], [n for n, on in states if not on]

    @cached_property
    def model_defaults(self) -> model_settings.ModelDefaults:
        """A live change replaces this frozen object, so its new key or order gets fresh defaults."""
        return model_settings.defaults(self)

    @classmethod
    def load(cls, *, stored_keys: dict[str, str] | None = None, stored_hosts: dict[str, str] | None = None) -> Settings:
        """The settings of the environment, the override file and the provider key file. `stored_keys` and
        `stored_hosts`: the keys of the provider key file and their hosts, to use in place of the file
        (`settings_table.change_key` checks a change with them before it writes the file).

        A stored key is used only while its provider has the host that the key is bound to: a base URL
        that moves to another host does not get the key. A key of before 2026-12-04 (no host) is bound to the host
        of its provider of now, and the file is written one time with that host."""
        _REJECTED.clear()
        config_sources: dict[str, str] = {}
        config_warnings: list[str] = []

        # Tier 1: System / Shell Environment Variables
        for k in os.environ:
            if k == "TG_BOT_TOKEN" or k in ALLOWED_CONFIG_KEYS:
                config_sources[k] = "environment"

        # Tier 2: Persistent overrides from data_dir (/data/env_override.json)
        app_providers = ""
        if os.environ.get(model_settings.APP_PROVIDERS_KEY):
            config_warnings.append(f"{model_settings.APP_PROVIDERS_KEY} of the environment is not used: only the control app sets it")
        data_dir_candidate = os.environ.get("DATA_DIR", "/data")
        override_file = os.path.join(data_dir_candidate, "env_override.json")
        if os.path.isfile(override_file):
            try:
                import json
                with open(override_file, encoding="utf-8") as f:
                    overrides = json.load(f)
                if isinstance(overrides, dict):
                    for k, v in overrides.items():
                        if k == model_settings.APP_PROVIDERS_KEY:
                            # Not into the environment: only the override file has the providers of the app.
                            app_providers = v.strip() if isinstance(v, str) else ""
                            config_sources[k] = f"override_file ({override_file})"
                            continue
                        if k == "TG_BOT_TOKEN":
                            config_warnings.append(f"Prohibited security override key in {override_file}: {k} (Bot identity must remain immutable)")
                            continue
                        if k not in ALLOWED_CONFIG_KEYS:
                            config_warnings.append(f"Ignored unknown override key in {override_file}: {k}")
                            continue
                        if isinstance(v, str) and v.strip():
                            _ENV_BEFORE_OVERRIDE.setdefault(k, os.environ.get(k))
                            os.environ[k] = v.strip()
                            config_sources[k] = f"override_file ({override_file})"
                        elif v is not None and not isinstance(v, (dict, list)):
                            _ENV_BEFORE_OVERRIDE.setdefault(k, os.environ.get(k))
                            os.environ[k] = str(v).strip()
                            config_sources[k] = f"override_file ({override_file})"
                else:
                    config_warnings.append(f"Invalid format in {override_file}: expected JSON object")
            except Exception as exc:
                config_warnings.append(f"Failed to parse override file {override_file}: {exc}")

        # Tier 3: the keys that the owner set in the control app. A stored key wins over the key
        # of the environment; the environment stays the fallback.
        from_file = stored_keys is None
        if stored_keys is None:
            stored_keys, stored_hosts, key_problems = provider_keys.read_entries(data_dir_candidate)
            config_warnings.extend(key_problems)
        else:
            stored_keys, stored_hosts = dict(stored_keys), dict(stored_hosts or {})
            provider_keys.remember(list(stored_keys.values()))
        specs: tuple[model_settings.ProviderSpec, ...] = ()
        with contextlib.suppress(model_settings.NotValid):  # `validate` tells a text that is not valid
            specs = model_settings.all_providers(
                model_settings.parse_providers(_str("MODEL_PROVIDERS")), model_settings.parse_app_providers(app_providers)[0])
        hosts_now = model_settings.hosts_of(_str("LLM_BASE_URL", DEFAULT_LLM_BASE_URL), _str("LLM_FALLBACK_BASE_URL"), specs)
        hosts = provider_keys.bound(stored_keys, stored_hosts, hosts_now)
        if from_file and hosts != stored_hosts:
            # Keys of before 2026-12-04: bind each to the host of its provider of now, one time.
            try:
                provider_keys.write(data_dir_candidate, stored_keys, hosts)
            except provider_keys.NotWritten as exc:
                config_warnings.append(f"The provider key file {provider_keys.FILE} was not written with the hosts ({exc})")
        kept = provider_keys.usable(stored_keys, hosts, hosts_now)
        if len(kept) < len(stored_keys):
            config_warnings.append(
                f"{len(stored_keys) - len(kept)} stored provider key(s) not used: the base URL of the provider has another"
                " host than the key was stored for")
        stored_keys = kept

        def _key(provider: str, name: str) -> str:
            return stored_keys.get(provider) or _str(name).strip()

        # Each key that can become active goes to the log formatter (`provider_keys.known_values`): also an
        # environment key that a stored key hides now, which a removal of the stored key makes active.
        key_names = ["LLM_API_KEY", "LLM_FALLBACK_API_KEY", "ANTHROPIC_API_KEY",
                     *(f"LLM_API_KEY_{group}" for group in ("REPLY", "VISION", "BACKGROUND", "WORLD"))]
        with contextlib.suppress(model_settings.NotValid):  # `validate` tells a MODEL_PROVIDERS that is not valid
            key_names += [spec.key_env for spec in model_settings.parse_providers(_str("MODEL_PROVIDERS"))]
        provider_keys.remember([_str(name) for name in key_names])

        tz_name = _str("TZ_NAME")
        if tz_name and named_zone(tz_name) is None:
            config_warnings.append("TZ_NAME is not a known time zone. Using TZ_OFFSET.")
            tz_name = ""
        pace = _float("INTERJECT_PACE", INTERJECT_PACE_DEFAULT, allow_non_finite=True)
        effective_pace = pace if math.isfinite(pace) else INTERJECT_PACE_DEFAULT
        llm_timeout = _float("LLM_TIMEOUT", 60.0, min_val=1.0, max_val=300.0)
        return cls(
            tg_bot_token=_str("TG_BOT_TOKEN"),
            llm_api_key=_key(model_settings.PRIMARY, "LLM_API_KEY"),
            llm_base_url=_str("LLM_BASE_URL", DEFAULT_LLM_BASE_URL).rstrip("/"),
            llm_model=_str("LLM_MODEL", DEFAULT_LLM_MODEL),
            llm_effort=_str("LLM_EFFORT", LLM_EFFORT_DEFAULT),
            llm_reasoning_fields=_bool("LLM_REASONING_FIELDS", True),
            llm_timeout=llm_timeout,
            llm_primary_wait=_float(
                "LLM_PRIMARY_WAIT",
                llm_timeout,
                min_val=min(LLM_PRIMARY_WAIT_MIN, llm_timeout),
                max_val=llm_timeout,
            ),
            llm_total_timeout=_float("LLM_TOTAL_TIMEOUT", 90.0, min_val=5.0, max_val=300.0),
            llm_image_timeout=_float("LLM_IMAGE_TIMEOUT", 60.0, min_val=5.0, max_val=300.0),
            llm_max_tokens=_int("LLM_MAX_TOKENS", LLM_MAX_TOKENS_DEFAULT),
            llm_penalty=_float("LLM_PENALTY", LLM_PENALTY_DEFAULT),
            llm_thinking_cooldown=_int("LLM_THINKING_COOLDOWN", 600),
            llm_fallback_base_url=_str("LLM_FALLBACK_BASE_URL").rstrip("/"),
            llm_fallback_model=_str("LLM_FALLBACK_MODEL"),
            llm_fallback_api_key=_key(model_settings.FALLBACK, "LLM_FALLBACK_API_KEY"),
            llm_api_key_reply=_str("LLM_API_KEY_REPLY"),
            llm_api_key_vision=_str("LLM_API_KEY_VISION"),
            llm_api_key_background=_str("LLM_API_KEY_BACKGROUND"),
            llm_api_key_world=_str("LLM_API_KEY_WORLD"),
            llm_fallback_cooldown=_int(
                "LLM_FALLBACK_COOLDOWN", LLM_FALLBACK_COOLDOWN_DEFAULT
            ),
            bot_names=_csv("BOT_NAMES"),
            self_names=_csv("SELF_ALIASES"),
            muted_names=_name_list("MUTED_NAMES"),
            self_look=_str("SELF_LOOK", DEFAULT_SELF_LOOK),
            persona_tone=_str("PERSONA_TONE", "normal").strip().lower(),
            owner_ids=_ids("OWNER_IDS"),
            allowed_chat_ids=_ids("ALLOWED_CHAT_IDS"),
            allow_any_chat=_allow_any("ALLOWED_CHAT_IDS"),
            data_dir=_str("DATA_DIR", "/data"),
            history_window=_int("HISTORY_WINDOW", 22, min_val=1, max_val=100),
            history_chars=_int("HISTORY_CHARS", 4000, min_val=100, max_val=50000),
            memory_chars=_int("MEMORY_CHARS", 1200, min_val=100, max_val=20000),
            roster_chars=_int("ROSTER_CHARS", 1600, min_val=100, max_val=20000),
            retention=_int("MESSAGE_RETENTION", 400, min_val=10, max_val=10000),
            tz_name=tz_name,
            tz_offset=_float("TZ_OFFSET", 8.0, min_val=-14.0, max_val=14.0),
            summary_enabled=_bool("SUMMARY_ENABLED", True),
            summary_chars=_int("SUMMARY_CHARS", 600),
            summary_keep=_int("SUMMARY_KEEP", 3),
            summary_min_rows=_int("SUMMARY_MIN_ROWS", 48),
            summary_max_rows=_int("SUMMARY_MAX_ROWS", 120),
            planner_enabled=_bool("PLANNER_ENABLED", True),
            planner_schedule=_bool("PLANNER_SCHEDULE", True),
            planner_mood=_bool("PLANNER_MOOD", True),
            planner_hour=_int("PLANNER_HOUR", 4),
            planner_max_tokens=_int("PLANNER_MAX_TOKENS", 1200),
            planner_tick_seconds=_int("PLANNER_TICK_SECONDS", 600),
            planner_drift=_float("PLANNER_DRIFT", 0.25),
            proactive_enabled=_bool("PROACTIVE_ENABLED", False),
            proactive_tick_seconds=_int("PROACTIVE_TICK_SECONDS", 300),
            proactive_idle_seconds=_int("PROACTIVE_IDLE_SECONDS", 7200),
            proactive_self_cooldown=_int("PROACTIVE_SELF_COOLDOWN", 21600),
            jev_api_key=_str("JEV_API_KEY", ""),
            jev_base_url=_str("JEV_BASE_URL", "https://api.typesafe.ai/v1/systemone"),
            closure_timeout=_float("CLOSURE_TIMEOUT", 1.5),
            closure_cooldown=_int("CLOSURE_COOLDOWN", 1200),
            closure_min_confidence=_float("CLOSURE_MIN_CONFIDENCE", 0.6),
            proactive_daily_cap=_int("PROACTIVE_DAILY_CAP", 1),
            proactive_think_cap=_int("PROACTIVE_THINK_CAP", 20),
            proactive_pass_wait=_int("PROACTIVE_PASS_WAIT", 3600),
            proactive_stale_seconds=_int("PROACTIVE_STALE_SECONDS", 604800),
            proactive_max_tokens=_int("PROACTIVE_MAX_TOKENS", 400),
            proactive_max_segments=_int("PROACTIVE_MAX_SEGMENTS", 2),
            proactive_chat_ids=_ids("PROACTIVE_CHAT_IDS"),
            proactive_kind=_str("PROACTIVE_KIND", "proactive"),
            proactive_allow_any_chat=_bool("PROACTIVE_ALLOW_ANY_CHAT", False),
            proactive_owner_dm=_bool("PROACTIVE_OWNER_DM", False),
            proactive_dm_follow_up=_bool("PROACTIVE_DM_FOLLOW_UP", False),
            proactive_jev_gate=_bool("PROACTIVE_JEV_GATE", False),
            proactive_owner_dm_daily_cap=_int("PROACTIVE_OWNER_DM_DAILY_CAP", 1),
            memory_recall=_int("MEMORY_RECALL", 8, min_val=1, max_val=50),
            memory_recent_fill=recent_fill_from_env(),
            memory_extract_every=_int("MEMORY_EXTRACT_EVERY", 30),
            memory_quiet_seconds=_int("MEMORY_QUIET_SECONDS", 240),
            memory_max_batch=_int("MEMORY_MAX_BATCH", 80),
            profile_refresh_every=_int("PROFILE_REFRESH_EVERY", 40),
            interject_pace=pace,
            interject_probability=min(
                1.0, _float("INTERJECT_PROBABILITY", 0.25) * max(0.0, effective_pace)
            ),
            interject_cooldown=max(
                1, round(_int("INTERJECT_COOLDOWN", 16) / max(0.1, effective_pace))
            ),
            interject_hourly_cap=_int("INTERJECT_HOURLY_CAP", 40, min_val=0, max_val=500),
            interject_decay_step=_int("INTERJECT_DECAY_STEP", 120),
            interject_segments_max=max(1, _int("INTERJECT_SEGMENTS_MAX", 2)),
            chat_velocity_burst=_int("CHAT_VELOCITY_BURST", 6),
            reply_necessity_enabled=_bool("REPLY_NECESSITY_ENABLED", True),
            reply_necessity_score=_int("REPLY_NECESSITY_SCORE", 50),
            reply_necessity_soft_hi=_int("REPLY_NECESSITY_SOFT_HI", 110),
            reply_pressure_pending=_int("REPLY_PRESSURE_PENDING", 8),
            focus_window=_float("FOCUS_WINDOW", 120.0),
            aggregate_delay=_float("AGGREGATE_DELAY", 4.0),
            aggregate_max=_int("AGGREGATE_MAX", 8),
            aggregate_max_wait=_float("AGGREGATE_MAX_WAIT", 20.0),
            direct_cooldown=_int("DIRECT_COOLDOWN", 3, min_val=0, max_val=3600),
            direct_hourly_cap=_int("DIRECT_HOURLY_CAP", 120, min_val=1, max_val=1000),
            vision_enabled=_bool("VISION_ENABLED", True),
            sticker_enabled=_bool("STICKER_ENABLED", True),
            sticker_animation_candidates=_int("STICKER_ANIMATION_CANDIDATES", 3),
            sticker_auto_chance=_float(
                "STICKER_AUTO_CHANCE", STICKER_AUTO_CHANCE_DEFAULT
            ),
            sticker_pick_llm=_bool("STICKER_PICK_LLM", False),
            sticker_sets=_csv("STICKER_SETS"),
            debug_topics=_csv("DEBUG_TOPICS"),
            debug_text=_bool("DEBUG_TEXT", True),
            reaction_enabled=_bool("REACTION_ENABLED", True),
            reaction_emoji=_emoji_list("REACTION_EMOJI", tuple(DEFAULT_REACT_LIST.split())),
            ack_reactions=_emoji_list("ACK_REACTION", ACK_REACTIONS_DEFAULT),
            ack_rule_exclude_last=_bool("ACK_RULE_EXCLUDE_LAST", True),
            ack_rule_type_priority=_bool("ACK_RULE_TYPE_PRIORITY", True),
            ack_rule_user_dedup=_bool("ACK_RULE_USER_DEDUP", True),
            ack_user_dedup_seconds=_int(
                "ACK_USER_DEDUP_SECONDS", ACK_USER_DEDUP_SECONDS_DEFAULT
            ),
            # Pace slows unprompted speech only. The persona promises her up to 5 bubbles.
            reply_segments_max=max(1, _int("REPLY_SEGMENTS_MAX", 5)),
            reply_segments_hard_max=max(1, _int("REPLY_SEGMENTS_HARD_MAX", 6)),
            reply_max_sentences=max(0, _int("REPLY_MAX_SENTENCES", 2)),
            reply_delay_enabled=_bool("REPLY_DELAY_ENABLED", True),
            reply_delay_min=max(0.0, _float("REPLY_DELAY_MIN", 1.5)),
            reply_delay_max=max(0.0, _float("REPLY_DELAY_MAX", 6.0)),
            reply_delay_per_char=max(0.0, _float("REPLY_DELAY_PER_CHAR", 0.06)),
            pre_ack_typing=_bool("PRE_ACK_TYPING", True),
            segment_delay_min=max(0.0, _float("SEGMENT_DELAY_MIN", 1.0)),
            segment_delay_max=max(0.0, _float("SEGMENT_DELAY_MAX", 2.5)),
            reply_window_short=max(0, _int("REPLY_WINDOW_SHORT", 60)),
            reply_window_short_cap=max(0, _int("REPLY_WINDOW_SHORT_CAP", 2)),
            reply_window_long=max(0, _int("REPLY_WINDOW_LONG", 600)),
            reply_window_long_cap=max(0, _int("REPLY_WINDOW_LONG_CAP", 4)),
            welcome_enabled=_bool("WELCOME_ENABLED", True),
            welcome_cooldown=_int("WELCOME_COOLDOWN", 60),
            auto_unpin_enabled=_bool("AUTO_UNPIN_ENABLED", True),
            auto_unpin_chat_ids=_ids("AUTO_UNPIN_CHAT_IDS"),
            auto_unpin_channel_ids=_ids("AUTO_UNPIN_CHANNEL_IDS"),
            auto_unpin_sweep_on_start=_bool("AUTO_UNPIN_SWEEP_ON_START", False),
            stream_enabled=_bool("STREAM_ENABLED", True),
            stream_interval=_float("STREAM_INTERVAL", 0.8),
            cost_prices=parse_prices(_str("COST_PRICES")),
            cost_budget_daily=_float("COST_BUDGET_DAILY", 5.0),
            cost_reply_reserve=_float("COST_REPLY_RESERVE", 0.3, min_val=0.0, max_val=COST_REPLY_RESERVE_MAX),
            cost_gate=_str("COST_GATE", "shadow").strip().lower(),
            cost_alert_enabled=_bool("COST_ALERT_ENABLED", True),
            cost_alert_window_seconds=_int(
                "COST_ALERT_WINDOW_SECONDS", int(COST_ALERT_WINDOW_SECONDS)
            ),
            cost_alert_group_text=_str("COST_ALERT_GROUP_TEXT"),
            log_level=_str("LOG_LEVEL", "INFO").upper(),
            log_dir=_str("LOG_DIR", os.path.join(_str("DATA_DIR", "/data"), "logs"), allow_empty=True),
            fortune_seed_version=_str("FORTUNE_SEED_VERSION", "fortune_v1"),
            stt_base_url=_str("STT_BASE_URL"),
            stt_api_key=_str("STT_API_KEY"),
            stt_model=_str("STT_MODEL") or default_stt_model(_str("STT_BASE_URL")),
            stt_fallback_base_url=_str("STT_FALLBACK_BASE_URL"),
            stt_fallback_api_key=_str("STT_FALLBACK_API_KEY"),
            stt_fallback_model=_str("STT_FALLBACK_MODEL", ""),
            stt_connect_timeout=_float("STT_CONNECT_TIMEOUT", 3.0),
            stt_timeout=_float("STT_TIMEOUT", 15.0),
            stt_language=_str("STT_LANGUAGE", ""),
            stt_prompt=_str("STT_PROMPT", ""),
            tts_base_url=_str("TTS_BASE_URL"),
            tts_api_key=_str("TTS_API_KEY"),
            tts_model=_str("TTS_MODEL", "tts-1"),
            tts_voice=_str("TTS_VOICE", "alloy"),
            tts_ssml=_bool("TTS_SSML", False),
            tts_rate=_str("TTS_RATE", ""),
            tts_pitch=_str("TTS_PITCH", ""),
            tts_ja_base_url=_str("TTS_JA_BASE_URL"),
            tts_ja_voice=(_str("TTS_JA_VOICE") or "cute").lower(),
            tts_ja_cute=_str("TTS_JA_CUTE", cls.tts_ja_cute),
            tts_ja_calm=_str("TTS_JA_CALM", cls.tts_ja_calm),
            voice_reply_enabled=_bool("VOICE_REPLY_ENABLED", False),
            memory_vector_enabled=_bool("MEMORY_VECTOR_ENABLED", False),
            embedding_base_url=_str("EMBEDDING_BASE_URL"),
            embedding_api_key=_str("EMBEDDING_API_KEY"),
            embedding_model=_str("EMBEDDING_MODEL", "bge-small-zh-v1.5"),
            embedding_timeout_seconds=_float("EMBEDDING_TIMEOUT_SECONDS", 2.0, min_val=0.1, max_val=30.0),
            watch_links_enabled=_bool("WATCH_LINKS_ENABLED", False),
            tweet_text_enabled=_bool("TWEET_TEXT_ENABLED", False),
            tweet_text_fallback_enabled=_bool("TWEET_TEXT_FALLBACK_ENABLED", False),
            reply_provider=_str("REPLY_PROVIDER").strip().lower(),
            reply_model_for=_str("REPLY_MODEL_FOR", "direct").strip().lower() or "direct",
            reply_model_order=_str("REPLY_MODEL_ORDER", "first").strip().lower() or "first",
            reply_model_style=_str("REPLY_MODEL_STYLE", "off").strip().lower() or "off",
            world_model_provider=_str("WORLD_MODEL_PROVIDER").strip().lower(),
            world_model_order=_str("WORLD_MODEL_ORDER", "first").strip().lower() or "first",
            reply_model=_str("REPLY_MODEL").strip(),
            reply_effort=_str("REPLY_EFFORT", "low").strip().lower() or "low",
            anthropic_api_key=_key(model_settings.ANTHROPIC, "ANTHROPIC_API_KEY"),
            provider_keys=tuple(sorted(stored_keys.items())),
            anthropic_workspace_id=_str("ANTHROPIC_WORKSPACE_ID").strip(),
            model_providers=_str("MODEL_PROVIDERS").strip(),
            model_providers_app=app_providers,
            model_use_reply=_str("MODEL_USE_REPLY").strip(),
            model_use_background=_str("MODEL_USE_BACKGROUND").strip(),
            model_use_world=_str("MODEL_USE_WORLD").strip(),
            model_use_vision=_str("MODEL_USE_VISION").strip(),
            tools_enabled=_bool("TOOLS_ENABLED", False),
            searxng_base_url=_str("SEARXNG_BASE_URL").rstrip("/"),
            search_backup_enabled=_bool("SEARCH_BACKUP_ENABLED", False),
            diary_enabled=_bool("DIARY_ENABLED", False),
            diary_evening_enabled=_bool("DIARY_EVENING_ENABLED", True),
            reminders_enabled=_bool("REMINDERS_ENABLED", False),
            hobby_enabled=_bool("HOBBY_ENABLED", False),
            hobby_per_day=_int("HOBBY_PER_DAY", 3, min_val=1, max_val=6),
            panel_port=_int("PANEL_PORT", 0, min_val=0, max_val=65535),
            panel_host=_str("PANEL_HOST", "127.0.0.1"),
            companion_port=_int("COMPANION_PORT", 0, min_val=0, max_val=65535),
            companion_host=_str("COMPANION_HOST", "127.0.0.1"),
            companion_key=_str("COMPANION_KEY", ""),
            companion_mark=_str("COMPANION_MARK", ""),
            companion_owner_id=_int("COMPANION_OWNER_ID", 0),
            panel_url=_str("PANEL_URL").rstrip("/"),
            owner_closeness=_bool("OWNER_CLOSENESS", False),
            cocoa_enabled=_bool("COCOA_ENABLED", False),
            report_bug_enabled=_bool("REPORT_BUG_ENABLED", False),
            self_across_chats=_bool("SELF_ACROSS_CHATS", False),
            diary_dir=_str("DIARY_DIR"),
            room_enabled=_bool("ROOM_ENABLED", False),
            room_dir=_str("ROOM_DIR"),
            world_enabled=_bool("WORLD_ENABLED", False),
            world_dir=_str("WORLD_DIR"),
            world_body_socket=_str("WORLD_BODY_SOCKET").strip(),
            world_body_generation=_str("WORLD_BODY_GENERATION").strip(),
            world_gap_minutes=_int("WORLD_GAP_MINUTES", 30, min_val=10, max_val=720),
            world_visits_per_day=_int("WORLD_VISITS_PER_DAY", 24, min_val=1, max_val=48),
            world_steps_per_visit=_int("WORLD_STEPS_PER_VISIT", 12, min_val=1, max_val=20),
            phone_enabled=_bool("PHONE_ENABLED", False),
            phone_adb_serial=_str("PHONE_ADB_SERIAL").strip(),
            phone_steps=_int("PHONE_STEPS", 12, min_val=1, max_val=30),
            phone_blocked_packages=_csv("PHONE_BLOCKED_PACKAGES"),
            embedding_dims=_int("EMBEDDING_DIMS", 0, min_val=0, max_val=8192),
            embedding_query_prefix=_str("EMBEDDING_QUERY_PREFIX").replace("\\n", "\n"),
            embedding_backfill_interval=_float("EMBEDDING_BACKFILL_INTERVAL", 0.0, min_val=0.0, max_val=3600.0),
            config_sources=config_sources,
            config_warnings=tuple(config_warnings),
            bot_id=extract_bot_id(_str("TG_BOT_TOKEN")),
        )

    def validate(self) -> list[str]:
        """Return a list of human readable configuration problems.

        Each caller gives the result of `load` (the start, the settings table). So a range check is
        here only where the reader allows a value outside the range: a reader with `min_val` and
        `max_val` rejects such a value and uses its default, and a check of the same range cannot
        fail."""
        problems: list[str] = []
        if not self.tg_bot_token:
            problems.append("TG_BOT_TOKEN is not configured")
        elif _is_placeholder(self.tg_bot_token):
            problems.append("TG_BOT_TOKEN is still an example value; get a token from @BotFather")
        if self.panel_url and not self.panel_url.startswith("https://"):
            problems.append("PANEL_URL must start with https:// (Telegram opens a Mini App only on HTTPS)")
        elif self.panel_url and "/" in self.panel_url[len("https://"):]:
            # The app asks for /m/ and /api/... at the root of its host.
            problems.append("PANEL_URL must be the root of a host name, with no path (for example https://panel.example.org)")
        if not self.llm_api_key:
            problems.append("LLM_API_KEY is not configured")
        elif _is_placeholder(self.llm_api_key):
            problems.append("LLM_API_KEY is still an example value; get a key from your model provider")
        if not self.allow_any_chat and not self.allowed_chat_ids:
            problems.append(
                "ALLOWED_CHAT_IDS is not configured: the bot will not respond to any groups (fail-closed). "
                "Specify group IDs (comma-separated, obtained via /id), or set ALLOWED_CHAT_IDS=* temporarily"
            )
        if not math.isfinite(self.interject_pace) or not (0.1 <= self.interject_pace <= 3.0):
            problems.append("INTERJECT_PACE must be between 0.1 and 3.0 (1.0 leaves pacing unchanged)")
        if not 0.0 <= self.interject_probability <= 1.0:
            problems.append("INTERJECT_PROBABILITY must be between 0.0 and 1.0")
        if self.interject_decay_step < 0:
            problems.append("INTERJECT_DECAY_STEP cannot be negative")
        # The reader keeps INTERJECT_SEGMENTS_MAX at 1 or more: only the top of the range can fail.
        if self.interject_segments_max > 5:
            problems.append("INTERJECT_SEGMENTS_MAX must be between 1 and 5")
        if self.chat_velocity_burst < 0:
            problems.append("CHAT_VELOCITY_BURST cannot be negative")
        if self.reply_necessity_score < 1:
            problems.append("REPLY_NECESSITY_SCORE must be at least 1")
        if self.reply_necessity_soft_hi != 0 and self.reply_necessity_soft_hi <= self.reply_necessity_score:
            problems.append("REPLY_NECESSITY_SOFT_HI must be 0 (soft gate disabled) or greater than REPLY_NECESSITY_SCORE")
        if self.reply_pressure_pending < 1:
            problems.append("REPLY_PRESSURE_PENDING must be at least 1")
        if not 0.0 <= self.focus_window <= 3600.0:
            problems.append("FOCUS_WINDOW must be between 0.0 and 3600.0 (0 disables active topic boost)")
        if not 0 <= self.planner_hour <= 23:
            problems.append("PLANNER_HOUR must be between 0 and 23")
        if not 30 <= self.planner_tick_seconds <= 1800:
            # The moment of her evening diary is 1 hour long (app/diary_evening.py).
            problems.append("PLANNER_TICK_SECONDS must be between 30 and 1800")
        if not 0.0 <= self.planner_drift <= 1.0:
            problems.append("PLANNER_DRIFT must be between 0.0 and 1.0")
        if not 60 <= self.proactive_tick_seconds <= 3600:
            problems.append("PROACTIVE_TICK_SECONDS must be between 60 and 3600")
        if not 600 <= self.proactive_idle_seconds <= 86400:
            problems.append("PROACTIVE_IDLE_SECONDS must be between 600 and 86400")
        if self.proactive_self_cooldown < self.proactive_idle_seconds:
            problems.append("PROACTIVE_SELF_COOLDOWN cannot be less than PROACTIVE_IDLE_SECONDS")
        elif self.proactive_self_cooldown > 172800:
            problems.append("PROACTIVE_SELF_COOLDOWN cannot exceed 172800")
        if not 0 <= self.proactive_daily_cap <= 10:
            problems.append("PROACTIVE_DAILY_CAP must be between 0 and 10 (0 means unlimited)")
        if not 1 <= self.proactive_owner_dm_daily_cap <= 5:
            problems.append("PROACTIVE_OWNER_DM_DAILY_CAP must be between 1 and 5")
        if not self.jev_base_url.startswith("https://"):
            problems.append("JEV_BASE_URL must start with https://")
        if not 0.1 <= self.closure_timeout <= 10:
            problems.append("CLOSURE_TIMEOUT must be between 0.1 and 10")
        if not 60 <= self.closure_cooldown <= 86400:
            problems.append("CLOSURE_COOLDOWN must be between 60 and 86400")
        if not 0 <= self.closure_min_confidence <= 1:
            problems.append("CLOSURE_MIN_CONFIDENCE must be between 0 and 1")
        if not 1 <= self.proactive_think_cap <= 100:
            problems.append("PROACTIVE_THINK_CAP must be between 1 and 100")
        if not 300 <= self.proactive_pass_wait <= 86400:
            problems.append("PROACTIVE_PASS_WAIT must be between 300 and 86400")
        if not 600 <= self.proactive_stale_seconds <= 2592000:
            problems.append("PROACTIVE_STALE_SECONDS must be between 600 and 2592000")
        if not 64 <= self.proactive_max_tokens <= 1200:
            problems.append("PROACTIVE_MAX_TOKENS must be between 64 and 1200")
        if not 1 <= self.proactive_max_segments <= 5:
            problems.append("PROACTIVE_MAX_SEGMENTS must be between 1 and 5")
        if not 3 <= len(self.proactive_kind) <= 16 or any(
            ch not in "abcdefghijklmnopqrstuvwxyz_" for ch in self.proactive_kind
        ):
            problems.append("PROACTIVE_KIND must contain only lowercase letters and underscores (3-16 chars)")
        # A kind of replies would put her own messages in the reply lane and the reply reserve; `world`
        # would count world visits in her day cap of own messages.
        if self.proactive_kind in REPLY_KINDS | {"world"}:
            problems.append(f"PROACTIVE_KIND must not be {self.proactive_kind}: it is the kind of other calls")
        if (
            self.proactive_chat_ids
            and not self.allow_any_chat
            and not (self.proactive_chat_ids & self.allowed_chat_ids)
        ):
            problems.append(
                "PROACTIVE_CHAT_IDS and ALLOWED_CHAT_IDS have no overlap: the bot will not proactively chime into any groups"
            )
        if not 0.0 <= self.aggregate_delay <= 10.0:
            problems.append("AGGREGATE_DELAY must be between 0.0 and 10.0")
        if self.aggregate_max < 1:
            problems.append("AGGREGATE_MAX must be at least 1")
        if self.aggregate_max_wait < 0.0 or self.aggregate_max_wait > 300.0:
            problems.append("AGGREGATE_MAX_WAIT must be between 0.0 and 300.0 (0 disables this ceiling)")
        if not LLM_MAX_TOKENS_MIN <= self.llm_max_tokens <= LLM_MAX_TOKENS_MAX:
            problems.append(
                f"LLM_MAX_TOKENS must be between {LLM_MAX_TOKENS_MIN} and {LLM_MAX_TOKENS_MAX}"
            )
        if not 0.0 <= self.llm_penalty <= 2.0:
            problems.append("LLM_PENALTY must be between 0.0 and 2.0 (0 disables repetition penalty)")
        if not 0 <= self.llm_thinking_cooldown <= LLM_THINKING_COOLDOWN_MAX:
            problems.append(
                f"LLM_THINKING_COOLDOWN must be between 0 and {LLM_THINKING_COOLDOWN_MAX} seconds (0 disables cooldown)"
            )
        if not 0 <= self.llm_fallback_cooldown <= LLM_FALLBACK_COOLDOWN_MAX:
            problems.append(
                f"LLM_FALLBACK_COOLDOWN must be between 0 and {LLM_FALLBACK_COOLDOWN_MAX} seconds (0 disables cooldown)"
            )
        if self.llm_fallback_base_url or self.llm_fallback_model or self.llm_fallback_api_key:
            missing = [
                name
                for name, value in (
                    ("LLM_FALLBACK_BASE_URL", self.llm_fallback_base_url),
                    ("LLM_FALLBACK_MODEL", self.llm_fallback_model),
                    ("LLM_FALLBACK_API_KEY", self.llm_fallback_api_key),
                )
                if not value
            ]
            if missing:
                problems.append(
                    "备用供应商要三个键一起配，缺：" + "、".join(missing)
                )
        if self.reply_provider not in ("", "anthropic"):
            problems.append("REPLY_PROVIDER must be empty or anthropic")
        if self.reply_model_for not in ("direct", "all"):
            problems.append("REPLY_MODEL_FOR must be direct or all")
        if self.reply_model_order not in ("first", "second"):
            problems.append("REPLY_MODEL_ORDER must be first or second")
        if self.reply_model_style not in REPLY_MODEL_STYLES:
            problems.append("REPLY_MODEL_STYLE must be " + " or ".join(REPLY_MODEL_STYLES))
        if self.tts_ja_voice not in JA_STYLES:
            problems.append("TTS_JA_VOICE must be " + " or ".join(JA_STYLES))
        if self.world_body_socket and not (self.world_body_socket.startswith("/") and len(self.world_body_socket.encode()) <= 107):
            problems.append("WORLD_BODY_SOCKET must be the absolute path of a socket, with 107 bytes at most")
        if self.world_body_socket and not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", self.world_body_generation):
            problems.append("WORLD_BODY_SOCKET needs WORLD_BODY_GENERATION: 1 to 64 letters, digits or . _ -")
        if self.world_model_order not in ("first", "second"):
            problems.append("WORLD_MODEL_ORDER must be first or second")
        if self.world_model_provider not in ("", "anthropic"):
            problems.append("WORLD_MODEL_PROVIDER must be empty or anthropic")
        if self.world_model_provider == "anthropic" and not self.anthropic_api_key:
            problems.append("WORLD_MODEL_PROVIDER=anthropic needs ANTHROPIC_API_KEY")
        if self.reply_effort not in ("low", "medium", "high", "xhigh", "max"):
            problems.append("REPLY_EFFORT must be low, medium, high, xhigh or max")
        if self.reply_provider == "anthropic" and not self.anthropic_api_key:
            problems.append("REPLY_PROVIDER=anthropic needs ANTHROPIC_API_KEY")
        problems.extend(model_settings.problems(self))
        if self.history_window < 4:
            problems.append("HISTORY_WINDOW 至少为 4")
        if self.summary_enabled:
            if self.summary_chars < 120:
                problems.append("SUMMARY_CHARS 至少为 120")
            if self.summary_keep < 1:
                problems.append("SUMMARY_KEEP 至少为 1")
            if self.summary_min_rows < 4:
                problems.append("SUMMARY_MIN_ROWS 至少为 4")
            if self.summary_max_rows < self.summary_min_rows:
                problems.append("SUMMARY_MAX_ROWS 不能小于 SUMMARY_MIN_ROWS")
        if not 0 <= self.ack_user_dedup_seconds <= ACK_USER_DEDUP_SECONDS_MAX:
            problems.append(
                f"ACK_USER_DEDUP_SECONDS 必须位于 0 ~ {ACK_USER_DEDUP_SECONDS_MAX}，"
                "0 表示不做同人去重"
            )
        if not 0 <= self.cost_alert_window_seconds <= COST_ALERT_WINDOW_SECONDS_MAX:
            problems.append(
                f"COST_ALERT_WINDOW_SECONDS 必须位于 0 ~ {COST_ALERT_WINDOW_SECONDS_MAX} 秒，"
                "0 表示不限频"
            )
        if self.retention < 4 * self.memory_extract_every:
            problems.append(
                "MESSAGE_RETENTION 至少要是 MEMORY_EXTRACT_EVERY 的 4 倍，"
                "否则滚动窗口会把长期记忆挤停"
            )
        if self.memory_max_batch < self.memory_extract_every:
            problems.append(
                "MEMORY_MAX_BATCH 不能小于 MEMORY_EXTRACT_EVERY，"
                "否则满堆保底会先于安静的防抖闸门触发"
            )
        if not 0 <= self.welcome_cooldown <= WELCOME_COOLDOWN_MAX:
            problems.append(
                f"WELCOME_COOLDOWN 必须位于 0 ~ {WELCOME_COOLDOWN_MAX} 秒，0 表示每来一个人都欢迎"
            )
        if not 0 <= self.sticker_animation_candidates <= STICKER_ANIMATION_CANDIDATES_MAX:
            problems.append(
                "STICKER_ANIMATION_CANDIDATES 必须位于 0 ~ "
                f"{STICKER_ANIMATION_CANDIDATES_MAX}，0 表示不发动图"
            )
        if not 0.0 <= self.sticker_auto_chance <= 1.0:
            problems.append(
                "STICKER_AUTO_CHANCE 必须位于 0.0 ~ 1.0，0 表示只在模型给了表情指令时才发"
            )
        if not 0.3 <= self.stream_interval <= 10.0:
            problems.append("STREAM_INTERVAL 必须位于 0.3 ~ 10.0 秒，太短会撞上 Telegram 的编辑限流")
        if self.cost_gate not in {"off", "shadow", "on"}:
            problems.append("COST_GATE 只能是 off / shadow / on 三者之一")
        if self.cost_budget_daily < 0.0:
            problems.append("COST_BUDGET_DAILY 不能为负数，0 表示关掉预算闸门")
        return problems


def local_zone(settings: Any, *, default: float = 8.0) -> tzinfo:
    """Her clock for every instant. The control API uses UTC for a missing setting."""
    return named_zone(getattr(settings, "tz_name", "")) or zone_of(getattr(settings, "tz_offset", default) or 0)
