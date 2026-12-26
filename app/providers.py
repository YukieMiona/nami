"""Model providers in four API formats, behind one interface.

A provider is a named model endpoint: a format, a base URL and a key. A model of a provider
(`Model`) answers one request one time, with no retry:

    text, calls, usage = await model.answer_with_tools(messages, tools, limit=..., on_text=...)

- `messages` and `tools` have the chat-completions form, as in the rest of the bot. An image is
  an `image_url` part of a user message.
- `on_text`: the answer is streamed, and `on_text` gets the whole text of now for each part
  (`llm_types.OnText`).
- `usage` has `input_tokens`, `output_tokens`, `cache_read` and `cache_write`.
- Each failure is `reply_model.ReplyModelFailed` (an `LLMError`), with `shown`, its text when
  a bubble of it is on the screen: a timeout, an HTTP status, a transport error, a refusal, `max_tokens`
  before the answer, no text. The texts of these errors hold no part of a body.

`LLMClient` asks the models of a `UsePlan` (`app/llm.py`) through this interface, before or after
its primary. The formats:

- `openai-chat`: `POST <base>/chat/completions` (`OpenAIChatModel`, httpx).
- `openai-responses`: `POST <base>/responses` (`OpenAIResponsesModel`, httpx).
- `anthropic-messages`: the Messages API (`reply_model.AnthropicReply`, the `anthropic` SDK that
  the reply model uses; the SDK is not imported when no provider has this format).
- `gemini-generate`: the native Gemini API, `POST <base>/models/<model>:generateContent`
  (`GeminiGenerateModel`, httpx). Its usage has the cached and the thinking tokens, which the
  chat-completions endpoint of Gemini does not give.

`model_names()` gives the model list of the provider (`GET <base>/models`; the SDK for the
Messages format). No request goes to a provider that the owner did not configure.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from .llm_types import (
    OnText,
    ReplyUsage,
    ThoughtsInText,
    ToolCall,
    UsePlan,
    chat_ended,
    cut_in_a_tag,
    parse_tool_calls,
    session_headers,
    sse_done,
    sse_payload,
)
from .model_json import Refused, parse_arguments
from .model_settings import (
    ANTHROPIC,
    ANTHROPIC_MESSAGES,
    FALLBACK,
    FORMATS,
    GEMINI_GENERATE,
    OPENAI_CHAT,
    OPENAI_RESPONSES,
    PRIMARY,
    USES,
    Entry,
    NotValid,
    all_providers,
    default_order,
    parse_order,
    provider_lists,
    refused_app_providers,
)
from .reply_model import (
    DEFAULT_MODEL,
    EMPTY,
    JSON_RULE,
    MAX_TOKENS,
    THINKING_ROOM,
    AnthropicReply,
    ReplyModelFailed,
    ReplyTotals,
    build_reply_model,
    error_kind,
    http_failure,
    model_orders,
    push_errors,
    strip_fence,
)
from .trace import text as trace_text
from .trace import trace

log = logging.getLogger(__name__)

# The most model names that a list gives, and the most characters of one name.
MODEL_LIST_MAX = 500
MODEL_NAME_MAX = 120
# The most bytes of a model list that are read (500 names of 120 characters with their other fields fit).
MODEL_LIST_BYTES = 1024 * 1024
_STREAM_ENDED_EARLY = "Reply model stream ended early"
_NOT_JSON = "Reply model gave an answer that is not JSON"


@dataclass(frozen=True)
class Provider:
    """One model endpoint. `key` is the value of the key (from the environment); it is in no log
    line and in no answer of the control API. `model`: the model name when a plan gives none."""

    name: str
    format: str
    base_url: str = ""
    key: str = ""
    model: str = ""
    # The headers of the provider: (name, value) pairs; not secret.
    headers: tuple[tuple[str, str], ...] = ()

    def __repr__(self) -> str:
        return f"Provider(name={self.name!r}, format={self.format!r}, key={'set' if self.key else 'none'})"


class _Status(Exception):
    """An HTTP status that is not 200, and the body of the answer."""

    def __init__(self, status: int, body: bytes = b"") -> None:
        super().__init__(f"status {status}")
        self.status = status
        self.body = body


def _content_text(content: Any) -> str:
    """The text of a message content: a text, or the text parts of a list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part["text"] for part in content
            if isinstance(part, dict) and part.get("type") in ("text", "output_text") and isinstance(part.get("text"), str)
        )
    return ""


def names_of(data: Any) -> list[str]:
    """The model names of a `GET /models` answer (`{"data": [{"id": ...}]}`): each `id` that is a
    short printable text, in the order of the answer, one time each."""
    rows = data.get("data") if isinstance(data, dict) else None
    names: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        name = row.get("id") if isinstance(row, dict) else None
        if not isinstance(name, str) or not name.strip() or len(name) > MODEL_NAME_MAX or not name.isprintable():
            continue
        if name not in names:
            names.append(name)
        if len(names) >= MODEL_LIST_MAX:
            break
    return names


@dataclass
class _Answer:
    text: str = ""
    calls: list[ToolCall] | None = None
    usage: dict[str, int] | None = None
    # "": an answer. "max_tokens": cut by the output limit. "refusal": the model refused.
    stop: str = ""
    # As in `ThoughtsInText.words`: does the server tell that the model itself ended the answer?
    complete: bool | None = False


