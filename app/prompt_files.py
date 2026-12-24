"""Cached access to the prompt templates under prompts/<locale>/.

The prompt files ship inside the image and do not change while the bot
runs, so each one is read from disk once. The loaders in persona, memory,
media, planner and summaries used to stat and read the file on every call,
on the event loop (media prompt reads).
"""

from __future__ import annotations

import functools
import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)


def _resolve_prompts_dir() -> Path:
    code_root = Path(__file__).resolve().parent.parent
    candidate = code_root / "prompts"
    if candidate.is_dir():
        return candidate
    return Path("prompts")


PROMPTS_DIR = _resolve_prompts_dir()


LANGUAGE_NAMES = {
    "zh": "Simplified Chinese",
    "zh-tw": "Traditional Chinese",
    "ja": "Japanese",
    "en": "English",
}


_ENDS_WITH_LANGUAGE = re.compile(r"(?:\A|\n)Output language:\n[^\n]+\s*\Z")


def with_output_language(text: str, locale: str, subject: str, *, follow_chat: bool) -> str:
    """Append the output-language line to an English machine-task prompt.

    The templates are English-only, but what the model writes is stored and
    searched in the chat's language (memories, notes, summaries, sticker tags,
    plans), so each prompt names the language explicitly. With follow_chat the
    model may match a transcript that clearly uses another language; `locale`
    is the fallback. Without it (no transcript: tags, plans, image captions)
    `locale` is binding.
    """
    # Only a text that ends with the line has it. The words in the middle of a text can be chat text
    # (a member can write them), and they must not stop the line.
    if not text or _ENDS_WITH_LANGUAGE.search(text):
        return text
    lang = LANGUAGE_NAMES.get(locale, "English")
    if follow_chat:
        rule = f"Write {subject} in the language the chat itself mostly uses; if that is unclear, use {lang}."
    else:
        rule = f"Write {subject} in {lang}."
    return f"{text}\n\nOutput language:\n{rule}"


@functools.lru_cache(maxsize=256)
def prompt_text(locale: str, filename: str) -> str | None:
    """Contents of prompts/<locale>/<filename>, or None if it is missing or unreadable.

    Falls back to prompts/en/<filename> if the locale-specific file does not exist.
    The result, including None, is cached for the life of the process.
    """
    path = PROMPTS_DIR / locale / filename
    if not path.is_file():
        if locale != "en":
            fallback = PROMPTS_DIR / "en" / filename
            if fallback.is_file():
                try:
                    return fallback.read_text(encoding="utf-8")
                except Exception as exc:
                    log.warning("Prompt file not read path=%s error=%s: %s", fallback, type(exc).__name__, exc)
                    return None
        return None
    try:
        return path.read_text(encoding="utf-8")
    except Exception as exc:
        log.warning("Prompt file not read path=%s error=%s: %s", path, type(exc).__name__, exc)
        return None


def prompt_template(locale: str, filename: str, default: str = "") -> str:
    """The text of prompts/<locale>/<filename> (see `prompt_text`) without white space at the start and
    the end, or `default` when the file is missing, unreadable or empty."""
    return (prompt_text(locale, filename) or "").strip() or default


def build_task(task_file: str, *, head: str, locale: str, values: str, gap: str = "\n", **fields: str) -> str:
    """The system prompt of a job of her own time: the head (who she is, her clock and her
    mood: `own_view.own_head`, with more text before it when the caller has some), `gap`, the English task
    text of `prompts/en/<task_file>` with `fields`, and the `Output language:` line for `values` (rule 6).

    Raises OSError when the task file is missing: the job then logs it and does not call the model."""
    return with_output_language(f"{head}{gap}{task_text(task_file, **fields)}", locale, values, follow_chat=False)


def task_text(task_file: str, **fields: str) -> str:
    """The English text of `prompts/en/<task_file>` with `fields`, without its outer blank lines. Raises OSError
    when the file is missing."""
    task = prompt_text("en", task_file)
    if not task:
        raise OSError(f"prompt file {task_file} is missing")
    return task.strip().format(**fields)
