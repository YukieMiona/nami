"""The companion API: the owner talks to her in another app, which uses her like a model.

A small HTTP server on its own port (`COMPANION_PORT`, off by default). It takes one request in the Anthropic
Messages format and gives her answer as a stream of that format:

    POST /v1/messages    header `x-api-key` or `Authorization: Bearer`: `COMPANION_KEY`

The app also sends its own persona, its memory, its tools and requests that nobody wrote (it sorts its memory, cuts a long
talk, reads notifications). She has a persona and a memory of her own, so only the last words of the person are read, and
only from a chat turn (`person_words`). Each other request gets the status 422: it is not stored and starts no model call.

Her answer comes from the reply path of the private chat of that owner (`compose_reply`): the same history, memories and
state, so she is one person in both places. What differs here:

- no text of a group goes into the prompt (`read_context(groups=False)`), and no name of a group;
- she gets no tool (`compose_reply(own_tools=False)`), and the tools of the request are not used;
- no sticker, no reaction and no voice message;
- nothing of the talk goes to Telegram, also no follow-up line. The rows have the message ID 0, so nothing quotes them there.
  Only the cost alert for the owners (`COST_BUDGET_DAILY`) goes there, as for each reply.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import hashlib
import hmac
import json
import logging
import re
import sqlite3
import time
import unicodedata
from collections import OrderedDict
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from .. import chat_settings, notes
from ..events import log_event, raised_at
from ..follow_up import FOLLOW_UP_KEY
from ..her_state import attach_link
from ..i18n import locale_from_text, set_context_locale
from ..llm import error_text
from ..llm_types import LLMError
from ..reply_parse import fit_bubbles
from ..trace import in_turn
from . import gates, record
from .bg import spawn_memory
from .compose import ChoseSilence, compose_reply, read_context
from .core import PendingTurn, apply_quiet, close_notes_told
from .stats import HEALTH

if TYPE_CHECKING:
    from aiogram import Bot

    from .core import AppContext

log = logging.getLogger("tgbot")

#: The app sends its tools and the talk with each request.
MAX_BODY = 4 * 1024 * 1024
MIN_KEY = 32
MIN_MARK = 12
#: The engine of the app writes a short text before the persona.
MARK_WITHIN = 1000
#: The app adds this block after the words of the person, and to no request that it writes by itself.
TURN_TAG = "<companion_device_context>"
#: The engine of the app can add messages of its own after the words of the person. Each text of them starts with one of these:
#: a reminder, or the notice in the first turn after the person chose another model.
REMINDER = ("<system-reminder>", "[model changed:")
#: A block of data that the app or its engine writes, such as `<system-reminder>`. A person can write "<3".
DATA_TAG = re.compile(r"</?[a-z]+(?:[-_][a-z]+)+[ >]")
#: Her row and the row of a member hold this many characters.
MAX_WORDS = 2000
#: A request that comes again gets the answer of the first one for this time.
SAME_SECONDS = 600.0
SAME_MAX = 32
#: The app stops a stream that is silent for 45 seconds.
PING_SECONDS = 10.0
#: She waits this many times for `DIRECT_COOLDOWN` before the app hears that she is busy.
COOLDOWN_TRIES = 3


class Busy(Exception):
    """She cannot answer now: `reason` is the gate or the error."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))


def _is_reminder(message: Any) -> bool:
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    content = message.get("content")
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
    return isinstance(blocks, list) and bool(blocks) and all(
        isinstance(b, dict) and b.get("type") == "text" and str(b.get("text")).lstrip().startswith(REMINDER) for b in blocks
    )


def turn_messages(body: Any) -> list[Any]:
    """The messages up to the newest one that is no reminder of the engine."""
    messages = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(messages, list):
        return []
    end = len(messages)
    while end and _is_reminder(messages[end - 1]):
        end -= 1
    return messages[:end]


