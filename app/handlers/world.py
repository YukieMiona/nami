"""`/world`: the owner sees her world of blocks.

In an owner's private chat, with WORLD_ENABLED=true: the map from above and the view around her,
as one album, with a caption from the locale catalog. Any other member, or an owner in a group, gets
the answer of the other owner commands (`/status`). With her visits in a real game (WORLD_BODY_SOCKET), it is a text with no
picture and no word of the land. The command reads the world file and never
writes it.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

import aiohttp
from aiogram import Bot, Router
from aiogram.enums import ChatAction, ChatType
from aiogram.exceptions import AiogramError
from aiogram.types import BufferedInputFile, InputMediaPhoto, Message

from .. import world as engine
from ..canned import pick as canned_pick
from ..config import local_zone
from ..events import log_event
from ..her_record import WORLD_KIND
from ..i18n import t as i18n_t
from ..local_time import Zone, zone_of
from ..messages import actor_id
from ..planner import her_day
from ..world_chat import Facts, facts
from ..world_facts import real_world
from .commands import Command

if TYPE_CHECKING:
    from ..handlers import AppContext

log = logging.getLogger("tgbot")
router = Router(name="world")

# The limit of a media caption in Telegram, in UTF-16 code units (an emoji such as 🌍 is 2 units).
CAPTION_CHARS = 1024
WISHES_SHOWN = 5
# The places with a number on the map (picture.NUMBERED): the caption gives the same numbers.
PLACES_SHOWN = 9
WEATHERS = ("clear", "cloudy", "rain", "fog", "snow")


def caption(found: Facts, note: dict | None, tz_offset: Zone) -> str:
    """The caption of the album, from the locale catalog. `note` is her last `activities` row of kind world."""
    sky = i18n_t(f"world_weather_{found.weather}") if found.weather in WEATHERS else found.weather
    lines = [i18n_t("world_caption_head", day=found.day, clock=found.clock, weather=sky)]
    place = found.place or i18n_t("world_place_home")
    if found.place_blocks == 0:
        lines.append(i18n_t("world_caption_at", place=place))
    else:
        lines.append(i18n_t("world_caption_near", place=place, blocks=found.place_blocks))
    if found.places:
        # Before the wishes: a cut of a long caption removes the end first (cut_utf16).
        named = " · ".join(f"{n} {name}" for n, name in enumerate(found.places[:PLACES_SHOWN], 1))
        lines.append(i18n_t("world_caption_places", places=named))
    return "\n".join([*lines, *her_words(found.goal, found.wishes, found.visits_today, note, tz_offset)])


def her_words(goal: str, wishes: tuple[str, ...], visits_today: int, note: dict | None, tz_offset: Zone) -> list[str]:
    """The lines of the caption that tell nothing of the land."""
    lines = [i18n_t("world_caption_goal", goal=goal) if goal else i18n_t("world_caption_no_goal")]
    if wishes:
        lines.append(i18n_t("world_caption_wishes"))
        lines += [f"{n}. {wish}" for n, wish in enumerate(wishes[:WISHES_SHOWN], 1)]
    did = " ".join(str((note or {}).get("observed") or "").split())
    if did:
        stamp = datetime.fromtimestamp(float(note.get("started_at") or 0), zone_of(tz_offset))
        lines.append(i18n_t("world_caption_note", when=f"{stamp:%m-%d %H:%M}", note=did))
    lines.append(i18n_t("world_caption_visits", count=visits_today))
    return lines


def utf16_units(text: str) -> int:
    """The length of `text` as Telegram counts it: UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def cut_utf16(text: str, limit: int) -> str:
    """`text` cut to at most `limit` UTF-16 code units, with "…" at the end when it is cut.

    The cut is between Python characters, so it never splits a surrogate pair.
    """
    if utf16_units(text) <= limit:
        return text
    out: list[str] = []
    used = 0
    for char in text:
        width = 2 if ord(char) > 0xFFFF else 1
        if used + width > limit - 1:
            break
        out.append(char)
        used += width
    return "".join(out) + "…"


