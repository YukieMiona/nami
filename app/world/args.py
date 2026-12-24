"""Checks for each argument from the model (AGENTS.md rule 4: model output is untrusted).

Each function returns a usable value or None. None is a refusal: the action
tells the model what a correct value is. Nothing here raises.
"""

from __future__ import annotations

import math
import re
from typing import Any

from .state import FACINGS

# The words that a model can use for a compass direction.
COMPASS = {
    "north": (0, 1), "northeast": (1, 1), "east": (1, 0), "southeast": (1, -1),
    "south": (0, -1), "southwest": (-1, -1), "west": (-1, 0), "northwest": (-1, 1),
}
_SHORT = {"n": "north", "ne": "northeast", "e": "east", "se": "southeast",
          "s": "south", "sw": "southwest", "w": "west", "nw": "northwest"}
_TURN = {"forward": 0, "ahead": 0, "front": 0, "right": 1, "back": 2, "behind": 2, "backward": 2, "left": 3}


def clean(args: Any) -> dict:
    """The arguments as a dict. A null value is a value that the model did not give."""
    if not isinstance(args, dict):
        return {}
    return {key: value for key, value in args.items() if isinstance(key, str) and value is not None}


def word(value: Any) -> str | None:
    """A word in lower case, with `_` and `-` as spaces; None for a value that is not a string."""
    if not isinstance(value, str):
        return None
    text = " ".join(re.sub(r"[_\-]", " ", value).split()).casefold()
    return text or None


def whole(value: Any, low: int, high: int) -> int | None:
    """A whole number in [low, high]. Not a boolean, not inf or NaN, not `1e999` as text."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d{1,6}", value.strip()):
        value = int(value.strip())
    if isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            return None
        value = int(value)
    if not isinstance(value, int) or not low <= value <= high:
        return None
    return value


def direction(value: Any, facing: str) -> str | None:
    """A compass direction from a compass word, a short form (`ne`) or a word relative to her facing."""
    text = word(value)
    if text is None:
        return None
    text = text.replace(" ", "")
    text = _SHORT.get(text, text)
    if text in COMPASS:
        return text
    if text in _TURN:
        return FACINGS[(FACINGS.index(facing) + _TURN[text]) % 4]
    return None


def item(value: Any, known: frozenset[str] | set[str] | dict) -> str | None:
    """An item name from `known`, in any case, with spaces or `_`, singular or plural (`Logs` is `log`)."""
    text = word(value)
    if text is None:
        return None
    name = text.replace(" ", "_")
    if name in known:
        return name
    # A plural form: `logs`, `torches`.
    for cut in ("es", "s"):
        if name.endswith(cut) and name[: -len(cut)] in known:
            return name[: -len(cut)]
    return None