class _HttpModel:
    """One model of a provider with an HTTP API (an OpenAI format, or the Gemini format). A subclass gives
    the path, the key header, the payload, the reader of a stream, the parser of an answer and of a model list."""

    format = ""
    path = ""
    models_path = "/models"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 60.0,
        max_tokens: int = MAX_TOKENS,
        provider: str = "",
        effort: str | None = "",
        client: httpx.AsyncClient | None = None,
        headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self.model = model
        self.provider = provider
        # "" sends no effort field. None (the primary with LLM_REASONING_FIELDS=false): no field for reasoning.
        self.effort = effort
        self._max_tokens = max_tokens
        self._client = client if client is not None else httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(float(timeout), connect=15.0),
            headers={**self._key_header(api_key), "Content-Type": "application/json", **session_headers(base_url, headers)},
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
        )
        self.totals = ReplyTotals()
        # The calls that are no reply count apart, as for the reply model.
        self.world_totals = ReplyTotals()
        # What the answers showed about thoughts in their text. `LLMClient` uses it too, for the primary and the fallback.
        self.thoughts = ThoughtsInText()

    @property
    def client(self) -> httpx.AsyncClient:
        """The connection, with the key and the headers of the provider."""
        return self._client

    async def aclose(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------ the format

    def _key_header(self, api_key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {api_key}"}

    def _path(self, stream: bool) -> str:
        return self.path

    def _names(self, data: Any) -> list[str]:
        return names_of(data)

    def payload(self, messages: list[dict], tools: list[dict] | None, limit: int, json_mode: bool, stream: bool) -> dict:
        raise NotImplementedError

    def _reader(self) -> Any:
        raise NotImplementedError

    def _parse(self, data: Any, tools: list[dict] | None) -> _Answer:
        raise NotImplementedError

    # ------------------------------------------------------------------ one request

    def _fail(self, reason: str, world: bool) -> None:
        totals = self.world_totals if world else self.totals
        totals.errors[reason] = totals.errors.get(reason, 0) + 1

    async def model_names(self, *, limit: float = 15.0) -> list[str]:
        """The model names of the provider (`GET <base>/models`). Raises ReplyModelFailed."""
        try:
            async with asyncio.timeout(max(0.01, limit)):
                # The body is read in parts, and not more than MODEL_LIST_BYTES of it.
                body = bytearray()
                timeout = httpx.Timeout(limit, connect=min(15.0, limit))
                async with self._client.stream("GET", self.models_path, timeout=timeout) as resp:
                    status = resp.status_code
                    if status == 200:
                        async for part in resp.aiter_bytes():
                            body += part
                            if len(body) > MODEL_LIST_BYTES:
                                raise ReplyModelFailed(f"Reply model list has more than {MODEL_LIST_BYTES} bytes")
        except TimeoutError as exc:
            raise ReplyModelFailed(f"Attempt timeout after {limit:.0f} s") from exc
        except httpx.HTTPError as exc:
            raise ReplyModelFailed(f"Attempt failed: {type(exc).__name__}") from exc
        if status != 200:
            raise ReplyModelFailed(f"HTTP {status} from the model list")
        try:
            return self._names(json.loads(body))
        except (ValueError, RecursionError) as exc:  # RecursionError: a body of many nested brackets
            raise ReplyModelFailed(_NOT_JSON) from exc

    async def answer(
        self, messages: list[dict], *, limit: float, on_text: OnText | None = None,
    ) -> tuple[str, dict[str, int]]:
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
        """The text, the tool calls and the usage of one request. With `tools`, an answer with calls
        and no text is an answer; with none, no text is a failure (`ReplyModelFailed`)."""
        # The limit of a caller is for the visible answer; a thinking model counts its thinking in
        # the limit, so it gets THINKING_ROOM on top (as the reply model).
        out_limit = (max_tokens + THINKING_ROOM) if max_tokens else self._max_tokens
        payload = self.payload(messages, tools, out_limit, json_mode, on_text is not None)
        path = self._path(on_text is not None)
        timeout = httpx.Timeout(limit, connect=min(15.0, max(0.01, limit)))
        started = time.monotonic()
        shown = last = ""
        on_screen = False
        clean = self.thoughts.clean
        try:
            async with asyncio.timeout(max(0.01, limit)):
                if on_text is None:
                    resp = await self._client.post(path, json=payload, timeout=timeout)
                    if resp.status_code != 200:
                        raise _Status(resp.status_code, resp.content)
                    data = resp.json()
                else:
                    chat_errors = push_errors()
                    reader = self._reader()
                    async with self._client.stream("POST", path, json=payload, timeout=timeout) as resp:
                        if resp.status_code != 200:
                            raise _Status(resp.status_code, await resp.aread())
                        async for line in resp.aiter_lines():
                            if not reader.feed(line):
                                continue
                            raw = reader.text()
                            clean = reader.own_field or clean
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
                    data = reader.data()
                    if data is None:
                        self._fail("stream_ended_early", world)
                        raise ReplyModelFailed(_STREAM_ENDED_EARLY, shown=shown)
        except TimeoutError as exc:
            self._fail("timeout", world)
            raise ReplyModelFailed(f"Attempt timeout after {limit:.0f} s", shown=shown) from exc
        except _Status as exc:
            self._fail(f"http_{exc.status}", world)
            kind = error_kind(exc.body)
            # The body can quote the request: a debug line, as chat text.
            trace("reply", "reply model refused", status=exc.status, kind=kind,
                  message=trace_text(exc.body.decode("utf-8", "replace")))
            raise ReplyModelFailed(http_failure(exc.status, kind), shown=shown) from exc
        except httpx.HTTPError as exc:
            self._fail(type(exc).__name__, world)
            raise ReplyModelFailed(f"Attempt failed: {type(exc).__name__}", shown=shown) from exc
        except ValueError as exc:
            # The body of a 200 answer is not JSON.
            self._fail("not_json", world)
            raise ReplyModelFailed(_NOT_JSON, shown=shown) from exc
        answer = self._parse(data, tools)
        usage = answer.usage or {}
        totals = self.world_totals if world else self.totals
        totals.calls += 1
        totals.input_tokens += usage.get("input_tokens", 0)
        totals.output_tokens += usage.get("output_tokens", 0)
        totals.cache_read += usage.get("cache_read", 0)
        took = int((time.monotonic() - started) * 1000)
        text = self.thoughts.words(answer.text, complete=answer.complete, clean=clean, json_mode=json_mode)
        calls = (answer.calls or []) if tools else []
        if answer.stop == "refusal":
            totals.refusals += 1
            log.warning("Reply model refused model=%s category=none took=%d ms", self.model, took)
            raise ReplyModelFailed("Reply model refused the request", usage=usage, shown=shown)
        if answer.stop == "max_tokens" and not calls:
            totals.cut += 1
            log.warning("Reply model hit max_tokens=%d model=%s chars=%d", out_limit, self.model, len(text))
            raise ReplyModelFailed("Reply model hit max_tokens", usage=usage, shown=shown)
        if answer.stop == "max_tokens":
            # The complete tool calls it got are used; text before a cut is not a whole answer.
            log.warning("Reply model hit max_tokens model=%s calls=%d; the complete calls are used", self.model, len(calls))
            text = ""
        if json_mode:
            text = strip_fence(text)
        if not text and not calls:
            self._fail("empty", world)
            raise ReplyModelFailed(EMPTY, usage=usage, shown=shown)
        return text, calls, usage


# ---------------------------------------------------------------------- chat completions


class _ChatStream:
    """The reader of a chat-completions stream: the text of now, and at the end the same data as an
    answer with no stream."""

    def __init__(self) -> None:
        # True: the thoughts come in a field of their own, so the text has none (also in the other readers).
        self.own_field = False
        self._pieces: list[str] = []
        self._calls: dict[int, dict[str, str]] = {}
        self._usage: Any = None
        self._finish: Any = None
        self._done = False
        self._failed = False

    def feed(self, line: str) -> bool:
        """Read one line. True when the text changed."""
        if sse_done(line):
            self._done = True
            return False
        chunk = sse_payload(line)
        if chunk is None:
            return False
        choices = chunk.get("choices")
        if "error" in chunk and not choices:
            self._failed = True
            return False
        if isinstance(chunk.get("usage"), dict):
            self._usage = chunk["usage"]
        changed = False
        for choice in choices if isinstance(choices, list) else []:
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason"):
                self._finish = choice["finish_reason"]
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            # vLLM calls the field `reasoning`; its older versions and other servers call it `reasoning_content`.
            self.own_field = self.own_field or bool(delta.get("reasoning_content") or delta.get("reasoning"))
            piece = delta.get("content")
            if isinstance(piece, str) and piece:
                self._pieces.append(piece)
                changed = True
            raw_calls = delta.get("tool_calls")
            for raw in raw_calls if isinstance(raw_calls, list) else []:
                self._call_part(raw)
        return changed

    def _call_part(self, raw: Any) -> None:
        """One part of a tool call: the id and the name come one time, the arguments in pieces."""
        if not isinstance(raw, dict):
            return
        index = raw.get("index")
        if not isinstance(index, int) or isinstance(index, bool):
            # Some servers send no index. A part with an id starts a call; a part with none (more
            # arguments) belongs to the newest call.
            starts = isinstance(raw.get("id"), str) and bool(raw["id"])
            index = len(self._calls) if starts or not self._calls else max(self._calls)
        call = self._calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
        if isinstance(raw.get("id"), str) and raw["id"]:
            call["id"] = raw["id"]
        fn = raw.get("function")
        if isinstance(fn, dict):
            if isinstance(fn.get("name"), str) and fn["name"]:
                call["name"] = fn["name"]
            if isinstance(fn.get("arguments"), str):
                call["arguments"] += fn["arguments"]

    def text(self) -> str:
        return "".join(self._pieces)

    def data(self) -> dict | None:
        """The answer in the form of a response with no stream; None when the stream did not end
        with a finish reason or `[DONE]`, or ended with an error event."""
        if self._failed or not (self._done or self._finish):
            return None
        message: dict[str, Any] = {"content": "".join(self._pieces)}
        if self._calls:
            message["tool_calls"] = [
                {"id": call["id"], "type": "function", "function": {"name": call["name"], "arguments": call["arguments"]}}
                for _index, call in sorted(self._calls.items())
            ]
        return {"choices": [{"message": message, "finish_reason": self._finish}], "usage": self._usage}


class OpenAIChatModel(_HttpModel):
    """One model of a provider in the chat-completions format (`POST <base>/chat/completions`)."""

    format = OPENAI_CHAT
    path = "/chat/completions"

    def named(self, model: str) -> OpenAIChatModel:
        """The model `model` (a name of a plan) on the same connection; "" keeps the name."""
        other = copy.copy(self)
        other.model = model or self.model
        return other

    def payload(
        self, messages: list[dict], tools: list[dict] | None, limit: int, json_mode: bool, stream: bool, *,
        temperature: float | None = None, penalty: float = 0.0, reasoning: dict[str, Any] | None = None,
    ) -> dict:
        """The body of a request. The three named values are for `LLMClient`: two fields that are not sent by default, and
        the reasoning fields of the LLM_* settings in the place of `reasoning_effort`."""
        payload: dict[str, Any] = {"model": self.model, "messages": messages, "max_tokens": limit}
        if temperature is not None:
            payload["temperature"] = temperature
        payload["stream"] = stream
        if self.effort and reasoning is None:
            payload["reasoning_effort"] = self.effort
        if stream:
            payload["stream_options"] = {"include_usage": True}
        payload.update(reasoning or {})
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        elif penalty:
            payload["frequency_penalty"] = penalty
        if tools:
            payload["tools"] = tools
        return payload

    def _reader(self) -> _ChatStream:
        return _ChatStream()

    def _parse(self, data: Any, tools: list[dict] | None) -> _Answer:
        choices = data.get("choices") if isinstance(data, dict) else None
        first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        message = first.get("message") if isinstance(first.get("message"), dict) else {}
        raw = data.get("usage") if isinstance(data, dict) else None
        raw = raw if isinstance(raw, dict) else {}
        details = raw.get("prompt_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else raw.get("prompt_cache_hit_tokens")
        usage = ReplyUsage(raw.get("prompt_tokens"), raw.get("completion_tokens"),
                           cached=cached, total=raw.get("total_tokens"))
        finish = first.get("finish_reason")
        stop = "max_tokens" if finish == "length" else "refusal" if finish == "content_filter" or message.get("refusal") else ""
        return _Answer(
            text=_content_text(message.get("content")),
            calls=parse_tool_calls(message) if tools else [], usage=usage, stop=stop, complete=chat_ended(finish),
        )


# ---------------------------------------------------------------------- responses


def to_responses_input(messages: list[dict]) -> tuple[str, list[dict]]:
    """Map chat-format messages to (`instructions`, `input`) of the Responses API.

    The system messages at the head are the instructions. A later system message stays a system
    item at its place. An `image_url` part is an `input_image`. A call of an assistant message is a
    `function_call` item, and a `tool` message is the `function_call_output` of the oldest call with
    the same id (or of the oldest call with no output); a result with no call is left out."""
    head: list[str] = []
    items: list[dict] = []
    open_calls: list[tuple[str, str]] = []  # (raw id, final id) of the calls with no output yet
    count = 0
    at_head = True
    for message in messages:
        role = str(message.get("role") or "")
        content = message.get("content")
        if role == "system":
            text = _content_text(content)
            if not text.strip():
                continue
            if at_head:
                head.append(text)
            else:
                items.append({"role": "system", "content": text})
            continue
        at_head = False
        if role == "tool":
            raw = str(message.get("tool_call_id") or "")
            found = next((i for i, (r, _f) in enumerate(open_calls) if raw and r == raw), 0 if open_calls else None)
            if found is None:
                log.warning("Tool result left out of a request reason=no_open_call")
                continue
            items.append({"type": "function_call_output", "call_id": open_calls.pop(found)[1],
                          "output": _content_text(content) or "(no result)"})
        elif role == "user":
            parts: list[dict] = []
            for part in content if isinstance(content, list) else [{"type": "text", "text": content}]:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text" and str(part.get("text") or "").strip():
                    parts.append({"type": "input_text", "text": str(part["text"])})
                elif part.get("type") == "image_url":
                    image = part.get("image_url")
                    url = str(image.get("url") or "") if isinstance(image, dict) else str(image or "")
                    if url:
                        parts.append({"type": "input_image", "image_url": url})
            if parts:
                items.append({"role": "user", "content": parts})
        elif role == "assistant":
            text = _content_text(content)
            if text.strip():
                items.append({"role": "assistant", "content": text})
            raw_calls = message.get("tool_calls")
            for raw_call in raw_calls if isinstance(raw_calls, list) else []:
                fn = raw_call.get("function") if isinstance(raw_call, dict) else None
                if not isinstance(fn, dict) or not str(fn.get("name") or "").strip():
                    continue
                raw_id = str(raw_call.get("id") or "")
                final = raw_id
                if not final or any(final == f for _r, f in open_calls):
                    count += 1
                    final = f"call_h{count}"
                open_calls.append((raw_id, final))
                arguments = fn.get("arguments")
                items.append({
                    "type": "function_call", "call_id": final, "name": str(fn["name"]),
                    "arguments": arguments if isinstance(arguments, str) and arguments.strip() else "{}",
                })
    return "\n\n".join(head), items


def to_responses_tools(tools: list[dict]) -> list[dict]:
    """Map the tool schemas of the chat format to the Responses API (the function fields at the top level)."""
    out: list[dict] = []
    for tool in tools:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(fn, dict) or not str(fn.get("name") or "").strip():
            continue
        schema = fn.get("parameters")
        out.append({
            "type": "function", "name": str(fn["name"]), "description": str(fn.get("description") or ""),
            "parameters": schema if isinstance(schema, dict) else {"type": "object", "properties": {}},
        })
    return out


class _ResponsesStream:
    """The reader of a Responses stream: the text of now from the `response.output_text.delta` events,
    and the whole response of the `response.completed` or `response.incomplete` event."""

    def __init__(self) -> None:
        self.own_field = False
        self._pieces: list[str] = []
        self._response: dict | None = None
        self._failed = False

    def feed(self, line: str) -> bool:
        event = sse_payload(line)
        if event is None:
            return False
        kind = event.get("type")
        if kind == "response.output_text.delta" and isinstance(event.get("delta"), str) and event["delta"]:
            self._pieces.append(event["delta"])
            return True
        if isinstance(kind, str) and kind.startswith("response.reasoning"):
            self.own_field = True
        elif kind in ("response.completed", "response.incomplete") and isinstance(event.get("response"), dict):
            self._response = event["response"]
        elif kind in ("response.failed", "error"):
            self._failed = True
        return False

    def text(self) -> str:
        return "".join(self._pieces)

    def data(self) -> dict | None:
        return None if self._failed else self._response


class OpenAIResponsesModel(_HttpModel):
    """One model of a provider in the format of the Responses API (`POST <base>/responses`)."""

    format = OPENAI_RESPONSES
    path = "/responses"

    def payload(self, messages: list[dict], tools: list[dict] | None, limit: int, json_mode: bool, stream: bool) -> dict:
        instructions, items = to_responses_input(messages)
        if not items:
            raise ReplyModelFailed("No user turn for the reply model")
        payload: dict[str, Any] = {"model": self.model, "input": items, "max_output_tokens": limit, "store": False}
        if self.effort:
            payload["reasoning"] = {"effort": self.effort}
        if json_mode:
            # The API takes the JSON format only when the input names JSON.
            instructions = f"{instructions}\n\n{JSON_RULE}" if instructions else JSON_RULE
            payload["text"] = {"format": {"type": "json_object"}}
        if instructions:
            payload["instructions"] = instructions
        if stream:
            payload["stream"] = True
        mapped = to_responses_tools(tools) if tools else []
        if mapped:
            payload["tools"] = mapped
        return payload

    def _reader(self) -> _ResponsesStream:
        return _ResponsesStream()

    def _parse(self, data: Any, tools: list[dict] | None) -> _Answer:
        data = data if isinstance(data, dict) else {}
        texts: list[str] = []
        calls: list[ToolCall] = []
        refused = False
        output = data.get("output")
        for item in output if isinstance(output, list) else []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "message":
                parts = item.get("content")
                for part in parts if isinstance(parts, list) else []:
                    if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(part.get("text"), str):
                        texts.append(part["text"])
                    elif isinstance(part, dict) and part.get("type") == "refusal":
                        refused = True
            elif item.get("type") == "function_call" and tools:
                name = item.get("name")
                args = parse_arguments(item.get("arguments"))
                if not isinstance(name, str) or not name.strip() or isinstance(args, Refused):
                    log.warning("Tool call dropped reason=bad_function_call_item")
                    continue
                calls.append(ToolCall(id=str(item.get("call_id") or item.get("id") or ""), name=name.strip(), arguments=args))
        raw = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        details = raw.get("input_tokens_details")
        usage = ReplyUsage(raw.get("input_tokens"), raw.get("output_tokens"),
                           cached=details.get("cached_tokens") if isinstance(details, dict) else None)
        stop = ""
        if data.get("status") == "incomplete":
            details = data.get("incomplete_details")
            reason = details.get("reason") if isinstance(details, dict) else None
            stop = "refusal" if reason == "content_filter" else "max_tokens"
        if refused and not texts:
            stop = "refusal"
        return _Answer(text="".join(texts), calls=calls, usage=usage, stop=stop, complete=data.get("status") == "completed")


# ---------------------------------------------------------------------- the Gemini API


# The thought signature that the Gemini API takes for a call that it did not give (a call of another model
# in the history, or a call whose signature is gone): a Gemini 3 model refuses a call of the current turn
# with no signature.
_NO_SIGNATURE = "skip_thought_signature_validator"
# The most calls whose thought signature one model keeps for the next round, and the most characters of one.
_SIGNATURES_MAX = 256
_SIGNATURE_CHARS = 65536
_CALL_ID_CHARS = 64
# The finish reasons of a candidate that are a refusal.
_GEMINI_REFUSALS = frozenset({"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY"})
# The effort of an entry as a Gemini thinking level. "none" (and no effort) sends no field: some models
# refuse a level that they do not know, as `minimal`.
_THINKING_LEVELS = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}
_DATA_URL = re.compile(r"data:([A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)")


def _gemini_user_parts(content: Any) -> list[dict]:
    """The text parts and the image parts of a user message. An image is an `inlineData` part; the API reads
    no image address, so an image that is not a `data:` URL is left out with one WARN line."""
    parts: list[dict] = []
    for part in content if isinstance(content, list) else [{"type": "text", "text": content}]:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and isinstance(part.get("text"), str) and part["text"].strip():
            parts.append({"text": part["text"]})
        elif part.get("type") == "image_url":
            image = part.get("image_url")
            url = str(image.get("url") or "") if isinstance(image, dict) else str(image or "")
            found = _DATA_URL.fullmatch(url)
            if found:
                parts.append({"inlineData": {"mimeType": found[1], "data": re.sub(r"\s", "", found[2])}})
            elif url:
                log.warning("Image left out of a request format=%s reason=not_a_data_url", GEMINI_GENERATE)
    return parts


def to_gemini_contents(messages: list[dict], calls: Mapping[str, tuple[str, str]] | None = None) -> tuple[str, list[dict]]:
    """Map chat-format messages to (`systemInstruction` text, `contents`) of the Gemini API.

    The system messages at the head are the system instruction; a later system message is a user text at
    its place. An assistant message is a `model` content, its calls are `functionCall` parts, and a `tool`
    message is the `functionResponse` of the oldest call with the same id (or of the oldest call with no
    result); a result with no call is left out. `calls`: (thought signature, id of the API) of the calls that
    the model gave, by call id. The first call of a model content has its signature, or `_NO_SIGNATURE`.
    Two contents of the same role in a row are one content."""
    calls = calls or {}
    head: list[str] = []
    contents: list[dict] = []
    open_calls: list[tuple[str, str]] = []  # (call id, function name) of the calls with no result yet
    at_head = True

    def add(role: str, parts: list[dict]) -> None:
        if not parts:
            return
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})

    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "")
        content = message.get("content")
        if role == "system":
            text = _content_text(content)
            if not text.strip():
                continue
            if at_head:
                head.append(text)
            else:
                add("user", [{"text": text}])
            continue
        at_head = False
        if role == "tool":
            raw = str(message.get("tool_call_id") or "")
            found = next((i for i, (r, _n) in enumerate(open_calls) if raw and r == raw), 0 if open_calls else None)
            if found is None:
                log.warning("Tool result left out of a request reason=no_open_call")
                continue
            call_id, name = open_calls.pop(found)
            result: dict[str, Any] = {"name": name, "response": {"result": _content_text(content) or "(no result)"}}
            native = calls.get(call_id, ("", ""))[1]
            if native:
                result["id"] = native
            add("user", [{"functionResponse": result}])
        elif role == "user":
            add("user", _gemini_user_parts(content))
        elif role == "assistant":
            parts: list[dict] = []
            text = _content_text(content)
            if text.strip():
                parts.append({"text": text})
            first = True
            raw_calls = message.get("tool_calls")
            for raw_call in raw_calls if isinstance(raw_calls, list) else []:
                fn = raw_call.get("function") if isinstance(raw_call, dict) else None
                if not isinstance(fn, dict) or not str(fn.get("name") or "").strip():
                    continue
                name = str(fn["name"]).strip()
                args = parse_arguments(fn.get("arguments"))
                call_id = str(raw_call.get("id") or "")
                open_calls.append((call_id, name))
                signature, native = calls.get(call_id, ("", ""))
                call: dict[str, Any] = {"name": name, "args": {} if isinstance(args, Refused) else args}
                if native:
                    call["id"] = native
                part: dict[str, Any] = {"functionCall": call}
                if signature or first:
                    part["thoughtSignature"] = signature or _NO_SIGNATURE
                first = False
                parts.append(part)
            add("model", parts)
    return "\n\n".join(head), contents


