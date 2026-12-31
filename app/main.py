"""Entry point: wire everything together and start long polling."""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Iterable
from contextlib import AsyncExitStack
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram import __version__ as aiogram_version
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import AiogramError, TelegramUnauthorizedError
from aiogram.methods import GetUpdates
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
    LinkPreviewOptions,
    MenuButtonCommands,
    MenuButtonDefault,
    MenuButtonWebApp,
    WebAppInfo,
)
from aiohttp.hdrs import USER_AGENT
from aiohttp.http import SERVER_SOFTWARE

from . import control_api, notes, provider_keys, report_bug, settings_table, trace
from .access import AccessGuard
from .clip_frames import missing_program
from .config import Settings, load_env_file, local_zone
from .db import Store
from .db.store import OWNER_GROUP
from .diary_evening import DiaryEvening
from .dm_groups import startup_group_ids
from .events import EVENT_MARK, raised_at
from .follow_up import FOLLOW_UP_POLL_SECONDS, FollowUpWorker
from .group_moves import GroupMoveMiddleware, move_on_refusal, restore_groups
from .handlers import (
    AppContext,
    CommandCatchupMiddleware,
    companion,
    drain_background,
    router,
    sweep_channel_pins,
)
from .handlers.joins import check_memberships
from .handlers.panel import ChatLocaleMiddleware
from .hobby import HobbyWorker
from .i18n import normalize_locale
from .i18n import t as i18n_t
from .jev import close_jev_client
from .llm import KEY_GROUPS, LLMClient
from .looplag import LoopLagProbe
from .media import import_sticker_sets
from .memory import MemoryWorker
from .persona_text import DEFAULT_TONE, TONES
from .planner import PlannerWorker
from .proactive import ProactiveWorker
from .providers import apply as apply_models
from .world_body_visit import worker_for
from .world_time import WorldWorker

log = logging.getLogger("tgbot")

# Background task references preventing garbage collection while pending;
# tasks remove themselves automatically via done callbacks upon completion.
_bg_tasks: set[asyncio.Task] = set()


def _handle_bg_task_done(task: asyncio.Task, name: str | None = None) -> None:
    """Safely discard finished background task and log any unhandled exception with context."""
    _bg_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        task_name = name or task.get_name()
        # The text and the traceback of an unknown exception can hold chat text: the type and the place only.
        log.error("Background task stopped task=%s error=%s at=%s", task_name, type(exc).__name__, raised_at(exc))


def _spawn(coro, *, name: str | None = None) -> asyncio.Task:
    task = asyncio.create_task(coro, name=name)
    _bg_tasks.add(task)
    task.add_done_callback(lambda t: _handle_bg_task_done(t, name=name))
    return task


_SECRET_REPLACEMENTS = (
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}"), "[REDACTED]"),
    # No closing \b: Chinese text runs straight into a token.
    (re.compile(r"(?<![0-9])\d{8,12}:[A-Za-z0-9_-]{30,}"), "[REDACTED]"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{10,}", re.IGNORECASE), r"\g<1>[REDACTED]"),
    (re.compile(r"([?&](?:key|api_key|apikey|token|access_token)=)[^&\s]+", re.IGNORECASE), r"\g<1>[REDACTED]"),
    (re.compile(r"(://[^/\s:@]*:)[^/\s]*@"), r"\g<1>[REDACTED]@"),
)


# The exact values of the model keys (any shape). Values shorter than this are not
# kept, so that a short test value cannot blank a log line.
_SECRET_VALUE_MIN = 8
_secret_values: tuple[str, ...] = ()


def register_secret_values(values: Iterable[str]) -> None:
    """Make the formatter remove these exact values (model keys) from each log line."""
    global _secret_values
    unique = {v.strip() for v in values if v and len(v.strip()) >= _SECRET_VALUE_MIN}
    # Longest first: a key that holds another key is removed whole.
    _secret_values = tuple(sorted(unique, key=len, reverse=True))


def model_key_values(settings: Any) -> list[str]:
    """LLM_API_KEY, the key of each group, LLM_FALLBACK_API_KEY and ANTHROPIC_API_KEY."""
    return [settings.llm_api_key, settings.llm_fallback_api_key, settings.model_defaults.key,
            *(getattr(settings, f"llm_api_key_{g}") for g in KEY_GROUPS)]


class RedactingFormatter(logging.Formatter):
    """Ensure secrets in log messages, arguments, and exception tracebacks are redacted."""

    def format(self, record: logging.LogRecord) -> str:
        formatted = super().format(record)
        return self._redact(formatted)

    def formatException(self, ei: Any) -> str:
        formatted = super().formatException(ei)
        return self._redact(formatted)

    @staticmethod
    def _redact(text: str) -> str:
        # The keys that the owner set in the control app are known after the start too.
        stored = provider_keys.known_values()
        values = sorted({*_secret_values, *stored}, key=len, reverse=True) if stored else _secret_values
        for value in values:
            text = text.replace(value, "[REDACTED]")
        for pat, repl in _SECRET_REPLACEMENTS:
            text = pat.sub(repl, text)
        return text


class EventLogFilter(logging.Filter):
    """Route only key lifecycle and behaviour events into events.log."""

    def filter(self, record: logging.LogRecord) -> bool:
        return bool(getattr(record, EVENT_MARK, False))


