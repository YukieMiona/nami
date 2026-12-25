"""Short fixed replies that need no model call: one phrase of the catalogs of app/i18n.py, by chance."""
from __future__ import annotations

from typing import Any

from .i18n import pick_canned


def pick(kind: str, tone: str = "normal", *, locale: str | None = None, **kw: Any) -> str:
    """One phrase of `kind` in the tone, with its fields filled. Raises KeyError for a kind that no catalog has."""
    phrase = pick_canned(kind, locale=locale, tone=tone, **kw)
    if not phrase:
        raise KeyError(f"Unknown canned phrase kind: {kind}")
    return phrase