def to_gemini_tools(tools: list[dict]) -> list[dict]:
    """Map the tool schemas of the chat format to Gemini function declarations. The schema goes as
    `parametersJsonSchema`, which takes JSON Schema as the chat format has it."""
    out: list[dict] = []
    for tool in tools:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(fn, dict) or not str(fn.get("name") or "").strip():
            continue
        declaration: dict[str, Any] = {"name": str(fn["name"]).strip(), "description": str(fn.get("description") or "")}
        schema = fn.get("parameters")
        if isinstance(schema, dict) and schema.get("properties"):
            declaration["parametersJsonSchema"] = schema
        out.append(declaration)
    return out


class _GeminiStream:
    """The reader of a Gemini stream (`alt=sse`): each event is a part of the answer. The text of now, and
    at the end one answer in the form of an answer with no stream."""

    def __init__(self) -> None:
        self.own_field = False
        self._parts: list[dict] = []
        self._pieces: list[str] = []
        self._finish: Any = None
        self._usage: Any = None
        self._feedback: Any = None
        self._failed = False

    def feed(self, line: str) -> bool:
        chunk = sse_payload(line)
        if chunk is None:
            return False
        if "error" in chunk:
            self._failed = True
            return False
        if isinstance(chunk.get("usageMetadata"), dict):
            self._usage = chunk["usageMetadata"]
            # The API counts the thoughts apart also when it does not send them.
            self.own_field = self.own_field or bool(self._usage.get("thoughtsTokenCount"))
        if isinstance(chunk.get("promptFeedback"), dict):
            self._feedback = chunk["promptFeedback"]
        candidates = chunk.get("candidates")
        first = candidates[0] if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict) else {}
        if first.get("finishReason"):
            self._finish = first["finishReason"]
        content = first.get("content") if isinstance(first.get("content"), dict) else {}
        parts = content.get("parts")
        changed = False
        for part in parts if isinstance(parts, list) else []:
            if not isinstance(part, dict):
                continue
            self._parts.append(part)
            if part.get("thought") is not True and isinstance(part.get("text"), str) and part["text"]:
                self._pieces.append(part["text"])
                changed = True
        return changed

    def text(self) -> str:
        return "".join(self._pieces)

    def data(self) -> dict | None:
        """None when the stream ended with an error event, or with no finish reason and no block."""
        blocked = isinstance(self._feedback, dict) and bool(self._feedback.get("blockReason"))
        if self._failed or not (self._finish or blocked):
            return None
        return {"candidates": [{"content": {"parts": self._parts}, "finishReason": self._finish}],
                "usageMetadata": self._usage, "promptFeedback": self._feedback}


