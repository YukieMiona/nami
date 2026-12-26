"""Fields on Telegram cards. Keep markup and button actions separate from member text."""

import html

from ..names import mask_muted


def card_names(ctx: object) -> tuple[str, ...]:
    return getattr(getattr(ctx, "settings", None), "muted_names", ())


def card_html(ctx: object, value: str) -> str:
    return html.escape(mask_muted(value, card_names(ctx)))