def _is_dir_writable(path: Path) -> bool:
    """Verify that path exists and can be written to without raising."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".write_probe_{os.getpid()}_{time.monotonic_ns()}"
        try:
            probe.write_text("ok", encoding="utf-8")
            return True
        finally:
            probe.unlink(missing_ok=True)
    except (OSError, PermissionError):
        return False


def _make_rotating_handler(
    file_path: Path,
    level: int,
    max_bytes: int,
    backup_count: int,
    formatter: logging.Formatter,
    log_filter: logging.Filter | None = None,
) -> RotatingFileHandler:
    handler = RotatingFileHandler(
        file_path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    handler.setLevel(level)
    handler.setFormatter(formatter)
    if log_filter is not None:
        handler.addFilter(log_filter)
    return handler


def configure_debug_log(settings: Settings) -> frozenset[str]:
    """The debug log (app/trace.py): the topics of DEBUG_TOPICS, each topic with LOG_LEVEL=DEBUG, none with NONE."""
    level = str(settings.log_level or "").strip().upper()
    topics: tuple[str, ...] = settings.debug_topics
    if level == "NONE":
        topics = ()
    elif level == "DEBUG":
        topics = (trace.ALL,)
    # The year and the zone in debug.log; the other logs keep their form.
    formatter = RedactingFormatter(trace.LINE_FORMAT, datefmt=trace.DATE_FORMAT)
    on = trace.configure(topics, settings.log_dir, formatter, with_text=settings.debug_text)
    if on:
        logging.getLogger("tgbot").info(
            "Debug log on: topics=%s text=%s", ",".join(sorted(on)), "yes" if settings.debug_text else "no"
        )
    return on


class _ShortOutages(logging.Filter):
    """The polling of aiogram writes an ERROR line for each failed request, also when the network is back some seconds later and
    she lost nothing. Such a line is a WARN here. An outage of OUTAGE_SECONDS is an ERROR, one time in that period. A refused
    token or a second bot with the token does not go away: these stay errors."""

    OUTAGE_SECONDS = 300.0
    PASSING = frozenset({"TelegramNetworkError", "TelegramServerError", "TelegramRetryAfter", "RestartingTelegram"})

    def __init__(self) -> None:
        super().__init__()
        self._since = self._last = 0.0

    def filter(self, record: logging.LogRecord) -> bool:
        if str(record.msg).startswith("Connection established"):
            self._last = 0.0  # the end of an outage
        if record.levelno != logging.ERROR or not isinstance(record.args, tuple) or not self.PASSING & set(map(str, record.args[:1])):
            return True
        # aiogram tries again after 5 seconds, and a request that gets no answer takes 90 seconds. After a longer time, or with a
        # clock that was set back, this is a new outage.
        if not 0 <= record.created - self._last <= 180:
            self._since = record.created
        self._last = record.created
        if record.created - self._since >= self.OUTAGE_SECONDS:
            self._since = record.created
        else:
            record.levelno, record.levelname = logging.WARNING, "WARNING"
        return True


_short_outages = _ShortOutages()


def setup_logging(level: str, log_dir: str | Path | None = None) -> None:
    level_name = str(level).strip().upper() if level else "INFO"
    # The five levels of AGENTS.md ("Logs"): ERROR, WARN, INFO, DEBUG, NONE. `logging` knows WARN.
    if level_name == "NONE":
        root_logger = logging.getLogger()
        for h in list(root_logger.handlers):
            with contextlib.suppress(Exception):
                h.close()
        root_logger.handlers.clear()
        root_logger.addHandler(logging.NullHandler())
        root_logger.setLevel(logging.CRITICAL + 1)
        trace.set_recorder(False)
        return
    trace.set_recorder(True)
    log_level = getattr(logging, level_name, logging.INFO)
    if not isinstance(log_level, int):
        log_level = logging.INFO

    formatter = RedactingFormatter(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%m-%d %H:%M:%S",
    )

    root_logger = logging.getLogger()
    # Close pre-existing handlers to prevent descriptor leaks during re-configuration
    for h in list(root_logger.handlers):
        with contextlib.suppress(Exception):
            h.close()
    root_logger.handlers.clear()
    root_logger.setLevel(log_level)

    # Configure stdout logging (always present). On Windows a redirected stdout has the code page of the system, and a
    # character outside it (`✗`) raised in the handler: a call stack on stderr in place of the line. Now it goes out escaped.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")
    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setLevel(log_level)
    stdout_handler.setFormatter(formatter)
    root_logger.addHandler(stdout_handler)

    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("aiogram.dispatcher").addFilter(_short_outages)
    logging.getLogger("httpx").setLevel(logging.WARNING)

    dir_str = str(log_dir or "").strip()
    if not dir_str:
        return
    target_dir = Path(dir_str)
    if not _is_dir_writable(target_dir):
        logging.warning("Log folder not writable path=%s; the logs go to stdout only", dir_str)
        return
    mb = 1024 * 1024
    made: list[RotatingFileHandler] = []
    try:
        # backupCount does not count the live file: 50 + 50 + 30 = 130 MB in total.
        made.append(_make_rotating_handler(target_dir / "events.log", logging.INFO, 10 * mb, 4, formatter, EventLogFilter()))
        made.append(_make_rotating_handler(target_dir / "errors.log", logging.WARNING, 10 * mb, 4, formatter))
        # app.log has INFO and above; with LOG_LEVEL=WARN or ERROR it has only that level and above.
        made.append(_make_rotating_handler(target_dir / "app.log", max(logging.INFO, log_level), 10 * mb, 2, formatter))
    except OSError as exc:
        for handler in made:
            handler.close()
        logging.warning("Log files not opened path=%s: %s; the logs go to stdout only", dir_str, exc)
        return
    for handler in made:
        root_logger.addHandler(handler)
    # A line of level ERROR also writes the recorder lines of its turn to errors.log (app/trace.py).
    root_logger.addHandler(trace.RecorderHandler(made[1]))
    # LOG_LEVEL rules stdout. The files keep their own levels.
    root_logger.setLevel(min(log_level, logging.INFO))


#: SHA-256 of `textwrap.dedent(inspect.getsource(AiohttpSession.create_session))` of the aiogram that
#: `EnvProxySession.create_session` copies (3.33.0).
AIOGRAM_CREATE_SESSION_SHA256 = "df93ddbcbe763581ca6e88ffabfaa44cc724e4b0073fb5c2f6334b531e47af48"


class EnvProxySession(AiohttpSession):
    """The Telegram session of aiogram, with `trust_env=True`: aiohttp then sends each request through
    the proxy of `HTTPS_PROXY` or `HTTP_PROXY` and obeys `NO_PROXY`, as the model client (httpx) does. The
    proxy option of aiogram needs `aiohttp_socks`, which is not a dependency. With no proxy variable, a
    request goes direct, as before. This copies `AiohttpSession.create_session` of aiogram 3.33.0:
    `AIOGRAM_CREATE_SESSION_SHA256` is the hash of that source, and test S47d of `test_suite_ops` fails when
    an aiogram update changes it. Then copy the new source here and write its hash."""

    async def create_session(self) -> aiohttp.ClientSession:
        if self._should_reset_connector:
            await self.close()
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=self._connector_type(**self._connector_init),
                headers={USER_AGENT: f"{SERVER_SOFTWARE} aiogram/{aiogram_version}"},
                trust_env=True,
            )
            self._should_reset_connector = False
        return self._session


_POLL_REPORT_SECONDS = 3600.0


def _polling_readiness(ctx: AppContext | None = None, *, clock: Callable[[], float] = time.monotonic):
    """Report the first successful poll, check the grants that existed at startup, and count the updates each hour."""
    reported = False
    # Without this line, a quiet chat and an intake that lost its messages look the same in the log.
    polls = updates = 0
    since = clock()
    grants = {chat: ctx.store.plans.get(OWNER_GROUP, str(chat)) for chat in ctx.store.owner_groups()} if ctx else {}

    async def observe(make_request, bot: Bot, method):
        nonlocal reported, polls, updates, since
        result = await make_request(bot, method)
        if isinstance(method, GetUpdates):
            polls += 1
            updates += len(result)
            if (now := clock()) - since >= _POLL_REPORT_SECONDS:
                log.info("Telegram polled polls=%d updates=%d seconds=%d", polls, updates, now - since)
                polls = updates = 0
                since = now
        if isinstance(method, GetUpdates) and not reported:
            # A broken stdout must not discard updates already received from Telegram.
            with contextlib.suppress(OSError, ValueError):
                print("[HEALTH] Telegram polling ready.", flush=True)
            reported = True
            if ctx and grants:
                _spawn(check_memberships(ctx, bot, grants), name="group-memberships")
        return result

    return observe


async def _get_me_with_retry(
    bot: Bot,
    *,
    max_retries: int = 5,
    initial_delay: float = 1.0,
    backoff_factor: float = 2.0,
    max_delay: float = 16.0,
):
    """Retrieve bot user identity with bounded exponential backoff on transient errors."""
    delay = initial_delay
    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            return await bot.get_me()
        except TelegramUnauthorizedError:
            # A rejected token will not start working on retry; fail fast.
            # `main` writes the one ERROR line and ends the start.
            raise
        except Exception as exc:
            last_exc = exc
            if attempt == max_retries:
                log.error("Telegram get_me failed attempts=%d error=%s: %s", max_retries, type(exc).__name__, exc)
                raise
            log.warning(
                "Telegram get_me retry attempt=%d/%d: %s; retry_in=%.1fs",
                attempt,
                max_retries,
                exc,
                delay,
            )
            await asyncio.sleep(delay)
            delay = min(max_delay, delay * backoff_factor)
    raise last_exc  # type: ignore[misc]


async def _privacy_selfcheck(bot: Bot, me=None) -> bool:
    """Group learning and random interjection both die if privacy mode is on."""
    if me is None:
        me = await _get_me_with_retry(bot)
    log.info("Bot online: @%s (%s) id=%s", me.username, me.first_name, me.id)
    can_read = bool(getattr(me, "can_read_all_group_messages", False))
    if can_read:
        log.info("Privacy mode: disabled - can read all group messages")
        return True
    log.warning(
        "Privacy mode: still enabled ✗ — the bot can only see @mentions. "
        "Sticker harvesting, member profiling, and spontaneous conversation will not work."
    )
    log.warning(
        "Open Telegram and message @BotFather → /setprivacy → choose @%s → Disable, then restart this process.",
        me.username,
    )
    return False


async def _load_group_titles(bot: Bot, store: Store, chat_ids: Any) -> None:
    """Titles of the allowed groups into `store.group_titles`, for the note in a private chat. A
    group that the bot is not in (or cannot read) is left out."""
    import aiohttp

    for chat_id in sorted(int(c) for c in chat_ids or ()):
        try:
            chat = await bot.get_chat(chat_id)
        except (TimeoutError, AiogramError, aiohttp.ClientError) as exc:
            log.info("Group title unavailable chat=%s: %s", chat_id, type(exc).__name__)
            continue
        store.group_titles.remember(chat_id, getattr(chat, "title", ""))


def build_llm(settings: Settings) -> LLMClient:
    """The model client of the bot, with the reply model of the settings. The caller closes it
    (`aclose`). `tests/eval/nami_cli.py say --real` uses the same function."""
    llm = LLMClient(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        model=settings.llm_model,
        effort=settings.llm_effort,
        reasoning_fields=settings.llm_reasoning_fields,
        timeout=settings.llm_timeout,
        total_timeout=settings.llm_total_timeout,
        max_tokens=settings.llm_max_tokens,
        penalty=settings.llm_penalty,
        thinking_cooldown=settings.llm_thinking_cooldown,
        fallback_base_url=settings.llm_fallback_base_url,
        fallback_model=settings.llm_fallback_model,
        fallback_api_key=settings.llm_fallback_api_key,
        fallback_cooldown=settings.llm_fallback_cooldown,
        primary_wait=settings.llm_primary_wait,
        image_timeout=settings.llm_image_timeout,
        api_keys={g: getattr(settings, f"llm_api_key_{g}") for g in KEY_GROUPS},
        kind_groups={settings.proactive_kind: "reply"},
    )
    apply_models(llm, settings)
    return llm


# Public command set registered to Telegram client command menus.
# Advanced administration and operations are consolidated in the /panel console.
_LOCALIZED_COMMANDS: dict[str, list[BotCommand]] = {
    "zh": [
        BotCommand(command="panel", description="🎛️ 控制中心（性格/节奏/状态）"),
        BotCommand(command="whoami", description="👤 个人画像与群聊印象"),
        BotCommand(command="help", description="📖 功能指南与玩法说明"),
        BotCommand(command="forgetme", description="🙈 退出个人画像记录（保持隐私）"),
        BotCommand(command="rememberme", description="👀 恢复个人画像记录"),
    ],
    "en": [
        BotCommand(command="panel", description="🎛️ Control Center (persona/pacing/status)"),
        BotCommand(command="whoami", description="👤 Persona Profile & Group Impressions"),
        BotCommand(command="help", description="📖 Feature Guide & Instructions"),
        BotCommand(command="forgetme", description="🙈 Opt out of persona memory tracking"),
        BotCommand(command="rememberme", description="👀 Resume persona memory tracking"),
    ],
    "ja": [
        BotCommand(command="panel", description="🎛️ コントロールセンター（性格/テンポ/状態）"),
        BotCommand(command="whoami", description="👤 プロフィールとグループの印象"),
        BotCommand(command="help", description="📖 ガイドと使い方"),
        BotCommand(command="forgetme", description="🙈 プロフィール記録をオプトアウト"),
        BotCommand(command="rememberme", description="👀 プロフィール記録を再開"),
    ],
}


def _default_language() -> str:
    """Language for users whose Telegram language has no entry of its own:
    the deployment locale (BOT_LOCALE) when we have text for it, otherwise English."""
    loc = normalize_locale()
    return loc if loc in _LOCALIZED_COMMANDS else "en"


def command_menus() -> dict[str, list[BotCommand]]:
    """Command menus keyed by Telegram language_code; "" is the default."""
    return {"": _LOCALIZED_COMMANDS[_default_language()], **_LOCALIZED_COMMANDS}


async def _set_commands(bot: Bot) -> None:
    """Register command menus across default, private, and group chat scopes with localization."""
    scopes = (
        BotCommandScopeDefault(),
        BotCommandScopeAllPrivateChats(),
        BotCommandScopeAllGroupChats(),
    )
    for scope in scopes:
        for lang_code, cmds in command_menus().items():
            try:
                await bot.set_my_commands(cmds, scope=scope, language_code=lang_code or None)
            except Exception as exc:
                log.info("Command menu not set scope=%s lang=%s: %s", scope.type, lang_code, exc)


# Telegram profile page, share card, and start page text synchronization.
# The "" (default-language) entries and the display name follow BOT_LOCALE.
BOT_DESCRIPTIONS: dict[str, str] = {
    "zh": "在猫窝里蹲着的鲸鱼，会记人、会接梗、被叫到就回，偶尔自己插一句。",
    "en": "A whale dwelling in a cat nest, remembering friends, bantering, replying on mention, and chiming in.",
    "ja": "猫の巣に潜むクジラ。人を覚え、ネタを拾い、呼ばれたら返事をして、たまに独り言も言います。",
}
BOT_SHORT_DESCRIPTIONS: dict[str, str] = {
    "zh": "猫窝里的鲸鱼，会记人也会接梗。",
    "en": "A whale in a cat nest who remembers friends and banters.",
    "ja": "猫の巣のクジラ。人を覚え、ネタも拾います。",
}


def bot_display_name() -> str:
    """Telegram display name: the persona's catalog name for the deployment locale."""
    return i18n_t("bot_name_fallback", locale=normalize_locale())