class GeminiGenerateModel(_HttpModel):
    """One model of a provider in the native Gemini format (`POST <base>/models/<model>:generateContent`). The key goes in the `x-goog-api-key` header. The usage has the cached tokens
    (`cachedContentTokenCount`) and the thinking tokens (`thoughtsTokenCount`, billed as output).

    A Gemini 3 model gives a thought signature with a call, and refuses the next round when the call in the
    history has none. The model keeps the signature of each call that it gave (the newest `_SIGNATURES_MAX`),
    by call id, and puts it back on the call in the next request."""

    format = GEMINI_GENERATE
    reads_images = True
    models_path = "/models?pageSize=1000"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._calls: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._call_count = 0

    def _key_header(self, api_key: str) -> dict[str, str]:
        return {"x-goog-api-key": api_key}

    def _path(self, stream: bool) -> str:
        name = quote(self.model.removeprefix("models/"), safe="-._")
        return f"/models/{name}:streamGenerateContent?alt=sse" if stream else f"/models/{name}:generateContent"

    def _names(self, data: Any) -> list[str]:
        """The models of a Gemini model list (`{"models": [{"name": "models/<id>"}]}`) that can answer
        a `generateContent` request."""
        rows = data.get("models") if isinstance(data, dict) else None
        found: list[dict] = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            methods = row.get("supportedGenerationMethods")
            if isinstance(methods, list) and "generateContent" not in methods:
                continue
            name = row.get("name")
            found.append({"id": name.removeprefix("models/") if isinstance(name, str) else name})
        return names_of({"data": found})

    def payload(self, messages: list[dict], tools: list[dict] | None, limit: int, json_mode: bool, stream: bool) -> dict:
        system, contents = to_gemini_contents(messages, self._calls)
        if not contents:
            raise ReplyModelFailed("No user turn for the reply model")
        config: dict[str, Any] = {"maxOutputTokens": limit}
        level = _THINKING_LEVELS.get(self.effort)
        if level:
            config["thinkingConfig"] = {"thinkingLevel": level}
        declarations = to_gemini_tools(tools) if tools else []
        if json_mode and not declarations:
            # The API refuses a JSON answer type together with functions; with tools, `strip_fence` reads the JSON.
            config["responseMimeType"] = "application/json"
        payload: dict[str, Any] = {"contents": contents, "generationConfig": config}
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        if declarations:
            payload["tools"] = [{"functionDeclarations": declarations}]
        return payload

    def _reader(self) -> _GeminiStream:
        return _GeminiStream()

    def _keep_call(self, native: Any, signature: Any) -> str:
        """The call id of a call that the model gave (its own id, else a new one), with its signature kept."""
        self._call_count += 1
        native = native if isinstance(native, str) and native.isprintable() and 0 < len(native) <= _CALL_ID_CHARS else ""
        call_id = native or f"gcall_{self._call_count}"
        kept = signature if isinstance(signature, str) and 0 < len(signature) <= _SIGNATURE_CHARS else ""
        self._calls[call_id] = (kept, native)
        self._calls.move_to_end(call_id)
        while len(self._calls) > _SIGNATURES_MAX:
            self._calls.popitem(last=False)
        return call_id

    def _parse(self, data: Any, tools: list[dict] | None) -> _Answer:
        data = data if isinstance(data, dict) else {}
        candidates = data.get("candidates")
        first = candidates[0] if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict) else {}
        content = first.get("content") if isinstance(first.get("content"), dict) else {}
        parts = content.get("parts")
        texts: list[str] = []
        calls: list[ToolCall] = []
        for part in parts if isinstance(parts, list) else []:
            if not isinstance(part, dict) or part.get("thought") is True:
                continue
            if isinstance(part.get("text"), str):
                texts.append(part["text"])
            call = part.get("functionCall")
            if isinstance(call, dict) and tools:
                name = call.get("name")
                args = parse_arguments(call.get("args"))
                if not isinstance(name, str) or not name.strip() or isinstance(args, Refused):
                    log.warning("Tool call dropped reason=bad_function_call_part")
                    continue
                calls.append(ToolCall(id=self._keep_call(call.get("id"), part.get("thoughtSignature")),
                                      name=name.strip(), arguments=args))
        raw = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
        usage = ReplyUsage(raw.get("promptTokenCount"), raw.get("candidatesTokenCount"),
                           cached=raw.get("cachedContentTokenCount"), thinking=raw.get("thoughtsTokenCount"))
        finish = first.get("finishReason")
        feedback = data.get("promptFeedback")
        blocked = isinstance(feedback, dict) and bool(feedback.get("blockReason"))
        stop = ""
        if blocked or (isinstance(finish, str) and finish in _GEMINI_REFUSALS):
            stop = "refusal"
        elif finish == "MAX_TOKENS":
            stop = "max_tokens"
        return _Answer(text="".join(texts), calls=calls, usage=usage, stop=stop, complete=finish == "STOP")


