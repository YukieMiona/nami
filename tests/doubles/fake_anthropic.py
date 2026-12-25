"""A fake `anthropic` SDK for the tests of the reply model (`app/reply_model.py`).

Nothing goes to the network. `FakeSDK` has the error types of the SDK, and `HTTPError`
with its subclasses stands for the errors of `httpx2`, the HTTP library of the SDK
(pass it as `transport_error`). `FakeClient` records each request and gives the next
queued response (a message, or an exception to raise). `stream()` gives the text of
the response in two pieces, then the message; `Broken(text, error)` gives the text (or each text of a tuple),
then raises `error` while the stream is read. This file is not a suite.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any


class APIError(Exception):
    pass


class APIResponseValidationError(APIError):
    pass


class APIStatusError(APIError):
    def __init__(self, status_code: int, body: object = None, message: str = "") -> None:
        super().__init__(f"status {status_code}")
        self.status_code = status_code
        self.body = body
        self.message = message or f"status {status_code}"


class APIConnectionError(APIError):
    pass


class APITimeoutError(APIConnectionError):
    pass


class HTTPError(Exception):
    """`httpx2.HTTPError`."""


class ReadError(HTTPError):
    pass


class RemoteProtocolError(HTTPError):
    pass


class ReadTimeout(HTTPError):
    pass


class FakeSDK:
    APIError = APIError
    APIResponseValidationError = APIResponseValidationError
    APIStatusError = APIStatusError
    APIConnectionError = APIConnectionError
    APITimeoutError = APITimeoutError

    def __init__(self) -> None:
        self.built: list[dict] = []

    def DefaultAsyncHttpxClient(self, **kwargs: Any) -> SimpleNamespace:  # the name of the SDK class
        return SimpleNamespace(kind="http_client", **kwargs)

    def AsyncAnthropic(self, **kwargs: Any) -> FakeClient:  # the name of the SDK class
        self.built.append(kwargs)
        return FakeClient()


def message(
    text: str = "",
    *,
    stop: str = "end_turn",
    input_tokens: int = 100,
    output_tokens: int = 30,
    cache_read: int = 50,
    cache_write: int = 20,
    category: str | None = None,
) -> SimpleNamespace:
    """A response of the Messages API: a thinking block, then the text block (if any)."""
    content = [SimpleNamespace(type="thinking", thinking="")]
    if text:
        content.append(SimpleNamespace(type="text", text=text))
    return SimpleNamespace(
        content=content,
        stop_reason=stop,
        stop_details=SimpleNamespace(type="refusal", category=category) if stop == "refusal" else None,
        usage=SimpleNamespace(
            input_tokens=input_tokens, output_tokens=output_tokens,
            cache_read_input_tokens=cache_read, cache_creation_input_tokens=cache_write,
        ),
    )


class Broken:
    """A stream that gives `text`, then raises `error`."""

    def __init__(self, text: str | tuple[str, ...], error: BaseException) -> None:
        self.text = text
        self.error = error


class _Stream:
    def __init__(self, response: Any) -> None:
        self._response = response
        self.text_stream = self._pieces()

    async def _pieces(self):
        if isinstance(self._response, BaseException):
            raise self._response
        if isinstance(self._response, Broken):
            texts = self._response.text
            for piece in (texts,) if isinstance(texts, str) else texts:
                yield piece
            raise self._response.error
        text = "".join(b.text for b in self._response.content if b.type == "text")
        half = len(text) // 2
        for piece in (text[:half], text[half:]):
            if piece:
                yield piece

    async def get_final_message(self) -> Any:
        return self._response

    async def __aenter__(self) -> _Stream:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


class _Messages:
    def __init__(self, owner: FakeClient) -> None:
        self._owner = owner

    def _next(self, params: dict) -> Any:
        self._owner.requests.append(params)
        if not self._owner.responses:
            return message("fake answer")
        return self._owner.responses.pop(0)

    async def create(self, **params: Any) -> Any:
        response = self._next(params)
        if isinstance(response, BaseException):
            raise response
        return response

    def stream(self, **params: Any) -> _Stream:
        return _Stream(self._next(params))


class _Models:
    """`client.models`: `list()` gives each model of `FakeClient.model_ids`, or raises `FakeClient.models_error`."""

    def __init__(self, owner: FakeClient) -> None:
        self._owner = owner

    async def _rows(self):
        if self._owner.models_error is not None:
            raise self._owner.models_error
        for name in self._owner.model_ids:
            yield SimpleNamespace(id=name)

    def list(self) -> Any:
        return self._rows()


class FakeClient:
    def __init__(self, responses: list[Any] | None = None) -> None:
        self.responses = list(responses or [])
        self.requests: list[dict] = []
        self.messages = _Messages(self)
        self.model_ids: list[Any] = []
        self.models_error: BaseException | None = None
        self.models = _Models(self)
