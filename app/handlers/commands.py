"""The filter of each command handler."""

from __future__ import annotations

from typing import Any

from aiogram import Bot, filters
from aiogram.types import Message

from ..messages import is_statement


class Command(filters.Command):  # noqa: TID251
    """A command that the sender wrote. A forwarded message is a text of another person or for another chat, so it starts no
    command: a forward of `/new` ended the talk of the group, and a forward by an owner ran with the rights of the owner. It goes
    on as a message of the chat."""

    async def __call__(self, message: Message, bot: Bot) -> bool | dict[str, Any]:
        if not is_statement(message):
            return False
        return await super().__call__(message, bot)
