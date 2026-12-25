"""The types and the stream helpers that the model client and the model providers share.

`app/llm.py` (the client), `app/providers.py` and `app/reply_model.py` (the models that the client asks) all use
these names. They live here so that the client imports the providers and no provider imports the client:
no import cycle (`ops/import_layers.py`, `cycles()`).
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from .model_json import Refused, parse_arguments

log = logging.getLogger(__name__)

# Gets the whole text of a streamed answer after each part. Returns True when a bubble of the answer is on the screen:
# then no other model answers. Only the function that shows the text knows it: a text can wait for the end of its
# bubble, so a model that counts the text it gave stops the retry and the fallback too early.
OnText = Callable[[str], Awaitable[bool]]

# One random value for each process. OpenCode refuses a chat request with no `x-opencode-session`
# header (HTTP 400 `MissingSessionID`), and sends the requests of one session to the same backend (its
# prefix cache). The value holds no chat ID and no key, so it tells the provider nothing about a chat.
_OPENCODE_SESSION = uuid.uuid4().hex


#: The word in a header value of a provider that becomes the ID of this process.
SESSION_WORD = "{session}"


def session_headers(base_url: str, extra: Iterable[tuple[str, str]] = ()) -> dict[str, str]:
    """The extra headers of a request to a model endpoint. The built-in default: the `x-opencode-session`
    header for a host on `opencode.ai` or a subdomain of it, and no header for each other host. Then
    `extra`, the headers of the provider (checked by `model_settings.parse_headers`): a name of `extra`
    replaces the built-in header of the same name (in any case), and `{session}` in a value is the ID of
    this process."""
    host = (urlsplit((base_url or "").strip()).hostname or "").rstrip(".")
    found = {"x-opencode-session": _OPENCODE_SESSION} if host == "opencode.ai" or host.endswith(".opencode.ai") else {}
    extra = tuple(extra)
    if extra:
        names = {name.lower() for name, _value in extra}
        found = {name: value for name, value in found.items() if name.lower() not in names}
        found.update({name: value.replace(SESSION_WORD, _OPENCODE_SESSION) for name, value in extra})
    return found


TOKEN_COUNT_MAX = 2**31 - 1


class ReplyUsage(dict[str, int]):
    """Keep the four counters for callers, and distinguish absent counts from a reported zero for the ledger."""

    def __init__(
        self, prompt: Any, output: Any, *, cached: Any = None, written: Any = None,
        total: Any = None, thinking: Any = None, separate_cache: bool = False,
    ) -> None:
        self.reported = False

        def count(value: Any) -> int:
            if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= TOKEN_COUNT_MAX:
                self.reported = True
                return value
            return 0

        inputs = count(prompt)
        # Some chat endpoints include reasoning only in the total. Native Gemini reports it separately.
        outputs = max(count(output) + count(thinking), count(total) - inputs)
        reads = count(cached)
        writes = count(written)
        if not separate_cache:
            reads = min(reads, inputs)
            inputs -= reads
        super().__init__(input_tokens=inputs, output_tokens=outputs, cache_read=reads, cache_write=writes)


@dataclass(frozen=True)
class UsePlan:
    """The models of one use, in their order. A model is an object of `app/providers.py` (one provider
    and one model name; `answer_with_tools` asks it one time).

    1. `first`: the models before the primary; a failure goes on to the next one.
    2. The primary (`primary`; its model name is `model`, "" for LLM_MODEL), with its retries and its cooldown.
    3. `second`: the models after the primary, asked when the primary failed or is in its cooldown.
    4. The fallback (`fallback`; its model name is `fallback_model`, "" for LLM_FALLBACK_MODEL).

    With `primary` False the use has only the models of `first`: when none of them answers, the call fails. A
    call that no model of `first` can answer (`LLMClient._route`: a reply with tools, for example) keeps the primary."""

    first: tuple[Any, ...] = ()
    second: tuple[Any, ...] = ()
    primary: bool = True
    fallback: bool = True
    model: str = ""
    fallback_model: str = ""

    @property
    def models(self) -> tuple[Any, ...]:
        return self.first + self.second


def sse_payload(line: str) -> dict[str, Any] | None:
    """One decoded server-sent-event frame. None when the line carries no JSON."""
    text = (line or "").strip()
    if not text or text.startswith(":"):
        return None
    if text.startswith("data:"):
        text = text[5:].strip()
    if not text or text == "[DONE]":
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def sse_done(line: str) -> bool:
    """True for the `data: [DONE]` frame that closes an OpenAI-style stream."""
    text = (line or "").strip()
    if text.startswith("data:"):
        text = text[5:].strip()
    return text == "[DONE]"


_TAGGED_THOUGHTS = re.compile(r"<think>.*?(?:</think>|\Z)", re.DOTALL)
# The start of one of the two tags at the end of a stream so far.
_CUT_TAG = re.compile(r"</?(?:t|th|thi|thin|think)?\Z")


def without_thoughts(text: str) -> str:
    """`text` without the thoughts of the model: some servers leave them in the answer, as `<think>...</think>`. An opening
    tag with no end takes all after it. A closing tag with no opening tag (the server removed it) takes all before it."""
    return _TAGGED_THOUGHTS.sub("", text).rpartition("</think>")[2]


class ThoughtsInText:
    """Tells which part of a stream of one model can go out now, from what the answers of the model showed before.

    A stream with only a closing tag starts as a stream with no tags does, and a text on the screen cannot be taken back.
    So the text of a stream waits for the closing tag, until one whole answer of the model had no such tag. After an
    answer with only a closing tag, each stream waits. A stream that has the thoughts in a field of their own never waits."""

    def __init__(self, clean: bool | None = None) -> None:
        # True: the text of the model has no closing tag without its opening tag. False: it has. None: no answer told it.
        self.clean = clean

    def learn(self, text: str, *, whole: bool) -> None:
        """Read the text of an answer. `whole`: the answer is complete, and the model could think in it."""
        if "</think>" in _TAGGED_THOUGHTS.sub("", text):
            self.clean = False
        elif whole and text and self.clean is None:
            self.clean = True

    def so_far(self, text: str, *, clean: bool = False) -> str:
        """The words of the answer in the `text` of a stream so far. `clean`: this stream has its thoughts in a field
        of their own, or the model does not think."""
        if "</think>" in text:
            # Also a stream that breaks later tells it.
            self.learn(text, whole=False)
        else:
            text = text.partition("<think>")[0] if self.clean or clean else ""
        return without_thoughts(_CUT_TAG.sub("", text))


class LLMError(Exception):
    """Raised when the provider refuses or fails a request."""


class NoMoney(LLMError):
    """The provider refused the request because the account of `model` has no money: only a top-up helps."""

    def __init__(self, message: str, model: str) -> None:
        super().__init__(message)
        self.model = model


class Picture(NamedTuple):
    """One image that a reply is about. `note` tells the model which message it belongs to; `url` is a data URL."""

    note: str
    url: str


def with_pictures(messages: list[dict[str, Any]], pictures: Sequence[Picture]) -> list[dict[str, Any]]:
    """`messages` with `pictures` in front of the text of the last user turn. The caller's list does not change."""
    at = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "user"), None)
    if not pictures or at is None:
        return messages
    content = messages[at].get("content")
    parts: list[dict[str, Any]] = []
    for picture in pictures:
        parts += [{"type": "text", "text": picture.note}, {"type": "image_url", "image_url": {"url": picture.url}}]
    parts += content if isinstance(content, list) else [{"type": "text", "text": str(content or "")}]
    return [*messages[:at], {**messages[at], "content": parts}, *messages[at + 1:]]


