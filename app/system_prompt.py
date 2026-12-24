"""The system prompt of a reply as named parts, with the place of its cache breakpoint.

`persona.build_system_prompt` makes it, `prompt_builder` puts its parts in their order, the tool
loop (`tools._without_tool_notes`) removes the part `tools`, and the reply model
(`reply_model.to_messages_api`) puts its cache breakpoint at `stable_chars`. This module imports no
other module of the bot, so each of them can use the type.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence


class SystemPrompt(str):
    """The system prompt text. `stable_chars`: the length of its start that does not change between
    the replies of a chat (the persona, the rules and her look). The reply model puts its cache
    breakpoint there (`app/reply_model.to_messages_api`). `parts`: its parts in their order, each with
    its name. `stable_names`: the names of the parts that do not change (`join_system_prompt`)."""

    stable_chars: int = 0
    parts: tuple[tuple[str, str], ...] = ()
    stable_names: frozenset[str] = frozenset()

    def without(self, name: str) -> SystemPrompt:
        """This prompt without the part `name`, with its breakpoint. The same object when it has no such part."""
        if all(part != name for part, _ in self.parts):
            return self
        return join_system_prompt([(part, text) for part, text in self.parts if part != name], self.stable_names)


def join_system_prompt(parts: Sequence[tuple[str, str]], stable: Iterable[str]) -> SystemPrompt:
    """The system prompt from its named parts: the texts with a line break between them.

    `stable` has the names of the parts that do not change between replies. The cache breakpoint
    (`SystemPrompt.stable_chars`) is after the stable parts at the start: the first part with a name
    that is not in `stable` ends the cached start, also when a stable part comes after it.
    """
    names = frozenset(stable)
    texts = [text for _, text in parts]
    head = 0
    while head < len(parts) and parts[head][0] in names:
        head += 1
    prompt = SystemPrompt("\n".join(texts))
    # The parts before the breakpoint do not change between replies; the parts after it can.
    prompt.stable_chars = len("\n".join(texts[:head])) + 1 if 0 < head < len(texts) else 0
    prompt.parts = tuple(parts)
    prompt.stable_names = names
    return prompt
