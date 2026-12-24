"""A refused action of a tool, as a value.

The `run` of a tool (`tools.Tool`) gives a `str` when it did its action or found its result, and a
`Refusal` when it did not do the action. `tools.run_tool` reads the type, not the words of the text:
a text that starts with the words of a refusal is not a refusal, and a refusal can have any words.

The model reads `text` as the result of the call. Each action keeps its own first words in that text
(`Not saved: ...`, `Not made: ...`), so she can tell what did not happen.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Refusal:
    """An action that did not happen; `text` tells her why."""

    text: str
