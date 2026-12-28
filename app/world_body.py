"""The bot's end of the stream to her body in a real world of blocks (`ops/world-body/README.md`, "Frames").

One `Body` is one visit on one stream: `open`, then each `act`, then `close`. Each call gives an `Outcome`. A failure of the
stream raises nothing; the one question is if the request went out:

- it did not: `refused`. Nothing was done;
- it did, and no answer came that can be used (a cut stream, a wrong answer, the time is over): `unknown`. It was possibly
  done. Look at the world in the next visit.

The stream is closed after each of them, after an `unknown` that the body gave, and after a cancelled call. The host then
ends the body. No request goes out two times, and none goes out on a closed stream. An argument that is not correct gives a
`refused` with no request, and the stream stays open.

`app/world_body_tool.py` makes the calls of a model from it, in a visit of `app/world_body_visit.py`.
"""

from __future__ import annotations

import asyncio
import json
import re
import socket

from . import trace
from .world_body_data import Action, BadAnswer, Outcome, read_action, read_data

VERSION = 1
REQUEST_BYTES = 4096  # one line, with its newline
RESPONSE_BYTES = 16384
DEADLINE_MAX_MS = 60_000
# The host ends a body that is too late in 1 second and then answers. This part of the time of a call is for that answer.
SPARE_SECONDS = 2.0

REASON = re.compile(r"[a-z0-9_]{0,40}")
SESSION = re.compile(r"[0-9a-f]{32}")
ANSWER = {"v": int, "generation": str, "session": str, "visit": str, "seq": int, "status": str, "reason": str, "data": dict}
NOT_OPEN = {"v": VERSION, "generation": "", "session": "", "visit": "", "seq": 0}  # of a `refused` for an `open`


class _End(Exception):
    """The stream ends, for this reason."""


