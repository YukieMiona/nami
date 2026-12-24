"""A virtual clock for tests that wait on timers of the event loop.

`run(coro)` is `asyncio.run(coro)` with a clock that jumps: when each task waits on a timer, no I/O is
ready and no executor job runs, `time.monotonic()`, `time.time()` and the loop time go forward to the
next timer at once. A test of the timing of the reply path (a line 1.5 s after the first one, a model
that answers in 2 s) then sees the same order of events and the same durations, with no real wait.

The clock does not jump while an executor job runs (the `Store` reads and writes, `asyncio.to_thread`):
a model timeout cannot end before a database call in a thread. Real time still passes in each step.
"""

from __future__ import annotations

import asyncio
import contextlib
import selectors
import time
from collections.abc import Coroutine, Iterator
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from typing import Any, TypeVar

T = TypeVar("T")

_real_monotonic = time.monotonic
_real_time = time.time


class _Clock:
    def __init__(self) -> None:
        self.offset = 0.0

    def monotonic(self) -> float:
        return _real_monotonic() + self.offset

    def time(self) -> float:
        return _real_time() + self.offset


class _JumpingSelector(selectors.DefaultSelector):  # type: ignore[misc,valid-type]
    def __init__(self, clock: _Clock, loop: VirtualTimeLoop) -> None:
        super().__init__()
        self._clock, self._loop = clock, loop

    def select(self, timeout: float | None = None) -> list[Any]:
        if timeout is None or timeout <= 0 or self._loop.busy:
            return super().select(timeout)
        events = super().select(0)
        if not events:
            self._clock.offset += timeout
        return events


class VirtualTimeLoop(asyncio.SelectorEventLoop):
    """An event loop whose clock jumps to the next timer when nothing else can run."""

    def __init__(self, clock: _Clock) -> None:
        self.busy = 0
        super().__init__(_JumpingSelector(clock, self))
        self.set_default_executor(ThreadPoolExecutor(thread_name_prefix="asyncio"))

    def set_default_executor(self, executor: ThreadPoolExecutor) -> None:
        super().set_default_executor(executor)
        self._pool = executor

    def run_in_executor(self, executor: Executor | None, func: Any, *args: Any) -> asyncio.Future[Any]:
        # The asyncio waiter can be cancelled while the executor still runs the job.
        work = (self._pool if executor is None else executor).submit(func, *args)
        self.busy += 1
        result = asyncio.wrap_future(work, loop=self)
        work.add_done_callback(self._finished)
        return result

    def _finished(self, _job: Future[Any]) -> None:
        if not self.is_closed():
            self.call_soon_threadsafe(self._idle)

    def _idle(self) -> None:
        self.busy -= 1

    async def shutdown_default_executor(self, *args: Any, **kwargs: Any) -> None:
        # The join runs on a separate thread. Its timeout uses real time.
        self.busy += 1
        try:
            await super().shutdown_default_executor(*args, **kwargs)
        finally:
            self.busy -= 1


@contextlib.contextmanager
def _patched(clock: _Clock) -> Iterator[None]:
    time.monotonic, time.time = clock.monotonic, clock.time  # type: ignore[method-assign]
    try:
        yield
    finally:
        time.monotonic, time.time = _real_monotonic, _real_time  # type: ignore[method-assign]


def run(coro: Coroutine[Any, Any, T]) -> T:
    """`asyncio.run(coro)` on a `VirtualTimeLoop`. `time.monotonic` and `time.time` follow its clock."""
    clock = _Clock()
    with _patched(clock), asyncio.Runner(loop_factory=lambda: VirtualTimeLoop(clock)) as runner:
        return runner.run(coro)
