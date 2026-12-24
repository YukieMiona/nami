"""Pre-crafted response templates for deterministic zero-token scenarios.

Delegates localized phrase selection and tone formatting to app.i18n catalogs.
Maintains live backward-compatible PHRASES and TONE_PHRASES views synchronized across reloads.
"""
from __future__ import annotations

import random
from collections.abc import Iterator, Mapping
from typing import Any

from .i18n import (
    CANNED_I18N,
    CANNED_TONE_I18N,
    DEFAULT_LOCALE,
    current_locale,
    normalize_locale,
)
from .i18n import (
    pick_canned as _i18n_pick,
)


class _DynamicCatalogView(Mapping):
    """Live read-only mapping view dynamically resolving to active i18n catalog."""

    def __init__(self, getter: Any) -> None:
        self._getter = getter

    def __getitem__(self, key: str) -> Any:
        val = self._getter()[key]
        if isinstance(val, dict) and not isinstance(val, _DynamicCatalogView):
            return _DynamicCatalogView(lambda: self._getter()[key])
        return val

    def __iter__(self) -> Iterator[str]:
        return iter(self._getter())

    def __len__(self) -> int:
        return len(self._getter())

    def __repr__(self) -> str:
        return repr(dict(self._getter()))


# Backward-compatible live views dynamically synchronized with i18n catalogs
PHRASES: Mapping[str, tuple[str, ...]] = _DynamicCatalogView(
    lambda: CANNED_I18N.get(DEFAULT_LOCALE, {})
)
TONE_PHRASES: Mapping[str, dict[str, tuple[str, ...]]] = _DynamicCatalogView(
    lambda: CANNED_TONE_I18N.get(DEFAULT_LOCALE, {})
)


def pick(kind: str, tone: str = "normal", *, locale: str | None = None, **kw: Any) -> str:
    """Randomly pick a phrase matching kind and tone, formatting with keyword arguments.

    Supports locale selection via locale parameter or active thread context.
    Raises KeyError if kind is completely unknown in all catalogs to satisfy error contracts.
    """
    loc = normalize_locale(locale or current_locale())
    val = _i18n_pick(kind, locale=loc, tone=tone, **kw)
    if val:
        return val

    # Verify key existence to raise KeyError on invalid kinds matching historic test invariants
    base_catalog = CANNED_I18N.get(loc, CANNED_I18N.get(DEFAULT_LOCALE, {}))
    tone_catalog = CANNED_TONE_I18N.get(loc, CANNED_TONE_I18N.get(DEFAULT_LOCALE, {})).get(tone, {})

    if kind not in base_catalog and kind not in tone_catalog:
        raise KeyError(f"Unknown canned phrase kind: {kind}")

    cands = tone_catalog.get(kind) or base_catalog.get(kind, ())
    if not cands:
        raise KeyError(f"Empty candidate pool for canned kind: {kind}")

    choice = random.choice(cands)
    return choice.format(**kw) if kw else choice