def _pictures(world: engine.World, now: float, tz_offset: Zone) -> tuple[bytes, bytes]:
    return engine.map_png(world, now, tz_offset), engine.view_png(world, now, tz_offset)


async def _last_note(store: Any, now: float) -> dict | None:
    try:
        rows = await store.run(store.activities.since, now - 7 * 86400, limit=1, kinds=(WORLD_KIND,))
    except (sqlite3.Error, RuntimeError) as exc:
        log.warning("World note for /world unavailable error=%s; the caption has no note", type(exc).__name__)
        return None
    return rows[0] if rows else None


@router.message(Command("world"))
async def on_world(message: Message, bot: Bot, ctx: AppContext) -> None:
    """Send the two pictures of her world and a caption to an owner in a private chat."""
    if actor_id(message) not in ctx.settings.owner_ids:
        await message.reply(canned_pick("not_owner"))
        return
    if message.chat.type != ChatType.PRIVATE:
        await message.reply(canned_pick("scope_group_only"))
        return
    settings = ctx.settings
    if not getattr(settings, "world_enabled", False):
        await message.reply(i18n_t("world_off"))
        return
    now = time.time()
    tz = local_zone(settings)
    try:
        world = await asyncio.to_thread(engine.load, settings)
    except (engine.WorldUnreadable, OSError) as exc:
        log.warning("World file unavailable for /world error=%s", engine.file_error(exc))
        await message.reply(i18n_t("world_unreadable"))
        return
    if world is None or not world.visits:
        await message.reply(i18n_t("world_none"))
        return
    if real_world(settings):
        today = sum(1 for start in world.visits if start >= her_day(now, settings)[1])
        await message.reply("\n".join(her_words(world.goal, tuple(world.wishes), today, await _last_note(ctx.store, now), tz)))
        log_event(log, "World words sent chat=%s", message.chat.id)
        return
    # The owner sees that something happens while the pictures are made (about 400 ms, more on a slow host).
    try:
        await bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_PHOTO)
    except (AiogramError, aiohttp.ClientError) as exc:
        log.warning("World chat action not sent chat=%s error=%s", message.chat.id, type(exc).__name__)
    started = time.monotonic()
    try:
        # About 400 ms of pure Python for the two pictures: off the event loop.
        map_bytes, view_bytes = await asyncio.to_thread(_pictures, world, now, tz)
        text = caption(facts(world, now, tz, her_day(now, settings)[1]), await _last_note(ctx.store, now), tz)
    except Exception as exc:
        # The one catch-all of this handler (AGENTS.md rule 3): a fault in the picture or caption code.
        log.error("World pictures not made chat=%s error=%s", message.chat.id, type(exc).__name__)
        await message.reply(i18n_t("world_not_sent"))
        return
    made = time.monotonic()
    units = utf16_units(text)
    if units > CAPTION_CHARS:
        text = cut_utf16(text, CAPTION_CHARS)
        log.warning("World caption cut units=%d limit=%d", units, CAPTION_CHARS)
    media = [
        InputMediaPhoto(media=BufferedInputFile(map_bytes, filename="world_map.png"), caption=text),
        InputMediaPhoto(media=BufferedInputFile(view_bytes, filename="world_view.png")),
    ]
    try:
        await bot.send_media_group(chat_id=message.chat.id, media=media)
    except (AiogramError, aiohttp.ClientError) as exc:
        log.error("World pictures not sent chat=%s error=%s", message.chat.id, type(exc).__name__)
        await message.reply(i18n_t("world_not_sent"))
        return
    log_event(log, "World pictures sent chat=%s bytes=%d made_ms=%d sent_ms=%d", message.chat.id,
              len(map_bytes) + len(view_bytes), int((made - started) * 1000), int((time.monotonic() - made) * 1000))
