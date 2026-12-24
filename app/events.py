"""One way to mark a behaviour line for events.log."""

from __future__ import annotations

import logging
import os
import time
import traceback
from typing import Any

EVENT_MARK = "event"


def log_event(logger: logging.Logger, message: str, *args: Any) -> None:
    """An INFO line that also reaches events.log."""
    logger.info(message, *args, extra={EVENT_MARK: True})


# One line a day for each service: the job `ops/error_issues.py` makes an issue from it.
KEY_REFUSED_SECONDS = 86400.0
_key_refused_at: dict[str, float] = {}


def log_refused_key(logger: logging.Logger, service: str, status: int, effect: str) -> bool:
    """True if `status` (HTTP 401 or 403) says that `service` refused the key of the settings.

    Only a person can change a key, so this is an ERROR line, with the `effect` on her. The other calls of the day
    write nothing here. For another status the answer is False, and the caller writes its own line.
    """
    if status not in (401, 403):
        return False
    now = time.monotonic()
    if now - _key_refused_at.get(service, -KEY_REFUSED_SECONDS) >= KEY_REFUSED_SECONDS:
        _key_refused_at[service] = now
        logger.error("Key refused service=%s status=%d effect=%s", service, status, effect)
    return True


RAISED_AT_FRAMES = 8


def raised_at(exc: BaseException) -> str:
    """The call chain of an exception on one line: `file:line in function`, innermost first, joined by " < ".

    At most RAISED_AT_FRAMES frames, from the exception's own traceback only (no `__cause__` or
    `__context__`). Frames of the standard library and of site-packages count and look the same.
    For an exception that is not known, a log line gets its type and this chain: its text and
    the source lines of its traceback can hold chat text (AGENTS.md, "Logs").
    Example: `store.py:1650 in add_message < stream.py:592 in send_segments < core.py:1890 in _flush`.
    """
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return "unknown"
    innermost = list(reversed(frames))[:RAISED_AT_FRAMES]
    return " < ".join(f"{os.path.basename(frame.filename)}:{frame.lineno} in {frame.name}" for frame in innermost)