def identity_texts(table: dict[str, str]) -> dict[str, str]:
    """A description table keyed by language_code, with "" filled from the deployment locale."""
    return {"": table[_default_language()], **table}


async def set_app_menu_button(bot: Bot, ctx: Any) -> int:
    """The menu button of the private chat of each owner: the control app when its server runs
    (`ctx.panel_app_url`), else the default button of the bot. Returns the count of chats that
    were set. An owner who never wrote to the bot has no chat: Telegram refuses it, and a line
    tells it."""
    import aiohttp

    url = str(getattr(ctx, "panel_app_url", "") or "")
    done = 0
    for owner in sorted(ctx.settings.owner_ids):
        # The text of the button in the language of the app for that owner (as the page).
        text = i18n_t("app_menu_button", locale=control_api.page_locale(ctx, owner, ""))
        button = MenuButtonWebApp(text=text, web_app=WebAppInfo(url=url)) if url else MenuButtonDefault()
        try:
            await bot.set_chat_menu_button(chat_id=owner, menu_button=button)
            done += 1
        except (AiogramError, aiohttp.ClientError, TimeoutError) as exc:
            log.warning("Menu button of an owner not set user=%s error=%s", owner, type(exc).__name__)
    if done:
        log.info("Menu button of the owners set chats=%d app=%s", done, "yes" if url else "no")
    return done


