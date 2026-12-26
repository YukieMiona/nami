"""The settings of one chat that an owner can change: tone, pacing, her own messages, language.

Each is a row of the `plans` table with the chat ID as the key. This module is the one writer
and reader of these rows (`ops/row_owners.py` checks it): the inline panel, the commands
`/tone` and `/pacing`, the reply gates and the control app call its functions. It has no aiogram,
so the control app (`control_api.py`) can use it.

| Kind | Value |
|---|---|
| `chat_tone` | a name of `persona_text.TONES`, or `default`. A tone that an owner sets lasts until the next 04:00 of the bot (`chat_tone_pinned_until`), then the default is back |
| `chat_pacing` | the chance that she joins a talk, `0.00` to `1.00` as text, or `default` (`INTERJECT_PROBABILITY`) |
| `chat_proactive` | `off`: an owner paused her own messages in this chat (`set_paused`; `proactive` reads it with `is_paused`) |
| `chat_locale` | the language of the chat (`i18n.stored_locale`), or `default`: the language of the client, then `BOT_LOCALE` |
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import re
import sqlite3
import time
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from . import dm_groups
from .access import her_groups, is_group_chat, is_private_chat
from .config import local_zone
from .events import log_event
from .i18n import DEFAULT_LOCALE, SUPPORTED_LOCALES, current_locale, resolve_locale, stored_locale
from .i18n import t as i18n_t
from .local_time import Zone, day_at, start_on, zone_of
from .names import mask_muted
from .persona_text import TONES

if TYPE_CHECKING:
    from .config import Settings
    from .db import Store

log = logging.getLogger("tgbot")

DEFAULT = "default"
#: The keys of a change, the only values of `key` that a log line can have.
KEYS = ("tone", "pacing", "proactive_paused", "language", "reset_feeling")
#: The kinds of a feeling event; another value is shown as "other".
FELT = ("warm", "tease", "rude", "hurt")
#: The newest feeling events on the page of a chat, and the most members she is cool toward.
FELT_EVENTS = 8
COOL_MEMBERS = 20
#: With ALLOWED_CHAT_IDS=*, the groups of the store are read again after this many seconds: the
#: query groups 30 days of messages, and one change in the app is 2 requests.
SEEN_SECONDS = 60.0
# Per-chat pause set from /panel; payload "off" means paused.
_PAUSE_KIND = "chat_proactive"
_seen: dict[str, Any] = {"at": None, "ids": frozenset()}


def next_4am(tz_offset: Zone, *, now: float | None = None) -> int:
    """The time of the next 04:00 in the time zone of the bot, in seconds: a tone lasts until then."""
    zone = zone_of(tz_offset)
    day, _ = day_at(time.time() if now is None else now, zone, 4)
    return int(start_on(day + timedelta(days=1), zone, 4))


def _payload(store: Any, kind: str, chat_id: int) -> str:
    row = store.plans.get(kind, str(chat_id))
    return str(row.get("payload") or "") if isinstance(row, dict) else ""


def tone_of(store: Any, chat_id: int, default_tone: str, *, now: float | None = None) -> tuple[str, bool]:
    """The tone of the chat now, and True when it is the default. A tone whose time is over counts
    as the default (the inline panel removes the row when it reads it; this read changes nothing)."""
    saved = _payload(store, "chat_tone", chat_id)
    if not saved or saved == DEFAULT or saved not in TONES:
        return default_tone, True
    try:
        until = float(_payload(store, "chat_tone_pinned_until", chat_id) or 0)
    except ValueError:
        until = 0.0
    if until > 0 and (time.time() if now is None else now) >= until:
        return default_tone, True
    return saved, False


def get_chat_effective_tone(
    store: Any,
    chat_id: int | str,
    default_tone: str = "normal",
) -> str:
    """Use the stored expiry instant. Only a change of tone needs the local clock."""
    saved_tone = store.plans.get("chat_tone", str(chat_id))
    if not saved_tone or not saved_tone.get("payload") or saved_tone["payload"] == "default":
        return default_tone

    pinned_record = store.plans.get("chat_tone_pinned_until", str(chat_id))
    if pinned_record and pinned_record.get("payload"):
        try:
            pinned_until = float(pinned_record["payload"])
            if pinned_until > 0 and time.time() >= pinned_until:
                # Expired: lazy eviction back to default
                store.plans.put("chat_tone", str(chat_id), payload="default")
                store.plans.put("chat_tone_pinned_until", str(chat_id), payload="0")
                return default_tone
        except (ValueError, TypeError):
            pass

    return str(saved_tone["payload"])


def set_tone(store: Any, chat_id: int, tone: str, *, tz_offset: Zone = 8.0, now: float | None = None) -> None:
    """Store the tone of a chat: a name of `TONES`, which lasts until the next 04:00 of the bot,
    or `DEFAULT`. Raises ValueError for another value. The tone and its time are one change: both
    rows are stored, or none."""
    if tone == DEFAULT:
        rows = (DEFAULT, "0")
    elif isinstance(tone, str) and tone in TONES:
        rows = (tone, str(next_4am(tz_offset, now=now)))
    else:
        raise ValueError("not a tone")
    with _one_write(store):
        store.plans.put("chat_tone", str(chat_id), payload=rows[0])
        store.plans.put("chat_tone_pinned_until", str(chat_id), payload=rows[1])


def set_pacing(store: Any, chat_id: int, pacing: Any) -> str:
    """Store the chance that she joins a talk in a chat: a number from 0 to 1, or `DEFAULT`
    (`INTERJECT_PROBABILITY`). Returns the stored text. Raises ValueError for another value."""
    if pacing == DEFAULT:
        text = DEFAULT
    elif isinstance(pacing, (int, float)) and not isinstance(pacing, bool) and math.isfinite(pacing) and 0.0 <= pacing <= 1.0:
        text = f"{float(pacing):.2f}"
    else:
        raise ValueError("not a pacing")
    store.plans.put("chat_pacing", str(chat_id), payload=text)
    return text


def locale_of(store: Any, chat_id: int) -> str | None:
    """The language that an owner chose for the chat, or None (no choice, or `default`). An error
    of the database goes to the caller."""
    return stored_locale(store.plans.get, "chat_locale", chat_id)


def effective_locale(store: Any, chat_id: int, user_language_code: str | None = None) -> str:
    """The language of a chat: the choice of an owner (`locale_of`), then the language of the
    client, then the locale of the context (`BOT_LOCALE`). A database error counts as no choice."""
    try:
        saved = locale_of(store, chat_id)
    except sqlite3.Error as exc:
        log.warning("Chat locale unavailable chat=%s error=%s", chat_id, type(exc).__name__)
        saved = None
    if saved:
        return saved
    client = resolve_locale(user_language_code)
    if client in SUPPORTED_LOCALES:
        return client
    return current_locale()


def owner_locale(store: Any, owner_id: int) -> str:
    """The language of a private note to an owner: the choice for the private chat, else `BOT_LOCALE`. The locale of
    the context does not count: in a turn, it is the language of the group that caused the note."""
    return effective_locale(store, owner_id, resolve_locale(os.environ.get("BOT_LOCALE")) or DEFAULT_LOCALE)


def set_locale(store: Any, chat_id: int, locale: str) -> str:
    """Store the language of a chat: a locale (`i18n.resolve_locale` reads the code), or `DEFAULT`
    (no choice: the language of the client, then `BOT_LOCALE`). Returns the stored value. Raises
    ValueError for another value."""
    target = DEFAULT if locale == DEFAULT else (resolve_locale(locale) if isinstance(locale, str) and len(locale) <= 16 else None)
    if target != DEFAULT and target not in SUPPORTED_LOCALES:
        raise ValueError("not a locale")
    store.plans.put("chat_locale", str(chat_id), payload=target)
    return target


def set_chat_locale(store: Any, chat_id: int, locale: str) -> None:
    """Store the language of a chat from a button of the panel: a code that is not a supported
    locale stores `DEFAULT_LOCALE`."""
    target = resolve_locale(locale)
    set_locale(store, chat_id, target if target in SUPPORTED_LOCALES else DEFAULT_LOCALE)


def chat_configured(settings: Settings, chat_id: int) -> bool:
    """Whether the deployment config lets proactive messages reach this chat."""
    if is_private_chat(chat_id):
        # A private chat: only an owner's, and only with PROACTIVE_OWNER_DM.
        return bool(settings.proactive_owner_dm and chat_id in settings.owner_ids)
    if settings.proactive_chat_ids:
        if chat_id not in settings.proactive_chat_ids:
            return False
        return settings.allow_any_chat or chat_id in settings.allowed_chat_ids
    if chat_id in settings.allowed_chat_ids:
        return True
    return bool(settings.allow_any_chat and settings.proactive_allow_any_chat)


def is_paused(store: Store | None, chat_id: int) -> bool:
    """Whether an owner paused proactive messages for this chat in /panel."""
    if store is None:
        return False
    record = store.plans.get(_PAUSE_KIND, str(chat_id))
    return bool(record and record.get("payload") == "off")


def set_paused(store: Store, chat_id: int, paused: bool) -> None:
    store.plans.put(_PAUSE_KIND, str(chat_id), payload="off" if paused else "on")


def panel_state(settings: Settings, store: Store, chat_id: int) -> str:
    """One of "disabled", "not_configured", "paused", "on", for the /panel status page."""
    if not settings.proactive_enabled:
        return "disabled"
    if not chat_configured(settings, chat_id):
        return "not_configured"
    return "paused" if is_paused(store, chat_id) else "on"


def pacing_of(store: Any, chat_id: int, default_pacing: float) -> tuple[float, bool]:
    """The chance that she joins a talk in the chat, and True when it is the default."""
    saved = _payload(store, "chat_pacing", chat_id)
    if saved and saved != DEFAULT:
        try:
            value = float(saved)
        except ValueError:
            return default_pacing, True
        if math.isfinite(value):
            return max(0.0, min(1.0, value)), False
    return default_pacing, True


def chat_ids(settings: Any, store: Any, owner_id: int, *, now: float | None = None) -> list[int]:
    """The chats that an owner can change: the allowed groups, and the private chat of that owner
    (a private chat has the user ID as its chat ID). With ALLOWED_CHAT_IDS=* the list is empty, so
    the groups are the groups with a stored message in the last `dm_groups.NAMES_DAYS` days (the
    same list as the title lookup at startup), and the groups whose title she got since the start
    (`store.group_titles`).
    An error of the database goes to the caller."""
    groups = her_groups(settings)
    if getattr(settings, "allow_any_chat", False):
        groups |= _groups_of_the_store(store, time.time() if now is None else now)
        groups |= set(store.group_titles.ids())
    return [int(owner_id), *sorted(groups)]


def ago(minutes: int, locale: str) -> str:
    """How long ago, in the words of the catalog. The inline panel and the app use it."""
    if minutes < 60:
        return i18n_t("ago_minutes", n=minutes, locale=locale)
    if minutes < 48 * 60:
        return i18n_t("ago_hours", n=minutes // 60, locale=locale)
    return i18n_t("ago_days", n=minutes // 1440, locale=locale)


def member_name(row: dict | None, user_id: int, muted: tuple[str, ...] = ()) -> str:
    """Show a name on one line. Mask it before the 24-character cut. Use the ID for a missing name."""
    row = row or {}
    for value in (row.get("name"), row.get("username")):
        clean = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", str(value or "")).split())
        if clean:
            return mask_muted(clean, muted)[:24]
    return str(int(user_id))


def feelings(store: Any, chat_id: int, *, now: float | None = None, muted: tuple[str, ...] = ()) -> dict[str, Any]:
    """How the members of a chat made her feel: the newest `FELT_EVENTS` events and the
    members she is cool toward (affinity below 50). A member who used /forgetme is left out of
    both (rule 1 of AGENTS.md). An error of the database goes to the caller."""
    now = time.time() if now is None else now
    events = []
    # Each stored event (the store keeps `FELT_LOG_KEEP`): the events of opted-out members are left out
    # after the read, so the page can show fewer than FELT_EVENTS.
    for event in store.profiles.recent_felt(chat_id, limit=int(getattr(store.profiles, "FELT_LOG_KEEP", 20))):
        try:
            user_id = int(event.get("user_id") or 0)
            delta, affinity, ts = int(event.get("delta") or 0), int(event.get("affinity") or 0), float(event.get("ts") or now)
        except (TypeError, ValueError, OverflowError):
            continue
        if not user_id or not math.isfinite(ts) or store.forgetme.opted_out(user_id):
            continue
        felt = str(event.get("felt") or "")
        events.append({
            "felt": felt if felt in FELT else "other", "delta": delta, "affinity": affinity,
            "minutes": max(0, int((now - ts) // 60)), "user_id": user_id,
            "name": member_name(store.profiles.get(chat_id, user_id), user_id, muted),
        })
        if len(events) >= FELT_EVENTS:
            break
    cool = []
    masked: dict[str, list[dict]] = {}
    for row in store.profiles.cool_members(chat_id, limit=COOL_MEMBERS):
        uid = int(row["user_id"])
        name = member_name(row, uid, muted)
        member = {"user_id": uid, "name": name, "affinity": int(row["affinity"])}
        cool.append(member)
        if muted and name != member_name(row, uid):
            masked.setdefault(name, []).append(member)
    for name, matches in masked.items():
        if len(matches) > 1:
            for index, member in enumerate(matches, 1):
                member["name"] = f"{name} ({index})"
    return {"events": events, "cool": cool}


def _groups_of_the_store(store: Any, now: float) -> frozenset[int]:
    """The groups with a stored message in the last `dm_groups.NAMES_DAYS` days, read again after
    `SEEN_SECONDS`. An error of the database goes to the caller, and nothing is kept."""
    at = _seen["at"]
    if at is None or not 0 <= now - at < SEEN_SECONDS or _seen.get("store") is not store:
        since = now - dm_groups.NAMES_DAYS * 86400
        ids = frozenset(int(chat) for chat in store.messages.group_ids_seen(since) if is_group_chat(chat))
        _seen.update(at=now, ids=ids, store=store)
    return _seen["ids"]


def view(ctx: Any, owner_id: int) -> dict[str, Any]:
    """The chats with their settings, as plain data. A title of a group is its name in Telegram:
    it goes to an owner only, and never to a log line."""
    settings, store = ctx.settings, ctx.store
    ids = chat_ids(settings, store, owner_id)
    titles = store.group_titles.known(ids)
    default_tone = str(getattr(settings, "persona_tone", "") or "normal")
    default_pacing = float(getattr(settings, "interject_probability", 0.0) or 0.0)
    chats = []
    for chat_id in ids:
        tone, tone_default = tone_of(store, chat_id, default_tone)
        pacing, pacing_default = pacing_of(store, chat_id, default_pacing)
        chats.append({
            "id": chat_id, "kind": "private" if is_private_chat(chat_id) else "group", "title": titles.get(chat_id, ""),
            "tone": tone, "tone_default": tone_default,
            "pacing": round(pacing, 2), "pacing_default": pacing_default,
            # "disabled" (PROACTIVE_ENABLED is off), "not_configured", "paused" or "on".
            "proactive": panel_state(settings, store, chat_id),
            "language": locale_of(store, chat_id) or "",
        })
    return {
        "chats": chats, "tones": list(TONES), "default_tone": default_tone, "default_pacing": round(default_pacing, 2),
        "languages": list(SUPPORTED_LOCALES),
    }


def _one_write(store: Any) -> Any:
    """The transaction of the store (one commit for several writes), or no transaction for a store
    double that has none."""
    begin = getattr(store, "transaction", None)
    return begin() if callable(begin) else contextlib.nullcontext()


def _set_one(settings: Any, store: Any, chat_id: int, key: str, value: Any, now: float | None) -> str:
    """The tone, the pacing or the language of a change of `apply()`, and the value for its log
    line. Raises ValueError for a value that is not one of the setting."""
    if key == "tone":
        set_tone(store, chat_id, value, tz_offset=local_zone(settings), now=now)
        return str(value)
    if key == "pacing":
        return set_pacing(store, chat_id, value)
    # `default` is not a locale (`i18n.stored_locale` reads it as no choice).
    return set_locale(store, chat_id, value)


def apply(ctx: Any, owner_id: int, chat_id: int, change: Any, *, now: float | None = None) -> tuple[bool, str]:
    """One change of a chat: `{"tone": name or "default"}`, `{"pacing": 0..1 or "default"}`,
    `{"proactive_paused": bool}`, `{"language": locale or "default"}` or `{"reset_feeling": the
    user ID of a member she is cool toward}` (back to neutral, `Store.profiles.reset_affinity`). Returns (True, the name
    of the changed setting) or (False, the problem, a word for the answer). `change` is untrusted
    input. Only a chat of `chat_ids()` can be changed."""
    settings, store = ctx.settings, ctx.store
    if not isinstance(change, dict) or len(change) != 1:
        return False, "one_change"
    key, value = next(iter(change.items()))
    if key not in KEYS:
        return False, "not_a_setting"
    try:
        known = chat_id in chat_ids(settings, store, owner_id, now=now)
    except sqlite3.Error as exc:
        log.warning("Chat list not read chat=%s key=%s error=%s", chat_id, key, type(exc).__name__)
        return False, "not_read"
    if not known:
        return False, "not_a_chat"
    try:
        if key in ("tone", "pacing", "language"):
            try:
                shown = _set_one(settings, store, chat_id, key, value, now)
            except ValueError:
                return False, "not_a_value"
        elif key == "proactive_paused":
            if not isinstance(value, bool):
                return False, "not_a_value"
            set_paused(store, chat_id, value)
            shown = "yes" if value else "no"
        elif key == "reset_feeling":
            if not isinstance(value, int) or isinstance(value, bool):
                return False, "not_a_value"
            # Only a member of the list of the page: an opted-out member is not in it (rule 1). The
            # affinity of the list is the one she uses (a local 50 reads the other chats).
            cool = {int(row["user_id"]): int(row["affinity"]) for row in store.profiles.cool_members(chat_id, limit=COOL_MEMBERS)}
            if value not in cool:
                return False, "not_a_value"
            store.profiles.reset_affinity(chat_id, value)
            shown = f"user={value} affinity={cool[value]}->{store.profiles.AFFINITY_NEUTRAL}"
    except sqlite3.Error as exc:
        log.warning("Chat setting not stored chat=%s key=%s error=%s", chat_id, key, type(exc).__name__)
        return False, "not_stored"
    # A tone name, a number, yes/no or a locale code: no chat text and no title.
    log_event(log, "Chat setting changed chat=%s key=%s value=%s by=%s from=app", chat_id, key, shown, owner_id)
    return True, key
