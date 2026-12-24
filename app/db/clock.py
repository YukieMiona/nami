"""The clock of the Store: the one source of "now" for each row that the Store writes or reads.

Each method of the Store reads the time here. A test sets the time with `Clock.set`. With no
set time, the clock reads `time.time()` at each call, so the values in production do not change.
"""

from __future__ import annotations

import time
from collections.abc import Callable


class Clock:
    """Wall-clock seconds for the Store. `set` fixes the time or gives another source."""

    __slots__ = ("_source",)

    def __init__(self, source: Callable[[], float] | float | None = None) -> None:
        self._source: Callable[[], float] | None = None
        self.set(source)

    def set(self, source: Callable[[], float] | float | None) -> None:
        """A number fixes the time, a function becomes the source, None reads `time.time()` again."""
        if source is None or callable(source):
            self._source = source
        else:
            fixed = float(source)
            self._source = lambda: fixed

    def time(self) -> float:
        """The time now, in seconds since the epoch."""
        # `time.time` is read at each call: a test that replaces it in the `time` module is obeyed.
        return float(time.time() if self._source is None else self._source())

    def now(self, at: float | None = None) -> int:
        """The time now in whole seconds. A caller that has the time of its own tick gives it as `at`."""
        return int(self.time() if at is None else at)
