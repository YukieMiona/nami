"""The model for her direct replies, when it is not the primary model.

With `REPLY_PROVIDER=anthropic`, the answer of a direct reply (a member called her)
comes from the Anthropic Messages API, through the official `anthropic` SDK. Joins,
follow-ups, the tool rounds and all other uses keep the primary client of `app/llm.py`.
With `REPLY_MODEL_FOR=all` the scope is wider: a reply where she joins and a message that she
starts herself (a first message and its follow-up) go to this model also.

`LLMClient` calls `AnthropicReply.answer()` inside a `direct_reply()` scope. When the
answer fails (an API error, a timeout, a refusal, `max_tokens` before text, no text),
`answer()` raises `ReplyModelFailed` (an `LLMError`), and `LLMClient` sends the same
request on its usual path: the primary, then the fallback. When a failure comes after text
went to the chat, that text is the answer if it ends at the end of a sentence; else the
primary answers, and the streamer edits the bubble to the answer of the primary.

The SDK is imported only when the provider is built, so the bot and the suites run
without the package when the setting is off.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .config import REPLY_MODEL_STYLES
from .i18n import current_locale
from .llm_types import (
    LLMError,
    OnText,
    ReplyUsage,
    ThoughtsInText,
    ToolCall,
    cut_in_a_tag,
    session_headers,
)
from .model_json import Refused, parse_arguments
from .prompt_files import prompt_text, with_output_language
from .trace import text as trace_text
from .trace import trace

log = logging.getLogger(__name__)

EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_MODEL = "claude-haiku-5-5"
# The output limit of one answer. Thinking counts in it; a chat reply is far shorter.
MAX_TOKENS = 2000
# The image types that the Messages API accepts in a base64 block.
_IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})
_DATA_URL = re.compile(r"^data:([\w/+.-]+);base64,(.+)$", re.S)
# The first user turn when the history starts with her own line (the API wants a user turn first).
_EARLIER = "(earlier talk)"
EMPTY = "No answer from the reply model"


def push_errors() -> tuple[type[BaseException], ...]:
    """The errors of the stream callback: the Telegram errors of the streamer, and the store
    reads of its first bubble. Imported here: the suites that do not stream have no aiogram."""
    from .tg_errors import TELEGRAM_ERRORS

    return (*TELEGRAM_ERRORS, sqlite3.Error)


class ReplyModelFailed(LLMError):
    """The reply model gave no usable answer. `shown` is its text before the failure when a bubble
    of it is on the screen, else ""."""

    def __init__(self, message: str, *, usage: dict[str, int] | None = None, shown: str = "") -> None:
        super().__init__(message)
        self.usage = usage or {}
        self.shown = shown


@dataclass
class ReplyTotals:
    """The tokens of all answers of this provider (for the bench)."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    refusals: int = 0
    cut: int = 0
    errors: dict[str, int] = field(default_factory=dict)


_LOGGABLE_ERROR_KINDS = frozenset({
    "invalid_request_error", "authentication_error", "permission_error", "not_found_error",
    "request_too_large", "rate_limit_error", "api_error", "overloaded_error", "server_error",
    "rate_limit_exceeded", "model_not_found", "insufficient_quota", "context_length_exceeded",
    "INVALID_ARGUMENT", "NOT_FOUND", "PERMISSION_DENIED", "RESOURCE_EXHAUSTED", "UNAUTHENTICATED",
    "FAILED_PRECONDITION", "INTERNAL", "UNAVAILABLE", "DEADLINE_EXCEEDED",
})
# The most bytes of an error body that `error_kind` parses.
_ERROR_BODY_MAX = 16_384


def error_kind(body: Any) -> str:
    """The kind of error that a provider gives in the body of an HTTP error, or "".

    Anthropic and OpenAI give `error.type` (`invalid_request_error`), Gemini gives `error.status`
    (`RESOURCE_EXHAUSTED`). Even a single word can be chat text. Only known categories can enter the log."""
    if isinstance(body, (bytes, str)):
        # An error body is short; a long or deeply nested one is no error object (json.loads raises RecursionError).
        if len(body) > _ERROR_BODY_MAX:
            return ""
        try:
            body = json.loads(body)
        except (ValueError, RecursionError):
            return ""
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return ""
    for key in ("type", "status", "code"):
        value = error.get(key)
        if isinstance(value, str) and value in _LOGGABLE_ERROR_KINDS:
            return value
    return ""