# ---------------------------------------------------------------------- the Messages API


class AnthropicMessagesModel(AnthropicReply):
    """One model of a provider in the format of the Messages API: the reply model
    (`reply_model.AnthropicReply`, the `anthropic` SDK), with the model list of the provider."""

    format = ANTHROPIC_MESSAGES

    async def model_names(self, *, limit: float = 15.0) -> list[str]:
        """The model names of the provider (the Models API of the SDK). Raises ReplyModelFailed."""
        names: list[dict] = []
        try:
            async with asyncio.timeout(max(0.01, limit)):
                async for row in self._client.models.list():
                    names.append({"id": getattr(row, "id", None)})
                    if len(names) >= MODEL_LIST_MAX:
                        break
        except TimeoutError as exc:
            raise ReplyModelFailed(f"Attempt timeout after {limit:.0f} s") from exc
        except self._api_errors as exc:
            status = getattr(exc, "status_code", None)
            text = f"HTTP {status} from the model list" if isinstance(status, int) else f"Attempt failed: {type(exc).__name__}"
            raise ReplyModelFailed(text) from exc
        return names_of({"data": names})


def build_model(
    provider: Provider, model: str = "", *, timeout: float = 60.0, effort: str = "low", style: str = "",
    workspace_id: str = "", sdk: Any = None, transport_error: type[BaseException] | None = None, client: Any = None,
    http_effort: str = "",
) -> Any:
    """The model `model` of `provider` (`provider.model` when `model` is empty), or None with one
    ERROR line when it cannot be built: an unknown format, no key, no model name, or the SDK of the
    Messages format is not installed. `sdk`, `transport_error` and `client` are for tests."""
    name = (model or provider.model).strip()
    reason = ""
    if provider.format not in FORMATS:
        reason = "unknown_format"
    elif not provider.key:
        reason = "no_key"
    elif not name:
        reason = "no_model_name"
    elif provider.format != ANTHROPIC_MESSAGES and not provider.base_url:
        reason = "no_base_url"
    if not reason and provider.format == ANTHROPIC_MESSAGES:
        if sdk is None:
            try:
                import anthropic as sdk
                import httpx2
            except ImportError:
                reason = "sdk_not_installed"
            else:
                transport_error = httpx2.HTTPError
        if not reason:
            return AnthropicMessagesModel(
                sdk=sdk, api_key=provider.key, model=name, effort=effort, timeout=timeout, client=client,
                workspace_id=workspace_id, transport_error=transport_error, style=style, base_url=provider.base_url,
                headers=provider.headers,
            )
    if reason:
        log.error("Model not used provider=%s format=%s reason=%s", provider.name[:40], provider.format[:40], reason)
        return None
    cls = {OPENAI_CHAT: OpenAIChatModel, OPENAI_RESPONSES: OpenAIResponsesModel, GEMINI_GENERATE: GeminiGenerateModel}[provider.format]
    try:
        return cls(base_url=provider.base_url, api_key=provider.key, model=name, timeout=timeout,
                   provider=provider.name, effort=http_effort, client=client, headers=provider.headers)
    except (httpx.InvalidURL, ValueError) as exc:
        # A base URL that the HTTP library refuses (the settings check refuses most of them before).
        log.error("Model not used provider=%s format=%s reason=bad_base_url error=%s",
                  provider.name[:40], provider.format[:40], type(exc).__name__)
        return None


