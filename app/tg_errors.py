"""Shared Telegram transport and API exception tuples."""

from __future__ import annotations

import aiohttp
from aiogram.exceptions import AiogramError

# The errors of one Telegram call. No RuntimeError: each `try` that catches this tuple holds
# only Telegram calls, and aiogram makes a new aiohttp session when the old one is closed. A
# RuntimeError there is a defect, and the `except Exception` of the task logs it.
TELEGRAM_ERRORS: tuple[type[Exception], ...] = (
    AiogramError,
    aiohttp.ClientError,
    TimeoutError,
    OSError,
)
