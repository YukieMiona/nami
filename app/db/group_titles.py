"""The titles of her groups: `Store.group_titles`.

A private-chat reply names her groups (app/dm_groups.py), the note about her other chats labels
them (app/across_chats.py), the owner finds a group by its title (app/say_across.py), and the
control app shows them (app/chat_settings.py). The titles come from Telegram: from each incoming
group message, and from one lookup for each allowed group at the start (app/main.py). So a reply
makes no API call.

The titles are in process memory, not in a table: the lookup at the start gives them again after
a restart. Each Store has its own titles, so two stores (for example two tests) do not share them.

A title is set by the admins of a group, so it is untrusted text: `remember` keeps one line with
no control characters, at most `TITLE_CHARS` characters. Each reader puts it in the user turn of a
prompt, never in a system note.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

TITLE_CHARS = 60


class GroupTitles:
    """The newest title of each group that she saw a message in, or looked up at the start.

    `remember` is the one writer. A write makes a new dict, so a reader on the thread of the
    store (`Store.run`) never iterates a dict that the event loop changes.
    """

    def __init__(self) -> None:
        self._titles: dict[int, str] = {}

    def remember(self, chat_id: int, title: Any) -> None:
        """Keep the newest title of a group (a negative chat ID): one line, no control characters."""
        if int(chat_id) >= 0 or not isinstance(title, str):
            return
        clean = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", title).split())[:TITLE_CHARS]
        if clean:
            self._titles = {**self._titles, int(chat_id): clean}

    def ids(self) -> list[int]:
        """The groups whose title she knows."""
        return sorted(self._titles)

    def known(self, chat_ids: Iterable[int]) -> dict[int, str]:
        """The title of each of `chat_ids` that she knows."""
        titles = self._titles
        return {int(c): titles[int(c)] for c in chat_ids if int(c) in titles}