@dataclass(frozen=True)
class ToolCall:
    """One function call the model asked for (OpenAI-compatible `tool_calls`)."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


def parse_tool_calls(message: dict[str, Any]) -> list[ToolCall]:
    """Tool calls from a response message; malformed entries are dropped.

    Arguments arrive as a JSON string. One that does not parse to an object is
    skipped rather than guessed at, so a caller never runs a tool on
    arguments the model did not actually give.
    """
    calls: list[ToolCall] = []
    raw_calls = message.get("tool_calls")
    # Model output is untrusted: a value that is no list (a number, a text) is no call.
    for raw in raw_calls if isinstance(raw_calls, list) else []:
        if not isinstance(raw, dict):
            continue
        fn = raw.get("function")
        if not isinstance(fn, dict):
            continue
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        # A tool with no parameters (make_cocoa): some providers send null or no arguments, which is `{}`.
        # 1e999 parses to inf, and inf is written back as `Infinity`, which is not JSON: the next
        # request with this call in its history is refused. parse_arguments makes such a number
        # null, so the tool sees a missing value and gives its own refusal.
        args = parse_arguments(fn.get("arguments"))
        if isinstance(args, Refused):
            log.warning("Tool call dropped name=%s reason=arguments_%s", name, args.reason)
            continue
        calls.append(ToolCall(id=str(raw.get("id") or ""), name=name, arguments=args))
    return calls