async def _set_identity(bot: Bot, me) -> str:
    """Synchronize bot profile information and localized bio descriptions in Telegram. Returns the name that she has now.

    Name changes have daily limits, so we only update when different from current value.
    Each item is isolated in a try-catch so one failure does not drop descriptions or buttons.
    """
    bot_name = bot_display_name()
    has_name = me.first_name or bot_name
    if me.first_name != bot_name:
        try:
            await bot.set_my_name(name=bot_name)
            has_name = bot_name
        except Exception as exc:
            log.info("Bot name not set: %s", exc)

    descriptions = identity_texts(BOT_DESCRIPTIONS)
    short_descriptions = identity_texts(BOT_SHORT_DESCRIPTIONS)
    for lang in ("", "zh", "en", "ja"):
        desc = descriptions.get(lang)
        if desc:
            try:
                await bot.set_my_description(description=desc, language_code=lang or None)
            except Exception as exc:
                log.info("Bot description not set lang=%s: %s", lang, exc)
        sdesc = short_descriptions.get(lang)
        if sdesc:
            try:
                await bot.set_my_short_description(short_description=sdesc, language_code=lang or None)
            except Exception as exc:
                log.info("Bot short description not set lang=%s: %s", lang, exc)

    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except Exception as exc:
        log.info("Chat menu button not set: %s", exc)
    return has_name