def person_words(body: Any, mark: str) -> str:
    """The words that the person wrote in a chat turn; "" for each other request.

    All must be true: the system prompt has the mark of the persona near its start; the last message (`turn_messages`) is from
    the user, its first block is a text with words, and a later block starts with `TURN_TAG`. A request of the app itself lacks one of them:
    the memory work has no persona, and a summary or a job result has no such block.
    """
    if not isinstance(body, dict) or len(mark) < MIN_MARK or mark not in _text_of(body.get("system"))[:MARK_WITHIN + len(mark)]:
        return ""
    messages = turn_messages(body)
    last = messages[-1] if messages else None
    if not isinstance(last, dict) or last.get("role") != "user" or not isinstance(last.get("content"), list):
        return ""
    blocks = last["content"]
    if not all(isinstance(b, dict) and b.get("type") in ("text", "image") for b in blocks):
        return ""
    texts = [b["text"] for b in blocks if b["type"] == "text" and isinstance(b.get("text"), str)]
    if len(texts) < 2 or not any(text.lstrip().startswith(TURN_TAG) for text in texts[1:]):
        return ""
    words = texts[0].strip()
    if DATA_TAG.match(words):
        return ""
    # Half of a cut emoji (a lone surrogate) cannot be stored.
    return words[:MAX_WORDS].encode("utf-8", "replace").decode()


def owner_of(settings: Any) -> int:
    """The owner whose private chat this is: `COMPANION_OWNER_ID`, or the only owner. 0: not known."""
    owners = frozenset(getattr(settings, "owner_ids", ()) or ())
    chosen = int(getattr(settings, "companion_owner_id", 0) or 0)
    if chosen:
        return chosen if chosen in owners else 0
    return next(iter(owners)) if len(owners) == 1 else 0


def _message(owner: int, name: str, text: str) -> Any:
    """The turn as the reply path reads a Telegram message. The ID 0 is no message of Telegram."""
    return SimpleNamespace(
        message_id=0, text=text, caption=None, chat=SimpleNamespace(id=owner, type="private", title=None),
        from_user=SimpleNamespace(id=owner, is_bot=False, first_name=name, last_name="", full_name=name, username=None,
                                  language_code=None),
        sender_chat=None, reply_to_message=None, pinned_message=None, edit_date=None, date=datetime.now(UTC), entities=[], caption_entities=[],
        photo=None, animation=None, sticker=None, document=None, voice=None, audio=None, video=None, video_note=None,
        forward_origin=None, is_automatic_forward=False, message_thread_id=None,
    )


def _visible(text: str) -> bool:
    """A character that a person sees. `str.strip` keeps a zero-width space and the fillers of Hangul and Braille."""
    return any(unicodedata.category(c) not in ("Cc", "Cf", "Zs", "Zl", "Zp") and c not in "\u115f\u1160\u2800\u3164\uffa0" for c in text)