# ---------------------------------------------------------------------- the settings


def providers_of(settings: Any, env: Mapping[str, str] | None = None) -> dict[str, Provider]:
    """The providers of the settings, by name. From the old settings: `primary` (LLM_BASE_URL, LLM_API_KEY,
    LLM_MODEL), `fallback` (LLM_FALLBACK_*, when the three are set) and `anthropic` (ANTHROPIC_API_KEY,
    REPLY_MODEL). Then the providers of MODEL_PROVIDERS and of the control app (MODEL_PROVIDERS_APP;
    `model_settings.all_providers`), each with its key from the control app (`settings.provider_keys`),
    else the key that its `key_env` names in `env` (the environment of the process); a provider with no key in
    either has an empty key."""
    env = os.environ if env is None else env
    stored = dict(getattr(settings, "provider_keys", ()))
    found = {PRIMARY: Provider(PRIMARY, OPENAI_CHAT, str(settings.llm_base_url), str(settings.llm_api_key), str(settings.llm_model))}
    fallback = (settings.llm_fallback_base_url, settings.llm_fallback_api_key, settings.llm_fallback_model)
    if all(fallback):
        found[FALLBACK] = Provider(FALLBACK, OPENAI_CHAT, *(str(value) for value in fallback))
    if settings.anthropic_api_key:
        found[ANTHROPIC] = Provider(
            ANTHROPIC, ANTHROPIC_MESSAGES, "", str(settings.anthropic_api_key), str(settings.reply_model or DEFAULT_MODEL),
        )
    from_env, from_app, problems = provider_lists(settings)
    for problem in problems:
        log.error("Model providers not used reason=%s", problem)
    for name, reason in refused_app_providers(settings):
        log.error("Model provider of the control app not used provider=%s reason=%s", name or "-", reason)
    specs = all_providers(from_env, from_app)
    if len(specs) < len(from_env) + len(from_app):
        # A provider of the environment has the name of one of the control app, or the lists have too many.
        log.warning("Model providers of the control app not used count=%d", len(from_env) + len(from_app) - len(specs))
    for spec in specs:
        key = stored.get(spec.name) or (str(env.get(spec.key_env) or "").strip() if spec.key_env else "")
        found[spec.name] = Provider(spec.name, spec.format, spec.base_url, key, headers=spec.headers)
    return found