_HEARTBEAT_STEP = 30.0
_PRUNE_EVERY = 20  # Run ledger pruning every 20 heartbeat cycles


def _write_heartbeat(path: str) -> None:
    """Flush heartbeat timestamp to disk via ``asyncio.to_thread`` without blocking event loop."""
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(str(int(time.time())))


async def _heartbeat(path: str, store: Store, stop: asyncio.Event) -> None:
    """Touch a file so the container healthcheck can tell we are still alive.

    `restart: unless-stopped` only notices a dead process. A hung poller looks
    perfectly healthy to Docker, and this is what catches that.

    The same loop caps the append-only tables on a timer, because the message
    window only prunes when a chat is busy and a quiet group would let the
    ledger grow without bound.

    Flushing and pruning are synchronous blocking calls, executed in a thread pool
    to avoid blocking the event loop: stalling the loop would freeze Telegram polling,
    which is exactly the failure condition this probe detects.
    """
    beats = 0
    while not stop.is_set():
        try:
            await asyncio.to_thread(_write_heartbeat, path)
        except OSError as exc:
            log.warning("Heartbeat not written: %s", exc)
        beats += 1
        # Low-frequency maintenance window (every 10 minutes) to eliminate write amplification
        # and prevent checkpoint lock contention with online backup processes.
        if beats % _PRUNE_EVERY == 0:
            try:
                await asyncio.to_thread(store.prune_ledgers)
            except Exception as exc:
                log.warning("Ledger pruning failed error=%s: %s", type(exc).__name__, exc)
            try:
                await asyncio.to_thread(store.wal_checkpoint_truncate)
            except Exception as exc:
                log.warning("WAL checkpoint truncation failed error=%s: %s", type(exc).__name__, exc)

        try:
            await asyncio.wait_for(stop.wait(), timeout=_HEARTBEAT_STEP)
        except TimeoutError:
            continue


async def _maintenance_loop(store: Store, stop: asyncio.Event, log_dir: str | None = None) -> None:
    """Periodic background maintenance loop for database defragmentation.

    Runs decoupled from the liveness heartbeat writer so that database maintenance
    operations cannot stall heartbeat timestamp updates or trigger watchdog restarts.
    """
    while not stop.is_set():
        try:
            res = await asyncio.to_thread(store.maybe_weekly_defrag)
            if res:
                if res.get("error"):
                    log.warning("Weekly database defragmentation stopped reason=%s", res["error"])
                elif res.get("defragmented"):
                    log.info("Weekly database defragmentation done result=%s", res)
        except Exception as exc:
            log.warning("Weekly database defragmentation failed error=%s: %s", type(exc).__name__, exc)
        try:
            purged = await asyncio.to_thread(store.forgetme.purge_stash)
            if purged:
                log.info("Opt-out stash purged items=%d reason=past_undo_window", purged)
        except Exception as exc:
            log.error("Opt-out stash purge failed error=%s: %s", type(exc).__name__, exc)
        try:
            purged_felt = await asyncio.to_thread(store.felt_events.purge_old)
            if purged_felt:
                log.info("Felt events purged events=%d older_than_days=90", purged_felt)
        except sqlite3.Error as exc:
            log.warning("Felt event purge failed: %s", exc)
        try:
            await asyncio.to_thread(notes.purge, store)
        except sqlite3.Error as exc:
            log.warning("Thought purge failed: %s", exc)
        try:
            await asyncio.to_thread(store.activities.purge_old)
        except sqlite3.Error as exc:
            log.warning("Activity purge failed: %s", exc)
        # The debug log can hold chat text, and /forgetme does not reach it: no line stays past KEEP_DAYS.
        removed = await asyncio.to_thread(trace.enforce_age, log_dir)
        if removed:
            log.info("Debug log files deleted files=%d older_than_days=%d", removed, trace.KEEP_DAYS)
        try:
            await asyncio.wait_for(stop.wait(), timeout=600.0)
        except TimeoutError:
            continue


