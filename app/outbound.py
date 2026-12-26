"""One version of a bubble and its preview. The caller decides when to try it and what to record."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .tools import PageSources, preview_options
from .voice import VoiceNote, send_voice_note


@dataclass(frozen=True, slots=True, repr=False)
class PreparedText:
    text: str
    preview: Any

    async def send(self, bot: Any, chat_id: int, *, voice: VoiceNote | None = None, **kwargs: Any) -> Any:
        kwargs["link_preview_options"] = self.preview
        if voice is not None:
            return await send_voice_note(bot, chat_id, voice, self.text, **kwargs)
        return await bot.send_message(chat_id, self.text, **kwargs)

    async def edit(self, bot: Any, chat_id: int, message_id: int) -> None:
        await bot.edit_message_text(
            text=self.text, chat_id=chat_id, message_id=message_id, link_preview_options=self.preview,
        )


def prepare_text(text: str, sources: PageSources | None = None, page: str = "") -> PreparedText:
    """Resolve the preview now so a retry of this request keeps it even if a source expires."""
    return PreparedText(text, preview_options(text, sources, page))