def order_of(settings: Any, use: str) -> tuple[tuple[Entry, ...], bool]:
    """The models of `use` in their order, and True when MODEL_USE_* gives it (False: the old settings do)."""
    try:
        entries = parse_order(getattr(settings, f"model_use_{use}", ""), use)
    except NotValid as exc:
        log.error("Model order not used use=%s reason=%s", use, exc)
        entries = ()
    return (entries, True) if entries else (default_order(settings, use), False)


def plans_for(
    settings: Any, *, cache: Mapping[Any, Any] | None = None, env: Mapping[str, str] | None = None,
    sdk: Any = None, transport_error: type[BaseException] | None = None,
) -> tuple[dict[str, UsePlan], dict[Any, Any]]:
    """The plan of each use for `LLMClient.set_plans`, and the models of the plans by their settings.

    A use with no MODEL_USE_* text has the plan of the old settings: the reply model of
    `reply_model.build_reply_model`, before or after the primary (`reply_model.model_orders`); with no
    such model, no plan. A use with a text has its entries: the models before `primary` are the `first`
    models, the models after it the `second` models, and the fallback answers only when the text names it.
    A model name at `primary` or `fallback` is the model of that use at that endpoint. A model that cannot
    be built (no key in the environment, no model name) is left out with one ERROR line. `cache`: the models
    of the plans of before; a model with the same settings is used again. `sdk`, `transport_error`: for tests."""
    providers = providers_of(settings, env)
    cache = cache or {}
    models: dict[Any, Any] = {}
    timeout = float(getattr(settings, "llm_timeout", 60.0))
    effort = str(getattr(settings, "reply_effort", "") or "low").strip().lower()
    old_setting = (effort, timeout, str(getattr(settings, "anthropic_workspace_id", "")))
    reply_style = str(getattr(settings, "reply_model_style", "") or "").strip().lower()

    def model_of(entry: Entry, use: str, old: bool = False) -> Any:
        """The model of an entry. `old`: the reply model of the old settings, built by
        `build_reply_model` as before 2026-11-29; an entry of a MODEL_USE_* order is built from its provider."""
        provider = providers.get(entry.provider)
        if provider is None:
            log.error("Model not used provider=%s reason=not_configured", entry.provider[:40])
            return None
        name = entry.model or provider.model
        # The style is for her replies only: the same model can describe images or write summaries.
        style = reply_style if use == "reply" or old else ""
        key = (provider, name, entry.effort, old, style, *old_setting)
        if key not in models:
            if key in cache:
                models[key] = cache[key]
            elif old:
                models[key] = build_reply_model(settings, sdk=sdk, transport_error=transport_error)
            else:
                mine = provider.name == ANTHROPIC
                models[key] = build_model(
                    provider, name, timeout=timeout, effort=entry.effort or effort, http_effort=entry.effort,
                    sdk=sdk, transport_error=transport_error,
                    workspace_id=old_setting[2] if mine else "", style=style,
                )
        return models[key]

    plans: dict[str, UsePlan] = {}
    old_orders = model_orders(settings)
    for use in USES:
        entries, own = order_of(settings, use)
        if not own:
            model = None
            if use in old_orders:
                # With no key, `build_reply_model` writes its ERROR line and the primary answers.
                model = model_of(Entry(ANTHROPIC), use, old=True) if ANTHROPIC in providers else build_reply_model(settings, sdk=sdk)
            if model is not None:
                plans[use] = UsePlan(first=(model,)) if old_orders[use] == "first" else UsePlan(second=(model,))
            continue
        names = [entry.provider for entry in entries]
        at = names.index(PRIMARY) if PRIMARY in names else len(entries)
        first = tuple(m for m in (model_of(e, use) for e in entries[:at]) if m is not None)
        second = tuple(m for m in (model_of(e, use) for e in entries[at + 1:] if e.provider != FALLBACK) if m is not None)
        if at == len(entries) and not first:
            log.error("Model order not used use=%s reason=no_model_can_be_built; the primary answers", use)
            continue
        plans[use] = UsePlan(
            first=first, second=second, primary=PRIMARY in names, fallback=FALLBACK in names,
            model=entries[at].model if PRIMARY in names else "",
            fallback_model=entries[-1].model if FALLBACK in names else "",
        )
    return plans, {key: model for key, model in models.items() if model is not None}


