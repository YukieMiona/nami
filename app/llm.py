"""Thin async client for the DeepSeek chat-completions API."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import math
import random
import re
import struct
import time
import uuid
import zlib
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from . import model_settings, providers
from .cost import REPLY_KINDS
from .llm_types import (
    TOKEN_COUNT_MAX,
    LLMError,
    NoMoney,
    OnText,
    Picture,
    ReplyUsage,
    ToolCall,
    UsePlan,
    chat_ended,
    cut_in_a_tag,
    parse_tool_calls,
    sse_done,
    sse_payload,
    with_pictures,
)
from .trace import trace, turn_kind

if TYPE_CHECKING:
    from .config import Settings

log = logging.getLogger(__name__)

# The longest hold-off we honour, in seconds. A provider asking for more than
# this is better served by failing the call than by freezing the reply lock.
_MAX_RETRY_AFTER = 30.0

# Tracks active call chat_id context for telemetry and /stats grouping.
# Uses contextvar to maintain coroutine isolation without manual parameter propagation.
_CHAT_ID: ContextVar[int] = ContextVar("llm_chat_id", default=0)


def _token_count(value: Any, default: int | None = 0) -> int | None:
    """A token count of a provider usage field: a whole number from 0 to TOKEN_COUNT_MAX, else `default`.

    The usage is untrusted input (rule 4): a field can be null, text, a list, negative, `inf` or `nan`.
    A string of digits is read as before."""
    if isinstance(value, bool):
        return default
    if isinstance(value, str):
        digits = value.strip()
        if not digits.isdecimal():
            return default
        value = 0
        for digit in digits:
            value = value * 10 + int(digit)
            if value > TOKEN_COUNT_MAX:
                return default
    if isinstance(value, float):
        if not math.isfinite(value) or not 0 <= value <= TOKEN_COUNT_MAX:
            return default
        value = int(value)
    if isinstance(value, int) and 0 <= value <= TOKEN_COUNT_MAX:
        return value
    return default


def _is_count(value: Any) -> bool:
    """True for a number (not a bool) that `_token_count` reads as a count."""
    return isinstance(value, (int, float)) and _token_count(value, None) is not None


def current_chat_id() -> int:
    """Active chat ID associated with current call; 0 indicates background or unbound task."""
    try:
        return int(_CHAT_ID.get() or 0)
    except Exception:
        return 0


@dataclass
class AnswerRoute:
    """The provider that gave the answer of one reply: the model name, and
    whether it was the fallback (decided by the provider, not by the name)."""

    model: str = ""
    fallback: bool = False
    task: Any = None


_ROUTE: ContextVar[AnswerRoute | None] = ContextVar("llm_answer_route", default=None)


@contextmanager
def answer_route():
    """Record which provider answers the calls in this block, in this task only.

    A call in another task (a background job that started in the block) does
    not change the record.
    """
    route = AnswerRoute(task=asyncio.current_task())
    token = _ROUTE.set(route)
    try:
        yield route
    finally:
        _ROUTE.reset(token)


def note_answer_route(model: str, fallback: bool) -> None:
    """Called by `chat()` and `stream()` for each answer."""
    route = _ROUTE.get()
    if route is not None and route.task is asyncio.current_task():
        route.model, route.fallback = model, fallback


@dataclass
class _ReplyScope:
    """One reply and the tasks that it starts share the failure of its reply model.

    A child task gets a copy of the context. Replacing a context variable in that copy
    cannot tell the parent to skip the model. Each new reply gets a separate object.
    """

    kinds: frozenset[str]
    failed: bool = False


_REPLY_SCOPE: ContextVar[_ReplyScope] = ContextVar("llm_reply_scope")


def _available_kinds() -> frozenset[str]:
    scope = _REPLY_SCOPE.get(None)
    return scope.kinds if scope is not None and not scope.failed else frozenset()


@contextmanager
def direct_reply(kinds: Iterable[str] = ("chat",)):
    """Mark the model calls in this block as an answer that the reply model can write.

    With REPLY_MODEL_FOR=all the scope also covers a join and a message that she starts.
    `kinds` keeps the call kind of each message so the day cap still counts it.
    """
    token = _REPLY_SCOPE.set(_ReplyScope(frozenset(kinds)))
    try:
        yield
    finally:
        _REPLY_SCOPE.reset(token)


# The pictures of the reply of now: an async function that gives them, or None. Only a reply model that reads
# images asks for them (`LLMClient._ask_model`). The primary and the fallback get the text alone, also in a tool round,
# because an endpoint can take an image and not show it to the model (the colour probe, `describe_image`).
_PICTURES: ContextVar[Callable[[], Awaitable[Sequence[Picture]]] | None] = ContextVar("llm_reply_pictures", default=None)


@contextmanager
def reply_pictures(source: Callable[[], Awaitable[Sequence[Picture]]] | None):
    """The replies of this block, and of the tasks that start in it, are about the pictures of `source`."""
    token = _PICTURES.set(source)
    try:
        yield
    finally:
        _PICTURES.reset(token)


async def pictures_now() -> Sequence[Picture]:
    """The pictures of the reply of now (`reply_pictures`); it waits for them when they are not here yet."""
    source = _PICTURES.get()
    return await source() if source is not None else ()


def reply_model_for_all(settings: Settings) -> bool:
    """True when REPLY_MODEL_FOR is `all`: joins and her own messages go to the reply model also."""
    return settings.reply_model_for == "all"


# The uses that have a plan of models: the groups of `USE_GROUPS`. `reply`: what she says to people.
# `background`: work that no person waits for. `world`: her world visits. `vision`: the description of an image.
USES: tuple[str, ...] = model_settings.USES


_NO_PLAN = UsePlan()
# The reply model is not asked with less time than this (seconds); the primary answers at once.
_REPLY_MODEL_MIN_SECONDS = 1.0
# REPLY_MODEL_ORDER=second with a fallback: the part of the time that is left which the reply model can use.
_SECOND_MODEL_SHARE = 0.5
# After a failure of the reply model in a world call, the next world calls skip it for this many seconds.
_WORLD_MODEL_COOLDOWN = 60.0
# The last characters of a streamed text that make it a whole answer (no cut in a sentence).
_REPLY_SENTENCE_ENDS = tuple("。！？!?.…~～」』）)”’\"'")


def in_direct_reply() -> bool:
    """True inside `direct_reply()` (and before a failure of the reply model in it)."""
    return bool(_available_kinds())


def reply_kind(kind: str) -> bool:
    """True inside `direct_reply()` for a call of one of its kinds (and before a failure of the reply model in it)."""
    return kind in _available_kinds()


@contextmanager
def chat_scope(chat_id: int):
    """Set active chat ID for LLM calls within current contextual scope."""
    token = _CHAT_ID.set(int(chat_id or 0))
    try:
        yield
    finally:
        _CHAT_ID.reset(token)


def _retry_after(value: str | None, *, limit: float = _MAX_RETRY_AFTER) -> float:
    """Seconds a `Retry-After` header asks us to wait. 0.0 when unusable."""
    try:
        return max(0.0, min(limit, float(str(value or "").strip())))
    except (TypeError, ValueError):
        return 0.0


_STREAM_INCOMPLETE = "Stream ended without a completion marker"
# The stream ended with a `data: {"error": ...}` event and no [DONE].
_STREAM_ERROR_EVENT = "Stream ended with an error event"
# An attempt with no HTTP answer that is not tried again, because the fallback gets the request.
_NO_ANSWER = "No answer from the provider"


# The LLMError texts that hold no part of a body: a status with the short reason of
# `_provider_message`, or a timeout. The texts of `_QUOTING_ERROR_STARTS` quote 200 characters of the body after these
# words, and a body can echo the prompt.
_QUOTING_ERROR_STARTS = ("No choices in LLM response", "Response is not valid JSON")
_SAFE_ERROR_STARTS = (
    "HTTP ",
    _NO_ANSWER,
    "Total timeout budget exceeded",
    "Attempt timeout",
    "Retries exhausted",
    "Streaming request retries exhausted",
    _STREAM_INCOMPLETE,
    _STREAM_ERROR_EVENT,
    "Image not read",
    "Attempt failed: ",
    "Reply model ",
    "No answer from the reply model",
    "No user turn for the reply model",
    "The last turn is not a user turn",
)


def error_text(exc: BaseException) -> str:
    """The exception for a log line at INFO, WARN or ERROR: its type, and its text when the text cannot hold chat text."""
    name = type(exc).__name__
    if isinstance(exc, LLMError):
        text = str(exc)
        if text.startswith(_SAFE_ERROR_STARTS):
            return f"{name}: {text}"
        return next((f"{name}: {start}" for start in _QUOTING_ERROR_STARTS if text.startswith(start)), name)
    if isinstance(exc, (httpx.HTTPError, TimeoutError, OSError)):
        return f"{name}: {exc}"
    return name


def _provider_message(body: str) -> str:
    """The provider's own short error reason, as ": <reason>", or "".

    On 2026-11-07 every call failed for hours with "HTTP 400, body 400 chars",
    while the body said "Penalty is not enabled for this model". Privacy: an
    error can quote part of the prompt, so only a short plain-ASCII reason
    before the first colon, quote or bracket is kept (at most 8 words); the
    rest of the body is never logged.
    """
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return ""
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        return ""
    error = data.get("error")
    if isinstance(error, dict):
        message = error.get("message")
    elif isinstance(error, str):
        message = error
    else:
        message = data.get("message")
    if not isinstance(message, str):
        return ""
    # Cut at the first colon, quote or bracket (where an excerpt starts), and
    # keep a short reason only: at most 8 words of plain ASCII.
    reason = re.sub(r"\s+", " ", re.split(r"[:'\"`(\[{<]", message, maxsplit=1)[0]).strip()
    if not reason or not reason.isascii() or len(reason.split()) > 8:
        return ""
    return ": " + reason[:120]


# The error codes of the primary endpoint (since 2026-11-15) that the log lines can name. The body of
# an error is untrusted and can hold prompt text, so any other code is logged as "other".
_KNOWN_ERROR_CODES = frozenset(
    {
        "model_capacity_exhausted",
        "server_busy",
        "upstream_timeout",
        "agy_unavailable",
        "rate_limit_exceeded",
        "image_input_not_supported",
        "image_not_read",
        "deadline_unreachable",
        "model_not_found",
        "credit_balance_exhausted",
        "Arrearage",
    }
)
# The answers of the primary that only a person can fix: a model name that the endpoint does not
# know (`model_not_found`, any status), and HTTP 401 or 403 to LLM_API_KEY (a refused key of a group is
# sent again with LLM_API_KEY first, `_key_refused`). The fallback still gets each request, with its
# WARN line. From 2026-11-24 the fallback hid such an answer for 33 hours: the error job reads only
# ERROR lines. So each status, code and model also writes one ERROR line, at most one in this many seconds.
_CONFIG_REFUSAL_CODES = frozenset({"model_not_found"})
_CONFIG_REFUSAL_STATUSES = frozenset({401, 403})
_CONFIG_REFUSAL_LOG_EVERY = 3600.0
# The account has no money: HTTP 402 (DeepSeek "Insufficient Balance", OpenRouter, Anthropic `billing_error`), or
# one of these codes: OpenAI with HTTP 429, and Alibaba Model Studio with HTTP 400. A spend limit has another code: a
# top-up does not end it. `insufficient_quota` is not here: Model Studio sends it for too many tokens in one minute.
_NO_MONEY_CODES = frozenset({"credit_balance_exhausted", "Arrearage"})
# HTTP 503 with one of these codes is a refusal: the primary is not tried first for
# _PRIMARY_REFUSAL_COOLDOWN seconds. HTTP 429 starts it with any code.
_REFUSAL_COOLDOWN_CODES = frozenset({"model_capacity_exhausted", "server_busy", "agy_unavailable"})
# The seconds after an explicit refusal (HTTP 429, or 503 with a code above) in which a request that can
# use the fallback goes there at once. 0 turns it off. LLM_FALLBACK_COOLDOWN (0) does not change it.
_PRIMARY_REFUSAL_COOLDOWN = 60.0
# A reply call to the primary asks for its first token in this many milliseconds (decision
# 2026-11-22). When the first-token times of its recent requests are longer, the endpoint refuses the
# request at once with HTTP 503 `deadline_unreachable`, and the next model gets the reply.
# The deadline is LLM_PRIMARY_WAIT in milliseconds (default: LLM_TIMEOUT): the time that the reply
# waits for the first text of the primary before the next model gets it (2026-11-29: more time
# for the primary). Before, it was a fixed 16000 ms, also when the setting was longer.


def _code_of(data: Any) -> str:
    """The known error code in a decoded error body or error event, else "other"."""
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        return "other"
    error = data.get("error")
    code = error.get("code") if isinstance(error, dict) else data.get("code")
    return code if isinstance(code, str) and code in _KNOWN_ERROR_CODES else "other"


def _error_code(body: str) -> str:
    """The known error code in the body of an error answer, else "other". The body can be absent,
    not JSON, a list, or hold a code that is not a string."""
    try:
        return _code_of(json.loads(body))
    except (TypeError, ValueError, RecursionError):
        return "other"


def _no_money(status: int, code: str) -> bool:
    """True when the answer of a provider tells that its account has no money."""
    return status == 402 or code in _NO_MONEY_CODES


def _http_error(status: int, full_body: str, model: str) -> LLMError:
    """The error for an HTTP status of a provider: `NoMoney`, or a plain `LLMError`."""
    text = f"HTTP {status}, body {len(full_body[:400])} chars{_provider_message(full_body)}"
    return NoMoney(text, model) if _no_money(status, _error_code(full_body)) else LLMError(text)


def tool_messages(calls: list[Any], results: list[str], content: str = "") -> list[dict[str, Any]]:
    """The assistant turn with its calls, then one `tool` message per result."""
    assistant = {
        "role": "assistant",
        "content": content or "",
        "tool_calls": [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": json.dumps(call.arguments, ensure_ascii=False)},
            }
            for call in calls
        ],
    }
    return [assistant] + [
        {"role": "tool", "tool_call_id": call.id, "content": result} for call, result in zip(calls, results, strict=True)
    ]


# Exception types triggering secondary provider failover (business errors, network, and timeouts).
_FALLBACK_EXCEPTIONS = (LLMError, httpx.HTTPError)

# The primary and the fallback (2026-11-13: the fallback is used only after the primary
# failed for that request):
#
# - Each request tries the primary first. With LLM_FALLBACK_COOLDOWN=0 (the
#   default) no request skips the primary. A value above 0 starts a cooldown:
#   after a fallback answer, or after 3 primary failures in a row, the requests
#   go to the next model first for that many seconds.
# - A cooldown needs a next model: the fallback, or the reply or world model as
#   the second model. With neither, each request asks the primary.
# - With a next model, LLM_PRIMARY_WAIT limits the wait for the first text of a stream
#   (content, reasoning or a tool call). For chat() it limits connection setup only.
#   After connection, a non-stream request can get no data until the whole answer is ready.
#   It keeps one full attempt (LLM_TIMEOUT, in the primary share).
# - A primary timeout gives the next model its turn. If all second models fail and no fallback can
#   answer, a temporary primary failure gets one last attempt with the time left and no bubble on screen.
#   A transport error in less than 1 s (a kept connection that the proxy closed) gets one immediate retry.
#   HTTP 500 and 502 keep their retries in the primary share.
# - With a next model, HTTP 429, 503 and 504 from the primary end its turn at once (`_primary_refusal`). HTTP 429, and
#   503 with the code model_capacity_exhausted, server_busy or agy_unavailable, also start a cooldown
#   of _PRIMARY_REFUSAL_COOLDOWN seconds: a request with a next model goes there first.
# - A reply call with a next model sends a deadline (`_reply_deadline_headers`: LLM_PRIMARY_WAIT in ms). HTTP 503 with the code
#   deadline_unreachable is raised at once, with no retry and no refusal cooldown (`_primary_refusal`).
# - The primary must not use the whole deadline. On 2026-11-12 (15:52 to
#   17:06) the primary timed out on each attempt, used all of the deadline,
#   and the fallback never ran. So a part of the remaining budget is kept for
#   the fallback: 40% of it, raised to one attempt timeout (LLM_TIMEOUT) if
#   that is larger, but never more than half of it, so that the primary
#   always keeps half. With LLM_TIMEOUT=30 and LLM_TOTAL_TIMEOUT=90 the
#   primary share is 54 s and the fallback has 36 s or more.
# - With no next model on this route, the primary keeps the whole deadline and its retries.
_FALLBACK_RESERVE_SHARE = 0.4
_FALLBACK_RESERVE_MAX_SHARE = 0.5
# With a cooldown above 0: after this many primary failures in a row, the
# primary goes into cooldown also when no fallback call succeeded.
_PRIMARY_FAILURES_FOR_COOLDOWN = 3
# With another model for a reply (the fallback or a reply model), the primary is
# "unreachable now" when a call failed with no answer (a timeout, a transport
# error, HTTP 502/503/504) less than this many seconds ago and no call succeeded
# since. Then a photo description (the fallback cannot do it) gets
# LLM_PRIMARY_WAIT for its whole call, not the whole deadline (11-13: a join
# waited 90 s).
_PRIMARY_FAILING_WINDOW = 300.0
# A transport error that comes in faster than this gets one immediate retry at
# the primary: a kept connection that the proxy closed fails at once.
_QUICK_TRANSPORT_ERROR = 1.0
# The LLMError texts that tell that the provider did not answer.
_NO_ANSWER_STARTS = ("Total timeout budget exceeded", "Attempt timeout", "HTTP 502", "HTTP 503", "HTTP 504")


def _failure_name(exc: BaseException) -> str:
    """The error for the line about a request that goes to the fallback: the
    type of the first cause (ReadTimeout, TimeoutError, ConnectError), or the
    readable LLMError (an HTTP status) when it has no cause."""
    root: BaseException = exc
    # A timeout of asyncio has the cancellation of the wait as its cause: stop at the timeout.
    while root.__cause__ is not None and not isinstance(root.__cause__, asyncio.CancelledError):
        root = root.__cause__
    if root is exc and isinstance(exc, LLMError):
        return error_text(exc)
    return type(root).__name__


def _no_answer(exc: BaseException) -> bool:
    """The failure shows that the provider could not be reached: a timeout, a
    transport error, or a gateway status (502, 503, 504). Not HTTP 400, "no
    choices" or invalid JSON: then the provider answered."""
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, (TimeoutError, httpx.TimeoutException, httpx.TransportError)):
            return True
        if isinstance(seen, LLMError) and str(seen).startswith((*_NO_ANSWER_STARTS, _NO_ANSWER)):
            return True
        seen = seen.__cause__
    return False


