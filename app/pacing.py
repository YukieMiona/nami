"""Her pacing record in one chat: when she last spoke, and the counters that limit how often.

`Pacing` is the only writer of `last_reply`, the hourly counts, `since_reply` and the join streak.
The reply path (`handlers/core.py`), her own messages (`proactive.py`) and the chat games report an
event to it (`note_reply`, `note_own_line`, `note_member_line`, `reset_streak`). The other code
reads the values through the read-only properties. `ChatState.pacing` holds one record for each chat.

The record is in memory only. It has no aiogram import, so the suites without aiogram can use it.
"""

from __future__ import annotations

import time

# A join more than this many seconds after the previous join starts a new streak.
STREAK_SECONDS = 1800.0


def window_since(now: float, seconds: int) -> int:
    """First included integer timestamp. At age `seconds` the row leaves the window."""
    return int(now) - seconds + 1


class Pacing:
    """The pacing values of one chat. Each write is one method; the values are read-only properties."""

    __slots__ = (
        "_direct_hour_count",
        "_hour_count",
        "_hour_seen",
        "_hour_start",
        "_interject_streak",
        "_last_interject",
        "_last_reply",
        "_since_reply",
    )

    def __init__(
        self,
        *,
        last_reply: float = 0.0,
        hour_start: float | None = None,
        hour_count: int = 0,
        direct_hour_count: int = 0,
        hour_seen: int = 0,
        since_reply: int = 0,
        interject_streak: int = 0,
        last_interject: float = 0.0,
    ) -> None:
        self._last_reply = last_reply
        self._hour_start = time.time() if hour_start is None else hour_start
        self._hour_count = hour_count
        self._direct_hour_count = direct_hour_count
        self._hour_seen = hour_seen
        self._since_reply = since_reply
        self._interject_streak = interject_streak
        self._last_interject = last_interject

    def __repr__(self) -> str:
        values = ", ".join(f"{name[1:]}={getattr(self, name)!r}" for name in sorted(self.__slots__))
        return f"Pacing({values})"

    # The values. Unix times are floats; 0.0 is "never".

    @property
    def last_reply(self) -> float:
        """The time of her last line in this chat: a reply, her own message or a game answer."""
        return self._last_reply

    @property
    def hour_start(self) -> float:
        """The start of the hourly window of the counts below."""
        return self._hour_start

    @property
    def hour_count(self) -> int:
        """Her replies in this hourly window (direct replies too). Her own messages do not count."""
        return self._hour_count

    @property
    def direct_hour_count(self) -> int:
        """Her direct replies in this hourly window."""
        return self._direct_hour_count

    @property
    def hour_seen(self) -> int:
        """Member lines for the join score: of this hour, and those that a reply across the hour answered."""
        return self._hour_seen

    @property
    def since_reply(self) -> int:
        """Member lines that reached the reply path since her last line."""
        return self._since_reply

    @property
    def interject_streak(self) -> int:
        """Her joins in a row, each less than `STREAK_SECONDS` after the one before."""
        return self._interject_streak

    @property
    def last_interject(self) -> float:
        """The time of her last join (a reply that was not direct)."""
        return self._last_interject

    # The events.

    def _roll_hour(self, now: float, *, seen: int = 0) -> None:
        if now - self._hour_start >= 3600:
            self._hour_start = now
            self._hour_count = 0
            self._direct_hour_count = 0
            self._hour_seen = seen

    def note_member_line(self) -> None:
        """A member line reached the reply path."""
        self._roll_hour(time.time())
        self._hour_seen += 1
        self._since_reply += 1

    def note_reply(self, *, direct: bool = False) -> None:
        """She answered: a reply of the reply path, an echo or a game answer."""
        now = time.time()
        # Charge the delivery hour. Of the hour before, the join score keeps only the lines that this reply answers:
        # with all of them, her share of the new hour looks small, and she joins too much.
        self._roll_hour(now, seen=min(self._since_reply, self._hour_seen))
        self._last_reply = now
        self._hour_count += 1
        self._since_reply = 0
        if direct:
            self._direct_hour_count += 1
        else:
            if now - self._last_interject < STREAK_SECONDS:
                self._interject_streak += 1
            else:
                self._interject_streak = 1
            self._last_interject = now

    def note_own_line(self) -> None:
        """She sent a message of her own. The hourly counts are for replies, so they do not change:
        her own messages have the short window limit and the daily cap."""
        self._last_reply = time.time()
        self._since_reply = 0

    def reset_streak(self) -> None:
        """A topic reset (/new, the panel): the join streak and the line count start again."""
        self._interject_streak = 0
        self._since_reply = 0

    # The checks.

    def allow_hourly(self, cap: int, *, direct: bool = False) -> bool:
        """Whether another reply fits in this hour's budget.

        Direct replies are counted separately, otherwise a chatty group can be
        answered without limit simply by typing the bot's name.
        """
        self._roll_hour(time.time())
        if cap <= 0:
            return True
        used = self._direct_hour_count if direct else self._hour_count
        return used < cap

    def interject_cooldown(self, base_cooldown: int, decay_step: int) -> float:
        """The join cooldown in seconds: the base plus one step for each join of the streak.
        After `STREAK_SECONDS` with no join the streak goes back to 0."""
        now = time.time()
        if now - self._last_interject >= STREAK_SECONDS:
            self._interject_streak = 0
        return float(base_cooldown + self._interject_streak * decay_step)

    def self_ratio(self) -> float:
        """Share of her replies among the lines used by the join score."""
        seen = self._hour_count + self._hour_seen
        if seen <= 0:
            return 0.0
        return self._hour_count / float(seen)
