"""A test kit for one reply through the real reply path (`app.handlers.core._flush`).

Many handler tests need the same parts: a fake Telegram message, a fake bot that
records what it sends, a fake model client that records the prompt, an
`AppContext` with an in-memory `Store`, a `PendingTurn`, and a capture of the
log lines. This module gives those parts once, and `reply_once()` puts them
together for one reply. Each call makes a new store and a new context, because a
chat ID that just got a reply can stop the next reply at the reply gates.

The suites and the tools of `tests/eval/` import it as `tests.doubles.replykit`, with
the code root on `sys.path`. It imports `app.handlers` and aiogram: import it only
from a suite with `needs_aiogram=True`, and import it inside the test function.

Example::

    from tests.doubles import replykit as kit

    settings = kit.settings(owner_ids=frozenset({111}), allowed_chat_ids=frozenset({-100123}))
    out = kit.reply_once(
        settings, kit.chat(-100123, "Game Hall"), [kit.turn("在吗", 111, "Mio")],
        earlier=[kit.Row(999, "Nami", "an earlier line", ago=30)],
        llm=kit.FakeLLM("第一句|||第二句"),
        rows_of=(-100123,),
    )
    check("bubbles_sent", out.bubbles == ["第一句", "第二句"], out.bubbles)
    check("prompt_has_the_line", "an earlier line" in out.user, out.user[-300:])
    check("delivered_is_logged", any(x.startswith("Reply delivered") for x in out.log), out.log)
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import logging
import re
import time
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError

from app import activity, trace
from app.config import Settings
from app.db import Store
from app.handlers import core

#: The synthetic ID of the bot.
BOT_ID = 999
#: The loggers that the reply path writes to. `handlers/core.py` logs as
#: `app.handlers.core`; `handlers/compose.py` and `handlers/stream.py` log as `tgbot`;
#: `feelings.py` (the `[[felt]]` tag of the answer) logs as `app.feelings`.
LOGGERS = ("app.handlers", "tgbot", "app.tools", "app.feelings", "app.report_bug", "app.sticker_note", "app.voice")

_message_ids = itertools.count(100_000)


#: The pauses that make her look like a person who types (`REPLY_DELAY_*`, `SEGMENT_DELAY_*`) are real
#: `asyncio.sleep` calls: with the defaults, one reply of 2 bubbles waits about 2.5 s and does about 10 ms of
#: work. The kit turns them off. A test of the pauses gives its values as overrides.
NO_PAUSES: dict[str, Any] = {"reply_delay_enabled": False, "segment_delay_min": 0.0, "segment_delay_max": 0.0}


def noon_offset() -> float:
    """The `tz_offset` that makes it 12:00 to 12:59 on her clock now."""
    return float((12 - datetime.now(UTC).hour + 11) % 24 - 11)


def settings(**overrides: Any) -> Settings:
    """`Settings.load()` with no typing pauses (`NO_PAUSES`), noon on her clock, and with the given fields changed.

    At noon she is awake. On the real clock a test of a streamed reply failed each night: in her sleep time
    nothing is streamed. A test of another hour gives its `tz_offset`."""
    return dataclasses.replace(Settings.load(), **{**NO_PAUSES, "tz_name": "", "tz_offset": noon_offset(), **overrides})


def chat(chat_id: int, title: str | None = None, kind: Any = None) -> SimpleNamespace:
    """A Telegram chat. With no `kind`, a positive ID is a private chat and a negative ID a supergroup."""
    if kind is None:
        kind = ChatType.PRIVATE if chat_id > 0 else ChatType.SUPERGROUP
    return SimpleNamespace(id=chat_id, type=kind, title=title)


def fake_message(
    text: str | None,
    chat: Any,
    user_id: int = 111,
    name: str = "Mio",
    *,
    message_id: int | None = None,
    **fields: Any,
) -> SimpleNamespace:
    """A Telegram message with each attribute that the handlers read. `fields` overrides any of them."""
    message = SimpleNamespace(
        message_id=next(_message_ids) if message_id is None else message_id,
        text=text,
        caption=None,
        chat=chat,
        from_user=SimpleNamespace(
            id=user_id, is_bot=False, first_name=name, last_name="", full_name=name, username=None
        ),
        sender_chat=None,
        reply_to_message=None,
        pinned_message=None,
        edit_date=None,
        date=datetime.now(UTC),
        entities=[],
        caption_entities=[],
        photo=None,
        animation=None,
        sticker=None,
        document=None,
        voice=None,
        audio=None,
        new_chat_members=None,
        left_chat_member=None,
        is_automatic_forward=False,
        message_thread_id=None,
        reply=AsyncMock(return_value=None),
    )
    for key, value in fields.items():
        setattr(message, key, value)
    return message


@dataclasses.dataclass
class Turn:
    """One new message for the reply. `reply_once()` makes the message and the `PendingTurn`."""

    text: str
    user_id: int = 111
    name: str = "Mio"
    direct: bool = True
    message_id: int | None = None
    fields: dict[str, Any] = dataclasses.field(default_factory=dict)
    # The `PendingTurn.quote` (a `quotes.Quote`), as the message handler builds it. None: no quote.
    quote: Any = None
    # The `PendingTurn.stored`: the line of a message with no text (a sticker). "": the text.
    stored: str = ""
    # The `PendingTurn.good_night`: a good night to the group that she can answer.
    good_night: bool = False


def turn(text: str, user_id: int = 111, name: str = "Mio", *, direct: bool = True, message_id: int | None = None,
         quote: Any = None, stored: str = "", good_night: bool = False, **fields: Any) -> Turn:
    """A new message from `user_id`. `direct=False` is a message that is not to her.

    `quote` is the quote of the pending turn (`quotes.Quote`). `fields` overrides attributes of the
    message (see `fake_message`), for example `reply_to_message`.
    """
    return Turn(text, user_id, name, direct, message_id, dict(fields), quote, stored, good_night)


@dataclasses.dataclass
class Row:
    """One earlier row in the store. `ago` is in seconds before the reply; `chat_id=None` is the chat of the reply."""

    user_id: int
    name: str
    text: str
    message_id: int = 0
    ago: float = 60.0
    chat_id: int | None = None
    topic_id: int = 0


@dataclasses.dataclass
class Send:
    """One `send_message` that the fake bot accepted."""

    chat_id: int
    text: str
    kwargs: dict[str, Any]


class FakeBot:
    """A bot that records what it sends.

    - `fail_chats`: each send to one of these chats raises `TelegramBadRequest(error)`.
    - `fail_from`: send attempt number `fail_from` and each later attempt raise it (1 is the first).
    - `script`: the result of each send attempt, in order, before the rules above. `None` is
      a success; an exception class (`TelegramNetworkError`, `TelegramBadRequest`) or an
      exception is raised. After the last item, the rules above apply.
    - `tried` has each send attempt, also the ones that raised; `sends` has only the accepted ones.
    - `albums` has each `send_media_group` call: `(chat_id, media)`.
    - `voices` has each accepted `send_voice` (`text` is the caption, `kwargs["voice"]` the sound). `voice_script` is
      the result of each attempt, as `script`.
    - Any other method of `aiogram.Bot` is an async no-op that returns None.
    """

    def __init__(self, *, bot_id: int = BOT_ID, fail_chats: Iterable[int] = (), fail_from: int = 0,
                 error: str = "chat not found", script: Sequence[Any] = ()) -> None:
        self.id = bot_id
        self.fail_chats = frozenset(fail_chats)
        self.fail_from = fail_from
        self.error = error
        self.script = list(script)
        self.attempts = 0
        self.tried: list[Send] = []
        self.sends: list[Send] = []
        self.stickers: list[tuple[int, str]] = []
        self.reactions: list[dict[str, Any]] = []
        # `(chat_id, media)` for each `send_media_group` (an album of photos).
        self.albums: list[tuple[int, list[Any]]] = []
        self.voices: list[Send] = []
        self.voice_script: list[Any] = []

    def _sent(self) -> SimpleNamespace:
        return SimpleNamespace(message_id=9000 + len(self.sends) + len(self.stickers) + len(self.voices), date=datetime.now(UTC))

    async def send_message(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
        chat_id = args[0] if args else kwargs.pop("chat_id", None)
        text = args[1] if len(args) > 1 else kwargs.pop("text", None)
        self.attempts += 1
        self.tried.append(Send(chat_id, text, dict(kwargs)))
        if self.script:
            step = self.script.pop(0)
            if step is not None:
                raise _error(step, self.error)
        elif chat_id in self.fail_chats or (self.fail_from and self.attempts >= self.fail_from):
            raise TelegramBadRequest(method=SimpleNamespace(), message=self.error)
        self.sends.append(Send(chat_id, text, kwargs))
        return self._sent()

    async def send_sticker(self, chat_id: int, sticker: str, **kwargs: Any) -> SimpleNamespace:
        self.stickers.append((chat_id, sticker))
        return self._sent()

    send_animation = send_sticker

    async def send_voice(self, chat_id: int, voice: Any, *, caption: str | None = None, **kwargs: Any) -> SimpleNamespace:
        step = self.voice_script.pop(0) if self.voice_script else None
        if step is not None:
            raise _error(step, self.error)
        self.voices.append(Send(chat_id, caption, {**kwargs, "voice": voice.data}))
        return self._sent()

    async def send_media_group(self, chat_id: int, media: list[Any], **kwargs: Any) -> list[SimpleNamespace]:
        self.albums.append((chat_id, list(media)))
        return [self._sent() for _ in media]

    async def set_message_reaction(self, **kwargs: Any) -> bool:
        self.reactions.append(kwargs)
        return True

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name.startswith("__"):
            raise AttributeError(name)

        async def no_op(*args: Any, **kwargs: Any) -> None:
            return None

        return no_op


def _error(step: Any, bad_request_text: str) -> BaseException:
    """The exception for one `FakeBot.script` item: an exception is used as it is."""
    if isinstance(step, BaseException):
        return step
    if step is TelegramNetworkError:
        # The text that aiogram 3.31 gives for a timeout of its session.
        return TelegramNetworkError(method=SimpleNamespace(), message="Request timeout error")
    if isinstance(step, type) and issubclass(step, TelegramBadRequest):
        return step(method=SimpleNamespace(), message=bad_request_text)
    return step()


class FakeLLM:
    """A model client with fixed answers.

    `chat` and `stream` return `answer`; `complete` (the side calls, for example
    a check) returns `complete_answer`. `chat_with_tools` returns the
    next `(content, [ToolCall, ...])` step of `script`, and `(answer, [])` after
    the last step. The messages of `chat`, `stream` and `chat_with_tools` are in
    `prompts`, in order; the names of the offered tools are in `offered`, and their specs in `specs`.
    """

    def __init__(self, answer: str = "嗯", script: Sequence[tuple[str, list[Any]]] = (),
                 complete_answer: str = "嗯") -> None:
        self.answer = answer
        self.complete_answer = complete_answer
        self.script = list(script)
        self.prompts: list[list[dict]] = []
        self.offered: list[str] = []
        self.specs: list[dict] = []
        self.completes: list[tuple[str, str]] = []

    async def chat(self, messages: list[dict], **kwargs: Any) -> str:
        self.prompts.append(messages)
        return self.answer

    stream = chat

    async def chat_with_tools(self, messages: list[dict], tools: list[dict], **kwargs: Any) -> tuple[str, list[Any]]:
        self.prompts.append(messages)
        self.offered.extend(spec["function"]["name"] for spec in tools)
        self.specs.extend(tools)
        return self.script.pop(0) if self.script else (self.answer, [])

    async def complete(self, system: str, user: str, **kwargs: Any) -> str:
        self.completes.append((system, user))
        return self.complete_answer

    def provider_status(self) -> dict[str, Any]:
        return {}

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        return AsyncMock(return_value=None)


def _role_text(prompts: list[list[dict]], role: str | None) -> str:
    return "\n".join(
        str(m.get("content") or "") for msgs in prompts for m in msgs if role is None or m.get("role") == role
    )


TURN_TAG = re.compile(r" turn=[0-9a-f]{8}$")


@dataclasses.dataclass
class Reply:
    """What one `reply_once()` call did."""

    chat_id: int
    bot: FakeBot
    llm: FakeLLM
    rows: dict[int, list[dict]]
    log: list[str]  # the log lines, without the ` turn=<8 hex>` at the end of a turn's lines
    raw_log: list[str] = dataclasses.field(default_factory=list)  # the same lines, as written

    @property
    def bubbles(self) -> list[str]:
        """The texts sent to the chat of the reply, in order."""
        return [s.text for s in self.bot.sends if s.chat_id == self.chat_id]

    @property
    def elsewhere(self) -> list[tuple[int, str]]:
        """The `(chat_id, text)` lines sent to other chats."""
        return [(s.chat_id, s.text) for s in self.bot.sends if s.chat_id != self.chat_id]

    @property
    def offered(self) -> list[str]:
        """The tool names that the model was offered, over all calls."""
        return self.llm.offered

    @property
    def system(self) -> str:
        """The system messages of all model calls, joined."""
        return _role_text(self.llm.prompts, "system")

    @property
    def user(self) -> str:
        """The user messages of all model calls, joined."""
        return _role_text(self.llm.prompts, "user")

    @property
    def first_prompt(self) -> str:
        """All messages of the first model call, joined."""
        return _role_text(self.llm.prompts[:1], None)


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.bare: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())
        self.bare.append(TURN_TAG.sub("", record.getMessage()))


def reply_once(
    with_settings: Settings,
    in_chat: Any,
    turns: Sequence[Turn],
    *,
    earlier: Iterable[Row] = (),
    llm: FakeLLM | None = None,
    bot: FakeBot | None = None,
    bot_id: int = BOT_ID,
    rows_of: Iterable[int] = (),
    store: Store | None = None,
    after: Any = None,
    recent_stickers: Iterable[tuple[Any, str, float]] = (),
    bot_name: str = "机器人",
) -> Reply:
    """Run one reply through `core._flush` and return a `Reply`.

    The kit makes a new in-memory `Store` with the `earlier` rows, and closes it
    at the end; `rows_of` gives the chats whose rows `Reply.rows` keeps (the newest
    50, as dicts). If you give a `store`, the kit adds the rows to it and does not
    close it. The log lines of `LOGGERS` are captured at INFO.
    """
    own_store = store is None
    store = Store(":memory:") if store is None else store
    llm = FakeLLM() if llm is None else llm
    bot = FakeBot(bot_id=bot_id) if bot is None else bot
    now = time.time()
    for row in earlier:
        store.messages._add(
            in_chat.id if row.chat_id is None else row.chat_id, row.user_id, row.name, row.text,
            message_id=row.message_id, ts=now - row.ago, topic_id=row.topic_id,
        )
    ctx = core.AppContext(
        store=store, llm=llm, memory=AsyncMock(), settings=with_settings,
        bot_id=bot_id, bot_name=bot_name, bot_username="NamiBot", started_at=now - 100.0,
    )
    pending = []
    for one in turns:
        message = fake_message(one.text, in_chat, one.user_id, one.name, message_id=one.message_id, **one.fields)
        pending.append(
            core.PendingTurn(
                message=message, row_id=message.message_id, direct=one.direct, quote=one.quote,
                media_kind="sticker" if message.sticker is not None else "", text=one.text, stored=one.stored or one.text,
                at=time.time(), good_night=one.good_night,
            )
        )
    ctx.state(in_chat.id).pending = pending
    # As `core._read_line` keeps them: (the message of the sticker, "sticker", its time).
    ctx.state(in_chat.id).recent_stickers = list(recent_stickers)
    lines = _Lines()
    loggers = [logging.getLogger(name) for name in LOGGERS]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.addHandler(lines)
        logger.setLevel(logging.INFO)
    try:
        async def turn() -> None:
            # `after` (an async function) runs in the same event loop, also when the turn raises:
            # a real model client closes its connections there.
            try:
                with trace.turn("reply") as turn_id:
                    await core._flush(ctx, bot, in_chat.id)
                if not (bot.sends or bot.voices or bot.stickers or bot.reactions or bot.albums):
                    # Use the current turn ID. A preceding go or change does not explain a stop.
                    summary = activity.find(turn_id)
                    steps = summary["steps"] if summary else []
                    assert steps and steps[-1]["verdict"] in ("wait", "drop") and steps[-1]["rule"] not in (
                        "none", "other", "",
                    ), ("silent_reply", steps)
                if after is not None:
                    # The tasks that the turn started (a summary, a closure check) use the model too.
                    from app.handlers import bg

                    await bg.drain_background()
            finally:
                if after is not None:
                    await after()

        asyncio.run(turn())
        rows = {cid: store.messages.recent(cid, 50) for cid in rows_of}
    finally:
        for logger, level in zip(loggers, levels, strict=True):
            logger.removeHandler(lines)
            logger.setLevel(level)
        if own_store:
            store.close()
    return Reply(in_chat.id, bot, llm, rows, lines.bare, lines.lines)