class Body:
    """One visit. One call at a time: a second one is `refused`, because there is no queue."""

    def __init__(self, path: str, generation: str, visit: str) -> None:
        self._path = path
        self._who = {"v": VERSION, "generation": generation, "session": "", "visit": visit}
        self._seq = 0
        self._sock: socket.socket | None = None
        self._busy = self._sent = self._over = False

    async def open(self, seconds: float = 32.0) -> Outcome:
        """Enter the world. `seconds` is the limit of the whole call; the body gets SPARE_SECONDS less, 60 at most."""
        return await self._ask("open", None, seconds)

    async def act(self, name: object, args: object, seconds: float = 32.0) -> Outcome:
        """One action, with the arguments as the model gave them."""
        action = read_action(name, args)
        return action if isinstance(action, Outcome) else await self._ask("act", action, seconds)

    async def close(self, seconds: float = 7.0) -> Outcome:
        """Leave the world. The stream is closed after it, with each outcome."""
        return await self._ask("close", None, seconds)

    async def _ask(self, op: str, action: Action | None, seconds: float) -> Outcome:
        if self._busy:
            return Outcome("refused", "one_at_a_time")
        if self._over or (op == "open") != (self._seq == 0):
            return Outcome("refused", "closed" if self._over else "not_open")
        self._busy, self._sent, outcome = True, False, None
        try:
            outcome = await self._exchange(op, action, seconds)
        except TimeoutError:
            outcome = self._failed("deadline")
        except OSError:
            outcome = self._failed("gone" if self._sent or self._seq else "no_host")
        except BadAnswer:
            outcome = self._failed("bad_answer")
        except _End as end:
            outcome = self._failed(str(end))
        finally:
            self._busy = False
            # With no outcome, the task was cancelled, and the cancellation goes on.
            if outcome is None or outcome.status == "unknown" or op == "close" or (op, outcome.status) == ("open", "refused"):
                self._over = True
            if self._over and self._sock:
                self._sock.close()
            status, reason = (outcome.status, outcome.reason) if outcome else ("cancelled", "")
            trace.trace("world", "body answer", op=op, action=action and action.name, seq=self._seq, sent=self._sent,
                        status=status, reason=reason)
        self._seq += 1
        return outcome

    def _failed(self, reason: str) -> Outcome:
        self._over = True
        return Outcome("unknown" if self._sent else "refused", reason)

    async def _exchange(self, op: str, action: Action | None, seconds: float) -> Outcome:
        """One request and its answer. Each wait counts in `seconds`."""
        if not seconds > SPARE_SECONDS:  # NaN too: a timer with it stops the other timers of the loop
            raise _End("deadline")
        loop = asyncio.get_running_loop()
        end = loop.time() + seconds
        async with asyncio.timeout_at(end):
            if op == "open":
                self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self._sock.setblocking(False)
                await loop.sock_connect(self._sock, self._path)
            request = self._request(op, action, end - loop.time() - SPARE_SECONDS)
            if self._came():
                return await self._early(op, loop)
            self._sent = True  # from here on, a part of it can be there
            await loop.sock_sendall(self._sock, request)
            return self._read(op, action, await self._answer(loop))

    def _request(self, op: str, action: Action | None, seconds: float) -> bytes:
        if seconds * 1000 < 1:
            raise _End("deadline")
        frame = {**self._who, "op": op, "seq": self._seq, "deadline_ms": int(min(DEADLINE_MAX_MS, seconds * 1000))}
        if action:
            frame["action"] = {"name": action.name, "args": action.args}
        line = json.dumps(frame).encode() + b"\n"
        if len(line) > REQUEST_BYTES:
            raise _End("too_long")
        return line

    def _came(self) -> bool:
        """Is something there before the request? The visit can end between two requests."""
        try:
            early = self._sock.recv(1, socket.MSG_PEEK)
        except BlockingIOError:
            return False
        if not early:
            raise _End("gone")
        return True

    async def _early(self, op: str, loop: asyncio.AbstractEventLoop) -> Outcome:
        """The host can refuse a stream before it reads (`busy`). Another line that nobody asked for is no answer."""
        outcome = self._read(op, None, await self._answer(loop)) if op == "open" else None
        if outcome is None or outcome.status != "refused":
            raise BadAnswer
        return outcome

    async def _answer(self, loop: asyncio.AbstractEventLoop) -> bytes:
        """The one line that came."""
        kept = b""
        while b"\n" not in kept and len(kept) <= RESPONSE_BYTES:
            chunk = await loop.sock_recv(self._sock, RESPONSE_BYTES + 1 - len(kept))
            if not chunk:
                raise _End("gone")
            kept += chunk
        line, _, more = kept.partition(b"\n")
        if len(line) >= RESPONSE_BYTES or more:
            raise BadAnswer
        return line

    def _read(self, op: str, action: Action | None, line: bytes) -> Outcome:
        try:
            frame = json.loads(line, object_pairs_hook=_once)
        except (ValueError, RecursionError):
            raise BadAnswer from None
        if type(frame) is not dict or {key: type(value) for key, value in frame.items()} != ANSWER:
            raise BadAnswer
        status, reason, who = frame["status"], frame["reason"], {**self._who, "seq": self._seq}
        if op == "open" and status == "refused":
            who = NOT_OPEN
        elif op == "open" and SESSION.fullmatch(frame["session"]):
            who["session"] = self._who["session"] = frame["session"]
        elif op == "open":
            raise BadAnswer
        if any(frame[key] != value for key, value in who.items()):
            raise BadAnswer
        if not REASON.fullmatch(reason) or bool(reason) == (status == "ok"):
            raise BadAnswer
        if status == "unknown":
            return Outcome(status, reason)
        name, args = (action.name, action.args) if action else (op, {})
        return Outcome(status, reason, read_data(name, args, status, frame["data"]))


def _once(pairs: list) -> dict:
    if len(dict(pairs)) != len(pairs):
        raise ValueError("a key occurs two times")
    return dict(pairs)