def plan_text(llm: Any, use: str) -> str:
    """The plan of `use` that the client has, for a log line: the model names in the order of the calls,
    `claude-x>primary>fallback` (a model that could not be built is not in it)."""
    plan = llm.plans.get(use)
    if plan is None:
        # No plan: the primary, then the fallback when one is configured and the call allows it.
        return "primary"
    names = [str(getattr(model, "model", "?")) for model in plan.first]
    if plan.primary:
        names.append(f"primary:{plan.model}" if plan.model else "primary")
    names += [str(getattr(model, "model", "?")) for model in plan.second]
    if plan.fallback:
        names.append(f"fallback:{plan.fallback_model}" if plan.fallback_model else "fallback")
    return ">".join(names)


def ignored_old_settings(settings: Any) -> dict[str, tuple[str, ...]]:
    """The old settings that are set and have no effect, by the MODEL_USE_* setting that replaces them."""
    found: dict[str, tuple[str, ...]] = {}
    if getattr(settings, "model_use_reply", "") and settings.reply_provider:
        found["MODEL_USE_REPLY"] = ("REPLY_PROVIDER", "REPLY_MODEL_ORDER")
    if getattr(settings, "model_use_world", "") and settings.world_model_provider:
        found["MODEL_USE_WORLD"] = ("WORLD_MODEL_PROVIDER", "WORLD_MODEL_ORDER")
    return found


def build(llm: Any, settings: Any, **more: Any) -> tuple[dict[str, UsePlan], dict[Any, Any]]:
    """The plans of `settings` and their models (`plans_for`), with the models of `llm` that stay. Nothing
    of `llm` changes: `install` gives them to it. A key change builds first and installs after."""
    return plans_for(settings, cache=llm.model_cache, **more)


def install(llm: Any, settings: Any, built: tuple[dict[str, UsePlan], dict[Any, Any]]) -> None:
    """Give the plans of `build` to the model client `llm`. The models that left the plans are closed by
    `llm.close_retired`."""
    plans, models = built
    llm.set_plans(plans)
    llm.model_cache = models
    log.info("Model plans set %s", " ".join(f"{use}={plan_text(llm, use)}" for use in USES))
    for by, names in ignored_old_settings(settings).items():
        log.warning("Old model settings have no effect settings=%s replaced_by=%s", ",".join(names), by)


def apply(llm: Any, settings: Any, **more: Any) -> None:
    """Build the plans of `settings` and give them to the model client `llm` (at the start, and after a live
    change of a model setting)."""
    install(llm, settings, build(llm, settings, **more))
