"""The media prompt files and their English defaults.

`app/media.py` (stickers and images) and `app/watch.py` (link videos) both load a media prompt. They share
this module so that `watch` imports no name of `media` (no import cycle, `ops/import_layers.py`).
"""

from __future__ import annotations

from .i18n import normalize_locale
from .prompt_files import prompt_template, with_output_language

PICK_SYSTEM_EN = """You are selecting a meme sticker for a group chat agent. Pick exclusively from candidate list and output JSON only."""


# media_pick only answers with an index, so it needs no language line.
_MEDIA_OUTPUT_SUBJECTS = {
    "media_vision": "the image description",
    "media_tag": "the tags",
}


def load_media_prompt(name: str, locale: str | None = None) -> str:
    """Media prompt template plus, where the output is text, the output-language line."""
    loc = normalize_locale(locale)
    subject = _MEDIA_OUTPUT_SUBJECTS.get(name)
    text = prompt_template(loc, f"{name}.txt", _MEDIA_DEFAULTS_EN.get(name, ""))
    return with_output_language(text, loc, subject, follow_chat=False) if subject else text


VISION_SYSTEM_EN = (
    "You are assisting a chat bot with image recognition. "
    "Describe noteworthy banter points concisely in 1-2 sentences without composition details. "
    "Copy numbers with their labels; do not read a number as an age, a price or a date unless its label says so. "
    "If something is unclear, say so instead of guessing."
)
TAG_SYSTEM_EN = "You are organizing a meme sticker library for a chat bot. Output only comma-separated tags."


# The English text of each media prompt when its file is missing or empty.
_MEDIA_DEFAULTS_EN = {
    "media_pick": PICK_SYSTEM_EN,
    "media_tag": TAG_SYSTEM_EN,
    "media_vision": VISION_SYSTEM_EN,
}
