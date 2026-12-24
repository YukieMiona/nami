"""A cup of hot cocoa that she makes herself (2026-11-10).

She asked for "a function to make hot cocoa" when she was asked about her wishes, and
her persona already lives on hot cocoa at night. She cannot touch the physical world, so
this is the part that is hers: when she wants a cup, she makes one. It is recorded as a
row of kind `cocoa` in the `activities` table, so for the next COCOA_HOURS a reply prompt
tells her that she has a warm cup. Nobody else does it for her, and nothing in `/panel`.

Only with COCOA_ENABLED. A cup is not an activity of the hobby job: it uses none of the
job's places in a prompt, and it does not count for the job's cap or gap.
"""

from __future__ import annotations

import time
from typing import Any

from .her_record import COCOA_KIND, minutes_words
from .refusal import Refusal

# How long the cup is "recent" for her prompts; a cup does not stay warm for a day.
COCOA_HOURS = 2
# At most this many cups in 24 hours, and at least this long between two cups.
COCOA_PER_DAY = 3
COCOA_GAP_MINUTES = 30
# The row needs a text: a row with no text is a rest of the hobby job.
COCOA_TEXT = "You made yourself a cup of hot cocoa."
# The first words of a refused cup (a `Refusal`), which she reads.
NOT_MADE = "Not made"

MAKE_COCOA = {
    "type": "function",
    "function": {
        "name": "make_cocoa",
        "description": (
            "Make yourself a cup of hot cocoa, when you want one (late at night, when you are cold, "
            "tired or just in the mood). It is your own small comfort; nobody asked for it. "
            "You do not need to mention it in the chat."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
}


def make_cocoa(store: Any, *, now: float | None = None) -> str | Refusal:
    """Record a cup, or say why not. The result is plain text for the model. Reads and writes the store."""
    now = time.time() if now is None else now
    cups = store.activities.since(now - 86400, kinds=(COCOA_KIND,))
    last = max((float(r.get("started_at") or 0) for r in cups), default=0.0)
    if cups and now - last < COCOA_GAP_MINUTES * 60:
        return Refusal(f"{NOT_MADE}: you made a cup {minutes_words(now - last)} ago, and it is still next to you.")
    if len(cups) >= COCOA_PER_DAY:
        return Refusal(f"{NOT_MADE}: you already had {len(cups)} cups of hot cocoa in the last 24 hours.")
    store.activities.add(COCOA_KIND, COCOA_TEXT, hours=COCOA_HOURS, now=now)
    return "Done: a warm cup of hot cocoa is next to you."