async def _planner_loop(
    worker: PlannerWorker, stop: asyncio.Event, interval: int, evening: DiaryEvening | None = None
) -> None:
    """Lazily synchronize weekly skeleton, daily schedule, and mood curves.

    Wakes up and checks if today's/this week's records exist; if already present,
    returns immediately without emitting model calls. Then her evening diary
    moment (app/diary_evening.py), which also only reads the store until it is due.
    """
    step = max(30, int(interval))
    while not stop.is_set():
        with trace.turn("planner"):
            try:
                await worker.tick()
                if evening is not None:
                    await evening.tick()
            except Exception as exc:
                log.error("Planner loop tick failed error=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=step)
        except TimeoutError:
            continue


def _backfill_wait(done: int, interval: float, retry_after: float | None) -> float:
    """Seconds until the next backfill step.

    After a step that embedded rows: the interval (at least 1 s). After an HTTP
    429 with `Retry-After`: those seconds (5 to 120). After another step
    that embedded nothing (all done, or the service is asleep or down): 60 s.
    """
    if done:
        return max(1.0, float(interval))
    return retry_after if retry_after is not None else 60.0


async def _embedding_backfill_loop(memory: MemoryWorker, stop: asyncio.Event, interval: float) -> None:
    """Embed old memories one batch at a time until none is left, then check rarely."""
    while not stop.is_set():
        done = 0
        try:
            done = await memory.backfill_step()
        except Exception as exc:
            log.warning("Embedding backfill step failed error=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=_backfill_wait(done, interval, memory.backfill_retry_after))
        except TimeoutError:
            continue


HOBBY_TICK_SECONDS = 600


async def _hobby_loop(worker: HobbyWorker, stop: asyncio.Event) -> None:
    """Her free-time job. Most ticks only read two timestamps and return."""
    while not stop.is_set():
        with trace.turn("hobby"):
            try:
                await worker.tick()
            except Exception as exc:
                # The one catch-all of this background task (AGENTS.md rule 3).
                log.error("Hobby tick failed error=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=HOBBY_TICK_SECONDS)
        except TimeoutError:
            continue


WORLD_TICK_SECONDS = 300


async def _world_loop(worker: WorldWorker, stop: asyncio.Event) -> None:
    """Her own time in her world. Most ticks only compare times and return."""
    while not stop.is_set():
        with trace.turn("visit"):
            try:
                await worker.tick()
            except Exception as exc:
                # The one catch-all of this background task (AGENTS.md rule 3).
                log.error("World tick failed error=%s at=%s", type(exc).__name__, raised_at(exc))
        try:
            await asyncio.wait_for(stop.wait(), timeout=WORLD_TICK_SECONDS)
        except TimeoutError:
            continue


async def _sticker_import_task(bot, llm, store, settings, stop: asyncio.Event) -> None:
    """One run after the start: she reads her sticker sets and tags the new stickers."""
    try:
        await import_sticker_sets(bot, llm, store, settings, stop)
    except Exception as exc:
        # The one catch-all of this background task (AGENTS.md rule 3).
        log.error("Sticker import failed error=%s", type(exc).__name__)


async def _follow_up_loop(worker: FollowUpWorker, stop: asyncio.Event) -> None:
    """Look at the owners' private chats every FOLLOW_UP_POLL_SECONDS for a due second thought.

    A poll reads the store only; a model call starts when a turn is due.
    """
    while not stop.is_set():
        with trace.turn("proactive"):
            try:
                await worker.tick()
            except Exception as exc:
                log.error("Follow-up poll failed error=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=FOLLOW_UP_POLL_SECONDS)
        except TimeoutError:
            continue


async def _proactive_loop(worker: ProactiveWorker, stop: asyncio.Event, interval: int) -> None:
    """Periodically check for spontaneous proactive care conversation during quiet lulls.

    Most ticks simply inspect database timestamps and continue sleeping; model
    requests are only dispatched when all conditions are satisfied.
    """
    step = max(60, int(interval))
    while not stop.is_set():
        with trace.turn("proactive"):
            try:
                await worker.tick()
            except Exception as exc:
                log.error("Proactive care tick failed error=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=step)
        except TimeoutError:
            continue


async def _poll_then_shut_down(
    dispatcher: Dispatcher,
    bot: Bot,
    ctx: AppContext,
    *,
    stop: asyncio.Event,
    control_runner: Any,
    companion_server: Any,
    tasks: list[asyncio.Task],
    llm: LLMClient,
    store: Store,
) -> None:
    """Poll Telegram until the polling ends, then stop each part: also when the polling raises or is cancelled.

    The order: the health line on stdout, `stop`, the control app (before the store closes), the loops of
    `tasks`, the other background tasks, the work of memory, the sessions, the model client, the bot, the store.
    """
    try:
        await dispatcher.start_polling(
            bot,
            ctx=ctx,
            allowed_updates=[
                "message",
                "message_reaction",
                "edited_message",
                "callback_query",
                "inline_query",
                "my_chat_member",
            ],
        )
    finally:
        with contextlib.suppress(OSError, ValueError):
            print("[HEALTH] Telegram polling stopped.", flush=True)
        stop.set()
        for task in getattr(ctx, "pending_joins", {}).values():
            task.cancel()
        # First: a request of the control app must not reach the settings after the store closes.
        await control_api.stop(control_runner)
        await companion.stop(companion_server)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        extra_tasks = [t for t in _bg_tasks if not t.done()]
        for t in extra_tasks:
            t.cancel()
        if extra_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*extra_tasks, return_exceptions=True),
                    timeout=5.0,
                )
            except TimeoutError:
                log.warning("Background task cancel at shutdown timed out after=5s; the unfinished tasks are left")
        if getattr(ctx, "memory", None) is not None:
            with contextlib.suppress(Exception):
                await ctx.memory.drain_quiet_work(timeout=5.0)
        await drain_background()
        if getattr(ctx, "embedding_session", None) is not None and not getattr(ctx.embedding_session, "closed", True):
            with contextlib.suppress(Exception):
                await ctx.embedding_session.close()
        with contextlib.suppress(Exception):
            await close_jev_client()
        await llm.aclose()
        await bot.session.close()
        store.checkpoint()
        store.close()
        log.info("Exited cleanly")


async def main(env_file_problems: Iterable[str] = ()) -> int:
    """Run the bot. `env_file_problems`: the problems of `.env` (`config.load_env_file`), each a
    `Configuration error` with exit code 2."""
    settings = Settings.load()
    register_secret_values(model_key_values(settings))
    setup_logging(settings.log_level, settings.log_dir)
    configure_debug_log(settings)
    Settings.log_rejected()

    for warning in settings.warnings():
        log.warning("Setting warning: %s", warning)
    if missing := missing_program():
        log.warning("Media reader limited: %s", missing)
    problems = [*env_file_problems, *settings.validate()]
    if problems:
        for problem in problems:
            log.error("Configuration error: %s", problem)
        return 2

    os.makedirs(settings.data_dir, exist_ok=True)

    async with AsyncExitStack() as stack:
        store = Store(
            os.path.join(settings.data_dir, "bot.db"),
            retention=settings.retention,
            recent_fill=settings.memory_recent_fill,
        )
        stack.callback(store.close)
        stack.callback(store.checkpoint)
        # The values of the old config page of /panel move from their rows into the override file once.
        settings = settings_table.move_old_rows(store, settings)
        settings = restore_groups(settings, store)

        llm = build_llm(settings)
        stack.push_async_callback(llm.aclose)
        stack.push_async_callback(close_jev_client)
        if settings.model_defaults.reply_second and not settings.model_defaults.selected("reply"):
            log.warning("REPLY_MODEL_ORDER=second has no effect: REPLY_PROVIDER is empty, so there is no reply model")

        # Shared persistent connection pool for vector embeddings
        shared_embedding_session = None
        emb_timeout = getattr(settings, "embedding_timeout_seconds", 2.0)
        if settings.memory_vector_enabled and settings.embedding_base_url:
            try:
                import aiohttp
                timeout_cfg = aiohttp.ClientTimeout(total=emb_timeout, sock_connect=min(3.0, emb_timeout))
                shared_embedding_session = aiohttp.ClientSession(timeout=timeout_cfg)
                stack.push_async_callback(shared_embedding_session.close)
            except ImportError:
                log.warning("Shared embedding session unavailable reason=aiohttp_not_installed")

        # Every model request lands in llm_calls, so /stats can answer "what is this
        # bot actually spending, and is anything failing quietly".
        llm.set_recorder(lambda event: store.llm.record_call(**event))
        memory = MemoryWorker(
            store=store,
            llm=llm,
            extract_every=settings.memory_extract_every,
            profile_every=settings.profile_refresh_every,
            tz=local_zone(settings),
            quiet_seconds=settings.memory_quiet_seconds,
            max_batch=settings.memory_max_batch,
            embedding_base_url=settings.embedding_base_url if settings.memory_vector_enabled else "",
            embedding_api_key=settings.embedding_api_key,
            embedding_model=settings.embedding_model,
            embedding_session=shared_embedding_session,
            embedding_timeout=emb_timeout,
            jev_settings=settings,
            embedding_dims=settings.embedding_dims,
        )
        # Persona state and daily schedule: generated and cached lazily in the background
        # to keep the message response path non-blocking.
        planner = PlannerWorker(
            store=store,
            llm=llm,
            tz=local_zone(settings),
            enabled=settings.planner_enabled,
            hour=settings.planner_hour,
            max_tokens=settings.planner_max_tokens,
            schedule=settings.planner_schedule,
            mood=settings.planner_mood,
            muted_names=settings.muted_names,
        )
        ctx = AppContext(
            settings=settings,
            store=store,
            llm=llm,
            memory=memory,
            embedding_session=shared_embedding_session,
        )

        bot = Bot(
            token=settings.tg_bot_token,
            session=EnvProxySession(),
            # Set the object only. The legacy flag also applies inside an explicit preview with a URL.
            default=DefaultBotProperties(parse_mode=None, link_preview=LinkPreviewOptions(is_disabled=True)),
        )
        stack.push_async_callback(bot.session.close)
        bot.session.middleware(_polling_readiness(ctx))
        bot.session.middleware(move_on_refusal(ctx))
        dispatcher = Dispatcher()

        try:
            me = await _get_me_with_retry(bot)
        except TelegramUnauthorizedError:
            # One line, no traceback. Exit code 2 is the same as for a setting that is not valid.
            log.error("TG_BOT_TOKEN was refused by Telegram; get a token from @BotFather")
            return 2
        ctx.bot_id = me.id
        memory.bot_id = me.id
        ctx.bot_name = me.first_name or i18n_t("bot_name_fallback")
        ctx.bot_username = me.username or ""
        # The sender of the report_bug tool: a direct message to an owner, not added to the chat history.
        report_bug.configure(report_bug.bot_sender(bot))

        dispatcher.include_router(router)
        dispatcher.message.middleware(CommandCatchupMiddleware(ctx))

        # Group whitelist access control: intercept events from unauthorized groups, preventing
        # message persistence, welcome replies, memory extraction, and model invocations.
        guard = AccessGuard(ctx)
        dispatcher.message.outer_middleware(GroupMoveMiddleware(ctx))
        dispatcher.message.outer_middleware(guard)
        dispatcher.edited_message.outer_middleware(guard)
        dispatcher.message_reaction.outer_middleware(guard)
        dispatcher.callback_query.outer_middleware(guard)
        chat_locale = ChatLocaleMiddleware(store)
        dispatcher.message.outer_middleware(chat_locale)
        dispatcher.edited_message.outer_middleware(chat_locale)
        dispatcher.callback_query.outer_middleware(chat_locale)
        log.info(
            "Group access: whitelist=%s allow_all=%s (owner private chats always allowed)",
            ",".join(str(i) for i in sorted(settings.allowed_chat_ids)) or "empty",
            "yes" if settings.allow_any_chat else "no",
        )
        ctx.can_read_all_group_messages = await _privacy_selfcheck(bot, me)
        await _load_group_titles(bot, store, startup_group_ids(settings, store, time.time()))
        await _set_commands(bot)
        # At the first start, `me` has the name that a person typed at @BotFather.
        ctx.bot_name = await _set_identity(bot, me)

        tone = settings.persona_tone
        if tone not in TONES:
            log.warning("Unknown PERSONA_TONE=%s; %s is used (valid: %s)", tone, DEFAULT_TONE, "/".join(TONES))

        log.info(
            "Configuration: model=%s effort=%s tone=%s window=%d interject=%.0f%% dataset=%s",
            settings.llm_model,
            settings.llm_effort,
            tone if tone in TONES else DEFAULT_TONE,
            settings.history_window,
            settings.interject_probability * 100,
            os.path.join(settings.data_dir, "bot.db"),
        )
        features_on, features_off = settings.feature_names()
        log.info("Features on=%s off=%s", ",".join(features_on) or "none", ",".join(features_off) or "none")
        if settings.llm_fallback_model:
            if settings.llm_fallback_cooldown > 0:
                use = f"cooldown {settings.llm_fallback_cooldown}s after a fallback answer"
            else:
                use = "used after each primary failure, no cooldown"
            log.info(
                "Fallback provider: %s (%s) primary_wait=%.1fs",
                settings.llm_fallback_model,
                use,
                settings.llm_primary_wait,
            )
        else:
            log.info("Fallback provider: not configured (fails immediately on primary outage)")

        heartbeat_path = os.path.join(settings.data_dir, "heartbeat")
        stop = asyncio.Event()
        heartbeat_task = _spawn(_heartbeat(heartbeat_path, store, stop))
        # The JSON API of the control app, when PANEL_PORT is not 0.
        control_runner = await control_api.start(ctx)
        # If the start fails after this line, the stack closes the server. After `pop_all()` the
        # `finally` of the polling closes it.
        stack.push_async_callback(control_api.stop, control_runner)
        companion_server = await companion.start(ctx, bot)
        stack.push_async_callback(companion.stop, companion_server)
        await set_app_menu_button(bot, ctx)
        maintenance_task = _spawn(_maintenance_loop(store, stop, settings.log_dir))
        # Measures loop stalls; it exits on its own within a second of stop.
        _spawn(LoopLagProbe().run(stop))
        planner_task = _spawn(
            _planner_loop(
                planner, stop, settings.planner_tick_seconds, DiaryEvening(store, llm, ctx, bot_id=me.id)
            )
        )
        # Steady backfill of old memories without a vector; off unless set.
        if settings.memory_vector_enabled and settings.embedding_base_url and settings.embedding_backfill_interval > 0:
            _spawn(_embedding_backfill_loop(memory, stop, settings.embedding_backfill_interval), name="embedding_backfill")

        if settings.hobby_enabled and not settings.searxng_base_url:
            log.warning("HOBBY_ENABLED is set but SEARXNG_BASE_URL is empty: the hobby job is not started")
        elif settings.hobby_enabled:
            _spawn(_hobby_loop(HobbyWorker(store, llm, settings, ctx=ctx), stop), name="hobby")
        if settings.world_enabled:
            _spawn(_world_loop(worker_for(settings)(store, llm, settings, ctx=ctx), stop), name="world")

        # One read of the sticker sets she uses, after the start; it must not delay polling.
        if settings.sticker_enabled and settings.sticker_sets:
            _spawn(_sticker_import_task(bot, llm, store, settings, stop), name="sticker-import")

        # Proactive care scheduler: instantiated and started only when enabled in configuration.
        proactive_task: asyncio.Task | None = None
        if settings.proactive_enabled:
            proactive = ProactiveWorker(
                store=store,
                llm=llm,
                settings=settings,
                ctx=ctx,
                bot=bot,
            )
            ctx.proactive = proactive
            proactive_task = _spawn(
                _proactive_loop(proactive, stop, settings.proactive_tick_seconds)
            )
            if settings.proactive_dm_follow_up:
                follow_up = FollowUpWorker(
                    store=store, llm=llm, settings=settings, ctx=ctx, bot=bot, pause=proactive.pause
                )
                ctx.follow_up = follow_up
                _spawn(_follow_up_loop(follow_up, stop), name="follow-up")

        # Skip offline channel pin sweep by default to avoid removing historical pinned messages.
        if (
            settings.auto_unpin_enabled
            and settings.auto_unpin_sweep_on_start
            and settings.allowed_chat_ids
        ):
            _spawn(sweep_channel_pins(ctx, bot, sorted(settings.allowed_chat_ids)))

        # Early initialization complete; cleanup responsibility transferred to outer finally block.
        stack.pop_all()

    ctx.started_at = time.time() - 2.0
    tasks = [heartbeat_task, maintenance_task, planner_task]
    if proactive_task is not None:
        tasks.append(proactive_task)
    await _poll_then_shut_down(
        dispatcher,
        bot,
        ctx,
        stop=stop,
        control_runner=control_runner,
        companion_server=companion_server,
        tasks=tasks,
        llm=llm,
        store=store,
    )
    return 0


if __name__ == "__main__":
    # Only at the start of the process, not in main() or Settings.load: a test must not read the .env
    # of a clone.
    _added, env_file_problems = load_env_file(os.path.abspath(".env"))
    try:
        raise SystemExit(asyncio.run(main(env_file_problems)))
    except KeyboardInterrupt:
        pass