def _reply_usage(usage: dict[str, int]) -> dict[str, int]:
    """The usage of the reply model in the form of `normalize_usage`: all input tokens
    (the cache reads and writes too) as prompt tokens, the cache reads as cached tokens."""
    if not usage or (isinstance(usage, ReplyUsage) and not usage.reported):
        return {}
    return {
        "prompt_tokens": usage.get("input_tokens", 0) + usage.get("cache_read", 0) + usage.get("cache_write", 0),
        "completion_tokens": usage.get("output_tokens", 0),
        "cached_tokens": usage.get("cache_read", 0),
    }


# The primary model can get a key for each group of use (LLM_API_KEY_<GROUP>). A group with
# no key uses the mandatory LLM_API_KEY. This is the one table: each `kind` that a caller
# passes to a model call has a group here. `PROACTIVE_KIND` can be another name: the caller
# gives it to the client as an extra kind (`kind_groups`). A kind that is not in the table uses LLM_API_KEY.
USE_GROUPS: dict[str, str] = {
    # What she says to people.
    "chat": "reply",
    "followup": "reply",
    "proactive": "reply",
    "sticker": "reply",
    "remold": "reply",
    "voice": "reply",
    # The description of an image.
    "vision": "vision",
    # Work that no person waits for.
    "memory": "background",
    "profile": "background",
    "summary": "background",
    "planner": "background",
    "hobby": "background",
    "diary": "background",
    "phone": "background",
    # Her world.
    "world": "world",
}
KEY_GROUPS: tuple[str, ...] = tuple(dict.fromkeys(USE_GROUPS.values()))

# The temperature of her replies.
REPLY_TEMPERATURE = 1.15


def _is_header_value(value: str) -> bool:
    """True if `value` can be an HTTP header value: printable ASCII, no line break."""
    return value.isascii() and all(32 <= ord(ch) < 127 for ch in value)


class PrimaryUnavailable(LLMError):
    """An image description got no answer from the primary in the short wait.
    The caller must not keep the empty result: the photo can be described when
    the primary is back."""


class ImageNotRead(LLMError):
    """HTTP 502 `image_not_read`: the model answered without opening an image, and the endpoint
    discarded the answer. `describe_image` turns it into ImageNotSeen."""


class DeadlineUnreachable(LLMError):
    """HTTP 503 `deadline_unreachable`: the primary cannot give the first token of a reply call in
    LLM_PRIMARY_WAIT. The text does not start with "HTTP 503": the primary answered, so it does not
    count as unreachable for an image description (`_no_answer`)."""


class ImageNotSeen(PrimaryUnavailable):
    """The endpoint answers, but the image does not reach the model (the colour
    probe failed). The caller must not keep the result: the image can be seen
    when the route is repaired."""


# The colour probe (2026-11-15: the primary answered HTTP 200 for an image_url
# part, but the model got no image, so a description was made from the prompt only).
# Colours far apart in RGB. A random one of 6 makes a guess right 1 time in 6.
_PROBE_COLORS: dict[str, tuple[int, int, int]] = {
    "red": (220, 30, 30),
    "green": (30, 170, 50),
    "blue": (30, 60, 220),
    "yellow": (240, 220, 30),
    "black": (0, 0, 0),
    "white": (255, 255, 255),
}
_PROBE_PROMPT = (
    "Name the main colour of the attached image with one English word from this list: "
    "red, green, blue, yellow, black, white. If you see no image, answer: none."
)
_PROBE_COLOR_RE = re.compile(r"\b(" + "|".join(_PROBE_COLORS) + r")\b")
_PROBE_SIZE = 64  # pixels on each side
_PROBE_MAX_TOKENS = 16
# A pass holds for 30 minutes: one probe of about 5 s before the first description in each 30 minutes.
_PROBE_SEEN_SECONDS = 1800.0
# A blind result holds for 10 minutes, so that she sees again soon after the route is repaired.
_PROBE_BLIND_SECONDS = 600.0


