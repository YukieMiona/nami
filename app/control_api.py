"""The server of the control app: a JSON API and the page that uses it.

A small HTTP server in the bot process, on a local port (`PANEL_PORT`). How HTTPS reaches the
port is not known here: a tunnel or a reverse proxy leads to it (`PANEL_URL`, the root of a host
name). So the security is in each request of the API, not in the network:

- The header `Authorization: tma <initData>` has the `initData` of a Telegram Mini App.
  `check_init_data()` checks the signature of Telegram for the token of this bot, the age
  (`MAX_AGE` seconds) and the user (`OWNER_IDS`).
- A request with no valid `initData` gets the status 401 and no data, with one answer for each
  reason and each path. Its body is not read.
- An owner has `LIMIT` requests in `WINDOW` seconds. The requests with no valid `initData` have
  their own count of `LIMIT`; more of them get the status 429. So a caller with no credentials
  cannot use up the requests of an owner.
- A body has a maximum of `MAX_BODY` bytes.

The API reads and changes the settings of `settings_table.TABLE` through
`settings_table.describe()` and `apply()`, and an owner can ask for a restart of the process. It
gives no shell, no file access and no database query. The files of the app (`/m/`), `/texts.json`
and `/ui.json` have no data of the bot, so they need no `initData`; no other path gives a file.

    GET  /api/settings          the groups and the settings with their values, and the texts of
                                the page in the language of the user
    POST /api/settings/<KEY>    {"value": ...} changes it; {"reset": true} removes the override
    POST /api/restart           stops the process after `RESTART_DELAY` seconds; the container
                                starts it again
    GET  /api/chats             the allowed groups and the private chat of the owner, each with its
                                tone, pacing, the state of her own messages and its language
    GET  /api/chats/<ID>        one chat of that list: her feelings (the newest events, the members she
                                is cool toward; names go to the owner only) and the counts of the chat
    POST /api/chats/<ID>        one change of a chat of that list: {"tone": ...}, {"pacing": ...},
                                {"proactive_paused": ...}, {"language": ...} or {"reset_feeling": <user ID>}
    GET  /api/chats/<ID>/memories  the newest memories of a chat of that list, with their number and day.
                                `?q=<text>`: only those with this text. `?limit=<n>`: at most `MEMORIES_MAX`
    DELETE /api/chats/<ID>/memories/<NUMBER>  she does not use this memory again (as `/forget_id`)
    GET  /api/chats/<ID>/impressions  her impression of each member of a chat of that list, at most
                                `IMPRESSIONS_MAX`. Her private notes about members stay out
    GET  /api/discover          today: the model use (all, for each kind, for each model), the newest
                                failed attempts, and the outcomes of her own messages. Counts only
    GET  /api/room              her room for the picture of the app: the size, the hour of her clock and
                                the things with their place. 404 when ROOM_ENABLED is off
    GET  /api/status            is she well: the start time, the models and their order, the
                                features that are on, the settings that wait for a restart
    GET  /api/turns             the newest turns of her replies, joins, own messages and follow-ups
                                (`app/activity.py`, at most 200, newest first): the ID, the kind,
                                the chat ID, the times, the outcome and its rule, the model, the
                                bubbles. `?chat=<ID>`: the turns of one chat. No chat text. A restart
                                empties the list.
    GET  /api/turns/<ID>        one turn of that list, with its steps (stage, verdict, rule, ms).
    POST /api/language          {"language": "zh"} stores the language of the app for that owner.
                                It changes only the page: not the language of a chat
    GET  /api/models            the model providers (name, format, the NAME of the key variable, if
                                the key is set and where it comes from, at most its last 4 characters;
                                never a key) and the models of each use in their order
    POST /api/models/use/<USE>  {"order": [{"provider": ..., "model": ..., "effort": ...}]} changes the
                                order of a use at once (an effort is optional); {"reset": true} gives the order of the old settings
    GET  /api/models/presets    the presets of a new provider: id, name, format, base URL, headers,
                                the page that makes a key, the API documentation (static links), and
                                `endpoints` (each format of the preset and its base URL)
    POST /api/models/provider/<NAME>  {"preset": ..., "format": ..., "base_url": ..., "headers": {...},
                                "key": ...}, each field optional, adds or changes a provider of the control
                                app (MODEL_PROVIDERS_APP), live. A field of the body wins over the
                                preset, and the preset over the provider of now. A format of the preset
                                with no base_url takes the base URL of that format. With a key, one request to
                                its model list tests it. A stored key is bound to the host of the base
                                URL: a base URL on another host with no new key leaves the provider with
                                no key. A provider of MODEL_PROVIDERS (the environment) cannot be changed
    DELETE /api/models/provider/<NAME>  removes a provider of the control app and its stored key; refused
                                while an order names it
    GET  /api/models/names/<PROVIDER>  the model names that the provider lists (one request to its
                                model list, with its key); the page has a text field when it gives none
    POST /api/models/key/<PROVIDER>    {"key": "..."} stores a key for the provider in the
                                provider key file (mode 600), live; then one request to its model list
                                tests it. The answer has where the key comes from, at most its last 4
                                characters, and "ok" or the class of the error: never the key
    DELETE /api/models/key/<PROVIDER>  removes the stored key: the key of the environment is used again
    GET  /                      302 to /m/ (the app), with the query; 503 when the image has no bundle
    GET  /m/, /m/<file>         the app (the bundle of `web-miuix/` in `app/web/miuix/`): static files
                                with no data, so they need no `initData`
    GET  /texts.json            the notices of the app in each locale (catalog text, no data of the
                                bot, no `initData`): the loading screen shows one when the app does
                                not start
    GET  /ui.json               {}. With ?seen=<a word of UI_SEEN>, one INFO line tells if the app
                                started on a device, or why not, at most one in 60 s for each word

`Api` has no HTTP and needs only the standard library. aiohttp is imported in `build_app()` and
`start()`, so a test of `Api` runs with no aiohttp.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import math
import os
import re
import signal
import sqlite3
import time
from collections import deque
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from . import activity, chat_settings, model_settings, provider_keys, room
from . import settings_table as table
from .config import local_zone
from .cost import KIND_LABEL, day_start, format_money
from .events import log_event, raised_at
from .i18n import LOCALE_LABELS, SUPPORTED_LOCALES, current_locale, resolve_locale, stored_locale
from .i18n import t as i18n_t
from .llm import error_text
from .llm_types import LLMError
from .names import mask_muted
from .proactive import daily_outcome_counters
from .providers import build_model, order_of, providers_of

log = logging.getLogger("tgbot")

#: The maximum age of an `initData`, in seconds (1 hour).
MAX_AGE = 3600
#: An `auth_date` can be this many seconds after the clock of this host.
CLOCK_SKEW = 60
#: The maximum length of an `initData`, in characters.
MAX_INIT_DATA = 4096
#: The maximum size of a request body, in bytes.
MAX_BODY = 16 * 1024
#: The requests in `WINDOW` seconds: one count for the owners, one for the callers with no valid `initData`.
LIMIT = 120
WINDOW = 60.0
#: The maximum count of topic names in a list value.
MAX_LIST = 16
SCHEME = "tma "
_HASH = re.compile(r"[0-9a-f]{64}")
_LANGUAGE = re.compile(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?")
_TAG = re.compile(r"<[^>]+>")
#: Seconds between the answer to a restart request and the stop of the process.
RESTART_DELAY = 1.0
#: The folder of the files of the control app.
WEB_DIR = Path(__file__).resolve().parent / "web"
#: The control app: the bundle of `web-miuix/`, built by the `miuix` stage of the Dockerfile (or by
#: `web-miuix/build.ps1` or `build.sh`) into `app/web/miuix/`. With no bundle the folder is missing, and `/`
#: answers 503.
MIUIX_DIR = WEB_DIR / "miuix"
MIUIX_PREFIX = "/m/"
MIUIX_TYPES = {
    ".html": "text/html", ".js": "application/javascript", ".mjs": "application/javascript",
    ".wasm": "application/wasm", ".css": "text/css", ".png": "image/png", ".ico": "image/x-icon",
    ".json": "application/json", ".ttf": "font/ttf", ".otf": "font/otf", ".woff2": "font/woff2",
    ".svg": "image/svg+xml", ".xml": "application/xml", ".cvr": "application/octet-stream", ".txt": "text/plain",
    # The license of the font MiSans travels with the font (its condition 4).
    ".pdf": "application/pdf",
}
#: One part of the path of a file of the bundle (Compose puts resources in `composeResources/<package>/`):
#: letters, digits, dot, dash, underscore, and not a name that starts with a dot.
_MIUIX_PART = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}")
#: At most this many parts in a path of the bundle.
_MIUIX_DEPTH = 6
#: The page can load only its own files and the script of Telegram, and can send requests only to
#: this server. Telegram for the web shows a Mini App in a frame of web.telegram.org.
#: 'unsafe-inline' is for styles only: the script of Telegram makes a <style> element for the theme.
#: 'wasm-unsafe-eval' allows the compile of the wasm of the app only, not eval of JavaScript. The
#: workers, the blob: and data: URLs and the fonts are those of the runtime of Compose.
_POLICY = {
    "default-src": "'none'", "script-src": "'self' https://telegram.org 'wasm-unsafe-eval'",
    "style-src": "'self' 'unsafe-inline'", "connect-src": "'self' data: blob:", "img-src": "'self' data: blob:",
    "font-src": "'self' data:", "worker-src": "'self' blob:", "base-uri": "'none'", "form-action": "'none'",
    "frame-ancestors": "https://web.telegram.org https://*.telegram.org",
}


def _csp(policy: dict[str, str]) -> str:
    return "; ".join(f"{name} {value}" for name, value in policy.items())


PAGE_HEADERS = {
    "Content-Security-Policy": _csp(_POLICY),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}
MIUIX_HEADERS = PAGE_HEADERS
#: The texts of the page: the name in the answer, and the key of the locale catalogs.
PAGE_TEXTS = {
    "start_value": "app_start_value", "restart_ask": "panel_table_restart_ask",
    "needs_restart": "panel_table_needs_restart", "pending": "app_pending", "limits": "panel_table_limits",
    "changed": "toast_setting_changed", "stored_for_restart": "toast_setting_restart", "refused": "panel_table_refused",
    "restarting": "toast_restarting", "save": "app_save", "zone_unknown": "app_zone_unknown", "language": "app_language",
    "tab_status": "app_tab_status", "tab_settings": "app_tab_settings", "sec_advanced": "app_sec_advanced",
    "row_restart": "app_row_restart", "row_about": "app_row_about", "about_text": "app_about_text",
    "status_since": "app_status_since", "status_revision": "app_status_revision",
    "status_writer": "app_status_writer", "status_second": "app_status_second", "status_backup": "app_status_backup",
    "status_cooldown": "app_status_cooldown", "status_features_on": "app_status_features_on",
    "status_models": "app_status_models", "none": "app_none", "back": "app_back",
    "models_row": "app_models_row", "models_uses": "app_models_uses", "models_first": "app_models_first", "models_next": "app_models_next", "models_about": "app_models_about",
    "models_from_old": "app_models_from_old", "models_own": "app_models_own", "models_providers": "app_models_providers",
    "models_provider": "app_models_provider", "models_model": "app_models_model", "models_model_default": "app_models_model_default",
    "models_add": "app_models_add", "models_add_confirm": "app_models_add_confirm", "models_remove": "app_models_remove",
    "models_names_failed": "app_models_names_failed", "models_key_set": "app_models_key_set",
    "models_key_missing": "app_models_key_missing", "models_key_here": "app_models_key_here", "models_key_remove": "app_models_key_remove",
    "models_key_remove_ask": "app_models_key_remove_ask",
    "models_refused": "app_models_refused", "replaced": "app_replaced",
    "models_providers_note": "app_models_providers_note", "models_provider_add": "app_models_provider_add",
    "models_name": "app_models_name",
    "models_format": "app_models_format", "models_base_url": "app_models_base_url", "models_key": "app_models_key",
    "models_headers": "app_models_headers", "models_header_name": "app_models_header_name",
    "models_header_value": "app_models_header_value", "models_remove_ask": "app_models_remove_ask",
    "models_test_ok": "app_models_test_ok", "models_test_key": "app_models_test_key",
    "models_test_timeout": "app_models_test_timeout", "models_test_transport": "app_models_test_transport",
    "models_test_failed": "app_models_test_failed", "models_type_openai_chat": "app_models_type_openai_chat",
    "models_type_openai_responses": "app_models_type_openai_responses",
    "models_type_anthropic_messages": "app_models_type_anthropic_messages",
    "models_type_gemini_generate": "app_models_type_gemini_generate", "models_connect": "app_models_connect",
    "models_count": "app_models_count",
    "tab_chats": "app_tab_chats", "chats_search": "app_chats_search",
    "chat_private": "app_chat_private", "chat_tone": "app_chat_tone",
    "chat_tone_about": "app_chat_tone_about", "chat_pacing": "app_chat_pacing", "chat_pacing_about": "app_chat_pacing_about",
    "chat_proactive": "app_chat_proactive", "chat_proactive_about": "app_chat_proactive_about",
    "chat_proactive_disabled": "app_chat_proactive_disabled", "chat_proactive_not_configured": "app_chat_proactive_not_configured",
    "chat_language": "app_chat_language", "chat_language_about": "app_chat_language_about", "default": "app_default",
    "chat_changed": "app_chat_changed", "chat_untitled": "app_chat_untitled",
    "tab_discover": "app_tab_discover", "today": "app_today", "today_requests": "app_today_requests",
    "today_attempts": "app_today_attempts", "today_failed": "app_today_failed", "today_tokens": "app_today_tokens",
    "today_cost": "app_today_cost", "by_kind": "app_by_kind", "by_model": "app_by_model",
    "count_requests": "app_count_requests", "count_attempts": "app_count_attempts", "count_failed": "app_count_failed",
    "mean_time": "app_mean_time", "failures": "app_failures", "attempt_number": "app_attempt_number",
    "own_messages": "app_own_messages", "own_sent": "app_own_sent",
    "own_passed": "app_own_passed", "own_dropped": "app_own_dropped", "own_failed": "app_own_failed",
    "chat_feelings": "app_chat_feelings", "chat_cool": "app_chat_cool",
    "chat_reset_feeling": "app_chat_reset_feeling",
    "chat_reset_ask": "app_chat_reset_ask", "chat_affinity": "app_chat_affinity",
    "felt_warm": "app_felt_warm", "felt_tease": "app_felt_tease", "felt_rude": "app_felt_rude",
    "felt_hurt": "app_felt_hurt", "felt_other": "app_felt_other", "chat_counts": "app_chat_counts",
    "chat_messages": "app_chat_messages", "chat_memories": "app_chat_memories", "chat_stickers": "app_chat_stickers",
    "chat_impressions": "app_chat_impressions", "memory_search": "app_memory_search", "memory_delete": "app_memory_delete", "memory_delete_ask": "app_memory_delete_ask",
    "memory_deleted": "app_memory_deleted", "not_changed": "toast_setting_refused", "more": "app_more",
    "chat_stickers_answered": "app_chat_stickers_answered", "chat_reactions_today": "app_chat_reactions_today",
    "room": "app_room", "activity": "app_activity", "activity_reply": "app_activity_reply", "activity_join": "app_activity_join",
    "activity_own": "app_activity_own", "activity_follow_up": "app_activity_follow_up",
    "activity_passed": "app_activity_passed", "activity_waited": "app_activity_waited",
    "activity_unknown": "app_activity_unknown", "activity_model": "app_activity_model",
    "activity_bubbles": "app_activity_bubbles", "activity_took": "app_activity_took", "activity_steps": "app_activity_steps",
}
#: The notices that the page shows when it has no answer of the API (`GET /texts.json`): the
#: loading screen of the app shows `start_failed` when the app does not start (`bridge.js`).
PAGE_NOTICES = {
    "start_failed": "app_notice_start_failed", "no_connection": "app_notice_no_connection",
    "sign_in_old": "app_notice_sign_in_old", "no_answer": "app_notice_no_answer", "retry": "app_retry",
}
#: If the app started on a device, or why it did not: the value of `GET /ui.json?seen=<value>`
#: that `bridge.js` sends. Only these fixed words are logged; any other value is not.
UI_SEEN = frozenset({"started", "start_timeout", "old_browser", "memory", "download", "graphics", "script_error", "rejection"})
#: The minimum time between two log lines of the same value (the path needs no initData).
UI_SEEN_GAP = 60.0
_ui_seen_at: dict[str, float] = {}
#: The kind of the `plans` row with the language of the app for an owner (the key is the user ID).
#: It is not the language of a chat (`chat_locale`), which also sets how she talks and plans there.
PANEL_LOCALE_KIND = "panel_locale"


def _notices() -> bytes:
    """`GET /texts.json`: each notice of the page in each locale, as JSON. It is made for each
    request: the catalogs can be loaded again while the process runs."""
    data = {
        locale: {name: _plain_text(i18n_t(key, locale=locale)) for name, key in PAGE_NOTICES.items()}
        for locale in SUPPORTED_LOCALES
    }
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def miuix_available() -> bool:
    """Whether the bundle of the miuix app is in the image (its page and its script)."""
    return (MIUIX_DIR / "index.html").is_file() and (MIUIX_DIR / "nami.js").is_file()


def miuix_file(path: str) -> tuple[Path, str] | None:
    """The file of the miuix bundle for a path under `/m/` and its type, or None: a part that is not a
    plain name, a type that is not in MIUIX_TYPES, a file that is not there, or a path that leads out of
    the folder (a link). The path is untrusted input. The file is not read here: the server sends it
    from the disk (no copy in memory)."""
    name = path[len(MIUIX_PREFIX):] or "index.html"
    parts = name.split("/")
    if len(parts) > _MIUIX_DEPTH or not all(_MIUIX_PART.fullmatch(part) for part in parts):
        return None
    kind = MIUIX_TYPES.get(Path(parts[-1]).suffix.lower())
    if kind is None:
        return None
    try:
        root = MIUIX_DIR.resolve(strict=True)
        found = (root / name).resolve(strict=True)
    except OSError:
        return None
    if root not in found.parents or not found.is_file():
        return None
    return found, kind


# A link of the page of the miuix app to a file of the bundle: a plain name with no scheme.
_MIUIX_LINK = re.compile(r'(\s(?:src|href)=")([A-Za-z0-9_-][A-Za-z0-9_.-]*\.(?:js|css))(")')


def miuix_page(found: Path) -> bytes:
    """The page of the miuix app with a version in each link to a script or a style of the bundle
    (`nami.js?v=<12 hex>`). The version is a hash of the names, sizes and change times of the
    top-level files of the bundle, so a new build has new links. A proxy can set a browser cache time
    on these files (the tunnel sets 4 hours), and an old `nami.js` loads the wasm files of an old build,
    which are gone after a deploy. The page itself is sent with `no-store`."""
    text = found.read_text(encoding="utf-8")
    seal = hashlib.sha256()
    for item in sorted(found.parent.iterdir()):
        if item.is_file():
            stat = item.stat()
            seal.update(f"{item.name}:{stat.st_size}:{stat.st_mtime_ns}\n".encode())
    version = seal.hexdigest()[:12]
    return _MIUIX_LINK.sub(lambda m: f"{m.group(1)}{m.group(2)}?v={version}{m.group(3)}", text).encode("utf-8")


def note_ui_seen(value: str, now: float) -> bool:
    """Log one INFO line for a value of `UI_SEEN`; True when it was logged. Any other value, and a
    second line of the same value within UI_SEEN_GAP seconds, is not logged: the value is untrusted."""
    if value not in UI_SEEN or now - _ui_seen_at.get(value, float("-inf")) < UI_SEEN_GAP:
        return False
    _ui_seen_at[value] = now
    log_event(log, "Control app start word=%s", value)
    return True


def static_file(path: str) -> tuple[bytes, str] | None:
    """The content and the type of a file of the page, or None for a path that is not one (or a
    file that cannot be read)."""
    if path == "/texts.json":
        return _notices(), "application/json"
    if path == "/ui.json":
        # `bridge.js` tells with ?seen= if the app started. No data, no initData.
        return b"{}", "application/json"
    return None


def init_data_language(init_data: str) -> str:
    """The language of the user of an `initData` that `check_init_data()` accepted ("" when it has
    none). The value is untrusted text: only a language tag is kept."""
    try:
        user = json.loads(dict(parse_qsl(init_data, keep_blank_values=True)).get("user", ""))
    except (ValueError, RecursionError):
        return ""
    language = user.get("language_code") if isinstance(user, dict) else None
    return language if isinstance(language, str) and _LANGUAGE.fullmatch(language) else ""


def _plain_text(text: str) -> str:
    """A catalog text with no HTML tags: the page puts it into the document as text."""
    return html.unescape(_TAG.sub("", text))


def page_locale(ctx: Any, user_id: int, language: str) -> str:
    """The locale of the page for an owner: the language that the owner set on the page; else
    the language of the private chat of the owner (the language button of /panel; a private chat
    has the user ID as its chat ID); else the language of the Telegram client (`language`); else
    the locale of the bot. A database error gives the next one in that order."""
    read = getattr(getattr(getattr(ctx, "store", None), "plans", None), "get", None)
    if read is not None:
        try:
            stored = stored_locale(read, PANEL_LOCALE_KIND, user_id) or chat_settings.locale_of(ctx.store, user_id)
        except sqlite3.Error as exc:
            log.warning("Language of the app not read error=%s", type(exc).__name__)
            stored = None
        if stored:
            return stored
    client = resolve_locale(language)
    return client if client in SUPPORTED_LOCALES else current_locale()


def page_view(data: dict[str, Any], locale: str) -> dict[str, Any]:
    """`settings_table.describe()` with the texts that the page shows, in `locale` (from
    `page_locale()`): the title of each group, the name and the line of each setting, the texts
    of the page, and the languages that the page can have."""
    data["language"] = locale
    data["languages"] = [{"code": code, "label": LOCALE_LABELS.get(code, code)} for code in SUPPORTED_LOCALES]
    for group in data["groups"]:
        group["title"] = _plain_text(i18n_t(f"setgroup_{group['name']}", locale=locale))
        for row in group["settings"]:
            row["name"] = _plain_text(i18n_t(f"set_{row['key']}", locale=locale))
            row["about"] = "" if row["kind"] == "text" else _plain_text(i18n_t(f"set_{row['key']}_about", locale=locale))
            row["short"] = _short_name(row["key"], locale)
            row["part_title"] = _plain_text(i18n_t(f"setpart_{row['part']}", locale=locale)) if row["part"] else ""
            # The words for the values, in the order of `choices`: the page shows these and posts the value.
            row["labels"] = [_value_label(table.BY_KEY[row["key"]], value, locale) for value in row["choices"]]
    data["texts"] = {name: _plain_text(i18n_t(key, locale=locale)) for name, key in PAGE_TEXTS.items()}
    return data


def _value_label(row: table.Setting, value: str, locale: str) -> str:
    """What the page shows for a value of a row (`settings_table.choice_key`)."""
    key = table.choice_key(row, value)
    return _plain_text(i18n_t(key, locale=locale)) if key else value


def _short_name(name: str, locale: str) -> str:
    """The name of a setting on the page of its group, or "" when it has only its full name."""
    key = f"setshort_{name}"
    text = i18n_t(key, locale=locale)
    return "" if text == key else _plain_text(text)


def _feature(name: str, locale: str) -> dict[str, str]:
    """A feature of `Settings.feature_names()` with its name for a person in `locale`. A feature
    with no catalog text keeps its short name."""
    key = f"app_feature_{name}"
    text = i18n_t(key, locale=locale)
    return {"id": name, "name": name if text == key else _plain_text(text)}


def status_view(ctx: Any, locale: str) -> dict[str, Any]:
    """`GET /api/status`: facts of the running bot, as plain data. No chat text, no chat ID and no
    secret: model names, feature names and a time. (The settings that wait for a restart are in
    `GET /api/settings`.)"""
    settings = ctx.settings
    status = getattr(getattr(ctx, "llm", None), "provider_status", None)
    models = status() if callable(status) else {}
    primary = str(models.get("model") or getattr(settings, "llm_model", "") or "")
    first = str(models.get("reply_model") or "")
    names = getattr(settings, "feature_names", None)
    on = names()[0] if callable(names) else []
    # The commit of the image (the build argument NAMI_REVISION): 7 to 64 hex characters (SHA-1 has 40, SHA-256
    # has 64), or "".
    revision = os.environ.get("NAMI_REVISION", "").strip().lower()
    return {
        "started_at": int(getattr(ctx, "started_at", 0) or 0),
        "revision": revision[:12] if re.fullmatch(r"[0-9a-f]{7,64}", revision) else "",
        "models": {
            # The model that writes a reply first, the one that answers when it fails, and the backup.
            "writer": first or primary,
            "second": primary if first else str(models.get("second_model") or ""),
            "backup": str(models.get("fallback_model") or ""),
            # The name of the primary model while it is in its cooldown (the requests then go to the
            # next model first); "" when it is not. It is the primary, also when a reply model is first.
            "primary_in_cooldown": primary if models.get("primary_in_cooldown") else "",
        },
        "features_on": [_feature(str(name), locale) for name in on],
    }


#: The variable that holds the key of each provider of the old settings (a name, for the page).
OLD_KEY_ENV = {
    model_settings.PRIMARY: "LLM_API_KEY", model_settings.FALLBACK: "LLM_FALLBACK_API_KEY",
    model_settings.ANTHROPIC: "ANTHROPIC_API_KEY",
}
#: The providers of the old settings that a person knows by their role. Each other provider keeps its name.
PROVIDER_LABELS = {model_settings.PRIMARY: "app_provider_primary", model_settings.FALLBACK: "app_provider_fallback"}
MODELS_PATH = "/api/models"
MODEL_USE_PATH = "/api/models/use/"
MODEL_NAMES_PATH = "/api/models/names/"
MODEL_KEY_PATH = "/api/models/key/"
MODEL_PRESETS_PATH = "/api/models/presets"
MODEL_PROVIDER_PATH = "/api/models/provider/"
#: The turns of the page Activity: `GET /api/turns[?chat=<id>]` and `GET /api/turns/<id>`.
TURNS_PATH = "/api/turns"
#: Her impression of each member of a chat: `GET /api/chats/<ID>/impressions`.
IMPRESSIONS_PATH = re.compile(r"/api/chats/(-?[0-9]{1,20})/impressions")
#: The most members on the page of her impressions.
IMPRESSIONS_MAX = 200
#: The memories of a chat: `GET .../memories[?q=<text>&limit=<n>]` and `DELETE .../memories/<number>`.
MEMORIES_PATH = re.compile(r"/api/chats/(-?[0-9]{1,20})/memories(?:/([0-9]{1,18}))?")
MEMORIES_STEP = 50
MEMORIES_MAX = 500
MEMORIES_QUERY_CHARS = 100
_HTTP_STATUS = re.compile(r"HTTP (\d{3})\b")


def key_view(settings: Any, name: str, providers: dict[str, Any] | None = None) -> dict[str, Any]:
    """Where the key of the provider `name` comes from, for an answer: `stored` (the control app),
    `environment` or `none`, and at most its last 4 characters (`provider_keys.key_end`). Never the key.
    `providers`: the result of `providers_of(settings)`, when the caller has it."""
    provider = (providers_of(settings) if providers is None else providers).get(name)
    key = provider.key if provider is not None else ""
    if name in dict(getattr(settings, "provider_keys", ())):
        source = "stored"
    else:
        source = "environment" if key else "none"
    return {"key_set": bool(key), "key_source": source, "key_end": provider_keys.key_end(key)}


def key_error_class(exc: BaseException) -> str:
    """The class of the error of a key test: `http_<status>`, `timeout`, `transport` or `failed`. The
    text of the error is not given: only its class."""
    text = str(exc)
    status = _HTTP_STATUS.match(text)
    if status:
        return f"http_{status.group(1)}"
    if "timeout" in text:
        return "timeout"
    if text.startswith("Attempt failed"):
        return "transport"
    return "failed"


def presets_view() -> dict[str, Any]:
    """`GET /api/models/presets`: the presets of a new provider (`model_settings.PRESETS`). No key."""
    return {"presets": [
        {"id": preset.id, "name": preset.name, "format": preset.format, "base_url": preset.base_url,
         "headers": dict(preset.headers), "keys_url": preset.keys_url, "docs_url": preset.docs_url,
         "endpoints": preset.endpoints()}
        for preset in model_settings.PRESETS
    ]}


def provider_rows(settings: Any) -> list[dict[str, Any]]:
    """The providers of `settings` for an answer: name, format, `source` (`built_in`: the old settings;
    `environment`: MODEL_PROVIDERS; `app`: the control app), base URL and headers (not for a built-in
    provider; header values are not secret), the NAME of the key variable, if it has a value (`key_env_set`: with no
    stored key, that key is used), and where the key comes from (`key_view`). No key."""
    from_env, from_app, _problems = model_settings.provider_lists(settings)
    env_names = {spec.name for spec in from_env}
    specs = {spec.name: spec for spec in model_settings.all_providers(from_env, from_app)}
    rows = []
    known = providers_of(settings)
    for name, provider in known.items():
        spec = specs.get(name)
        source = "built_in" if spec is None else "environment" if name in env_names else "app"
        key_env = spec.key_env if spec is not None else OLD_KEY_ENV.get(name, "")
        rows.append({
            "name": name, "format": provider.format, "built_in": spec is None, "source": source,
            "base_url": spec.base_url if spec is not None else "",
            "headers": dict(spec.headers) if spec is not None else {},
            "key_env": key_env, "key_env_set": bool(key_env and os.environ.get(key_env, "").strip()),
            "model": provider.model, **key_view(settings, name, known),
        })
    return rows


def models_view(ctx: Any, locale: str) -> dict[str, Any]:
    """`GET /api/models`: the providers (`provider_rows`) and the models of each use, as plain data.
    No key is in the answer. Of a provider of the environment, the page can change only the key;
    a provider of the control app can change in full."""
    settings = ctx.settings
    providers = provider_rows(settings)
    for row in providers:
        # `name` is what a change posts; `label` is what the page shows.
        key = PROVIDER_LABELS.get(row["name"])
        row["label"] = _plain_text(i18n_t(key, locale=locale)) if key else row["name"]
    uses = []
    for use in model_settings.USES:
        entries, own = order_of(settings, use)
        uses.append({
            "use": use, "title": _plain_text(i18n_t(f"app_models_use_{use}", locale=locale)),
            "about": _plain_text(i18n_t(f"app_models_use_{use}_about", locale=locale)), "own": own,
            # The page posts the entries back in their new order, so an effort must be in them.
            "order": [{"provider": entry.provider, "model": entry.model, **({"effort": entry.effort} if entry.effort else {})}
                      for entry in entries],
        })
    return {
        "uses": uses, "providers": providers, "formats": list(model_settings.FORMATS),
        "order_max": model_settings.ORDER_MAX, "providers_max": model_settings.PROVIDERS_MAX,
    }


#: The newest failed attempts in `GET /api/discover`.
FAILURES = 5


def _use(row: dict[str, Any]) -> dict[str, int]:
    """The counts of one row of `llm_calls`, as whole numbers."""
    calls = int(row.get("calls") or 0)
    return {
        "requests": int(row.get("requests") or calls),
        "attempts": calls,
        "failed": int(row.get("failed") or 0),
        "output_tokens": int(row.get("output_tokens") or 0),
        # The mean time of one attempt, in ms.
        "mean_ms": int((row.get("duration_ms") or 0) / calls) if calls else 0,
    }


def _kind(kind: str, locale: str) -> str:
    key = KIND_LABEL.get(kind)
    return _plain_text(i18n_t(key, locale=locale)) if key else kind


def _by_label(rows: list[dict[str, Any]], locale: str) -> list[dict[str, Any]]:
    """The use for each label of a kind: the kinds with one label (`reply` and `chat`) are one row."""
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        label = _kind(str(row.get("kind") or ""), locale)
        item = out.setdefault(label, {"label": label, "requests": 0, "attempts": 0, "failed": 0, "output_tokens": 0, "time_ms": 0})
        use = _use(row)
        for key in ("requests", "attempts", "failed", "output_tokens"):
            item[key] += use[key]
        item["time_ms"] += int(row.get("duration_ms") or 0)
    for item in out.values():
        item["mean_ms"] = int(item.pop("time_ms") / item["attempts"]) if item["attempts"] else 0
    return sorted(out.values(), key=lambda item: (-item["attempts"], item["label"]))


def _clock(ts: int, tz: tzinfo) -> str:
    """HH:MM of a time in the time zone of the bot, as "today" is."""
    return datetime.fromtimestamp(ts, tz).strftime("%H:%M")


def room_view(ctx: Any, *, now: float) -> dict[str, Any]:
    """`GET /api/room`: what the picture of her room needs. Her words about a thing go through `room.shown`, as in
    `room_look`: not those from an answer to a member who used /forgetme (rule 1)."""
    settings = ctx.settings
    things = room.shown(room.load(settings), settings, hidden=room.opted_out_check(ctx.store), owner_view=True)
    return {
        "x": room.ROOM_X, "y": room.ROOM_Y,
        "hour": datetime.fromtimestamp(now, local_zone(settings, default=0)).hour,
        "things": [{**{key: thing[key] for key in ("id", "kind", "name", "note", "colour", "x", "y", "turn", "on")},
                    "item": thing.get("item", "")} for thing in things],
    }


def discover_view(ctx: Any, locale: str, user_id: int, *, now: float | None = None) -> dict[str, Any]:
    """`GET /api/discover`: the facts of today (from local midnight). Counts, kinds, model names
    and times only: no chat text, no chat ID, no title, and not the `error` field of a failed
    attempt (it can hold a part of the message of a provider). An error of the database goes to
    the caller."""
    settings, store = ctx.settings, ctx.store
    now = time.time() if now is None else now
    tz = local_zone(settings, default=0)
    since = day_start(now, tz)
    total = store.llm.usage_since(since)
    spent = store.llm.spend_since(since, overrides=getattr(settings, "cost_prices", None))
    own = {"sent": 0, "passed": 0, "dropped": 0, "failed": 0}
    # The private chats of each owner, and the groups: the same chats for each owner who asks.
    chats: set[int] = set()
    for owner in sorted(getattr(settings, "owner_ids", ()) or ()) or [user_id]:
        chats.update(chat_settings.chat_ids(settings, store, int(owner), now=now))
    for chat_id in sorted(chats):
        for outcome, count in daily_outcome_counters(store, chat_id, now, tz).items():
            own[outcome] = own.get(outcome, 0) + int(count or 0)
    return {
        "since": since,
        "total": {**_use(total), "cost": format_money(float(spent or 0.0))},
        "by_kind": _by_label(store.llm.usage_by_kind_since(since), locale),
        # A request that went to a second model counts once for each model: the attempts are the measure.
        "by_model": [{"model": str(row.get("model") or ""), **{k: v for k, v in _use(row).items() if k != "requests"}}
                     for row in store.llm.usage_by_model_since(since)],
        "failures": [{"ts": int(row.get("ts") or 0), "time": _clock(int(row.get("ts") or 0), tz),
                      "kind": _kind(str(row.get("kind") or ""), locale),
                      "model": str(row.get("model") or ""), "attempt": int(row.get("attempt") or 1)}
                     for row in store.llm.recent_failures(since, FAILURES)],
        "own_messages": own,
        "room": bool(getattr(settings, "room_enabled", False)),
    }


def stop_process() -> None:
    """Stop the process with the signal that the dispatcher handles; the container starts it again."""
    os.kill(os.getpid(), signal.SIGTERM)


def _restart_soon() -> None:
    """`stop_process()` after `RESTART_DELAY` seconds. It needs a running event loop. The inline
    pages (`handlers/panel_table.py`) use the same delay and the same function."""
    asyncio.get_running_loop().call_later(RESTART_DELAY, stop_process)


def sign_init_data(fields: dict[str, str], token: str) -> str:
    """The hash that Telegram gives for the fields of an `initData` and the token of a bot
    (https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app)."""
    lines = "\n".join(f"{name}={value}" for name, value in sorted(fields.items()) if name != "hash")
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    # A header with bytes that are not UTF-8 has surrogates (the HTTP layer decodes it so): they
    # become the bytes again here, and do not raise.
    return hmac.new(secret, lines.encode("utf-8", "surrogateescape"), hashlib.sha256).hexdigest()


def check_init_data(
    init_data: str, token: str, owner_ids: frozenset[int], *, now: float | None = None,
) -> tuple[int, str]:
    """The user ID of a valid `initData` of an owner, and "". Else 0 and the reason, a word for a
    log line. Each part of `init_data` is untrusted input."""
    if not init_data or len(init_data) > MAX_INIT_DATA or not token:
        return 0, "no_init_data"
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return 0, "not_parsed"
    fields = dict(pairs)
    if len(fields) != len(pairs):
        return 0, "field_two_times"
    given = fields.get("hash", "")
    # The hash is 64 hex characters. (`compare_digest` raises for text that is not ASCII.)
    if not _HASH.fullmatch(given) or not hmac.compare_digest(sign_init_data(fields, token).encode(), given.encode()):
        return 0, "bad_signature"
    # From here the fields are what Telegram signed for this bot.
    stamp = fields.get("auth_date", "")
    if not stamp.isascii() or not stamp.isdigit() or len(stamp) > 12:
        return 0, "no_auth_date"
    made = int(stamp)
    age = (time.time() if now is None else now) - made
    if age > MAX_AGE or age < -CLOCK_SKEW:
        return 0, "too_old"
    try:
        user = json.loads(fields.get("user", ""))
    except (ValueError, RecursionError):
        return 0, "no_user"
    user_id = user.get("id") if isinstance(user, dict) else None
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id not in owner_ids:
        return 0, "not_an_owner"
    return user_id, ""


def _valid_value(value: Any) -> bool:
    """A value of a request body that `settings_table.change()` can get: text, a switch, a whole
    number or a finite number. (`math.isfinite` raises for a whole number of 400 digits; the table
    refuses such a number by its limits.)"""
    if isinstance(value, (bool, str, int)):
        return True
    return isinstance(value, float) and math.isfinite(value)


class _Count:
    """`LIMIT` events in `WINDOW` seconds."""

    def __init__(self) -> None:
        self._times: deque[float] = deque()

    def full(self, now: float) -> bool:
        """True when the window has `LIMIT` events; else the event of `now` is counted."""
        times = self._times
        while times and now - times[0] > WINDOW:
            times.popleft()
        if len(times) >= LIMIT:
            return True
        times.append(now)
        return False


class Api:
    """The API with no HTTP. `answer()` gets the parts of a request and gives the status and the
    data of the answer; it is `admit()` (who sends it) and then `route()` (what it asks). The
    server calls the 2 parts, and reads the body only between them. `ctx` is the context of the
    bot (`settings`, and the parts that a live setting changes). `clock` gives the time of now."""

    def __init__(self, ctx: Any, *, clock: Any = time.time, ticks: Any = time.monotonic, restart: Any = None) -> None:
        self.ctx = ctx
        # What a restart request calls (a test gives a double).
        self._restart = restart or _restart_soon
        self.clock = clock
        # The limits and the log lines count with a clock that does not go back (`ticks`): a
        # change of the host clock must not hold a window open. The age check uses `clock`.
        self.ticks = ticks
        self._owners = _Count()
        self._others = _Count()
        self._told: dict[str, tuple[float, int]] = {}

    def _tell(self, kind: str, what: str, *values: Any) -> None:
        """One WARN line in `WINDOW` seconds for each kind of request that gets no data (each
        reason of a refusal is a kind): a caller with no credentials must not fill the log, and
        the lines of a scanner must not hide a different reason. `more` is the count of requests
        of the kind that had no line."""
        now = self.ticks()
        last = self._told.get(kind)
        if last is not None and now - last[0] < WINDOW:
            self._told[kind] = (last[0], last[1] + 1)
            return
        log.warning(what + " more=%d", *values, last[1] if last else 0)
        self._told[kind] = (now, 0)

    def admit(self, method: str, authorization: str) -> tuple[int, tuple[int, dict[str, Any]] | None]:
        """The user ID of the owner who sends the request, and None. Else 0 and the answer."""
        tick = self.ticks()
        init_data = authorization[len(SCHEME):] if authorization.startswith(SCHEME) else ""
        settings = self.ctx.settings
        user_id, problem = check_init_data(init_data, settings.tg_bot_token, settings.owner_ids, now=self.clock())
        if problem:
            if self._others.full(tick):
                self._tell("limit_others", "Control API request limit reached for=others limit=%d window=%d s", LIMIT, int(WINDOW))
                return 0, (429, {"error": "too_many_requests"})
            # One answer for each reason, and for each path: a caller must not learn which check
            # refused it, or which paths the API has.
            self._tell(problem, "Control API request refused reason=%s method=%s", problem, method[:8])
            return 0, (401, {"error": "unauthorized"})
        if self._owners.full(tick):
            self._tell("limit_owners", "Control API request limit reached for=owners limit=%d window=%d s", LIMIT, int(WINDOW))
            return 0, (429, {"error": "too_many_requests"})
        return user_id, None

    def route(self, method: str, path: str, body: bytes, user_id: int, language: str = "") -> tuple[int, dict[str, Any]]:
        """The answer for a request of the owner `user_id`. `language` is the language of that
        user, for the texts of `GET /api/settings`. `path` can end with a query (`?chat=-100123`)."""
        path, _, query = path.partition("?")
        if path == TURNS_PATH and method == "GET":
            return self._turns(query)
        if path.startswith(TURNS_PATH + "/") and method == "GET":
            found = activity.find(path[len(TURNS_PATH) + 1:]) if re.fullmatch(r"/[0-9a-f]{8}(-[0-9]{1,3})?", path[len(TURNS_PATH):]) else None
            return (200, found) if found is not None else (404, {"error": "not_a_turn"})
        if path == "/api/settings" and method == "GET":
            return 200, page_view(table.describe(self.ctx), page_locale(self.ctx, user_id, language))
        if path == "/api/language" and method == "POST":
            return self._set_language(body, user_id)
        if path == "/api/chats" and method == "GET":
            return self._chats(user_id, language)
        impressions = IMPRESSIONS_PATH.fullmatch(path)
        if impressions is not None and method == "GET":
            return self._impressions(int(impressions[1]), user_id)
        memories = MEMORIES_PATH.fullmatch(path)
        if memories is not None:
            chat_id, number = int(memories[1]), memories[2]
            if number is None and method == "GET":
                return self._memories(chat_id, query, user_id)
            if number is not None and method == "DELETE":
                return self._forget_memory(chat_id, int(number), user_id)
            return 404, {"error": "not_found"}
        if path.startswith("/api/chats/") and method == "GET":
            return self._chat(path[len("/api/chats/"):], user_id, language)
        if path.startswith("/api/chats/") and method == "POST":
            return self._change_chat(path[len("/api/chats/"):], body, user_id)
        if path == "/api/discover" and method == "GET":
            try:
                return 200, discover_view(self.ctx, page_locale(self.ctx, user_id, language), user_id)
            except sqlite3.Error as exc:
                log.warning("Discover view not read error=%s", type(exc).__name__)
                return 503, {"error": "not_read"}
        if path == "/api/room" and method == "GET":
            if not getattr(self.ctx.settings, "room_enabled", False):
                return 404, {"error": "no_room"}
            try:
                return 200, room_view(self.ctx, now=self.clock())
            except (OSError, room.RoomUnreadable) as exc:
                log.warning("Room not read error=%s", type(exc).__name__)
                return 503, {"error": "not_read"}
        if path == "/api/status" and method == "GET":
            return 200, status_view(self.ctx, page_locale(self.ctx, user_id, language))
        if path.startswith("/api/settings/") and method == "POST":
            return self._write(path[len("/api/settings/"):], body, user_id)
        if path == MODELS_PATH and method == "GET":
            return 200, models_view(self.ctx, page_locale(self.ctx, user_id, language))
        if path == MODEL_PRESETS_PATH and method == "GET":
            return 200, presets_view()
        if path.startswith(MODEL_USE_PATH) and method == "POST":
            use = path[len(MODEL_USE_PATH):].lower()
            if use not in model_settings.USES:
                return 404, {"error": "not_a_use"}
            return self._change_models(model_settings.use_key(use), "order", body, user_id)
        if path == "/api/restart" and method == "POST":
            waiting = len(table.pending(self.ctx, table.stored(self.ctx)))
            log_event(log, "Restart asked by=%s waiting=%d from=app", user_id, waiting)
            self._restart()
            return 200, {"ok": True, "waiting": waiting}
        return 404, {"error": "not_found"}

    @staticmethod
    def _turns(query: str) -> tuple[int, dict[str, Any]]:
        """`GET /api/turns[?chat=<id>]`: the newest turns of `app/activity.py`, newest first.
        The chat ID of the query is untrusted input."""
        chat: int | None = None
        for name, value in parse_qsl(query, keep_blank_values=True):
            if name != "chat":
                continue
            if not re.fullmatch(r"-?[0-9]{1,20}", value):
                return 400, {"error": "not_a_chat"}
            chat = int(value)
        return 200, {"turns": activity.turns(chat), "limit": activity.MAX_TURNS}

    @staticmethod
    def language(authorization: str) -> str:
        """The language of the user of an `Authorization` header that `admit()` accepted."""
        return init_data_language(authorization[len(SCHEME):]) if authorization.startswith(SCHEME) else ""

    def answer(self, method: str, path: str, authorization: str = "", body: bytes = b"") -> tuple[int, dict[str, Any]]:
        """The status and the data for one request. `authorization` is the header of that name."""
        user_id, refused = self.admit(method, authorization)
        if refused is not None:
            return refused
        return self.route(method, path, body, user_id, self.language(authorization))

    async def route_async(self, method: str, path: str, body: bytes, user_id: int, language: str = "") -> tuple[int, dict[str, Any]]:
        """`route()`, and the one route that waits for the network: the model list of a provider."""
        # `route()` reads the query of the path; these routes take none.
        bare = path.partition("?")[0]
        if bare.startswith(MODEL_NAMES_PATH) and method == "GET":
            return await self.model_names(bare[len(MODEL_NAMES_PATH):])
        if bare.startswith(MODEL_KEY_PATH) and method in ("POST", "DELETE"):
            return await self.change_key(bare[len(MODEL_KEY_PATH):], method, body, user_id)
        if bare.startswith(MODEL_PROVIDER_PATH) and method in ("POST", "DELETE"):
            return await self.change_provider(bare[len(MODEL_PROVIDER_PATH):], method, body, user_id)
        return self.route(method, path, body, user_id, language)

    async def answer_async(self, method: str, path: str, authorization: str = "", body: bytes = b"") -> tuple[int, dict[str, Any]]:
        """`answer()` with `route_async()`."""
        user_id, refused = self.admit(method, authorization)
        if refused is not None:
            return refused
        return await self.route_async(method, path, body, user_id, self.language(authorization))

    async def model_names(self, name: str) -> tuple[int, dict[str, Any]]:
        """`GET /api/models/names/<PROVIDER>`: the model names that the provider lists. One request goes to
        the model list of that provider, with its key; no chat text goes with it. 404: no such provider.
        409: its key is not in the environment, or its client cannot be built. 502: it gave no list."""
        provider = providers_of(self.ctx.settings).get(name.lower())
        if provider is None:
            return 404, {"error": "not_a_provider"}
        if not provider.key:
            return 409, {"error": "no_key"}
        # A model list needs no model name; the client wants one.
        model = build_model(provider, provider.model or "-")
        if model is None:
            return 409, {"error": "not_built"}
        try:
            names = await model.model_names()
        except LLMError as exc:
            log.warning("Model list not read provider=%s error=%s", provider.name, error_text(exc))
            return 502, {"error": "list_failed"}
        finally:
            await model.aclose()
        return 200, {"provider": provider.name, "names": names}

    async def change_key(self, name: str, method: str, body: bytes, user_id: int) -> tuple[int, dict[str, Any]]:
        """`POST /api/models/key/<PROVIDER>` with `{"key": "..."}`, or `DELETE`. The key goes only
        into the provider key file; no answer and no log line has it, also not a refused key. 404: no such
        provider. 400: the body or the key is not valid. 422: the start check refuses the change. 503: the
        key file cannot be read or written. After a change, `check_key` sends one request to the provider."""
        name = name.lower()
        if name not in table.key_providers(self.ctx.settings):
            return 404, {"error": "not_a_provider"}
        key: str | None = None
        if method == "POST":
            if len(body) > MAX_BODY:
                return 413, {"error": "body_too_large"}
            try:
                data = json.loads(body)
            except (ValueError, RecursionError):
                return 400, {"error": "body_not_json"}
            if not isinstance(data, dict) or not isinstance(data.get("key"), str):
                return 400, {"error": "no_value"}
            key = data["key"]
            problem = provider_keys.key_problem(key)
            if problem:
                # The text tells the rule (the length, the characters), with no part of the key.
                return 400, {"error": "key_not_valid", "problem": problem}
        done = table.change_key(self.ctx, name, key, by=user_id)
        if not done.ok:
            if done.problem in (table.KEY_FILE_UNREADABLE, table.KEY_FILE_UNWRITTEN):
                return 503, {"error": "not_stored"}
            # `problem` is English text of the start check: the name of a setting, never a value.
            return 422, {"error": "refused", "provider": name, "problem": done.problem}
        view = key_view(self.ctx.settings, name)
        result = await self.check_key(name) if view["key_set"] else "no_key"
        return 200, {"ok": True, "provider": name, **view, "live": done.live, "test": result}

    async def change_provider(self, name: str, method: str, body: bytes, user_id: int) -> tuple[int, dict[str, Any]]:
        """`POST /api/models/provider/<NAME>` or `DELETE`: add, change or remove a provider of the control
        app (`settings_table.change_provider`). The new provider is the provider of now (if any), then the
        preset of `preset`, then the fields of the body. 400: the body, a field or the key is not valid. 404: no
        such provider (a removal). 422: the change is refused (a provider of the environment, a provider in an
        order, too many providers, the start check). 503: a file cannot be read or written. No answer and no log
        line has the key."""
        try:
            name = model_settings.check_name(name)
        except model_settings.NotValid as exc:
            # The text tells the rule of a name (no part of the path).
            return (404, {"error": "not_a_provider"}) if method == "DELETE" else (400, {"error": "not_valid", "problem": str(exc)})
        spec: model_settings.ProviderSpec | None = None
        key: str | None = None
        if method == "POST":
            if len(body) > MAX_BODY:
                return 413, {"error": "body_too_large"}
            try:
                data = json.loads(body) if body else {}
            except (ValueError, RecursionError):
                return 400, {"error": "body_not_json"}
            if not isinstance(data, dict):
                return 400, {"error": "body_not_an_object"}
            if "key" in data:
                key = data["key"]
                problem = provider_keys.key_problem(key)
                if problem:
                    return 400, {"error": "key_not_valid", "problem": problem}
            row: dict[str, Any] = {}
            current = next((item for item in model_settings.provider_specs(self.ctx.settings) if item.name == name), None)
            if current is not None:
                row = {"format": current.format, "base_url": current.base_url, "headers": dict(current.headers)}
            if "preset" in data:
                preset = model_settings.PRESETS_BY_ID.get(data["preset"]) if isinstance(data["preset"], str) else None
                if preset is None:
                    return 400, {"error": "not_a_preset"}
                # A format of the preset with no base URL in the body takes the base URL of that format.
                fmt = data.get("format", preset.format)
                base_url = preset.endpoints().get(fmt, preset.base_url) if isinstance(fmt, str) else preset.base_url
                row.update(format=preset.format, base_url=base_url, headers=dict(preset.headers))
            row.update({field: data[field] for field in ("format", "base_url", "headers") if field in data})
            try:
                # The same check as a provider of the override file at the start.
                spec = model_settings.parse_providers(json.dumps([{"name": name, **row}]), app=True)[0]
            except (model_settings.NotValid, TypeError, ValueError) as exc:
                # The text tells the rule that the field breaks, with no header value and no part of a base URL.
                problem = str(exc) if isinstance(exc, model_settings.NotValid) else "a field is not valid"
                return 400, {"error": "not_valid", "problem": problem}
        done = table.change_provider(self.ctx, name, spec, key, by=user_id)
        if not done.ok:
            if done.problem == table.NOT_A_PROVIDER:
                return 404, {"error": "not_a_provider"}
            if done.problem in (table.FILE_UNREADABLE, table.FILE_UNWRITTEN, table.KEY_FILE_UNREADABLE, table.KEY_FILE_UNWRITTEN):
                return 503, {"error": "not_stored"}
            # `problem` is English text of the code: a provider name and the name of a setting, never a value.
            return 422, {"error": "refused", "provider": name, "problem": done.problem}
        if spec is None:
            return 200, {"ok": True, "provider": name, "removed": True, "live": done.live}
        view = next(row for row in provider_rows(self.ctx.settings) if row["name"] == name)
        result = await self.check_key(name) if key is not None and view["key_set"] else "not_tested"
        return 200, {"ok": True, "provider": view, "live": done.live, "test": result}

    async def check_key(self, name: str) -> str:
        """One request to the model list of the provider `name` with its key of now: "ok", or the class of
        the error (`key_error_class`), `not_built` or `no_key`. No chat text goes with it."""
        provider = providers_of(self.ctx.settings).get(name)
        if provider is None or not provider.key:
            return "no_key"
        model = build_model(provider, provider.model or "-")
        if model is None:
            return "not_built"
        try:
            await model.model_names()
            result = "ok"
        except LLMError as exc:
            result = key_error_class(exc)
        finally:
            await model.aclose()
        log.info("Provider key tested provider=%s result=%s", name, result)
        return result

    def _change_models(self, key: str, field: str, body: bytes, user_id: int) -> tuple[int, dict[str, Any]]:
        """Change the order of a use (`settings_table.change_models`): `{field: [...]}`, or `{"reset": true}`."""
        if len(body) > MAX_BODY:
            return 413, {"error": "body_too_large"}
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            return 400, {"error": "body_not_json"}
        if not isinstance(data, dict):
            return 400, {"error": "body_not_an_object"}
        remove = data.get("reset") is True
        value = data.get(field)
        if not remove and (not isinstance(value, list) or len(value) > MAX_LIST or not all(isinstance(item, dict) for item in value)):
            return 400, {"error": "no_value"}
        done = table.change_models(self.ctx, key, None if remove else value, by=user_id)
        if not done.ok:
            # `problem` is English text of the code: the rule that the list breaks. It has no part of a base URL.
            return 422, {"error": "refused", "key": key, "problem": done.problem}
        return 200, {"ok": True, "key": key, "live": done.live}

    def _chats(self, user_id: int, language: str = "") -> tuple[int, dict[str, Any]]:
        try:
            data = chat_settings.view(self.ctx, user_id)
        except sqlite3.Error as exc:
            log.warning("Chat settings not read error=%s", type(exc).__name__)
            return 503, {"error": "not_read"}
        locale = page_locale(self.ctx, user_id, language)
        data["tone_labels"] = {tone: _plain_text(i18n_t(f"btn_tone_{tone}", locale=locale)) for tone in data["tones"]}
        data["language_labels"] = {code: LOCALE_LABELS.get(code, code) for code in SUPPORTED_LOCALES}
        return 200, data

    def _chat(self, name: str, user_id: int, language: str = "") -> tuple[int, dict[str, Any]]:
        """The feelings and the counts of one chat of the list. The chat ID of the path is untrusted input."""
        if not re.fullmatch(r"-?[0-9]{1,20}", name):
            return 404, {"error": "not_a_chat"}
        chat_id = int(name)
        locale = page_locale(self.ctx, user_id, language)
        settings, store = self.ctx.settings, self.ctx.store
        try:
            if chat_id not in chat_settings.chat_ids(settings, store, user_id):
                return 404, {"error": "not_a_chat"}
            now = self.clock()
            felt = chat_settings.feelings(store, chat_id, now=now)
            counts = store.chat_totals(chat_id, day_start(now, local_zone(settings, default=0)))
            # The number of the memory page: without the memories that lapsed.
            counts["memories_live"] = store.memories.page(chat_id, limit=1)[0]
            counts["impressions"] = len(store.profiles.impressions(chat_id, IMPRESSIONS_MAX))
        except sqlite3.Error as exc:
            log.warning("Chat page not read chat=%s error=%s", chat_id, type(exc).__name__)
            return 503, {"error": "not_read"}
        for event in felt["events"]:
            event["ago"] = _plain_text(chat_settings.ago(event.pop("minutes"), locale))
        return 200, {"id": chat_id, **felt, "counts": {key: int(value or 0) for key, value in counts.items()}}

    def _impressions(self, chat_id: int, user_id: int) -> tuple[int, dict[str, Any]]:
        """Her impression of each member of one chat of the list. The chat ID is untrusted input."""
        store, muted = self.ctx.store, tuple(getattr(self.ctx.settings, "muted_names", ()))
        try:
            if chat_id not in chat_settings.chat_ids(self.ctx.settings, store, user_id):
                return 404, {"error": "not_a_chat"}
            rows = store.profiles.impressions(chat_id, IMPRESSIONS_MAX)
        except sqlite3.Error as exc:
            log.warning("Impressions not read chat=%s error=%s", chat_id, type(exc).__name__)
            return 503, {"error": "not_read"}
        return 200, {"impressions": [
            {"name": chat_settings.member_name(row, int(row["user_id"]), muted), "text": mask_muted(str(row["note"]).strip(), muted)}
            for row in rows]}

    def _memories(self, chat_id: int, query: str, user_id: int) -> tuple[int, dict[str, Any]]:
        """The memories of one chat of the list, newest first. The chat ID and the query are untrusted input."""
        asked = dict(parse_qsl(query, keep_blank_values=True))
        limit = asked.get("limit", "")
        count = int(limit) if re.fullmatch(r"[0-9]{1,4}", limit) else MEMORIES_STEP
        store, tz = self.ctx.store, local_zone(self.ctx.settings, default=0)
        try:
            if chat_id not in chat_settings.chat_ids(self.ctx.settings, store, user_id):
                return 404, {"error": "not_a_chat"}
            total, rows = store.memories.page(
                chat_id, limit=min(count, MEMORIES_MAX), query=asked.get("q", "")[:MEMORIES_QUERY_CHARS])
        except sqlite3.Error as exc:
            log.warning("Memories not read chat=%s error=%s", chat_id, type(exc).__name__)
            return 503, {"error": "not_read"}
        return 200, {"total": total, "max": MEMORIES_MAX, "memories": [
            {"id": int(row["id"]), "text": str(row["content"] or ""),
             "day": datetime.fromtimestamp(int(row["observed"] or 0), tz).date().isoformat()} for row in rows]}

    def _forget_memory(self, chat_id: int, number: int, user_id: int) -> tuple[int, dict[str, Any]]:
        """Retire one memory of a chat of the list. The log has its number and never its text."""
        store = self.ctx.store
        try:
            if chat_id not in chat_settings.chat_ids(self.ctx.settings, store, user_id):
                return 404, {"error": "not_a_chat"}
            # The list of the page can be old: a row with a newer wording is not a delete of the fact.
            done = store.memories.invalidate(chat_id, number, live=True)
        except sqlite3.Error as exc:
            log.warning("Memory not retired chat=%s id=%d error=%s", chat_id, number, type(exc).__name__)
            return 503, {"error": "not_stored"}
        if not done:
            return 404, {"error": "not_a_memory"}
        log_event(log, "Memory retired chat=%s id=%d by=%s from=app", chat_id, number, user_id)
        return 200, {"ok": True}

    def _change_chat(self, name: str, body: bytes, user_id: int) -> tuple[int, dict[str, Any]]:
        """One change of one chat. The chat ID of the path and the body are untrusted input."""
        if not re.fullmatch(r"-?[0-9]{1,20}", name):
            return 404, {"error": "not_a_chat"}
        if len(body) > MAX_BODY:
            return 413, {"error": "body_too_large"}
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            return 400, {"error": "body_not_json"}
        done, word = chat_settings.apply(self.ctx, user_id, int(name), data)
        if done:
            return 200, {"ok": True, "changed": word}
        status = {"not_a_chat": 404, "not_stored": 503, "not_read": 503}.get(word, 400)
        return status, {"error": word}

    def _set_language(self, body: bytes, user_id: int) -> tuple[int, dict[str, Any]]:
        """Store the language of the app for the owner `user_id`. Only the page uses it."""
        if len(body) > MAX_BODY:
            return 413, {"error": "body_too_large"}
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            return 400, {"error": "body_not_json"}
        wanted = data.get("language") if isinstance(data, dict) else None
        locale = resolve_locale(wanted) if isinstance(wanted, str) and len(wanted) <= 16 else None
        if locale not in SUPPORTED_LOCALES:
            return 400, {"error": "not_a_language"}
        write = getattr(getattr(getattr(self.ctx, "store", None), "plans", None), "put", None)
        if write is None:
            return 503, {"error": "no_store"}
        try:
            write(PANEL_LOCALE_KIND, str(user_id), payload=locale)
        except sqlite3.Error as exc:
            log.warning("Language of the app not stored error=%s", type(exc).__name__)
            return 503, {"error": "not_stored"}
        log_event(log, "Language of the app set user=%s language=%s", user_id, locale)
        return 200, {"ok": True, "language": locale}

    def _write(self, name: str, body: bytes, user_id: int) -> tuple[int, dict[str, Any]]:
        key = name.upper()
        row = table.BY_KEY.get(key)
        if row is None:
            return 404, {"error": "not_a_setting"}
        if len(body) > MAX_BODY:
            return 413, {"error": "body_too_large"}
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):  # RecursionError: a body of many nested brackets
            return 400, {"error": "body_not_json"}
        if not isinstance(data, dict):
            return 400, {"error": "body_not_an_object"}
        remove = data.get("reset") is True
        value = data.get("value")
        if row.kind == "topics" and isinstance(value, list):
            # The list that `GET /api/settings` gives for this row. No name is the word for no topic.
            if len(value) > MAX_LIST or not all(isinstance(item, str) for item in value):
                return 400, {"error": "no_value"}
            value = ",".join(value) or table.NO_TOPICS
        if not remove and not _valid_value(value):
            return 400, {"error": "no_value"}
        applied = table.apply(self.ctx, key, value, remove=remove, by=user_id)
        done = applied.change
        if not done.ok:
            # The table wrote the reason to the log. `problem` is English text of the code.
            return 422, {"error": "refused", "key": key, "problem": done.problem}
        return 200, {"ok": True, "key": key, "value": table.plain(done.value), "live": done.live, "waits": applied.waits}


async def serve(api: Api, request: Any) -> Any:
    """One HTTP request (an aiohttp request) to its answer. The body is read only for an owner:
    `admit()` comes first. A body of more than `MAX_BODY` bytes gets the status 413."""
    from aiohttp import ClientError, web

    def reply(status: int, data: dict[str, Any]) -> web.Response:
        return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})

    try:
        if request.method == "GET" and request.path == "/":
            # The address of the Mini App opens the app; the part after # (the data of Telegram) stays
            # with the address in the browser.
            if not miuix_available():
                return web.json_response({"error": "no_bundle"}, status=503,
                                         headers={**PAGE_HEADERS, "Cache-Control": "no-store"})
            # The raw query: the decoded one can hold a "#" or a line break from a %-escape.
            raw = request.rel_url.raw_query_string
            where = MIUIX_PREFIX + (f"?{raw}" if raw else "")
            return web.Response(status=302, headers={**PAGE_HEADERS, "Location": where})
        bundle = miuix_file(request.path) if request.method == "GET" and request.path.startswith(MIUIX_PREFIX) else None
        if bundle is not None:
            # A file of the miuix app: from the disk, with ETag and Last-Modified (a second open gets
            # 304), and a `.gz` file next to it when the client accepts gzip. It needs no initData.
            if bundle[0].name == "index.html":
                # The page names the scripts with a version, and is never kept.
                return web.Response(body=miuix_page(bundle[0]), content_type="text/html", charset="utf-8",
                                    headers={**MIUIX_HEADERS, "Cache-Control": "no-store"})
            return web.FileResponse(bundle[0], headers={**MIUIX_HEADERS, "Content-Type": bundle[1]})
        page = static_file(request.path) if request.method == "GET" else None
        if page is not None and request.path == "/ui.json" and "seen" in request.query:
            note_ui_seen(request.query.get("seen", ""), time.monotonic())
        if page is not None:
            # A file of the page has no data of the bot, so it needs no initData.
            return web.Response(body=page[0], content_type=page[1], charset="utf-8", headers=PAGE_HEADERS)
        authorization = request.headers.get("Authorization", "")
        user_id, refused = api.admit(request.method, authorization)
        if refused is not None:
            return reply(*refused)
        try:
            body = await request.read() if request.can_read_body else b""
        except web.HTTPRequestEntityTooLarge:
            return reply(413, {"error": "body_too_large"})
        except (TimeoutError, OSError, ClientError, asyncio.IncompleteReadError) as exc:
            # The connection of the owner dropped in the middle of the body: nothing was changed.
            log.warning("Control API request body not read error=%s", type(exc).__name__)
            return reply(400, {"error": "body_not_read"})
        return reply(*await api.route_async(request.method, request.path_qs, body, user_id, api.language(authorization)))
    except Exception as exc:  # the one catch of this handler: a request must get an answer
        # The text of an unknown exception can hold a value of the request: the type and the place only.
        log.error("Control API request not answered error=%s at=%s", type(exc).__name__, raised_at(exc))
        return reply(500, {"error": "internal"})


def build_app(ctx: Any, *, clock: Any = time.time, restart: Any = None) -> Any:
    """The HTTP layer (an aiohttp application): each request of each path goes to `serve()`.
    `restart` is what a restart request calls (a tool gives a double)."""
    from aiohttp import web

    api = Api(ctx, clock=clock, restart=restart)

    async def handler(request: web.Request) -> web.Response:
        return await serve(api, request)

    # `client_max_size` makes `request.read()` raise for a body of more than `MAX_BODY` bytes.
    app = web.Application(client_max_size=MAX_BODY)
    app.router.add_route("*", "/{tail:.*}", handler)
    return app


def _without_the_request(record: logging.LogRecord) -> bool:
    """aiohttp writes an ERROR line with the text of the exception, and that text can quote the request (a header, a login).
    Keep the type and the place. A stranger can send a request that cannot be read, so its line is a WARN line."""
    from aiohttp.http_exceptions import HttpProcessingError
    from aiohttp.web_protocol import RequestPayloadError

    exc = record.exc_info[1] if record.exc_info else None
    if exc is None:
        return True
    record.msg, record.args = "Control API request failed error=%s at=%s", (type(exc).__name__, raised_at(exc))
    record.exc_info = record.exc_text = None
    if isinstance(exc, (HttpProcessingError, RequestPayloadError)):
        record.msg = "Control API request not read error=%s at=%s"
        if record.levelno > logging.WARNING:
            record.levelno, record.levelname = logging.WARNING, "WARNING"
    return True


def make_runner(ctx: Any) -> Any:
    """The runner of the server, with no port yet."""
    from aiohttp import web

    logging.getLogger("aiohttp.server").addFilter(_without_the_request)
    # The default of aiohttp keeps an idle connection for about an hour, also the one of a stranger.
    return web.AppRunner(build_app(ctx), access_log=None, keepalive_timeout=75)


async def start(ctx: Any) -> Any:
    """Start the server when `PANEL_PORT` is not 0. Returns the runner (give it to `stop()` at the
    stop of the bot), or None. A port that cannot be opened does not stop the bot."""
    settings = ctx.settings
    port = int(getattr(settings, "panel_port", 0) or 0)
    if port <= 0:
        return None
    if not getattr(settings, "owner_ids", None):
        # Each request needs a user of OWNER_IDS: with no owner the server can answer nobody.
        log.warning("Control API not started reason=no_owner_ids port=%d", port)
        return None
    from aiohttp import web

    host = str(getattr(settings, "panel_host", "") or "127.0.0.1")
    runner = make_runner(ctx)
    try:
        await runner.setup()
        await web.TCPSite(runner, host, port).start()
    except OSError as exc:
        log.error("Control API not started host=%s port=%d error=%s", host, port, type(exc).__name__)
        await runner.cleanup()
        return None
    log.info("Control API started host=%s port=%d url=%s", host, port, getattr(settings, "panel_url", "") or "none")
    # The inline pages show the button of the app only when the server runs.
    ctx.panel_app_url = str(getattr(settings, "panel_url", "") or "")
    return runner


async def stop(runner: Any, *, timeout: float = 5.0) -> None:
    """Close the server of `start()` (None: nothing). The stop of the bot calls this before it
    closes the store: a request after that must not reach the settings."""
    if runner is None:
        return
    try:
        await asyncio.wait_for(runner.cleanup(), timeout)
    except (TimeoutError, OSError, RuntimeError) as exc:
        log.warning("Control API stop not complete error=%s after=%.0f s", type(exc).__name__, timeout)
        return
    log.info("Control API stopped")