class Companion:
    """Her answers for one owner. A request that comes again joins the first one, also after a lost connection."""

    def __init__(self, ctx: AppContext, bot: Bot, owner: int) -> None:
        self.ctx, self.bot, self.owner = ctx, bot, owner
        self._same: OrderedDict[str, tuple[float, asyncio.Task[list[str]]]] = OrderedDict()

    def ask(self, body: dict[str, Any], words: str) -> asyncio.Task[list[str]]:
        """The task that gives her bubbles. It goes on when the caller leaves, so the answer is stored one time."""
        now = time.monotonic()
        key = hashlib.sha256(json.dumps(turn_messages(body), sort_keys=True).encode()).hexdigest()
        for old in [k for k, (at, task) in self._same.items() if now - at > SAME_SECONDS and task.done()]:
            del self._same[old]
        known = self._same.get(key)
        if known is not None and not (known[1].done() and (known[1].cancelled() or known[1].exception() is not None)):
            return known[1]
        task = asyncio.create_task(self._answer(words))
        # Read on each exit, so that asyncio writes no line with the text of the exception.
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        self._same[key] = (now, task)
        while len(self._same) > SAME_MAX:
            self._same.popitem(last=False)
        return task

    def stop(self) -> None:
        for _, task in self._same.values():
            task.cancel()

    @in_turn("reply")
    async def _answer(self, words: str) -> list[str]:
        ctx, owner = self.ctx, self.owner
        store, state = ctx.store, ctx.state(owner)
        set_context_locale(chat_settings.effective_locale(store, owner, locale_from_text(words, None)))
        async with state.busy:
            await self._gate(state)
            topic = state.topic_gen
            profile = await store.run(store.profiles.get, owner, owner)
            name = str((profile or {}).get("name") or "") or "Owner"
            row_id = await store.run(self._row, profile, name, words)
            message = _message(owner, name, words)
            turn = PendingTurn(message, row_id, True, None, "", words, words, at=time.time())
            shown: set[int] = set()
            told: list[int] = []
            try:
                known = await read_context(ctx, message, bot_name=ctx.bot_name, quote=None, incoming=words, turns=(turn,), groups=False)
                # The same context with fewer switches. A copy, because a reply in Telegram can run in another chat now.
                quiet = copy.copy(ctx)
                quiet.settings = dataclasses.replace(
                    ctx.settings, sticker_enabled=False, reaction_enabled=False, voice_reply_enabled=False,
                )
                composed = await compose_reply(
                    quiet, message, bot_name=ctx.bot_name, direct=True, incoming=words, turns=(turn,), note_owner=owner,
                    said=lambda: [words], read=known, topic_texts=(words,), shown=shown, own_tools=False,
                )
                HEALTH.note_success(time.time())
                # Before the limit, because a blank bubble must not take the place of a bubble with words.
                kept = [i for i, text in enumerate(composed.segments) if _visible(text)]
                if not kept:
                    raise Busy("empty_answer")
                link = -1 if composed.page is None else min(sum(i < composed.page.index for i in kept), len(kept) - 1)
                fitted = fit_bubbles([composed.segments[i] for i in kept], [], ctx.settings.reply_segments_hard_max, link_index=link)
                bubbles = fitted.texts
                if state.topic_gen != topic:
                    raise Busy("new_topic")
                if composed.page is not None:
                    bubbles = attach_link(bubbles, composed.page.url, fitted.link_index)
                if fitted.merged or fitted.left_out:
                    log_event(log, "Companion answer limited chat=%s limit=%d merged=%d left_out=%d", owner, fitted.limit,
                              fitted.merged, fitted.left_out)
                await store.run(self._book, row_id, bubbles)
                apply_quiet(state, owner, composed)
                told = close_notes_told(ctx, owner, composed, bubbles)
            except ChoseSilence as silence:
                raise Busy(silence.rule or "silence") from None
            except LLMError as exc:
                HEALTH.note_failure(exc, time.time())
                log.error("Companion answer failed chat=%s error=%s", owner, error_text(exc))
                raise Busy("model_error") from None
            finally:
                for note_id in sorted(shown - set(told)):
                    with contextlib.suppress(sqlite3.Error, OSError):
                        notes.shown(store, note_id)
            record.record_reply(state, owner, record.ReplyExit.SENT, direct=True, planned=len(bubbles), delivered=len(bubbles))
        spawn_memory(ctx, owner, owner, name, "")
        log_event(log, "Companion answer sent chat=%s bubbles=%d chars=%d model=%s fallback=%s", owner, len(bubbles),
                  sum(map(len, bubbles)), composed.model, composed.fallback)
        return bubbles

    async def _gate(self, state: Any) -> None:
        for tries_left in reversed(range(COOLDOWN_TRIES + 1)):
            gate = await gates.gate_batch(self.ctx, self.bot, self.owner, state, [], direct=True, requeue=lambda turns, delay: None, tell_chat=False)
            if gate.allowed:
                return
            if gate.rule != "cooldown" or not tries_left:
                break
            await asyncio.sleep(gates.requeue_delay(state, self.ctx.settings, cooldown=True))
        raise Busy(gate.rule)

    def _row(self, profile: dict[str, Any] | None, name: str, words: str) -> int:
        """Store the line of the person. After a failed answer the same line comes again: it has its row already."""
        messages = self.ctx.store.messages
        last = messages.recent(self.owner, 1)
        hidden = bool(last) and messages.context_reset_boundary(self.owner).hides(last[0])
        if last and not hidden and int(last[0]["user_id"]) == self.owner and not int(last[0].get("message_id") or 0) and last[0]["text"] == words:
            return int(last[0]["id"])
        # The app gives no name: without a known name no profile is touched, and a known username stays.
        known = bool(str((profile or {}).get("name") or ""))
        username = str((profile or {}).get("username") or "")
        return messages.record(self.owner, self.owner, name, words, username=username, profile=known)

    def _book(self, row_id: int, bubbles: list[str]) -> None:
        """Store her bubbles, and mark the line of the person as followed up: a second thought would go to Telegram."""
        store = self.ctx.store
        with store.transaction():
            at = next((int(row["ts"]) for row in store.messages.recent(self.owner, 40) if int(row["id"]) == row_id), 0)
            if at:
                store.plans.put(FOLLOW_UP_KEY, str(self.owner), payload=str(at))
            for text in bubbles:
                self.ctx.store.messages.add_her(self.owner, self.ctx.bot_id, self.ctx.bot_name, text)


def _event(name: str, **data: Any) -> bytes:
    return f"event: {name}\ndata: {json.dumps({'type': name, **data}, ensure_ascii=False)}\n\n".encode("utf-8", "replace")