def _probe_png_url(rgb: tuple[int, int, int]) -> str:
    """A data URL of a PNG with one colour (no file, no dependency)."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    row = b"\x00" + bytes(rgb) * _PROBE_SIZE
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", _PROBE_SIZE, _PROBE_SIZE, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(row * _PROBE_SIZE))
        + chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def _has_image(messages: list[dict]) -> bool:
    """True if a message has a content part of the type `image_url`."""
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in content):
            return True
    return False


# The cooldown lanes of the primary: `reply` for the kinds that a person waits for
# (`cost.REPLY_KINDS`), `background` for each other kind. Each lane has its own `PrimaryCooldown`, so
# the failures and refusals of background work do not send a reply to the fallback. In a lane, a use with
# its own key (`USE_GROUPS`) has its own `PrimaryCooldown` too: the endpoint can limit each key.
LANES: tuple[str, ...] = ("reply", "background")


def call_lane(kind: str) -> str:
    """The cooldown lane of a call kind. Her own messages (proactive, follow-up) are background: no person
    waits for them, and they send no deadline headers."""
    return "reply" if kind in REPLY_KINDS else "background"


class PrimaryCooldown:
    """The cooldown state of the primary model for one lane. Each change of the state goes
    through a method of this object: the primary failures in a row, the last failure with no answer, and the
    time until which a request with a next model goes there first (after 3 failures in a row with
    LLM_FALLBACK_COOLDOWN above 0, after an answer of the fallback or of the second model, or after a refusal
    of the primary). `other` names the next model for the log line (`LLMClient._other_model`); with "" no
    cooldown starts."""

    def __init__(self, *, model: str, fallback_cooldown: float, lane: str = "reply") -> None:
        self._lane = lane
        self._model = model
        self._fallback_cooldown = max(0.0, float(fallback_cooldown))
        self._until = 0.0
        # True while the cooldown was started by a refusal (the INFO line when it ends).
        self._refusal_on = False
        # Primary failures in a row, and when the run started (wall clock).
        self._failures = 0
        self._failing_since = 0.0
        # The last primary failure with no answer (monotonic; 0: none since the last success).
        self._last_no_answer = 0.0

    @property
    def failures(self) -> int:
        """The primary failures in a row."""
        return self._failures

    def remaining(self) -> float:
        """The seconds that are left of the cooldown; 0 with no cooldown."""
        return max(0.0, self._until - time.monotonic())

    def active(self, has_next: bool) -> bool:
        """True if a request with a next model goes there first now. One INFO line
        when the cooldown of a refusal has ended: the primary is tried first again."""
        now = time.monotonic()
        if self._refusal_on and now >= self._until:
            self._refusal_on = False
            log.info("Primary model %s is tried again after a refusal cooldown lane=%s", self._model, self._lane)
        return has_next and now < self._until

    def note_failure(self, exc: BaseException, *, other: str = "") -> None:
        """Count a primary failure; warn on the 3rd in a row and every 20th after.

        From the 3rd failure in a row, start the primary cooldown if the call
        has a next model (`other`) and the primary is not in cooldown now. A
        call with no next model only counts.
        """
        if self._failures == 0:
            self._failing_since = time.time()
        self._failures += 1
        if _no_answer(exc):
            self._last_no_answer = time.monotonic()
        if self._failures == 3 or self._failures % 20 == 0:
            log.warning(
                "Primary model %s failed %d times in a row since=%s last=%s lane=%s",
                self._model,
                self._failures,
                time.strftime("%m-%d %H:%M", time.localtime(self._failing_since)),
                error_text(exc),
                self._lane,
            )
        now = time.monotonic()
        if (
            other
            and self._fallback_cooldown > 0
            and self._failures >= _PRIMARY_FAILURES_FOR_COOLDOWN
            and now >= self._until
        ):
            self._until = now + self._fallback_cooldown
            log.warning(
                "Primary model %s in cooldown after %d failures; %s is used for %.0fs lane=%s",
                self._model,
                self._failures,
                other,
                self._fallback_cooldown,
                self._lane,
            )

    def note_ok(self) -> None:
        """A primary answer: the failures in a row start again at 0."""
        if self._failures >= 3:
            log.info("Primary model %s works again after %d failures lane=%s", self._model, self._failures, self._lane)
        self._failures = 0
        self._last_no_answer = 0.0

    def unreachable_now(self) -> bool:
        """A primary call failed with no answer less than _PRIMARY_FAILING_WINDOW
        seconds ago, and no primary call succeeded since."""
        return self._last_no_answer > 0.0 and time.monotonic() - self._last_no_answer < _PRIMARY_FAILING_WINDOW

    def end_after_next_failure(self, other: str, error: str, *, retry: bool) -> None:
        """No next model answered while the primary was in cooldown: end the cooldown,
        so that the cooldown cannot send each request to a model that does not
        work. A failure of the primary retry does not start a new cooldown."""
        self._until = 0.0
        self._refusal_on = False
        log.warning(
            "%s failed in cooldown error=%s; cooldown ended retry_primary=%s lane=%s",
            other,
            error,
            retry,
            self._lane,
        )

    def start_refusal(self, status: int, code: str, other: str) -> None:
        """The primary refused the request on purpose (HTTP 429, or 503 with a known code): for
        _PRIMARY_REFUSAL_COOLDOWN seconds the requests with a next model go there first."""
        if not other or _PRIMARY_REFUSAL_COOLDOWN <= 0:
            return
        now = time.monotonic()
        if now >= self._until:
            log.info(
                "Primary model %s in cooldown after a refusal status=%d code=%s; %s is used for %.0fs lane=%s",
                self._model,
                status,
                code,
                other,
                _PRIMARY_REFUSAL_COOLDOWN,
                self._lane,
            )
        self._until = max(self._until, now + _PRIMARY_REFUSAL_COOLDOWN)
        self._refusal_on = True

    def after_fallback_answer(self, other: str) -> None:
        """With LLM_FALLBACK_COOLDOWN above 0: an answer of a next model starts or
        extends the cooldown. With 0 nothing changes: the next request tries the
        primary first."""
        if self._fallback_cooldown <= 0:
            return
        now = time.monotonic()
        if now >= self._until:
            log.warning(
                "Primary model %s in cooldown after a fallback answer; %s is used for %.0fs lane=%s",
                self._model,
                other,
                self._fallback_cooldown,
                self._lane,
            )
        self._until = now + self._fallback_cooldown


@dataclass(frozen=True)
class CallRoute:
    """The route of one call, from `LLMClient._route`. The models in their order:

    1. `first`: the models before the primary (the `first` models of the `UsePlan`); a failure goes on to the next one.
    2. The primary in its cooldown (`PrimaryCooldown.active`): the second model, the fallback, then
       the primary one time when neither answered and time is left.
    3. Else: the primary, the second model, the fallback.

    `second`: the models that can answer after the primary (the reply model, the world model). `fallback`: the
    fallback can answer. With a next model (`has_next`) the primary has its part of the time
    (`_primary_deadline`), it fails fast, and a reply call sends the deadline headers. `lane`: the name of
    the `PrimaryCooldown` that the call reads and changes (`LLMClient._cooldown_name`)."""

    first: tuple[Any, ...] = ()
    second: tuple[Any, ...] = ()
    fallback: bool = False
    lane: str = "reply"
    # The use of the call (`USES`), and from its `UsePlan`: the primary answers (`primary`), and the
    # model names of the primary and of the fallback ("" for LLM_MODEL and LLM_FALLBACK_MODEL).
    use: str = "reply"
    primary: bool = True
    model: str = ""
    fallback_model: str = ""

    @property
    def has_next(self) -> bool:
        return self.fallback or bool(self.second)


def _nothing_shown() -> bool:
    return False


class LLMClient:
    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        effort: str = "low",
        reasoning_fields: bool = True,
        timeout: float = 60.0,
        total_timeout: float | None = None,
        max_tokens: int = 320,
        penalty: float = 0.0,
        thinking_cooldown: int = 0,
        fallback_base_url: str = "",
        fallback_model: str = "",
        fallback_api_key: str = "",
        fallback_cooldown: float = 0.0,
        primary_wait: float | None = None,
        image_timeout: float | None = None,
        api_keys: Mapping[str, str] | None = None,
        kind_groups: Mapping[str, str] | None = None,
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._model = model
        # The colour probe: state "seen" or "blind" until _vision_until; None is unknown.
        self._rng = rng or random.Random()
        self._vision_clock = clock
        self._vision_state: str | None = None
        self._vision_until = 0.0
        # Counts the changes of the vision plan (`set_plans`): a probe that started before a change does
        # not write its result, because the old models gave it.
        self._vision_gen = 0
        self._vision_lock: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None
        self._api_key = api_key
        # A key for each group of use; a group with no key is not in this dict.
        self._group_keys: dict[str, str] = {}
        for group, value in (api_keys or {}).items():
            if group not in KEY_GROUPS:
                log.warning("Model key group is unknown and ignored group=%s", str(group)[:40])
                continue
            key = str(value or "").strip()
            if not key:
                continue
            if not _is_header_value(key):
                log.warning("Model key is not valid in an HTTP header and is ignored group=%s", group)
                continue
            self._group_keys[group] = key
        # Kinds that the table does not know (a custom PROACTIVE_KIND); a kind of the table keeps its group.
        self._kind_groups: dict[str, str] = dict(USE_GROUPS)
        for kind_name, group in (kind_groups or {}).items():
            if group in KEY_GROUPS:
                self._kind_groups.setdefault(str(kind_name), group)
        log.info(
            "Model keys by use %s",
            " ".join(f"{g}={'own' if g in self._group_keys else 'default'}" for g in KEY_GROUPS),
        )
        self._effort = effort
        # The token limit of an answer when a call gives none. A live change of LLM_MAX_TOKENS sets it
        # (`settings_table`).
        self.max_tokens = max_tokens
        # Nudges the model off re-using the same words twice in one answer. Two
        # segments built on one gag is the failure this is aimed at; structured
        # extraction calls skip it because repetition there is meaningful.
        self._penalty = max(0.0, min(2.0, penalty))
        # A turn whose whole budget went into reasoning produced nothing but cost
        # real output tokens. When that happens the model is clearly not going to
        # reach an answer by thinking, so switching reasoning off for the next few
        # minutes is free accuracy-wise and saves the duplicate attempt.
        self._thinking_cooldown = max(0, min(3600, int(thinking_cooldown)))
        self._think_off_until = 0.0
        self._reasoning_empty_streak = 0
        self._last_reasoning_empty = 0.0
        self._recorder: Callable[[dict[str, Any]], None] | None = None
        self._plans: dict[str, UsePlan] = {}
        # The models that left the plans (`set_plans`); `close_retired` and `aclose` close them.
        # One tuple for each time that a model left, so a model that came back and left again is a new entry.
        self._retired: list[tuple[Any]] = []
        self._closing: set[asyncio.Task[None]] = set()
        # The seconds between a live change of the plans and the close of the models that left: the
        # longest time of one call (set after the timeouts below).
        self.retire_delay = 0.0
        # The models of the plans by their settings; `providers.apply` keeps it, so a change of the
        # settings builds only the models that are new.
        self.model_cache: dict[Any, Any] = {}
        # After a failure of a model in a call that is no reply, the next calls skip it until this time
        # (monotonic), by `id()` of the model object.
        self._skip_until: dict[int, float] = {}
        self._timeout = timeout
        self._total_timeout = (
            float(total_timeout)
            if total_timeout is not None and float(total_timeout) > 0
            else max(timeout, timeout * 1.5)
        )
        # A request with an image part has its own limit for each attempt (LLM_IMAGE_TIMEOUT), and
        # a total budget of at least one attempt at that limit. Without the setting: LLM_TIMEOUT.
        self._image_timeout = (
            float(image_timeout) if image_timeout is not None and float(image_timeout) > 0 else float(timeout)
        )
        self._image_total_timeout = max(self._total_timeout, self._image_timeout)
        self.retire_delay = self._image_total_timeout + 5.0

        # The primary is a model of a provider, as the models of the plans: it gives the connection and the body of a
        # request. This client sends the request, because its retries, keys and stream limits are not in `providers`.
        # Not with `providers.build_model`: it refuses an empty key or address, and this client accepts both.
        # LLM_REASONING_FIELDS=false: some endpoints (muse on OpenCode) refuse each request with a reasoning field (HTTP 400).
        self._primary = providers.OpenAIChatModel(
            base_url=base_url, api_key=api_key, model=model, timeout=timeout, provider=model_settings.PRIMARY,
            effort=effort if reasoning_fields else None,
        )

        # The fallback is a model of the same class. `_get_fallback` makes it for the first request that needs it.
        self._fallback_base_url = (fallback_base_url or "").strip().rstrip("/")
        self._fallback_model = (fallback_model or "").strip()
        self._fallback_api_key = (fallback_api_key or "").strip()
        self._fallback: providers.OpenAIChatModel | None = None
        # One cooldown for each lane: a failure of background work does not change the route of a reply.
        # A use with its own key adds one for its lane and group when it first needs it (`_cooldown`).
        self._fallback_cooldown = fallback_cooldown
        self._cooldowns: dict[str, PrimaryCooldown] = {}
        for lane in LANES:
            self._cooldown(lane)
        # The time that the primary has to start its answer when the fallback
        # can be used (LLM_PRIMARY_WAIT), never more than one attempt timeout.
        wait = timeout if primary_wait is None else float(primary_wait)
        self._primary_wait = max(0.01, min(float(timeout), wait))
        # The time (monotonic) of the last ERROR line for each (status, code, model) of `_note_config_refusal`.
        self._config_refusal_logged: dict[tuple[int, str, str], float] = {}

    @property
    def image_timeout(self) -> float:
        """The seconds that one attempt of a request with an image part may take."""
        return self._image_timeout

    def _cooldown_name(self, kind: str) -> str:
        """The name of the `PrimaryCooldown` of a call of `kind`: its lane (`call_lane`), and
        `<lane>/<group>` when the kind has its own key. The uses on LLM_API_KEY share their lane."""
        lane = call_lane(kind)
        group = self._own_key_group(self._primary, kind)
        return f"{lane}/{group}" if group else lane

    def _cooldown(self, name: str) -> PrimaryCooldown:
        """The `PrimaryCooldown` of `name` (`_cooldown_name`); a new one when no call used it yet."""
        cooldown = self._cooldowns.get(name)
        if cooldown is None:
            cooldown = self._cooldowns[name] = PrimaryCooldown(
                model=self._model, fallback_cooldown=self._fallback_cooldown, lane=name,
            )
        return cooldown

    def _other_model(self, use: str) -> str:
        """The model that can answer a call of `use` when the primary does not, for the log lines:
        the fallback, or the second model of a use with no fallback. "": none, so no cooldown starts."""
        plan = self._plan(use)
        if self._has_fallback and (plan.fallback or not plan.second):
            return f"fallback {self._fallback_model}"
        return f"second model {self._model_name(plan.second)}" if plan.second else ""

    def _own_key_group(self, target: providers.OpenAIChatModel, kind: str) -> str:
        """The group whose own key a request to `target` for `kind` uses; "" for the
        fallback and for a kind with no own key (then LLM_API_KEY is used)."""
        if target.provider != model_settings.PRIMARY:
            return ""
        group = self._kind_groups.get(kind, "")
        return group if group in self._group_keys else ""

    def _auth_headers(self, target: providers.OpenAIChatModel, group: str, *, interactive: bool = False) -> dict[str, str] | None:
        """The Authorization header of one primary request: the key of `group` (`_own_key_group`),
        or LLM_API_KEY for "". With `interactive` (`_deadline_call`), also the deadline and
        priority headers of a reply. None for the fallback, which keeps its own key."""
        if target.provider != model_settings.PRIMARY:
            return None
        headers = {"Authorization": f"Bearer {self._group_keys[group] if group else self._api_key}"}
        if interactive:
            headers.update(self._reply_deadline_headers())
        return headers

    def _reply_deadline_headers(self) -> dict[str, str]:
        """The deadline and priority headers of a reply call: the deadline is LLM_PRIMARY_WAIT in ms."""
        return {"X-Request-Deadline-Ms": str(int(self._primary_wait * 1000)), "X-Priority": "interactive"}

    @staticmethod
    def _deadline_call(kind: str, has_next: bool) -> bool:
        """True when a primary call sends the deadline headers: a reply (the kind `chat` inside
        `direct_reply()`; a join only with REPLY_MODEL_FOR=all) with a next model (the fallback or
        the second model). A message that she starts herself, a background call, and a call with no
        next model send none: a refusal of such a call loses the answer and gains no time."""
        return has_next and kind == "chat" and reply_kind(kind)

    @staticmethod
    def _key_refused(status: int, group: str) -> bool:
        """True (and one WARN line) when the endpoint refused the key of a group
        (HTTP 401 or 403): the request is sent again one time with LLM_API_KEY."""
        if not group or status not in (401, 403):
            return False
        log.warning("Model key refused group=%s status=%d; used LLM_API_KEY", group, status)
        return True

    def _note_config_refusal(self, status: int, code: str, model: str) -> None:
        """One ERROR line when the primary refused for a cause that only a person can fix
        (`_CONFIG_REFUSAL_CODES`, `_CONFIG_REFUSAL_STATUSES`, `_no_money`), at most one in
        _CONFIG_REFUSAL_LOG_EVERY seconds for each status, code and model. The model name is a setting."""
        no_money = _no_money(status, code)
        if not no_money and code not in _CONFIG_REFUSAL_CODES and status not in _CONFIG_REFUSAL_STATUSES:
            return
        now = time.monotonic()
        last = self._config_refusal_logged.get((status, code, model))
        if last is not None and now - last < _CONFIG_REFUSAL_LOG_EVERY:
            return
        self._config_refusal_logged[(status, code, model)] = now
        log.error(
            "%s status=%d code=%s model=%s every=%ds",
            "Primary model account has no money, top it up" if no_money else "Primary model refused for a configuration cause",
            status,
            code,
            model,
            int(_CONFIG_REFUSAL_LOG_EVERY),
        )

    def _primary_refusal(
        self, status: int, full_body: str, target: providers.OpenAIChatModel, *, fail_fast: bool, started: float, kind: str,
        retry_after: str | None,
    ) -> LLMError | None:
        """The error to raise at once for an answer of the primary, or None when the usual
        retry rules apply (always for the fallback). By HTTP status, with the code of the body as detail:
        - 400 `image_input_not_supported`: the same request cannot work. Raise.
        - 502 `image_not_read`: the answer is discarded. Raise ImageNotRead.
        - 503 `deadline_unreachable`: only a call with a next model sends a deadline. A retry sees the
          same first-token times. Raise DeadlineUnreachable, also with no fallback (the second model
          can answer). No refusal cooldown: the background calls send no deadline and can still use
          the primary.
        - 429, 503, 504 with `fail_fast` (another model can answer): a retry gives the same answer.
          Raise, so that the next model gets the request. 429, and 503 with a known code, also
          start the refusal cooldown of `kind` (`_cooldown_name`; also with no fail_fast: an image description).
          429 for an account with no money: raise, also with no fallback.
        A cause that only a person can fix also writes one ERROR line (`_note_config_refusal`).
        The code is logged only as a known word, and no part of the body."""
        if target.provider != model_settings.PRIMARY:
            return None
        code = _error_code(full_body)
        self._note_config_refusal(status, code, target.model)
        err = _http_error(status, full_body, target.model)
        if status == 400 and code == "image_input_not_supported":
            action = "raise"
        elif status == 502 and code == "image_not_read":
            action, err = "raise", ImageNotRead(f"Image not read by the model (HTTP {status})")
        elif status == 503 and code == "deadline_unreachable":
            deadline_ms = int(self._primary_wait * 1000)
            action, err = "next_model", DeadlineUnreachable(f"Deadline {deadline_ms} ms unreachable (HTTP {status})")
        elif status in (429, 503, 504):
            if status == 429 or (status == 503 and code in _REFUSAL_COOLDOWN_CODES):
                other = self._other_model(self._use(kind)[0])
                self._cooldown(self._cooldown_name(kind)).start_refusal(status, code, other)
            if not fail_fast and not isinstance(err, NoMoney):
                return None
            if status == 429 and retry_after:
                # The other models can answer during this wait. Keep the full time so a long
                # Retry-After can rule out the last attempt instead of starting it too soon.
                err.retry_at = time.monotonic() + _retry_after(retry_after, limit=math.inf)
            fallback = self._has_fallback and self._plan(self._use(kind)[0]).fallback
            action = ("fallback" if fallback else "next_model") if fail_fast else "raise"
        else:
            return None
        log.warning(
            "Primary refused status=%d code=%s action=%s took=%dms",
            status,
            code,
            action,
            int((time.monotonic() - started) * 1000),
        )
        return err

    def _primary_deadline(self, dl: float, use_fallback: bool) -> float:
        """The deadline for the primary attempts: `dl` less the fallback reserve."""
        if not use_fallback:
            return dl
        budget = dl - time.monotonic()
        if budget <= 0:
            return dl
        reserve = max(
            budget * _FALLBACK_RESERVE_SHARE,
            min(self._timeout, budget * _FALLBACK_RESERVE_MAX_SHARE),
        )
        return dl - reserve

    def _note_fallback_used(self, exc: BaseException, took: float, fallback_model: str = "") -> None:
        """One WARN line for each request that goes to the fallback after a primary failure."""
        log.warning(
            "Primary failed error=%s after=%.1fs; fallback %s gets this request",
            _failure_name(exc),
            took,
            fallback_model or self._fallback_model,
        )

    def set_keys(self, *, primary: str, fallback: str) -> None:
        """A live change of LLM_API_KEY and LLM_FALLBACK_API_KEY (a key that the owner set or removed in the
        control app). The next request uses the new key: the clients keep their connections and get the
        new Authorization header. A fallback with no key is not used. The keys of the groups
        (LLM_API_KEY_<GROUP>) do not change. No key goes into a log line."""
        primary = (primary or "").strip()
        if primary and primary != self._api_key:
            self._api_key = primary
            self._primary.client.headers["Authorization"] = f"Bearer {primary}"
        fallback = (fallback or "").strip()
        if fallback != self._fallback_api_key:
            self._fallback_api_key = fallback
            if self._fallback is not None:
                self._fallback.client.headers["Authorization"] = f"Bearer {fallback}"
        log.info("Model keys changed primary=%s fallback=%s", "set" if self._api_key else "none",
                 "set" if self._has_fallback else "none")

    @property
    def _has_fallback(self) -> bool:
        """True when the three settings of the fallback have a value."""
        return bool(self._fallback_base_url and self._fallback_model and self._fallback_api_key)

    def _get_fallback(self) -> providers.OpenAIChatModel:
        """The fallback; the first call makes it."""
        if self._fallback is None:
            self._fallback = providers.OpenAIChatModel(
                base_url=self._fallback_base_url, api_key=self._fallback_api_key, model=self._fallback_model,
                timeout=self._timeout, provider=model_settings.FALLBACK, effort=self._effort,
            )
        return self._fallback

    def provider_status(self) -> dict[str, Any]:
        """Retrieve current provider health status and circuit breaker cooldown metrics."""
        now = time.monotonic()
        # The reply lane: the route of a reply now. The background lane: its longest cooldown, of LLM_API_KEY
        # or of a use with its own key.
        # With no next model a reply asks the primary, so it is in no cooldown.
        reply_cooldown = self._cooldown(self._cooldown_name("chat"))
        other = self._other_model("reply")
        cooldown_left = reply_cooldown.remaining() if other else 0.0
        # The plan of the replies can name another model of the same provider.
        plan = self._plan("reply")
        primary, fallback = plan.model or self._model, plan.fallback_model or self._fallback_model
        next_model = fallback if other.startswith("fallback ") else self._model_name(plan.second)
        background_left = max(
            cd.remaining() for name, cd in self._cooldowns.items() if name.partition("/")[0] == "background"
        )
        primary_in_cooldown = cooldown_left > 0
        return {
            "model": self._model,
            "fallback_configured": self._has_fallback,
            "fallback_model": self._fallback_model if self._has_fallback else "",
            "active_model": next_model if primary_in_cooldown else primary,
            # The names that `ping_provider` tests.
            "probe_model": primary,
            "probe_fallback_model": fallback if self._has_fallback else "",
            # The model that writes the direct replies first; "" when the primary does (no reply
            # model, or REPLY_MODEL_ORDER=second). `second_model`: the reply model in the order second.
            "reply_model": self._model_name(self._plan("reply").first),
            "second_model": self._model_name(self._plan("reply").second),
            "primary_in_cooldown": primary_in_cooldown,
            "cooldown_remaining_seconds": cooldown_left,
            "background_in_cooldown": background_left > 0,
            "background_cooldown_remaining_seconds": background_left,
            "thinking_cooldown_remaining": max(0.0, self._think_off_until - now) if now < self._think_off_until else 0.0,
        }

    @staticmethod
    def _model_name(models: tuple[Any, ...]) -> str:
        """The model name of the first of `models`; "" for none."""
        return str(getattr(models[0], "model", "") or "") if models else ""

    def _plan(self, use: str) -> UsePlan:
        """The plan of `use`; with none, the primary and the fallback answer its calls."""
        return self._plans.get(use, _NO_PLAN)

    async def ping_provider(self, *, use_fallback: bool = False) -> tuple[bool, float, str]:
        """Test the key and the model that replies use on the primary, once. A retry with the default key can hide a refusal.

        The error goes to a chat, so it has the status and the name of the setting to repair, and no text of the provider."""
        plan = self._plan("reply")
        target = self._get_fallback().named(plan.fallback_model) if use_fallback else self._primary.named(plan.model)
        payload = target.payload(
            [{"role": "user", "content": "ping"}], None, 5, False, False, reasoning=self._reasoning(target, thinking=False),
        )
        group = self._own_key_group(target, "chat")
        ok, took, error = await self._ping(target, payload, headers=self._auth_headers(target, group))
        if not ok:
            setting = "LLM_FALLBACK_API_KEY" if use_fallback else f"LLM_API_KEY_{group.upper()}" if group else "LLM_API_KEY"
            log.warning("Model probe failed group=reply target=%s key=%s error=%s",
                        "fallback" if use_fallback else "primary", setting, error)
            if error in ("HTTP 401", "HTTP 403") or error.startswith(("HTTP 401:", "HTTP 403:")):
                error = f"{error}, {setting}"
        return ok, took, error

    async def ping_reply(
        self, *, stream: bool = True, thinking: bool = True, tools: list[dict[str, Any]] | None = None,
    ) -> str:
        """Ask the primary one short question with the fields of a reply of hers, and no other field. Gives "" for an
        answer, else the error. For the setup: a provider can answer `ping_provider` and refuse one of these fields.

        `stream` as a reply with no tools, `stream=False` with `tools` as a tool round, and `stream=False` with
        `thinking=False` as a background call. A model can refuse the 5 tokens of `ping_provider` as too few."""
        messages = [
            {"role": "system", "content": "You are a member of a chat."},
            {"role": "user", "content": "Say hi, with one word."},
        ]
        payload = self._payload(
            self._primary, messages, stream=stream, max_tokens=None, temperature=REPLY_TEMPERATURE,
            thinking=thinking, tools=tools,
        )
        ok, _ms, error = await self._ping(self._primary, payload, explain=True)
        return "" if ok else error or "no answer"

    def _without_keys(self, text: str) -> str:
        """`text` of a provider or of an exception with each key of this client replaced."""
        for key in (self._api_key, self._fallback_api_key, *self._group_keys.values()):
            if key:
                text = text.replace(key, "***")
        return text

    async def _ping(
        self, target: providers.OpenAIChatModel, payload: dict[str, Any], *, headers: dict[str, str] | None = None,
        explain: bool = False,
    ) -> tuple[bool, float, str]:
        """Send one request one time. Gives (success, duration_ms, error).

        With `explain` the error has the words of the provider, without the keys: for the terminal of the setup only, where
        a person must see if the key, the address or the model is wrong."""
        started = time.monotonic()
        try:
            resp = await target.client.post("/chat/completions", json=payload, headers=headers)
            duration_ms = (time.monotonic() - started) * 1000.0
            if resp.status_code != 200:
                if explain:
                    return False, duration_ms, f"HTTP {resp.status_code}: {self._without_keys(resp.text)[:100]}"
                # The body can repeat the credential. Only known error codes are safe to show.
                code = _error_code(resp.text)
                detail = "" if code == "other" else f": {code}"
                return False, duration_ms, f"HTTP {resp.status_code}{detail}"
            # A wrong address can answer 200 with a web page.
            with contextlib.suppress(ValueError):
                answers = map(sse_payload, resp.text.splitlines()) if payload["stream"] else [resp.json()]
                if any(isinstance(answer, dict) and answer.get("choices") for answer in answers):
                    return True, duration_ms, ""
            return False, duration_ms, "HTTP 200, but not the answer of a model: examine the address"
        except Exception as exc:
            duration_ms = (time.monotonic() - started) * 1000.0
            return False, duration_ms, (self._without_keys(str(exc))[:150] if explain else "") or type(exc).__name__

    async def aclose(self) -> None:
        """Close the HTTP connection pools, and the client of the reply model."""
        await self._primary.aclose()
        if self._fallback is not None:
            await self._fallback.aclose()
        await self.close_retired()
        closed: set[int] = set()
        for plan in self._plans.values():
            for model in plan.models:
                close = getattr(model, "aclose", None)
                if id(model) not in closed and callable(close):
                    closed.add(id(model))
                    await close()

    def _payload(
        self,
        target: providers.OpenAIChatModel,
        messages: list[dict],
        *,
        stream: bool,
        max_tokens: int | None,
        temperature: float,
        thinking: bool,
        json_mode: bool = False,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """The body of a chat request to the primary or the fallback. A stream has a penalty only with `thinking`."""
        return target.payload(
            messages, tools, max_tokens or self.max_tokens, json_mode, stream, temperature=temperature,
            penalty=self._penalty if thinking or not stream else 0.0, reasoning=self._reasoning(target, thinking=thinking),
        )

    # ------------------------------------------------------------------ reasoning

    @staticmethod
    def _reasoning(target: providers.OpenAIChatModel, *, thinking: bool) -> dict[str, Any]:
        """The fields `effort` and `thinking` (a switch) of a request.

        With LLM_REASONING_FIELDS=false a request to the primary has neither field. A request to the
        fallback keeps them: the fallback is a different endpoint.
        """
        if target.effort is None:
            return {}
        fields: dict[str, Any] = {"effort": target.effort} if target.effort else {}
        return fields if thinking else {**fields, "thinking": {"type": "disabled"}}

    def _thinking_enabled(self, thinking: bool) -> bool:
        """Whether reasoning may be paid for on this request.

        A caller asking for thinking still gets it switched off while a cooldown
        from an earlier reasoning-only turn is running.
        """
        if not thinking:
            return False
        return time.monotonic() >= self._think_off_until

    def _cool_down_thinking(self) -> None:
        """Stop paying for reasoning for a while after it wasted a whole turn."""
        if self._thinking_cooldown <= 0:
            return
        self._think_off_until = time.monotonic() + self._thinking_cooldown
        log.info("Thinking turned off seconds=%.0f reason=reasoning_only_answers", self._thinking_cooldown)

    def _note_reasoning_empty(self) -> None:
        """Record empty responses with reasoning-only output, entering thinking cooldown mode."""
        now = time.monotonic()
        if now - self._last_reasoning_empty < 300.0:
            self._reasoning_empty_streak += 1
        else:
            self._reasoning_empty_streak = 1
        self._last_reasoning_empty = now
        if self._reasoning_empty_streak >= 2:
            self._cool_down_thinking()

    # ------------------------------------------------------------------ accounting

    def set_recorder(self, recorder: Callable[[dict[str, Any]], None] | None) -> None:
        """Install a sink for per-call accounting.

        Every call goes through here so the bot can tell what it actually spends
        and which feature is failing. Telemetry must never break a reply, so the
        sink is wrapped and a failure is only logged.
        """
        self._recorder = recorder

    def set_plans(self, plans: Mapping[str, UsePlan]) -> None:
        """Install the plan of each use (`USES`); a use with no plan keeps the primary and the fallback.
        The change is in effect for the next call. An unknown use raises ValueError. A model that is in no
        plan after the change is closed by `close_retired` or `aclose`: a call that runs now can still use it.
        A change of the plan of `vision` clears the result of the colour probe."""
        unknown = sorted(use for use in plans if use not in USES)
        if unknown:
            raise ValueError(f"unknown use of a model plan: {unknown}")
        kept = {id(model) for plan in plans.values() for model in plan.models}
        self._retired = [entry for entry in self._retired if id(entry[0]) not in kept]
        for plan in self._plans.values():
            for model in plan.models:
                if id(model) not in kept and all(model is not old for (old,) in self._retired):
                    self._retired.append((model,))
        if plans.get("vision", _NO_PLAN) != self._plans.get("vision", _NO_PLAN):
            # The probe result is of the models before the change: unknown again, and the next image probes.
            # A probe that runs now sees the new count and does not write its result.
            self._vision_gen += 1
            if self._vision_state is not None:
                log.info("Image probe result cleared reason=vision_plan_changed was=%s", self._vision_state)
                self._vision_state, self._vision_until = None, 0.0
        self._plans = dict(plans)
        self._skip_until = {}

    def build_model_plans(self, settings: Settings) -> Any:
        """The plans of the model settings of `settings`, built and not installed (`providers.build`). This
        client does not change: `install_model_plans` installs them."""
        return providers.build(self, settings)

    def install_model_plans(self, settings: Settings, built: Any) -> None:
        """Install the plans of `build_model_plans`; the models that left the plans close after `retire_delay`."""
        providers.install(self, settings, built)
        self._close_retired_later()

    def apply_model_settings(self, settings: Settings) -> None:
        """Build and install the plans of the model settings of `settings`. A live change of a model
        setting calls it (`settings_table`)."""
        self.install_model_plans(settings, self.build_model_plans(settings))

    def _close_retired_later(self) -> None:
        """Start the task that closes the models that left the plans, when a loop runs."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop runs (a start, a tool): `aclose` closes the models that left
        task = loop.create_task(self._close_retired_task(list(self._retired)))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    async def _close_retired_task(self, entries: list[tuple[Any]]) -> None:
        """The task of `apply_model_settings` that closes the models of `entries`, which left the plans at that change or before."""
        try:
            # A call that started before the change can still use such a model: wait for its deadline.
            await asyncio.sleep(self.retire_delay)
            await self.close_retired(entries)
        except Exception as exc:  # the one catch of this task: a close that fails must be told
            log.error("Model connections not closed error=%s", type(exc).__name__)

    @property
    def plans(self) -> dict[str, UsePlan]:
        """The plan of each use that has one (a copy)."""
        return dict(self._plans)

    async def close_retired(self, entries: list[tuple[Any]] | None = None) -> None:
        """Close the connections of the models that left the plans: of `entries` only, or of all (None). A model that
        left at a later change stays open: a call that runs now can use it."""
        retired = [entry for entry in self._retired if entries is None or any(entry is one for one in entries)]
        self._retired = [entry for entry in self._retired if all(entry is not one for one in retired)]
        used = {id(model) for plan in self._plans.values() for model in plan.models}
        for (model,) in retired:
            close = getattr(model, "aclose", None)
            if id(model) not in used and callable(close):
                await close()

    def _model_ready(self, model: Any) -> bool:
        """False while `model` is skipped after a failure (`_WORLD_MODEL_COOLDOWN`)."""
        return time.monotonic() >= self._skip_until.get(id(model), 0.0)

    def world_model_active(self) -> bool:
        """True when a model of the plan can answer a call of the kind "world" now (a model is skipped for
        `_WORLD_MODEL_COOLDOWN` seconds after any failure, so a visit does not wait for it each round)."""
        return any(self._model_ready(model) for model in self._plan("world").models)

    @property
    def reply_model(self) -> Any:
        """The reply model when it answers the direct replies (the use `reply`), else None."""
        models = self._plan("reply").models
        return models[0] if models else None

    def reply_model_active(self) -> bool:
        """True when a call in this task now goes to the reply model first."""
        return bool(self._plan("reply").first) and in_direct_reply()

    def _reads_images(self, model: Any) -> bool:
        """True when `model` reads images: its API has them for each model (`reads_images` of its class), or the
        owner also uses it for the description of images (MODEL_USE_VISION)."""
        if getattr(model, "reads_images", False) is True:
            return True
        name = (getattr(model, "provider", None), getattr(model, "model", None))
        return any(name == (getattr(m, "provider", None), getattr(m, "model", None)) for m in self._plan("vision").models)

    def reply_model_reads_images(self) -> bool:
        """True when a model that writes replies before the primary can look at a picture (`reply_pictures`). A model
        after the primary answers only when the primary fails: the pictures are not read for it alone."""
        return any(self._reads_images(model) for model in self._plan("reply").first)

    def _use(self, kind: str) -> tuple[str, bool]:
        """The use of a call of `kind` (`USES`), and True when the models of its plan can answer it. A call
        of a kind of `direct_reply()` is a reply. Else the group of the kind (`USE_GROUPS`) gives the use; a
        call of the reply group outside `direct_reply()` keeps the primary and the fallback."""
        if kind in ("world", "vision"):
            return kind, True
        if reply_kind(kind):
            return "reply", True
        use = self._kind_groups.get(kind, "background")
        return (use, use != "reply") if use in USES else ("background", True)

    def _route(
        self, kind: str, *, tools: list[dict[str, Any]] | None = None, json_mode: bool = False,
        allow_fallback: bool = True, stream: bool = False,
    ) -> CallRoute:
        """The route of one call (`CallRoute`), the one place that decides it.

        - `reply` first: a call of a kind of `direct_reply()` with no tools and no JSON mode, when the reply
          model writes first (REPLY_MODEL_ORDER=first).
        - A use of `set_plans`: the `first` and `second` models of its plan, with the same rules; a use
          that is no reply skips a model in its skip window.
        - `world` first (not for a stream): a call of the kind `world` when the world model writes first
          (WORLD_MODEL_ORDER=first) and is not in its skip window.
        - `second`: the models after the primary (REPLY_MODEL_ORDER=second or WORLD_MODEL_ORDER=second).
        - `fallback`: a fallback is configured, and the caller allows it.
        - `lane`: the cooldown of the call (`_cooldown_name`): `reply` or `background`, with the group of its
          own key when it has one."""
        use, in_scope = self._use(kind)
        plan = self._plan(use)
        first: tuple[Any, ...] = ()
        second: tuple[Any, ...] = ()
        if use == "reply":
            # A reply: the tool rounds and a JSON request keep the primary; a model after the primary gets the tools.
            if in_scope and not tools and not json_mode:
                first = plan.first
            if in_scope and not json_mode:
                second = plan.second
        elif in_scope and not plan.primary:
            # A use with no primary has only these models: each call asks them, also a stream and also
            # in the 60 seconds after a failure (no other model can answer).
            first = plan.first
        elif in_scope:
            # A stream has no model before the primary.
            if not stream:
                first = tuple(model for model in plan.first if self._model_ready(model))
            second = tuple(model for model in plan.second if self._model_ready(model))
        return CallRoute(
            first=first,
            second=second,
            fallback=self._has_fallback and allow_fallback and plan.fallback,
            lane=self._cooldown_name(kind),
            use=use,
            # A call that no model of the plan can answer (a reply with tools or in JSON mode, a call of the
            # reply group outside `direct_reply()`, a call after a failure of a model in the same reply) keeps
            # the primary, also when the plan has none: else the call fails with no model asked.
            primary=plan.primary or not first,
            model=plan.model,
            fallback_model=plan.fallback_model,
        )

    async def _follow_route(
        self,
        route: CallRoute,
        *,
        kind: str,
        deadline: float,
        call: Callable[..., Awaitable[Any]],
        ask_second: Callable[[str, bool], Awaitable[str | None]],
        shown: Callable[[], bool] = _nothing_shown,
        first_reason: str = "",
    ) -> tuple[Any, tuple[str, bool] | None]:
        """Send one request on the route after its `first` models: the primary, the second model and the
        fallback, in the order of `CallRoute`. `call(target, deadline=, reason=, ...)` sends one
        request to the primary or the fallback. `ask_second(reason, recover)` tells the second model
        whether the primary can try again after a temporary failure. `shown()` tells
        if a bubble of the answer is on the screen (a stream): then no other model answers.

        Returns (result, by): `by` is (model, fallback) for a result of `call`, and None for the text of the
        second model (it wrote its own route). `first_reason` is the retry reason of the first request."""
        dl = deadline
        cooldown = self._cooldown(route.lane)
        primary = self._primary.named(route.model)
        other = self._other_model(route.use) if route.has_next else ""
        # An image goes to the primary also in a cooldown: the result of the colour probe holds for each next image, and
        # most of them go to the primary.
        if cooldown.active(route.has_next and route.use != "vision"):
            # REPLY_MODEL_ORDER=second: the reply model comes before the fallback.
            second = await ask_second("primary_in_cooldown", False)
            if second is not None:
                return second, None
            if route.fallback:
                fallback = self._get_fallback().named(route.fallback_model)
                try:
                    out = await call(fallback, deadline=dl, reason=first_reason or "primary_in_cooldown", last_model=False)
                    return out, (fallback.model, True)
                except _FALLBACK_EXCEPTIONS as fb_exc:
                    # The fallback does not work: end the cooldown, and try the primary one time in this
                    # request if time is left. Text that the chat already shows is not sent again.
                    retry = not shown() and time.monotonic() < dl
                    cooldown.end_after_next_failure(f"Fallback model {fallback.model}", error_text(fb_exc), retry=retry)
                    if not retry:
                        raise
                    reason = "fallback_failed_in_cooldown"
            else:
                # The second model was the only next model: the primary is the last one, also for a
                # bubble that the second model cut, which its answer writes over. With no time left
                # the call raises.
                cooldown.end_after_next_failure(f"Second model {self._model_name(route.second)}", "no answer", retry=True)
                reason = "second_failed_in_cooldown"
            try:
                out = await call(primary, deadline=dl, reason=reason)
            except _FALLBACK_EXCEPTIONS as exc:
                cooldown.note_failure(exc)
                raise
            cooldown.note_ok()
            return out, (primary.model, False)

        primary_started = time.monotonic()
        try:
            # A second model alone can take over after a timeout or a refusal.
            out = await call(
                primary,
                deadline=self._primary_deadline(dl, route.has_next),
                reason=first_reason,
                retry_no_answer=not route.has_next,
                interactive=self._deadline_call(kind, route.has_next),
                first_wait=self._primary_wait if route.has_next else None,
                last_model=not route.has_next,
            )
            cooldown.note_ok()
            return out, (primary.model, False)
        except _FALLBACK_EXCEPTIONS as exc:
            cooldown.note_failure(exc, other=other)
            if shown():
                raise
            # Give the second models priority over a retry. If none answers, use only the time
            # they left. A refusal for an empty account cannot change during this call.
            retry_at = exc.retry_at if isinstance(exc, LLMError) else 0.0
            recover = (
                bool(route.second) and not route.fallback and not isinstance(exc, NoMoney)
                and retry_at <= dl - _REPLY_MODEL_MIN_SECONDS
                and (_no_answer(exc) or str(exc).startswith("HTTP 429,") or str(exc) == _STREAM_ERROR_EVENT)
            )
            second = await ask_second("primary_failover", recover)
            if second is not None:
                cooldown.after_fallback_answer(other)
                return second, None
            if shown() or time.monotonic() >= dl:
                raise
            if not route.fallback:
                if not recover:
                    raise
                wait = retry_at - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                if dl - time.monotonic() < _REPLY_MODEL_MIN_SECONDS:
                    raise
                if cooldown.active(True):
                    cooldown.end_after_next_failure(other, "no answer", retry=True)
                out = await call(primary, deadline=dl, reason="second_failed_retry_primary", retries=0, last_model=True)
                cooldown.note_ok()
                return out, (primary.model, False)
            self._note_fallback_used(exc, time.monotonic() - primary_started, route.fallback_model)
            fallback = self._get_fallback().named(route.fallback_model)
            out = await call(fallback, deadline=dl, reason="primary_failover")
            cooldown.after_fallback_answer(other)
            return out, (fallback.model, True)

    async def _second_answer(
        self,
        route: CallRoute,
        messages: list[dict],
        *,
        kind: str,
        deadline: float,
        request_id: str,
        on_text: OnText | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_calls_out: list[ToolCall] | None = None,
        reason: str,
        recover: bool,
    ) -> str | None:
        """The answer of the first model of `route.second` that gives one (REPLY_MODEL_ORDER=second,
        WORLD_MODEL_ORDER=second, or the models after the primary in a `UsePlan`), for a request that
        the primary did not answer. None: the request goes on to the fallback (the route has no such
        model, or each one failed). `reason` is why the primary did not answer (`primary_failover`,
        `primary_in_cooldown`), for the `llm_calls` row. Each location where the fallback starts calls
        this first."""
        # Reserve time for a primary in cooldown, but not for a primary that already failed.
        in_cooldown = reason == "primary_in_cooldown"
        after = "fallback" if route.fallback else ("primary" if in_cooldown or recover else "none")
        for i, model in enumerate(route.second):
            final = i == len(route.second) - 1
            answer = await self._ask_model(
                model, messages, use=route.use, kind=kind, deadline=deadline, request_id=request_id, on_text=on_text,
                tools=tools, tool_calls_out=tool_calls_out, second=reason,
                last=final and not route.fallback and not in_cooldown, then=after if final else "next_model",
            )
            if answer is not None:
                return answer
        return None

    async def _first_answer(
        self,
        route: CallRoute,
        messages: list[dict],
        *,
        kind: str,
        deadline: float,
        request_id: str,
        on_text: OnText | None,
        **more: Any,
    ) -> str | None:
        """The answer of the first model of `route.first` that gives one, or None: the primary gets the
        request. A route with no primary (`UsePlan.primary` False) has only these models: when none
        answers, the call fails with LLMError."""
        for i, model in enumerate(route.first):
            final = i == len(route.first) - 1
            answer = await self._ask_model(
                model, messages, use=route.use, kind=kind, deadline=deadline, request_id=request_id, on_text=on_text,
                last=not route.primary and final, then=("primary" if route.primary else "none") if final else "next_model",
                **more,
            )
            if answer is not None:
                return answer
        if not route.primary:
            log.warning("No model of the use answered use=%s kind=%s models=%d", route.use, kind, len(route.first))
            raise LLMError(f"{_NO_ANSWER}: no model of the use {route.use} answered")
        return None

    async def _ask_model(
        self,
        reply: Any,
        messages: list[dict],
        *,
        use: str,
        kind: str,
        deadline: float,
        request_id: str,
        on_text: OnText | None,
        tools: list[dict[str, Any]] | None = None,
        tool_calls_out: list[ToolCall] | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
        second: str = "",
        last: bool,
        then: str,
    ) -> str | None:
        """The answer of the model `reply` (a model of a `UsePlan`: the reply model, the world model), or
        None: then the caller sends the request on its usual path (the next model, the primary, then the
        fallback). After a failure, the rest of this direct reply skips the models of the plan; a model
        of another use is skipped for `_WORLD_MODEL_COOLDOWN` seconds. `second` (REPLY_MODEL_ORDER=second)
        is the reason why the primary did not answer before this call. If another model can still answer,
        a second model gets at most half the time left. Its answer has fallback=True because the primary
        did not write it. `model=` identifies the writer. The last model gets all the time left.

        The time of the call: the attempt limit (`LLM_IMAGE_TIMEOUT` for a request with an image),
        and not more than the part of `deadline` that a primary has before the fallback. Less than
        `_REPLY_MODEL_MIN_SECONDS`: the model is skipped. A failure after text went to the
        chat keeps that text when it ends at the end of a sentence; else the primary answers, and
        the streamer edits the bubble to its answer.
        """
        world = use != "reply"
        if use in ("background", "vision") and max_tokens is None:
            # As the primary: a call that gives no limit has the live LLM_MAX_TOKENS.
            max_tokens = self.max_tokens
        # The topic of the caller: a proactive call (REPLY_MODEL_FOR=all) goes to `proactive`, not `reply`.
        topic = "world" if use == "world" else ("proactive" if turn_kind() == "proactive" else "reply")
        label = f"{use.capitalize()} model"
        # Read before the pictures of the reply go in: a reply with a sticker has the time of a text request.
        has_image = _has_image(messages)
        pictures = await pictures_now() if use == "reply" and self._reads_images(reply) else ()
        messages = with_pictures(messages, pictures)
        started = time.monotonic()
        attempt = self._image_timeout if has_image else self._timeout
        if last:
            limit = min(attempt, deadline - started)
        elif second:
            limit = min(attempt, (deadline - started) * _SECOND_MODEL_SHARE)
        else:
            limit = min(attempt, self._primary_deadline(deadline, True) - started)
        if limit < _REPLY_MODEL_MIN_SECONDS:
            if world:
                self._skip_until[id(reply)] = time.monotonic() + _WORLD_MODEL_COOLDOWN
            trace(topic, f"{label.lower()} skipped", reason="no_time", limit_ms=int(limit * 1000), image=has_image)
            return None
        try:
            text, calls, usage = await reply.answer_with_tools(
                messages, tools, limit=limit, on_text=on_text, max_tokens=max_tokens, json_mode=json_mode, world=world,
            )
        except LLMError as exc:
            if world:
                self._skip_until[id(reply)] = time.monotonic() + _WORLD_MODEL_COOLDOWN
            else:
                # Only a call inside direct_reply() can reach a model of the reply plan.
                _REPLY_SCOPE.get().failed = True
            got = getattr(exc, "usage", None) or {}
            self._record(
                kind=kind, started=started, status="error", error=error_text(exc), usage=_reply_usage(got),
                model=reply.model, request_id=request_id, retry_reason="second_model" if second else "reply_model",
            )
            took = int((time.monotonic() - started) * 1000)
            shown = str(getattr(exc, "shown", "") or "")
            if last and then == "primary" and (shown or deadline - time.monotonic() < _REPLY_MODEL_MIN_SECONDS):
                then = "none"
            if shown:
                keep = shown.endswith(_REPLY_SENTENCE_ENDS)
                log.warning(
                    f"{label} failed after text was sent model=%s error=%s took=%d ms shown=%d then=%s",
                    reply.model, error_text(exc), took, len(shown), "kept_shown" if keep else then,
                )
                if keep:
                    note_answer_route(reply.model, bool(second))
                    return shown
                return None
            log.warning(
                f"{label} failed model=%s error=%s took=%d ms then=%s",
                reply.model, error_text(exc), took, then,
            )
            return None
        self._record(
            kind=kind, started=started, status="ok", error="", usage=_reply_usage(usage),
            model=reply.model, request_id=request_id, **({"retry_reason": second} if second else {}),
        )
        note_answer_route(reply.model, bool(second))
        if tool_calls_out is not None:
            tool_calls_out.extend(calls)
        trace(
            topic, f"{label.lower()} answered", chat=_CHAT_ID.get(), kind=kind, model=reply.model, chars=len(text),
            input=usage.get("input_tokens", 0), output=usage.get("output_tokens", 0),
            cache_read=usage.get("cache_read", 0), cache_write=usage.get("cache_write", 0),
            ms=int((time.monotonic() - started) * 1000), pictures=len(pictures),
        )
        return text

    @staticmethod
    def normalize_usage(usage: dict[str, Any] | None) -> dict[str, Any]:
        """Normalize provider token usage fields, supporting OpenAI structure and usage_known."""
        if not usage or not isinstance(usage, dict):
            return {
                "input_tokens": 0,
                "cached_tokens": 0,
                "output_tokens": 0,
                "usage_known": False,
            }
        input_tokens = _token_count(usage.get("prompt_tokens"))
        output_tokens = _token_count(usage.get("completion_tokens"))
        cached_tokens = 0
        details = usage.get("prompt_tokens_details")
        if isinstance(details, dict) and details.get("cached_tokens") is not None:
            cached_tokens = _token_count(details["cached_tokens"])
        elif usage.get("prompt_cache_hit_tokens") is not None:
            cached_tokens = _token_count(usage["prompt_cache_hit_tokens"])
        elif usage.get("cached_tokens") is not None:
            cached_tokens = _token_count(usage["cached_tokens"])

        # Validate token usage fields: marks usage_known False if both prompt and completion are absent.
        prompt_val = usage.get("prompt_tokens")
        completion_val = usage.get("completion_tokens")
        has_prompt = _is_count(prompt_val)
        has_completion = _is_count(completion_val)
        usage_known = bool(has_prompt or has_completion)

        return {
            "input_tokens": input_tokens,
            "cached_tokens": cached_tokens,
            "output_tokens": output_tokens,
            "usage_known": usage_known,
        }

    def _record(
        self,
        *,
        kind: str,
        started: float,
        status: str,
        error: str,
        usage: dict[str, Any],
        model: str = "",
        request_id: str = "",
        attempt: int = 1,
        retry_reason: str = "",
    ) -> None:
        if self._recorder is None:
            return
        try:
            norm = self.normalize_usage(usage)
            self._recorder(
                {
                    "kind": kind,
                    "chat_id": current_chat_id(),
                    "model": model or self._model,
                    "input_tokens": norm["input_tokens"],
                    "cached_tokens": norm["cached_tokens"],
                    "output_tokens": norm["output_tokens"],
                    "usage_known": norm["usage_known"],
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "status": status,
                    "error": error,
                    "request_id": request_id,
                    "attempt": attempt,
                    "retry_reason": retry_reason,
                }
            )
        except Exception as exc:
            log.warning("LLM call row not saved error=%s", error_text(exc))

    # ------------------------------------------------------------------ transport

    async def _post(
        self,
        target: providers.OpenAIChatModel,
        payload: dict[str, Any],
        *,
        retries: int = 2,
        kind: str = "chat",
        request_id: str = "",
        attempt_tracker: list[int] | None = None,
        deadline: float | None = None,
        initial_retry_reason: str = "",
        retry_no_answer: bool = True,
        attempt_limit: float | None = None,
        first_wait: float | None = None,
        interactive: bool = False,
    ) -> tuple[dict, int, str, float]:
        """POST one request with retries.

        `retry_no_answer=False`: a timeout is not tried again, and a transport
        error only one time at once if it came in less than _QUICK_TRANSPORT_ERROR
        seconds (a kept connection that the proxy closed). HTTP 500 and 502 keep their retries.
        `attempt_limit`: the time for one attempt in seconds (default LLM_TIMEOUT).
        `first_wait`: cap the connection timeout only. A connected server can be silent until the full answer.
        `interactive`: send the deadline headers of a reply (`_deadline_call`).
        """
        limit = self._timeout if attempt_limit is None else attempt_limit
        connect_limit = min(15.0, first_wait) if first_wait is not None else 15.0
        quick_retry_left = True
        last: Exception | None = None
        group = self._own_key_group(target, kind)
        attempt_i = -1
        while attempt_i < retries:
            attempt_i += 1
            attempt_started = time.monotonic()
            if deadline is not None and attempt_started >= deadline:
                err_msg = "Total timeout budget exceeded"
                raise LLMError(err_msg)

            if attempt_tracker is not None:
                attempt_tracker[0] += 1
                curr_attempt = attempt_tracker[0]
            else:
                curr_attempt = attempt_i + 1

            if deadline is not None:
                rem = deadline - attempt_started
                req_timeout = min(limit, rem)
            else:
                req_timeout = limit

            wait: float | None = None
            retry_reason = initial_retry_reason if attempt_i == 0 else f"retry_after_{last}"
            try:
                post_coro = target.client.post(
                    "/chat/completions",
                    json=payload,
                    headers=self._auth_headers(target, group, interactive=interactive),
                    timeout=httpx.Timeout(req_timeout, connect=min(connect_limit, req_timeout)),
                )
                if deadline is not None:
                    resp = await asyncio.wait_for(post_coro, timeout=max(0.01, req_timeout))
                else:
                    resp = await post_coro
            except TimeoutError as exc:
                last = exc
                if deadline is not None and time.monotonic() >= deadline:
                    err_msg = "Total timeout budget exceeded"
                    log.warning("LLM total timeout budget exceeded attempt=%d", curr_attempt)
                    self._record(
                        kind=kind,
                        started=attempt_started,
                        status="error",
                        error=err_msg,
                        usage={},
                        model=target.model,
                        request_id=request_id,
                        attempt=curr_attempt,
                        retry_reason="timeout_budget_exceeded",
                    )
                    raise LLMError(err_msg) from exc

                # Per-attempt timeout while total deadline remains
                log.warning(
                    "LLM attempt timed out attempt=%d after=%.1fs limit=%gs", curr_attempt, req_timeout, limit
                )
                self._record(
                    kind=kind,
                    started=attempt_started,
                    status="error",
                    error=f"Attempt timeout after {req_timeout:.1f}s",
                    usage={},
                    model=target.model,
                    request_id=request_id,
                    attempt=curr_attempt,
                    retry_reason="timeout",
                )
                if attempt_i >= retries or not retry_no_answer:
                    raise LLMError(f"Attempt timeout after {req_timeout:.1f}s") from exc
            except httpx.HTTPError as exc:
                last = exc
                reason = "timeout" if isinstance(exc, httpx.TimeoutException) else type(exc).__name__
                log.warning("LLM network error attempt=%d error=%s", curr_attempt, error_text(exc))
                self._record(
                    kind=kind,
                    started=attempt_started,
                    status="error",
                    error=str(exc)[:200],
                    usage={},
                    model=target.model,
                    request_id=request_id,
                    attempt=curr_attempt,
                    retry_reason=reason,
                )
                if not retry_no_answer:
                    took = time.monotonic() - attempt_started
                    quick = (
                        quick_retry_left
                        and not isinstance(exc, httpx.TimeoutException)
                        and took < _QUICK_TRANSPORT_ERROR
                    )
                    if not quick:
                        raise LLMError(f"{_NO_ANSWER}: {type(exc).__name__}") from exc
                    quick_retry_left = False
                    wait = 0.0
                    log.warning(
                        "LLM transport error attempt=%d after=%.2fs error=%s; one quick retry",
                        curr_attempt, took, type(exc).__name__,
                    )
            else:
                if deadline is not None and time.monotonic() >= deadline:
                    err_msg = "Total timeout budget exceeded"
                    late_usage = {}
                    if resp.status_code == 200:
                        with contextlib.suppress(Exception):
                            late_usage = (resp.json() or {}).get("usage") or {}
                    self._record(
                        kind=kind,
                        started=attempt_started,
                        status="error",
                        error=err_msg,
                        usage=late_usage,
                        model=target.model,
                        request_id=request_id,
                        attempt=curr_attempt,
                        retry_reason="timeout_budget_exceeded",
                    )
                    raise LLMError(err_msg)

                if resp.status_code == 200:
                    try:
                        data = resp.json()
                        return data, curr_attempt, retry_reason, attempt_started
                    except json.JSONDecodeError as exc:
                        err_text = f"{_QUOTING_ERROR_STARTS[1]}: {resp.text[:200]}"
                        self._record(
                            kind=kind,
                            started=attempt_started,
                            status="error",
                            error=err_text,
                            usage={},
                            model=target.model,
                            request_id=request_id,
                            attempt=curr_attempt,
                            retry_reason="invalid_json",
                        )
                        raise LLMError(err_text) from exc

                full_body = resp.text
                body = full_body[:400]
                reason = f"http_{resp.status_code}"
                self._record(
                    kind=kind,
                    started=attempt_started,
                    status="error",
                    error=f"HTTP {resp.status_code}: {body}"[:200],
                    usage={},
                    model=target.model,
                    request_id=request_id,
                    attempt=curr_attempt,
                    retry_reason=reason,
                )
                if self._key_refused(resp.status_code, group):
                    # The same request again at once, with LLM_API_KEY; it is no attempt.
                    group = ""
                    attempt_i -= 1
                    continue
                refusal = self._primary_refusal(
                    resp.status_code,
                    full_body,
                    target,
                    fail_fast=not retry_no_answer,
                    started=attempt_started,
                    kind=kind,
                    retry_after=resp.headers.get("Retry-After"),
                )
                if refusal is not None:
                    raise refusal
                if resp.status_code in (429, 500, 502, 503, 504) and attempt_i < retries:
                    last = _http_error(resp.status_code, full_body, target.model)
                    backoff = 1.2 * (attempt_i + 1)
                    told = _retry_after(resp.headers.get("Retry-After"))
                    wait = told if resp.status_code == 429 and told else backoff
                    log.warning(
                        "LLM HTTP %s retry_in=%.1fs body_chars=%d", resp.status_code, wait, len(body)
                    )
                else:
                    raise _http_error(resp.status_code, full_body, target.model)

            if attempt_i < retries:
                sleep_wait = wait if wait is not None else 1.2 * (attempt_i + 1)
                if deadline is not None and time.monotonic() + sleep_wait >= deadline:
                    err_msg = f"Total timeout budget exceeded before retry: {last}"
                    raise LLMError(err_msg)
                await asyncio.sleep(sleep_wait)

        raise LLMError(f"Retries exhausted: {last}") from last

    # ---------------------------------------------------------------------- calls

    async def _do_chat(
        self,
        target: providers.OpenAIChatModel,
        messages: list[dict],
        *,
        max_tokens: int | None,
        temperature: float,
        json_mode: bool,
        thinking: bool,
        kind: str = "chat",
        request_id: str = "",
        attempt_tracker: list[int] | None = None,
        deadline: float | None = None,
        initial_retry_reason: str = "",
        tools: list[dict[str, Any]] | None = None,
        tool_calls_out: list[ToolCall] | None = None,
        retry_no_answer: bool = True,
        attempt_limit: float | None = None,
        first_wait: float | None = None,
        interactive: bool = False,
        retries: int = 2,
    ) -> tuple[str, dict[str, Any], bool]:
        """Send a non-streaming completion request to `target` (the primary or the fallback).

        Returns (content, usage, retry_without_thinking). With `tools`, any
        function calls the model makes are appended to `tool_calls_out`.
        """
        payload = self._payload(
            target, messages, stream=False, max_tokens=max_tokens, temperature=temperature, thinking=thinking,
            json_mode=json_mode, tools=tools,
        )

        data, used_attempt, success_reason, attempt_started = await self._post(
            target,
            payload,
            retries=retries,
            kind=kind,
            request_id=request_id,
            attempt_tracker=attempt_tracker,
            deadline=deadline,
            initial_retry_reason=initial_retry_reason,
            retry_no_answer=retry_no_answer,
            attempt_limit=attempt_limit,
            first_wait=first_wait,
            interactive=interactive,
        )
        usage = data.get("usage") or {}
        choices = data.get("choices") or []
        if not choices:
            err_msg = f"{_QUOTING_ERROR_STARTS[0]}: {str(data)[:200]}"
            self._record(
                kind=kind,
                started=attempt_started,
                status="error",
                error=err_msg,
                usage=usage,
                model=target.model,
                request_id=request_id,
                attempt=used_attempt,
                retry_reason="no_choices",
            )
            raise LLMError(err_msg)

        message = choices[0].get("message") or {}
        content = (message.get("content") or "").strip()
        reasoning = (message.get("reasoning_content") or "").strip()

        finish = choices[0].get("finish_reason")
        # With no stream, no lost connection can cut an answer that gives no reason.
        content = target.thoughts.words(
            content, complete=chat_ended(finish) if finish else None, clean=bool(reasoning) or target.thoughts.clean,
            json_mode=json_mode,
        )

        calls = parse_tool_calls(message) if tools else []
        if content or calls:
            self._record(
                kind=kind,
                started=attempt_started,
                status="ok",
                error="",
                usage=usage,
                model=target.model,
                request_id=request_id,
                attempt=used_attempt,
                retry_reason=success_reason,
            )
            if tool_calls_out is not None:
                tool_calls_out.extend(calls)
            return content, usage, False

        # If content is empty but reasoning was returned (in its own field, or as the whole text)
        if reasoning or str(message.get("content") or "").strip():
            self._record(
                kind=kind,
                started=attempt_started,
                status="ok",
                error="reasoning_only",
                usage=usage,
                model=target.model,
                request_id=request_id,
                attempt=used_attempt,
                retry_reason="reasoning_only",
            )
            if not retries:
                raise LLMError(f"{_NO_ANSWER}: only reasoning on the last attempt")
            if thinking:
                log.warning("Model gave only reasoning chars=%d; a retry without thinking follows", len(reasoning))
                self._note_reasoning_empty()
                return "", usage, True
            else:
                log.warning("Model gave only reasoning chars=%d; the reply is empty", len(reasoning))
                self._note_reasoning_empty()
                return "", usage, False

        log.warning("Model gave an empty reply finish_reason=%s usage=%s", finish, data.get("usage"))
        self._record(
            kind=kind,
            started=attempt_started,
            status="ok",
            error="empty_content",
            usage=usage,
            model=target.model,
            request_id=request_id,
            attempt=used_attempt,
            retry_reason="empty_content",
        )
        return "", usage, False

    async def chat(
        self,
        messages: list[dict],
        *,
        max_tokens: int | None = None,
        temperature: float = REPLY_TEMPERATURE,
        json_mode: bool = False,
        thinking: bool = True,
        kind: str = "chat",
        request_id: str | None = None,
        attempt_tracker: list[int] | None = None,
        deadline: float | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_calls_out: list[ToolCall] | None = None,
        allow_fallback: bool = True,
    ) -> str:
        """One reply. With allow_fallback=False the fallback model is never used,
        also while the primary is in cooldown (for a call that the fallback
        cannot do, such as an image for a text-only model)."""
        req_id = request_id or f"req_{uuid.uuid4().hex}"
        tracker = attempt_tracker if attempt_tracker is not None else [0]
        # A request with an image part: LLM_IMAGE_TIMEOUT for each attempt, and a total budget of
        # at least one such attempt. A text request keeps LLM_TIMEOUT and LLM_TOTAL_TIMEOUT.
        has_image = _has_image(messages)
        limit = self._image_timeout if has_image else None
        total = self._image_total_timeout if has_image else self._total_timeout
        dl = deadline if deadline is not None else (time.monotonic() + total)

        route = self._route(kind, tools=tools, json_mode=json_mode, allow_fallback=allow_fallback)
        # The reply model has its own limit of output tokens (`app/reply_model.py`), also for a
        # message that she starts herself: the limit of the caller is for the primary. The model of
        # another use (the world model) gets the tools, the limit and the JSON mode of the call.
        more: dict[str, Any] = (
            {"tools": tools, "tool_calls_out": tool_calls_out, "max_tokens": max_tokens, "json_mode": json_mode}
            if route.use != "reply" else {}
        )
        answer = await self._first_answer(route, messages, kind=kind, deadline=dl, request_id=req_id, on_text=None, **more)
        if answer is not None:
            return answer

        thinking = self._thinking_enabled(thinking)

        async def call(
            target: providers.OpenAIChatModel, *, deadline: float, reason: str,
            retry_no_answer: bool = True, interactive: bool = False, first_wait: float | None = None,
            last_model: bool = True, retries: int = 2,
        ) -> tuple[str, dict[str, Any], bool]:
            return await self._do_chat(
                target, messages, max_tokens=max_tokens, temperature=temperature, json_mode=json_mode,
                thinking=thinking, kind=kind, request_id=req_id, attempt_tracker=tracker, deadline=deadline,
                tools=tools, tool_calls_out=tool_calls_out, attempt_limit=limit, initial_retry_reason=reason,
                retry_no_answer=retry_no_answer, first_wait=first_wait, interactive=interactive, retries=retries,
            )

        async def ask_second(reason: str, recover: bool) -> str | None:
            return await self._second_answer(
                route, messages, kind=kind, deadline=dl, request_id=req_id, tools=tools, tool_calls_out=tool_calls_out,
                reason=reason, recover=recover,
            )

        out, by = await self._follow_route(route, kind=kind, deadline=dl, call=call, ask_second=ask_second)
        if by is None:
            return out
        content, _usage, retry_thinking = out
        note_answer_route(*by)
        if retry_thinking:
            return await self.chat(
                messages,
                max_tokens=max_tokens,
                temperature=temperature,
                json_mode=json_mode,
                thinking=False,
                kind=kind,
                request_id=req_id,
                attempt_tracker=tracker,
                deadline=dl,
                tools=tools,
                tool_calls_out=tool_calls_out,
                allow_fallback=allow_fallback,
            )
        return content

    async def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict[str, Any]],
        **kwargs: Any,
    ) -> tuple[str, list[ToolCall]]:
        """One chat round that may answer with function calls instead of text.

        Returns (content, calls). The caller runs the calls and, if it wants
        the model to continue, sends another round with the results appended
        as `tool` messages. Failover and retries behave exactly as in chat().
        """
        calls: list[ToolCall] = []
        content = await self.chat(messages, tools=tools, tool_calls_out=calls, **kwargs)
        return content, calls

    async def _do_stream(
        self,
        target: providers.OpenAIChatModel,
        messages: list[dict],
        *,
        on_text: OnText | None,
        shown: Callable[[], bool],
        max_tokens: int | None,
        temperature: float,
        thinking: bool,
        retries: int = 2,
        kind: str = "chat",
        request_id: str = "",
        attempt_tracker: list[int] | None = None,
        deadline: float | None = None,
        initial_retry_reason: str = "",
        first_wait: float | None = None,
        retry_no_answer: bool = True,
        interactive: bool = False,
        last_model: bool = True,
    ) -> tuple[str, dict[str, Any], int, str]:
        """Send a streaming completion request to `target` (the primary or the fallback).

        Returns (answer, usage, reasoning_chars, raw_answer).
        Retries network and status errors with exponential backoff. When a bubble of the answer
        is on the screen (`shown()`), raises immediately to avoid duplicate output.
        `first_wait`: the most time that one attempt can wait for an HTTP error status
        or the first text (content, reasoning or a tool call); after that, only the
        deadline limits it.
        `retry_no_answer=False`: a timeout is not tried again, and a transport error
        only one time at once if it came in less than _QUICK_TRANSPORT_ERROR seconds.
        `interactive`: send the deadline headers of a reply (`_deadline_call`).
        `last_model`: no model comes after this one, so an answer that ended early is kept when no retry is left.
        """
        payload = self._payload(
            target, messages, stream=True, max_tokens=max_tokens, temperature=temperature, thinking=thinking,
        )

        last: Exception | None = None
        quick_retry_left = [True]
        group = self._own_key_group(target, kind)
        key_refused = [False]
        attempt_i = -1
        while attempt_i < retries:
            attempt_i += 1
            attempt_started = time.monotonic()
            if deadline is not None and attempt_started >= deadline:
                err_msg = "Total timeout budget exceeded"
                raise LLMError(err_msg)

            if attempt_tracker is not None:
                attempt_tracker[0] += 1
                curr_attempt = attempt_tracker[0]
            else:
                curr_attempt = attempt_i + 1

            if deadline is not None:
                rem = deadline - attempt_started
                req_timeout = min(self._timeout, rem)
            else:
                req_timeout = self._timeout

            pieces: list[str] = []
            reasoning_chars = 0
            # Content can carry inline reasoning that is only closed later by a
            # bare `</think>`; text pushed before that tag cannot be retracted.
            # It is safe to stream early only when thinking is off (and no answer
            # of the model had a bare tag) or the provider delivers reasoning in
            # its own field. False: the model is known to leave a bare tag.
            content_clean: list[bool | None] = [target.thoughts.clean is not False and (not thinking or None)]
            usage: dict[str, Any] = {}
            wait: float | None = None
            retry_reason = initial_retry_reason if attempt_i == 0 else f"retry_after_{last}"

            async def _run_stream_attempt(
                attempt_i=attempt_i,
                curr_attempt=curr_attempt,
                attempt_started=attempt_started,
                req_timeout=req_timeout,
                retry_reason=retry_reason,
                pieces=pieces,
                content_clean=content_clean,
                on_answer=None,
            ):
                nonlocal reasoning_chars, usage, last, wait, group
                # A stream is complete only when the provider says so, with a
                # finish_reason or [DONE]. A connection that just stops after some
                # content would otherwise pass for a normal, finished answer.
                completed = False
                finish: Any = None
                stream_error: str | None = None
                async with target.client.stream(
                    "POST",
                    "/chat/completions",
                    json=payload,
                    headers=self._auth_headers(target, group, interactive=interactive),
                    timeout=httpx.Timeout(req_timeout, connect=min(15.0, req_timeout)),
                ) as resp:
                    if resp.status_code != 200:
                        if on_answer is not None:
                            on_answer()
                        raw = await resp.aread()
                        full_body = raw.decode("utf-8", "replace")
                        body = full_body[:400]
                        self._record(
                            kind=kind,
                            started=attempt_started,
                            status="error",
                            error=f"HTTP {resp.status_code}: {body}"[:200],
                            usage={},
                            model=target.model,
                            request_id=request_id,
                            attempt=curr_attempt,
                            retry_reason=f"http_{resp.status_code}",
                        )
                        # The status comes before any text, so no text was sent yet.
                        if self._key_refused(resp.status_code, group):
                            group = ""
                            key_refused[0] = True
                            return None
                        refusal = self._primary_refusal(
                            resp.status_code,
                            full_body,
                            target,
                            fail_fast=not retry_no_answer,
                            started=attempt_started,
                            kind=kind,
                            retry_after=resp.headers.get("Retry-After"),
                        )
                        if refusal is not None:
                            raise refusal
                        if resp.status_code in (429, 500, 502, 503, 504) and attempt_i < retries:
                            last = _http_error(resp.status_code, full_body, target.model)
                            backoff = 1.2 * (attempt_i + 1)
                            told = _retry_after(resp.headers.get("Retry-After"))
                            wait = told if resp.status_code == 429 and told else backoff
                            log.warning(
                                "LLM stream HTTP %s attempt=%d retry_in=%.1fs body_chars=%d",
                                resp.status_code,
                                curr_attempt,
                                wait,
                                len(body),
                            )
                            return None
                        else:
                            raise _http_error(resp.status_code, full_body, target.model)

                    async for line in resp.aiter_lines():
                        if deadline is not None and time.monotonic() >= deadline:
                            err_msg = "Total timeout budget exceeded during stream"
                            self._record(
                                kind=kind,
                                started=attempt_started,
                                status="error",
                                error=err_msg,
                                usage=usage,
                                model=target.model,
                                request_id=request_id,
                                attempt=curr_attempt,
                                retry_reason="timeout_budget_exceeded",
                            )
                            raise LLMError(err_msg)
                        if sse_done(line):
                            completed = True
                            continue
                        chunk = sse_payload(line)
                        if chunk is None:
                            continue
                        if "error" in chunk and not chunk.get("choices"):
                            # The endpoint ends a failed stream with an error event and no [DONE].
                            # A code that only a person can fix gets its ERROR line here too:
                            # the HTTP status of such a stream is 200.
                            stream_error = _code_of(chunk)
                            if target.provider == model_settings.PRIMARY:
                                self._note_config_refusal(resp.status_code, stream_error, target.model)
                            break
                        if on_answer is not None and any(
                            (c.get("delta") or {}).get(k)
                            for c in chunk.get("choices") or []
                            for k in ("content", "reasoning_content", "tool_calls")
                        ):
                            # Real text ends the first wait; a role-only or empty chunk
                            # can come from the proxy before the model answers.
                            on_answer()
                        if chunk.get("usage"):
                            usage = chunk["usage"] or {}
                        for choice in chunk.get("choices") or []:
                            if choice.get("finish_reason"):
                                completed = True
                                finish = choice["finish_reason"]
                            delta = choice.get("delta") or {}
                            note = delta.get("reasoning_content") or ""
                            if note:
                                reasoning_chars += len(note)
                                content_clean[0] = True
                            piece = delta.get("content") or ""
                            if not piece:
                                continue
                            pieces.append(piece)
                            if on_text is not None:
                                try:
                                    # "" while the text can still be a thought: the caller sends
                                    # an answer with no tag in one piece at the end.
                                    full_text = "".join(pieces)
                                    filtered_text = target.thoughts.so_far(full_text, clean=content_clean[0]).lstrip()
                                    if filtered_text:
                                        await on_text(filtered_text)
                                    if shown() and (not filtered_text or cut_in_a_tag(full_text)):
                                        # The text on the screen was a thought, or can be one: it is no answer to keep.
                                        await on_text("")
                                except Exception as exc:
                                    log.warning("Stream push to the chat failed error=%s", type(exc).__name__)

                    raw_answer = "".join(pieces).strip()
                    answer = target.thoughts.words(
                        raw_answer, complete=chat_ended(finish), clean=content_clean[0] or target.thoughts.clean,
                    )

                    status = "ok"
                    if stream_error is not None and not completed and not shown() and not retry_no_answer:
                        # Nothing is on the screen and the fallback can answer: a retry at the
                        # primary gives the same error. The caller sends the request to the fallback.
                        self._record(
                            kind=kind,
                            started=attempt_started,
                            status="error",
                            error=_STREAM_ERROR_EVENT,
                            usage=usage,
                            model=target.model,
                            request_id=request_id,
                            attempt=curr_attempt,
                            retry_reason="stream_error_event",
                        )
                        log.warning(
                            "Primary stream error event code=%s chars=%d action=raise took=%dms",
                            stream_error,
                            len(raw_answer),
                            int((time.monotonic() - attempt_started) * 1000),
                        )
                        raise LLMError(_STREAM_ERROR_EVENT)
                    if not completed:
                        # Nothing on screen yet and retries left: asking again is safe.
                        retry = not shown() and attempt_i < retries
                        if retry or not answer or not (last_model or shown()):
                            self._record(
                                kind=kind,
                                started=attempt_started,
                                status="error",
                                error=_STREAM_INCOMPLETE,
                                usage=usage,
                                model=target.model,
                                request_id=request_id,
                                attempt=curr_attempt,
                                retry_reason="stream_incomplete",
                            )
                            if not retry:
                                raise LLMError(_STREAM_INCOMPLETE)
                            last = LLMError(_STREAM_INCOMPLETE)
                            wait = 1.2 * (attempt_i + 1)
                            log.warning(
                                "LLM stream ended early attempt=%d chars=%d retry_in=%.1fs",
                                curr_attempt,
                                len(raw_answer),
                                wait,
                            )
                            return None
                        # A bubble of the answer is on the screen, or no retry and no other model
                        # is left: keep the partial text, but book the call as incomplete.
                        log.warning(
                            "LLM stream ended early attempt=%d kept_chars=%d code=%s",
                            curr_attempt,
                            len(answer),
                            stream_error or "none",
                        )
                        status = "incomplete"

                    self._record(
                        kind=kind,
                        started=attempt_started,
                        status=status,
                        error="" if status == "ok" else _STREAM_INCOMPLETE,
                        usage=usage,
                        model=target.model,
                        request_id=request_id,
                        attempt=curr_attempt,
                        retry_reason=retry_reason,
                    )
                    return answer, usage, reasoning_chars, raw_answer

            # One limit for the attempt: the deadline, and before the first part
            # of the answer also `first_wait`. The first part moves it to the deadline.
            loop = asyncio.get_running_loop()
            end_at = (
                loop.time() + max(0.01, deadline - attempt_started) if deadline is not None else None
            )
            first_at = loop.time() + first_wait if first_wait is not None else None
            if first_at is not None and (end_at is None or first_at < end_at):
                limit_at: float | None = first_at
            else:
                first_at = None
                limit_at = end_at
            answered = [first_at is None]
            try:
                async with asyncio.timeout_at(limit_at) as limit:

                    def _answered(limit=limit, answered=answered, end_at=end_at) -> None:
                        if not answered[0]:
                            answered[0] = True
                            limit.reschedule(end_at)

                    stream_res = await _run_stream_attempt(on_answer=_answered)

                if stream_res is not None:
                    return stream_res
                if key_refused[0]:
                    # The same request again at once, with LLM_API_KEY; it is no attempt.
                    key_refused[0] = False
                    attempt_i -= 1
                    continue
            except TimeoutError as exc:
                last = exc
                if not answered[0]:
                    # No HTTP status and no text in `first_wait`.
                    err_msg = f"{_NO_ANSWER} in {first_wait:.1f}s"
                    self._record(
                        kind=kind,
                        started=attempt_started,
                        status="error",
                        error=err_msg,
                        usage={},
                        model=target.model,
                        request_id=request_id,
                        attempt=curr_attempt,
                        retry_reason="first_wait_timeout",
                    )
                    log.warning("LLM stream gave no answer attempt=%d after=%.1fs", curr_attempt, first_wait)
                    raise LLMError(err_msg) from exc
                err_msg = "Total timeout budget exceeded during stream"
                self._record(
                    kind=kind,
                    started=attempt_started,
                    status="error",
                    error=err_msg,
                    usage=usage,
                    model=target.model,
                    request_id=request_id,
                    attempt=curr_attempt,
                    retry_reason="timeout_budget_exceeded",
                )
                raise LLMError(err_msg) from exc
            except httpx.HTTPError as exc:
                last = exc
                reason = "timeout" if isinstance(exc, httpx.TimeoutException) else type(exc).__name__
                self._record(
                    kind=kind,
                    started=attempt_started,
                    status="error",
                    error=str(exc)[:200],
                    usage={},
                    model=target.model,
                    request_id=request_id,
                    attempt=curr_attempt,
                    retry_reason=reason,
                )
                if shown():
                    raise
                took = time.monotonic() - attempt_started
                quick = (
                    not retry_no_answer
                    and quick_retry_left[0]
                    and not isinstance(exc, httpx.TimeoutException)
                    and took < _QUICK_TRANSPORT_ERROR
                )
                if quick and attempt_i < retries:
                    # A kept connection that the proxy closed: one retry at once.
                    quick_retry_left[0] = False
                    wait = 0.0
                    log.warning(
                        "LLM stream transport error attempt=%d after=%.2fs error=%s; one quick retry",
                        curr_attempt, took, type(exc).__name__,
                    )
                elif attempt_i < retries and retry_no_answer:
                    wait = 1.2 * (attempt_i + 1)
                    log.warning(
                        "LLM stream network error attempt=%d retry_in=%.1fs error=%s",
                        curr_attempt,
                        wait,
                        error_text(exc),
                    )
                else:
                    log.warning("LLM stream network error attempt=%d error=%s", curr_attempt, error_text(exc))
                    raise

            if attempt_i < retries and wait is not None:
                if deadline is not None and time.monotonic() + wait >= deadline:
                    raise LLMError(f"Total timeout budget exceeded before retry: {last}")
                await asyncio.sleep(wait)

        raise LLMError("Streaming request retries exhausted")

    async def stream(
        self,
        messages: list[dict],
        *,
        on_text: OnText | None = None,
        max_tokens: int | None = None,
        temperature: float = REPLY_TEMPERATURE,
        thinking: bool = True,
        kind: str = "chat",
        request_id: str | None = None,
        attempt_tracker: list[int] | None = None,
        deadline: float | None = None,
        initial_retry_reason: str = "",
    ) -> str:
        """Same request as `chat`, but the answer arrives while it is written."""
        req_id = request_id or f"req_{uuid.uuid4().hex}"
        tracker = attempt_tracker if attempt_tracker is not None else [0]
        dl = deadline if deadline is not None else (time.monotonic() + self._total_timeout)
        on_screen = False
        stream_on_text = None
        if on_text is not None:

            async def _on_text_wrapper(text: str) -> bool:
                nonlocal on_screen
                # True until `on_text` answers: a send that the deadline stops can still arrive in the chat.
                on_screen = bool(text)
                if text:
                    on_screen = await on_text(text)
                return on_screen

            stream_on_text = _on_text_wrapper

        route = self._route(kind, stream=True)
        first_answer = await self._first_answer(route, messages, kind=kind, deadline=dl, request_id=req_id, on_text=on_text)
        if first_answer is not None:
            return first_answer

        thinking = self._thinking_enabled(thinking)

        async def call(
            target: providers.OpenAIChatModel, *, deadline: float, reason: str,
            retry_no_answer: bool = True, interactive: bool = False, first_wait: float | None = None,
            last_model: bool = True, retries: int = 2,
        ) -> tuple[str, dict[str, Any], int, str]:
            result = await self._do_stream(
                target, messages, on_text=stream_on_text, shown=lambda: on_screen, max_tokens=max_tokens,
                temperature=temperature, thinking=thinking, kind=kind, request_id=req_id, attempt_tracker=tracker, deadline=deadline,
                initial_retry_reason=reason, first_wait=first_wait, retry_no_answer=retry_no_answer,
                interactive=interactive, last_model=last_model, retries=retries,
            )
            if not retries and not result[0]:
                # No further request without thinking after the last primary attempt.
                raise LLMError("Primary recovery stream gave no text")
            return result

        async def ask_second(reason: str, recover: bool) -> str | None:
            # If the second model showed a bubble, a final primary attempt can duplicate it.
            return await self._second_answer(
                route, messages, kind=kind, deadline=dl, request_id=req_id,
                on_text=stream_on_text if recover else on_text, reason=reason, recover=recover,
            )

        try:
            out, by = await self._follow_route(
                route, kind=kind, deadline=dl, call=call, ask_second=ask_second, shown=lambda: on_screen,
                first_reason=initial_retry_reason,
            )
        except httpx.HTTPError as exc:
            # As `chat`: the caller gets one kind of error, also when the connection broke.
            raise LLMError(f"{_NO_ANSWER}: {type(exc).__name__}") from exc
        if by is None:
            return out
        answer, _usage, reasoning_chars, raw_answer = out
        note_answer_route(*by)
        # A text with no words in it has only thoughts.
        if not answer and (reasoning_chars or raw_answer) and thinking and not on_screen:
            log.warning("Stream gave only reasoning chars=%d; a retry without thinking follows", reasoning_chars)
            self._cool_down_thinking()
            return await self.stream(
                messages,
                on_text=on_text,
                max_tokens=max_tokens,
                temperature=temperature,
                thinking=False,
                kind=kind,
                request_id=req_id,
                attempt_tracker=tracker,
                deadline=dl,
                initial_retry_reason="reasoning_only",
            )
        return answer

    async def complete(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int = 600,
        temperature: float = 0.4,
        json_mode: bool = False,
        thinking: bool = True,
        kind: str = "chat",
        request_id: str | None = None,
    ) -> str:
        return await self.chat(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            max_tokens=max_tokens,
            temperature=temperature,
            json_mode=json_mode,
            thinking=thinking,
            kind=kind,
            request_id=request_id,
        )

    async def describe_image(
        self, *, system: str, prompt: str, data_url: str, max_tokens: int = 200
    ) -> str:
        # The fallback cannot describe an image. When another model can write the reply (the
        # fallback or a reply model) and the primary is unreachable now (a failure with no answer in
        # the last 300 s),
        # the call has LLM_PRIMARY_WAIT in all, not the whole deadline: on 11-13 a
        # join waited 90 s for a description that did not come. A failure in that
        # wait raises PrimaryUnavailable, so the caller does not keep the empty result.
        deadline = None
        # A failure of each lane counts: the primary is the same model for replies and background work.
        # With no fallback and a model of its own for images, that model keeps its usual time.
        other_writer = self._has_fallback or bool(self._plan("reply").models and not self._plan("vision").models)
        short = other_writer and any(cd.unreachable_now() for cd in self._cooldowns.values())
        if short:
            deadline = time.monotonic() + self._primary_wait
            log.warning(
                "Image description gets a short wait wait=%.1fs reason=primary_unreachable failures=%d",
                self._primary_wait,
                max(cd.failures for cd in self._cooldowns.values()),
            )
        try:
            return await self._probe_and_describe(
                deadline,
                [
                    {"role": "system", "content": system},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    },
                ],
                max_tokens,
            )
        except ImageNotRead as exc:
            # The endpoint discarded the answer: the model did not open the image of this one call. That
            # can be one miss, so she is not blind: the state is unknown and the next description probes.
            self._vision_state, self._vision_until = None, 0.0
            raise ImageNotSeen("the model does not see the image input") from exc
        except LLMError as exc:
            if short and _no_answer(exc):
                raise PrimaryUnavailable(f"{_NO_ANSWER} for the image in {self._primary_wait:.1f}s") from exc
            raise

    async def _probe_and_describe(self, deadline: float | None, messages: list[dict], max_tokens: int) -> str:
        """The colour probe (if no result holds) and the description, at the same time.

        The description is used only after the probe passes. A probe that finds the model blind
        cancels the description. After a blind result the two calls run one after the other, so a
        blind period sends no description requests."""

        async def describe() -> str:
            return await self.chat(
                messages,
                max_tokens=max_tokens,
                temperature=0.6,
                thinking=False,
                kind="vision",
                # The fallback (deepseek-flash) has no image input: on 11-06 and
                # 11-07 it answered "ok" for 3 images it could not see.
                allow_fallback=False,
                deadline=deadline,
            )

        if self._vision_fresh():
            return await describe()
        started = time.monotonic()
        if self._vision_state == "blind":
            await self._check_vision(deadline)
            probe_ms = int((time.monotonic() - started) * 1000)
            answer = await describe()
            together = False
        else:
            task = asyncio.create_task(describe())
            try:
                await self._check_vision(deadline)
            except BaseException:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, LLMError):
                    await task
                raise
            probe_ms = int((time.monotonic() - started) * 1000)
            answer = await task
            together = True
        log.info(
            "Image probe and description took probe_ms=%d total_ms=%d together=%s",
            probe_ms,
            int((time.monotonic() - started) * 1000),
            str(together).lower(),
        )
        return answer

    def _vision_lock_now(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._vision_lock is None or self._vision_lock[0] is not loop:
            self._vision_lock = (loop, asyncio.Lock())
        return self._vision_lock[1]

    async def _check_vision(self, deadline: float | None) -> None:
        """Make sure that the endpoint gives an image to the model; raise ImageNotSeen if not.

        One probe at a time: a description that arrives during a probe waits for its result.
        A probe that fails with LLMError leaves the state unknown, and the description runs by itself."""
        if self._vision_fresh():
            return
        async with self._vision_lock_now():
            if self._vision_fresh():
                return
            was_blind = self._vision_state == "blind"
            gen = self._vision_gen
            started = time.monotonic()
            sent, got, seen = "", "", False
            used: set[str] = set()
            for _attempt in range(2):
                # The second colour is not the first one and not the wrong answer to it, so a
                # model that always gives one colour passes by chance in the first try only (1 in 6).
                sent = self._rng.choice([n for n in _PROBE_COLORS if n not in used])
                try:
                    answer = await self.chat(
                        [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": _PROBE_PROMPT},
                                    {"type": "image_url", "image_url": {"url": _probe_png_url(_PROBE_COLORS[sent])}},
                                ],
                            }
                        ],
                        max_tokens=_PROBE_MAX_TOKENS,
                        temperature=0.0,
                        thinking=False,
                        kind="vision",
                        allow_fallback=False,
                        deadline=deadline,
                    )
                except ImageNotRead as exc:
                    if self._vision_gen != gen:
                        return self._probe_is_old(started)
                    self._mark_vision_blind(sent=sent, got="not_read")
                    raise ImageNotSeen("the model does not see the image input") from exc
                except LLMError as exc:
                    trace("tools", "Image probe failed", error=type(exc).__name__, took_ms=int((time.monotonic() - started) * 1000))
                    return
                if self._vision_gen != gen:
                    return self._probe_is_old(started)
                match = _PROBE_COLOR_RE.search((answer or "").lower())
                got = match.group(1) if match else "other"
                seen = got == sent
                used.update({sent, got})
                trace("tools", "Image probe", sent=sent, got=got, took_ms=int((time.monotonic() - started) * 1000))
                if seen:
                    break
            if seen:
                self._vision_state, self._vision_until = "seen", self._vision_clock() + _PROBE_SEEN_SECONDS
                if was_blind:
                    log.info("Image input is seen again")
                return
            self._mark_vision_blind(sent=sent, got=got)
        raise ImageNotSeen("the model does not see the image input")

    def _probe_is_old(self, started: float) -> None:
        """The vision plan changed while the probe waited: its answer is of the old models. The state stays
        unknown, and the description runs by itself, as after a probe that failed."""
        trace("tools", "Image probe dropped", reason="vision_plan_changed", took_ms=int((time.monotonic() - started) * 1000))

    def _mark_vision_blind(self, *, sent: str = "", got: str = "") -> None:
        """The one place that sets the blind state for _PROBE_BLIND_SECONDS (a failed probe, or
        HTTP 502 `image_not_read`); one WARN line when she was not blind before."""
        was_blind = self._vision_state == "blind"
        self._vision_state, self._vision_until = "blind", self._vision_clock() + _PROBE_BLIND_SECONDS
        if not was_blind:
            log.warning(
                "Image input is not seen by the model sent=%s got=%s next_check=%ds",
                sent,
                got,
                int(_PROBE_BLIND_SECONDS),
            )

    def _vision_fresh(self) -> bool:
        """True if a probe result holds now. Raises ImageNotSeen while a blind result holds."""
        if self._vision_state is None or self._vision_clock() >= self._vision_until:
            return False
        if self._vision_state == "blind":
            raise ImageNotSeen("the model does not see the image input")
        return True
