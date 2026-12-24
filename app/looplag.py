"""Event-loop lag probe (measure before moving Store calls).

Every interval the probe sleeps and checks how late it woke up. A late
wake-up means something ran on the loop without yielding: a synchronous
Store call waiting on its lock, a slow fsync, or CPU-heavy parsing. Every
chat shares that one loop, so a stall here delays all of them.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
import traceback

log = logging.getLogger(__name__)

_STACK_FRAMES = 6


def _where(thread_id: int) -> str:
    """Where a thread is now. File, line and function only, so no value reaches the log."""
    frame = sys._current_frames().get(thread_id)  # noqa: SLF001 - the standard library has no public name
    if frame is None:
        return "unknown"
    stack = traceback.StackSummary.extract(traceback.walk_stack(frame), limit=_STACK_FRAMES, lookup_lines=False)
    return " > ".join(f"{os.path.basename(f.filename)}:{f.lineno}:{f.name}" for f in reversed(stack))


class LoopLagProbe:
    """Measure event-loop scheduling delay and warn when it gets large.

    Warnings are rate-limited: at most one per ``report_every`` seconds,
    carrying the worst lag and the stall count seen since the last one.
    """

    def __init__(
        self,
        interval: float = 1.0,
        warn_after: float = 0.25,
        report_every: float = 60.0,
        stuck_after: float = 3.0,
    ) -> None:
        self.interval = interval
        self.warn_after = warn_after
        self.report_every = report_every
        self.stuck_after = stuck_after
        self._beat = time.monotonic()
        self.max_lag = 0.0
        self.stalls = 0
        self._window_max = 0.0
        self._window_stalls = 0
        self._last_report = float("-inf")

    def observe(self, lag: float, now: float) -> None:
        """Record one measured lag in seconds; log if the window is due.

        The due check runs on healthy observations too. Otherwise stalls
        seen during a cooldown would wait for the next stall to be reported,
        and the worst one might never reach the log.
        """
        lag = max(0.0, lag)
        self.max_lag = max(self.max_lag, lag)
        if lag >= self.warn_after:
            self.stalls += 1
            self._window_stalls += 1
            self._window_max = max(self._window_max, lag)
        if self._window_stalls and now - self._last_report >= self.report_every:
            log.warning(
                "Event loop stalled worst=%.0f ms stalls=%d since the last report",
                self._window_max * 1000,
                self._window_stalls,
            )
            self._last_report = now
            self._window_max = 0.0
            self._window_stalls = 0

    def _watch(self, loop_thread: int, done: threading.Event) -> None:
        """A stalled loop cannot report itself, so a thread names the code once per stall."""
        told_for = 0.0
        while not done.wait(self.stuck_after / 3):
            beat = self._beat
            stuck = time.monotonic() - beat
            if stuck >= self.stuck_after and beat != told_for:
                told_for = beat
                try:
                    log.warning("Event loop stuck %.1f s at %s", stuck, _where(loop_thread))
                except Exception as exc:
                    log.warning("Event loop watcher failed error=%s", type(exc).__name__)

    async def run(self, stop: asyncio.Event) -> None:
        loop = asyncio.get_running_loop()
        done = threading.Event()
        self._beat = time.monotonic()
        threading.Thread(
            target=self._watch, args=(threading.get_ident(), done), name="looplag-watch", daemon=True
        ).start()
        try:
            while not stop.is_set():
                started = loop.time()
                await asyncio.sleep(self.interval)
                now = loop.time()
                self._beat = time.monotonic()
                self.observe(now - started - self.interval, now)
        finally:
            done.set()