def build_app(companion: Companion, key: str, mark: str) -> Any:
    from aiohttp import web

    def refuse(status: int, kind: str, text: str) -> web.Response:
        return web.json_response({"type": "error", "error": {"type": kind, "message": text}}, status=status)

    async def messages(request: web.Request) -> web.StreamResponse:
        given = request.headers.get("x-api-key") or request.headers.get("Authorization", "").removeprefix("Bearer ")
        if not hmac.compare_digest(given.encode("utf-8", "replace"), key.encode()):
            return refuse(401, "authentication_error", "invalid key")
        try:
            body = await request.json()
        except (ValueError, LookupError, RecursionError):
            return refuse(400, "invalid_request_error", "the body is not JSON")
        words = person_words(body, mark)
        if not words:
            log.info("Companion request refused reason=not_a_chat_turn")
            return refuse(422, "invalid_request_error", "only a chat turn gets an answer here")
        if body.get("stream") is not True:
            return refuse(400, "invalid_request_error", "stream must be true")
        task = companion.ask(body, words)
        out = web.StreamResponse(headers={"Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-store"})
        await out.prepare(request)
        usage = {"input_tokens": 0, "output_tokens": 0}
        await out.write(_event("message_start", message={
            "id": "msg_companion", "type": "message", "role": "assistant", "model": str(body.get("model") or "")[:100],
            "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage,
        }))
        try:
            while not (await asyncio.wait({task}, timeout=PING_SECONDS))[0]:
                await out.write(_event("ping"))
        except ConnectionResetError:
            # The answer is stored when it is ready, and the same request gets it again.
            log.info("Companion connection lost before the answer")
            return out
        try:
            bubbles = task.result()
        except Busy as exc:
            log.info("Companion answer not given reason=%s", exc.reason)
            await out.write(_event("error", error={"type": "overloaded_error", "message": f"no answer now: {exc.reason}"}))
            return out
        except Exception as exc:  # the one catch of this handler: the app must hear that no answer comes
            log.error("Companion request failed error=%s at=%s", type(exc).__name__, raised_at(exc))
            await out.write(_event("error", error={"type": "api_error", "message": "internal error"}))
            return out
        # The app makes a bubble of each part between two blank lines.
        text = "\n\n".join(bubbles)
        await out.write(_event("content_block_start", index=0, content_block={"type": "text", "text": ""}))
        await out.write(_event("content_block_delta", index=0, delta={"type": "text_delta", "text": text}))
        await out.write(_event("content_block_stop", index=0))
        await out.write(_event("message_delta", delta={"stop_reason": "end_turn", "stop_sequence": None}, usage=usage))
        await out.write(_event("message_stop"))
        return out

    app = web.Application(client_max_size=MAX_BODY)
    app.router.add_post("/v1/messages", messages)
    return app


async def start(ctx: AppContext, bot: Bot) -> Any:
    """Start the server when `COMPANION_PORT` is not 0. Gives what `stop()` needs, or None. A wrong setting starts no
    server and does not stop the bot."""
    settings = ctx.settings
    port = int(getattr(settings, "companion_port", 0) or 0)
    if port <= 0:
        return None
    key, mark, owner = settings.companion_key.strip(), settings.companion_mark.strip(), owner_of(settings)
    wrong = ("no_owner" if not owner else "short_key" if len(key) < MIN_KEY else "short_mark" if len(mark) < MIN_MARK else "")
    if wrong:
        log.error("Companion API not started reason=%s port=%d", wrong, port)
        return None
    from aiohttp import web

    companion = Companion(ctx, bot, owner)
    runner = web.AppRunner(build_app(companion, key, mark), access_log=None)
    try:
        await runner.setup()
        await web.TCPSite(runner, settings.companion_host, port).start()
    except OSError as exc:
        log.error("Companion API not started port=%d error=%s", port, type(exc).__name__)
        await runner.cleanup()
        return None
    log.info("Companion API started host=%s port=%d", settings.companion_host, port)
    return runner, companion


async def stop(started: Any) -> None:
    """Close the server of `start()` (None: nothing), before the store closes."""
    if started is None:
        return
    runner, companion = started
    companion.stop()
    try:
        await asyncio.wait_for(runner.cleanup(), 5.0)
    except (TimeoutError, OSError, RuntimeError) as exc:
        log.warning("Companion API stop not complete error=%s", type(exc).__name__)
