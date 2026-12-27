"""The filter of each command handler."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from aiogram import Bot, filters
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import Message

from .. import chat_settings, i18n
from ..canned import pick as canned_pick
from ..messages import actor_id
from ..tg_errors import TELEGRAM_ERRORS

if TYPE_CHECKING:
    from ..handlers import AppContext

log = logging.getLogger("tgbot")


async def send_owner_page(message: Message, bot: Bot, owner_id: int, text: str, **kwargs: Any) -> None:
    """Send a page to the verified owner. Only a receipt goes to the group, even after a send error."""
    try:
        await bot.send_message(owner_id, text, **kwargs)
    except TELEGRAM_ERRORS as exc:
        closed = isinstance(exc, TelegramForbiddenError)
        log.warning("Owner page not sent chat=%s error=%s", message.chat.id, type(exc).__name__)
        await message.reply(i18n.t("memories_private_closed" if closed else "memories_private_failed"))
        return
    await message.reply(i18n.t("memories_private_sent"))


async def owner_report(
    message: Message, ctx: AppContext, render: Callable[[], Awaitable[str]], *, bot: Bot | None = None, **kwargs: Any,
) -> None:
    """Run an owner command in the language of the destination and send its result only there."""
    owner_id = actor_id(message)
    if owner_id not in ctx.settings.owner_ids:
        await message.reply(canned_pick("not_owner"))
        return
    if message.chat.type == ChatType.PRIVATE and message.chat.id == owner_id:
        await message.reply(await render(), **kwargs)
        return
    previous = i18n.get_context_locale()
    try:
        i18n.set_context_locale(chat_settings.owner_locale(ctx.store, owner_id))
        text = await render()
    finally:
        i18n.set_context_locale(previous)
    await send_owner_page(message, bot or message.bot, owner_id, text, **kwargs)


class Command(filters.Command):  # noqa: TID251
    """A command that the sender wrote. A forwarded message is a text of another person or for another chat, so it starts no
    command: a forward of `/new` ended the talk of the group, and a forward by an owner ran with the rights of the owner. It goes
    on as a message of the chat."""

    async def __call__(self, message: Message, bot: Bot) -> bool | dict[str, Any]:
        if getattr(message, "forward_origin", None) is not None:
            return False
        return await super().__call__(message, bot)