def http_failure(status: int, kind: str) -> str:
    """The text of a `ReplyModelFailed` for an HTTP status: `HTTP 400 invalid_request_error from the reply model`."""
    return f"HTTP {status} {kind} from the reply model" if kind else f"HTTP {status} from the reply model"


def usage_of(message: Any) -> ReplyUsage:
    """The Messages API reports cache reads and writes separately from the input count."""
    usage = getattr(message, "usage", None)
    return ReplyUsage(
        getattr(usage, "input_tokens", None), getattr(usage, "output_tokens", None),
        cached=getattr(usage, "cache_read_input_tokens", None),
        written=getattr(usage, "cache_creation_input_tokens", None), separate_cache=True,
    )


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "") for part in content if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def _image_block(url: str) -> dict | None:
    match = _DATA_URL.match(url)
    if match:
        media = match.group(1).lower()
        if media not in _IMAGE_TYPES:
            log.warning("Image part left out of a reply request media_type=%s", media[:40])
            return None
        return {"type": "image", "source": {"type": "base64", "media_type": media, "data": match.group(2)}}
    if url.startswith(("https://", "http://")):
        return {"type": "image", "source": {"type": "url", "url": url}}
    log.warning("Image part left out of a reply request reason=unknown_url_form")
    return None


def _blocks(content: Any) -> list[dict]:
    """The content blocks of one message: text, and images (`image_url` parts of the chat format)."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content.strip() else []
    out: list[dict] = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and str(part.get("text") or "").strip():
            out.append({"type": "text", "text": str(part["text"])})
        elif part.get("type") == "image_url":
            image = part.get("image_url")
            url = str(image.get("url") or "") if isinstance(image, dict) else str(image or "")
            block = _image_block(url)
            if block is not None:
                out.append(block)
    return out


_VALID_ID = re.compile(r"^[A-Za-z0-9_-]+$")


class _Ids:
    """The tool ids of one conversation. The API wants a valid id (`[A-Za-z0-9_-]+`), unique in the
    whole conversation, and the same in a `tool_use` and its `tool_result`. A missing, foreign or
    repeated id gets a stable one (`toolu_h<n>`, a counter over the conversation)."""

    def __init__(self) -> None:
        self.used: set[str] = set()
        self.open: list[tuple[str, str]] = []  # (raw id, final id) of the calls with no result yet
        self.count = 0

    def call(self, raw: Any) -> str:
        raw = str(raw or "")
        final = raw
        if not _VALID_ID.match(final) or final in self.used:
            self.count += 1
            final = f"toolu_h{self.count}"
        self.used.add(final)
        self.open.append((raw, final))
        return final

    def result(self, raw: Any) -> str | None:
        """The final id for a result: the call with the same raw id, else the oldest call with no
        result. None: no call is open (the result is dropped)."""
        raw = str(raw or "")
        for i, (r, _final) in enumerate(self.open):
            if raw and r == raw:
                return self.open.pop(i)[1]
        return self.open.pop(0)[1] if self.open else None


def _tool_use_blocks(raw_calls: Any, ids: _Ids) -> list[dict]:
    """The `tool_use` blocks of an assistant message with `tool_calls` (chat format)."""
    out: list[dict] = []
    for raw in raw_calls if isinstance(raw_calls, list) else []:
        fn = raw.get("function") if isinstance(raw, dict) else None
        if not isinstance(fn, dict) or not str(fn.get("name") or "").strip():
            continue
        args = parse_arguments(fn.get("arguments"))
        out.append({"type": "tool_use", "id": ids.call(raw.get("id")), "name": str(fn["name"]),
                    "input": {} if isinstance(args, Refused) else args})
    return out


def to_tools(tools: list[dict]) -> list[dict]:
    """Map the tool schemas of the chat format (`{"type":"function","function":{...}}`) to the
    Messages API (`{"name","description","input_schema"}`)."""
    out: list[dict] = []
    for tool in tools:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(fn, dict) or not str(fn.get("name") or "").strip():
            continue
        schema = fn.get("parameters")
        out.append({
            "name": str(fn["name"]), "description": str(fn.get("description") or ""),
            "input_schema": schema if isinstance(schema, dict) else {"type": "object", "properties": {}},
        })
    return out


def _tool_calls(message: Any) -> list[ToolCall]:
    """The `tool_use` blocks of the response as the tool calls of the client. A block with no name,
    or an input that is not an object or has too many levels, is dropped (model output is untrusted)."""
    calls: list[ToolCall] = []
    for block in getattr(message, "content", None) or []:
        if getattr(block, "type", "") != "tool_use":
            continue
        name = getattr(block, "name", None)
        given = getattr(block, "input", None)
        args = parse_arguments(given) if isinstance(given, dict) else None
        if not isinstance(name, str) or not name.strip() or not isinstance(args, dict):
            log.warning("Tool call dropped reason=bad_tool_use_block")
            continue
        calls.append(ToolCall(id=str(getattr(block, "id", "") or f"toolu_{uuid.uuid4().hex[:16]}"), name=name, arguments=args))
    return calls


def to_messages_api(messages: list[dict]) -> tuple[list[dict], list[dict]]:
    """Map chat-format messages to (`system`, `messages`) of the Messages API.

    The system messages at the head become the system blocks. The first system message is split
    after its stable part (`stable_chars` of a `system_prompt.SystemPrompt`: the persona, which does not
    change between replies), and only that part gets `cache_control`; the roster, the memories and
    the scene after it are not in the cached prefix. A system message after the head becomes user text at its place. Turns of the
    same role are merged. The first turn is a user turn. A last turn of hers cannot be sent
    (these models refuse a prefill): `ReplyModelFailed`.
    """
    system: list[dict] = []
    turns: list[dict] = []
    ids = _Ids()
    head = True
    for message in messages:
        role = str(message.get("role") or "")
        content = message.get("content")
        if role == "system":
            text = _text_of(content)
            if not text.strip():
                continue
            if head:
                stable = getattr(content, "stable_chars", 0) if not system else 0
                if isinstance(stable, int) and 0 < stable < len(text) and text[:stable].strip():
                    system.append({"type": "text", "text": text[:stable]})
                    text = text[stable:]
                    if not text.strip():
                        continue
                system.append({"type": "text", "text": text})
                continue
            role, content = "user", text
        head = False
        if role == "tool":
            # The result of a tool call (a world visit): a `tool_result` block of a user turn.
            use_id = ids.result(message.get("tool_call_id"))
            if use_id is None:
                log.warning("Tool result left out of a reply request reason=no_open_call")
                continue
            blocks = [{"type": "tool_result", "tool_use_id": use_id, "content": _text_of(content) or "(no result)"}]
            role = "user"
        elif role in ("user", "assistant"):
            blocks = _blocks(content)
            if role == "assistant":
                blocks += _tool_use_blocks(message.get("tool_calls"), ids)
        else:
            continue
        if not blocks:
            continue
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"].extend(blocks)
        else:
            turns.append({"role": role, "content": blocks})
    if not turns:
        raise ReplyModelFailed("No user turn for the reply model")
    if turns[0]["role"] != "user":
        turns.insert(0, {"role": "user", "content": [{"type": "text", "text": _EARLIER}]})
    if turns[-1]["role"] != "user":
        raise ReplyModelFailed("The last turn is not a user turn")
    if system:
        system[0]["cache_control"] = {"type": "ephemeral"}
    return system, turns


JSON_RULE = "Answer with one JSON object only. No text before or after it."


def style_prompt(name: str, locale: str) -> str:
    """The style prompt of REPLY_MODEL_STYLE `name`, with its output-language line; "" for no style
    ("off" or an empty name).

    A name that is not in REPLY_MODEL_STYLES, or a file that is missing or empty, gives "" and a WARN line.
    """
    if not name or name == "off":
        return ""
    text = prompt_text("en", f"reply_style_{name}.txt") if name in REPLY_MODEL_STYLES else None
    if not text or not text.strip():
        log.warning("Reply style not used style=%s reason=no_prompt_file", name[:40])
        return ""
    return with_output_language(text.strip(), locale, "your reply", follow_chat=True)


_FENCE = re.compile(r"^```[A-Za-z]*\s*(.*?)\s*```$", re.S)


def strip_fence(text: str) -> str:
    """The text without a ```json fence around it."""
    match = _FENCE.match(text.strip())
    return match.group(1).strip() if match else text


def _answer_text(message: Any) -> str:
    """Only the `text` blocks of the response; the other blocks (thinking) are not her answer."""
    parts = []
    for block in getattr(message, "content", None) or []:
        if getattr(block, "type", "") == "text" and isinstance(getattr(block, "text", None), str):
            parts.append(block.text)
    return "".join(parts)


# Tokens added to a caller's max_tokens for the model's thinking, which counts against the limit.
THINKING_ROOM = 1500


class AnthropicReply:
    """The direct-reply answer from the Anthropic Messages API."""

    reads_images = True

    def __init__(
        self,
        *,
        sdk: Any,
        api_key: str,
        model: str = DEFAULT_MODEL,
        effort: str = "low",
        timeout: float = 60.0,
        max_tokens: int = MAX_TOKENS,
        client: Any = None,
        workspace_id: str = "",
        transport_error: type[BaseException] | None = None,
        style: str = "",
        base_url: str = "",
        headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self._sdk = sdk
        # REPLY_MODEL_STYLE: a style prompt as the first system block of a reply.
        self.style = style
        self.model = model or DEFAULT_MODEL
        self.effort = effort if effort in EFFORTS else "low"
        self._max_tokens = max_tokens
        # No retries in the SDK: a failed answer goes to the primary at once.
        # A key that is not scoped to a workspace needs the workspace in a header.
        # An endpoint on opencode.ai also needs its session header. `headers`: the headers of the
        # provider.
        extra = {**({"anthropic-workspace-id": workspace_id} if workspace_id else {}), **session_headers(base_url, headers)} or None
        # `base_url`: an endpoint in the Messages format that is not api.anthropic.com (a provider of
        # `app/providers.py`); with none the SDK uses its default.
        more = {"base_url": base_url} if base_url else {}
        if client is None:
            # The HTTP client of the SDK follows a redirect by default, with `x-api-key` and the headers of
            # the provider. `DefaultAsyncHttpxClient` keeps the connection limits of the SDK; a
            # redirect is then an `APIStatusError`, and the next model answers. `close` closes it.
            http = sdk.DefaultAsyncHttpxClient(timeout=float(timeout), follow_redirects=False)
            client = sdk.AsyncAnthropic(
                api_key=api_key, timeout=float(timeout), max_retries=0, default_headers=extra, http_client=http, **more
            )
        self._client = client
        self.totals = ReplyTotals()
        # The world calls count apart: the panel counts the direct replies only.
        self.world_totals = ReplyTotals()
        # The API of Anthropic gives the thoughts in blocks of their own. Another server can leave them in the text.
        self.thoughts = ThoughtsInText(clean=None if base_url else True)
        if transport_error is None:
            # The HTTP library of the SDK: its errors while a streamed body is read are not
            # wrapped by the SDK (ReadError, RemoteProtocolError, ReadTimeout).
            import httpx2

            transport_error = httpx2.HTTPError
        # The errors of the SDK and of its HTTP library (AGENTS.md rule 3). `APIError` is the
        # base of APIStatusError, APIConnectionError, APITimeoutError and
        # APIResponseValidationError.
        self._api_errors: tuple[type[BaseException], ...] = (sdk.APIError, transport_error)

    async def aclose(self) -> None:
        """Close the connections of the SDK client (`LLMClient.aclose` calls it)."""
        close = getattr(self._client, "close", None)
        if callable(close):
            await close()

    def _params(
        self, messages: list[dict], limit: float, tools: list[dict] | None = None,
        max_tokens: int | None = None, json_mode: bool = False, world: bool = False,
    ) -> dict[str, Any]:
        system, turns = to_messages_api(messages)
        params: dict[str, Any] = {
            "model": self.model,
            # A caller's limit is for the visible answer; thinking is on and counts too (a world round of
            # 500 tokens hit max_tokens), so it gets THINKING_ROOM on top.
            "max_tokens": (max_tokens + THINKING_ROOM) if max_tokens else self._max_tokens,
            "messages": turns,
            # The time of each read of this request (the image limit for a request with an image).
            "timeout": limit,
            # No temperature, top_p or thinking: these models refuse them; effort sets the depth.
            "output_config": {"effort": self.effort},
        }
        if json_mode:
            system = [*system, {"type": "text", "text": JSON_RULE}]
        elif self.style not in ("", "off") and not world:
            # Only for a reply: a world call and a JSON call keep their own form. Before the persona:
            # as a block after it, Haiku wrote its plan as a bubble in 3 of 46 bench replies;
            # before it, in 0 of 45. The style text does not change, so the cached prefix stays the same.
            style = style_prompt(self.style, current_locale())
            if style:
                system = [{"type": "text", "text": style}, *system]
                trace("reply", "reply style added", style=self.style, chars=len(style))
        if system:
            params["system"] = system
        mapped = to_tools(tools) if tools else []
        if mapped:
            params["tools"] = mapped
        return params

    def _note(self, usage: dict[str, int], world: bool = False) -> None:
        totals = self.world_totals if world else self.totals
        totals.calls += 1
        totals.input_tokens += usage.get("input_tokens", 0)
        totals.output_tokens += usage.get("output_tokens", 0)
        totals.cache_read += usage.get("cache_read", 0)
        totals.cache_write += usage.get("cache_write", 0)

    def _fail(self, reason: str, world: bool = False) -> None:
        totals = self.world_totals if world else self.totals
        totals.errors[reason] = totals.errors.get(reason, 0) + 1

    async def answer(
        self,
        messages: list[dict],
        *,
        limit: float,
        on_text: OnText | None = None,
    ) -> tuple[str, dict[str, int]]:
        """The answer text and its usage. `limit`: the seconds for the whole call.

        Each failure raises `ReplyModelFailed`.
        """
        text, _calls, usage = await self.answer_with_tools(messages, None, limit=limit, on_text=on_text)
        return text, usage

    async def answer_with_tools(
        self,
        messages: list[dict],
        tools: list[dict] | None,
        *,
        limit: float,
        on_text: OnText | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
        world: bool = False,
    ) -> tuple[str, list[ToolCall], dict[str, int]]:
        """The text, the tool calls and the usage of one round (a world visit). With `tools`, a
        response with calls and no text is an answer; with none, no text is a failure."""
        params = self._params(messages, limit, tools, max_tokens, json_mode, world)
        started = time.monotonic()
        shown = last = ""
        on_screen = False
        clean = self.thoughts.clean
        try:
            async with asyncio.timeout(max(0.01, limit)):
                if on_text is None:
                    message = await self._client.messages.create(**params)
                else:
                    chat_errors = push_errors()
                    pieces: list[str] = []
                    async with self._client.messages.stream(**params) as stream:
                        async for piece in stream.text_stream:
                            if not isinstance(piece, str) or not piece:
                                continue
                            pieces.append(piece)
                            raw = "".join(pieces)
                            text = self.thoughts.so_far(raw, clean=clean).strip()
                            if text and text != last:
                                last = text
                                try:
                                    on_screen = await on_text(text)
                                except chat_errors as exc:
                                    # As the push of the primary stream (llm.py): the chat can refuse an
                                    # edit, and the answer still goes on and is sent at the end.
                                    log.warning("Stream push to the chat failed error=%s", type(exc).__name__)
                            # The text to keep when the stream fails now: none when it was a thought, or can be one.
                            shown = text if on_screen and not cut_in_a_tag(raw) else ""
                        message = await stream.get_final_message()
        except TimeoutError as exc:
            self._fail("timeout", world)
            raise ReplyModelFailed(f"Attempt timeout after {limit:.0f} s", shown=shown) from exc
        except self._api_errors as exc:
            status = getattr(exc, "status_code", None)
            reason = f"http_{status}" if isinstance(status, int) else type(exc).__name__
            self._fail(reason, world)
            if isinstance(status, int):
                kind = error_kind(getattr(exc, "body", None))
                # The message of the provider can quote the request: a debug line, as chat text.
                trace("reply", "reply model refused", status=status, kind=kind,
                      message=trace_text(str(getattr(exc, "message", "") or "")))
                text = http_failure(status, kind)
            else:
                text = f"Attempt failed: {type(exc).__name__}"
            raise ReplyModelFailed(text, shown=shown) from exc
        usage = usage_of(message)
        self._note(usage, world)
        stop = getattr(message, "stop_reason", None)
        text = self.thoughts.words(
            _answer_text(message), complete=stop in ("end_turn", "tool_use", "stop_sequence"), clean=clean, json_mode=json_mode,
        )
        took = int((time.monotonic() - started) * 1000)
        if stop == "refusal":
            (self.world_totals if world else self.totals).refusals += 1
            details = getattr(message, "stop_details", None)
            category = getattr(details, "category", None)
            log.warning(
                "Reply model refused model=%s category=%s took=%d ms",
                self.model, str(category or "none")[:40], took,
            )
            raise ReplyModelFailed("Reply model refused the request", usage=usage, shown=shown)
        calls = _tool_calls(message) if tools else []
        if stop == "max_tokens" and not calls:
            (self.world_totals if world else self.totals).cut += 1
            log.warning(
                "Reply model hit max_tokens=%d model=%s chars=%d", max_tokens or self._max_tokens, self.model, len(text),
            )
            raise ReplyModelFailed("Reply model hit max_tokens", usage=usage, shown=shown)
        if stop == "max_tokens":
            # The complete tool calls it got are used; text before a cut is not a whole answer.
            log.warning("Reply model hit max_tokens model=%s calls=%d; the complete calls are used", self.model, len(calls))
            text = ""
        if json_mode:
            text = strip_fence(text)
        if not text and not calls:
            self._fail("empty", world)
            raise ReplyModelFailed(EMPTY, usage=usage, shown=shown)
        return text, calls, usage


def model_orders(settings: Any) -> dict[str, str]:
    """The uses of the reply model and the order of each, for `LLMClient.set_reply_model`: `reply`
    with REPLY_PROVIDER=anthropic (order REPLY_MODEL_ORDER), `world` with WORLD_MODEL_PROVIDER=anthropic
    (order WORLD_MODEL_ORDER). A use with no provider is not in it: the primary answers its calls."""
    orders: dict[str, str] = {}
    if settings.reply_provider == "anthropic":
        orders["reply"] = settings.reply_model_order
    if settings.world_model_provider == "anthropic":
        orders["world"] = settings.world_model_order
    return orders


def build_reply_model(
    settings: Any, *, sdk: Any = None, transport_error: type[BaseException] | None = None,
) -> AnthropicReply | None:
    """The reply model of the settings, or None (the primary answers the direct replies).

    With `REPLY_PROVIDER=anthropic` and the SDK not installed, an ERROR line tells it and the
    primary answers. `sdk` and `transport_error` (the base error of its HTTP library) are for tests.
    """
    provider = str(getattr(settings, "reply_provider", "") or "").strip().lower()
    world = str(getattr(settings, "world_model_provider", "") or "").strip().lower()
    # One object for both uses; `model_orders` gives the uses and their orders to `LLMClient.set_reply_model`.
    if provider != "anthropic" and world != "anthropic":
        return None
    key = str(getattr(settings, "anthropic_api_key", "") or "").strip()
    if not key:
        log.error("Reply model not used provider=anthropic reason=no_ANTHROPIC_API_KEY")
        return None
    if sdk is None:
        try:
            import anthropic as sdk
            import httpx2
        except ImportError:
            log.error("Reply model not used provider=anthropic reason=sdk_not_installed")
            return None
        transport_error = httpx2.HTTPError
    model = str(getattr(settings, "reply_model", "") or "").strip() or DEFAULT_MODEL
    effort = str(getattr(settings, "reply_effort", "") or "low").strip().lower()
    reply = AnthropicReply(
        sdk=sdk, api_key=key, model=model, effort=effort, timeout=float(getattr(settings, "llm_timeout", 60.0)),
        workspace_id=str(getattr(settings, "anthropic_workspace_id", "") or "").strip(),
        transport_error=transport_error,
        style=str(getattr(settings, "reply_model_style", "") or "").strip().lower(),
    )
    log.info(
        "Reply model on provider=anthropic model=%s effort=%s style=%s",
        reply.model, reply.effort, reply.style or "off",
    )
    return reply
