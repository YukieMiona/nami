#!/usr/bin/env python3
"""The host side of her body: one private Unix socket, one player, one child process (README.md).

    python3 ops/world-body/supervisor.py CONFIG.json

The bot sends one line of JSON and waits for one line: `open`, then each `act`, then `close`. The child gets the same
lines on its stdin and answers on its stdout. This program decides who can speak, and when the child must end:

- Only the user `peer_uid` can speak: the kernel gives the user of the other end of the socket.
- One stream has the player. A second stream gets `busy`. The child holds the lock too, so the player stays taken
  until the child is gone, also when this program is killed.
- The child ends first, then the lock, then the bot gets the last answer. So an `open` after that answer can work.
- A request goes to the child one time at most. A repeat of the last line gets the kept answer. Each other line that
  does not fit ends the stream.

`unknown` tells that the child got the action and gave no answer that can be used. `refused` from this program tells
that the child did not get it. A log line has no text from the world. Standard library only, with no import of `app/`:
a host that runs the image has no source code of the bot.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import re
import secrets
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

VERSION = 1
REQUEST_BYTES = 4096  # one line, with its newline
RESPONSE_BYTES = 16384
DEADLINE_MAX_MS = 60_000
LIFE_MAX = 240  # seconds
OPEN_WAIT = 10.0  # seconds from the connection to the line `open`
GRACE = 1.0  # seconds from SIGTERM to SIGKILL
TICK = 0.25  # seconds between two looks at the memory of the child

NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
REASON = re.compile(r"[a-z0-9_]{0,40}")
IDENTITY = {"v": int, "generation": str, "session": str, "visit": str, "seq": int}
REQUEST = {**IDENTITY, "op": str, "deadline_ms": int}
ANSWER = {**IDENTITY, "status": str, "reason": str, "data": dict}


class End(Exception):
    """The stream ends, for this reason."""


@dataclass(frozen=True)
class Config:
    socket: str
    lock: str
    peer_uid: int
    generation: str
    command: list
    life_seconds: int = LIFE_MAX
    memory_mb: int = 256

    def __post_init__(self) -> None:
        texts = (self.socket, self.lock, self.generation, *self.command)
        numbers = (self.peer_uid, self.life_seconds, self.memory_mb)
        if type(self.command) is not list or {*map(type, texts)} != {str} or {*map(type, numbers)} != {int}:
            raise ValueError("a value has a wrong type")
        if not all(os.path.isabs(p) for p in (self.socket, self.lock, *self.command[:1])) or not self.command:
            raise ValueError("socket, lock and command[0] must be absolute paths")
        if not NAME.fullmatch(self.generation) or not 1 <= self.life_seconds <= LIFE_MAX or self.memory_mb < 1:
            raise ValueError("generation, life_seconds or memory_mb is outside its range")


def shape(frame: dict) -> dict:
    """The exact type of each field: `True` is no integer."""
    return {key: type(value) for key, value in frame.items()}


def _once(pairs: list) -> dict:
    if len(dict(pairs)) != len(pairs):
        raise ValueError("a key occurs two times")
    return dict(pairs)


def _finite(text: str) -> float:
    if not math.isfinite(float(text)):
        raise ValueError("not a finite number")
    return float(text)


def decode(line: bytes) -> dict:
    """One JSON object. ValueError or RecursionError when it is something else."""
    frame = json.loads(line.decode(), object_pairs_hook=_once, parse_float=_finite, parse_constant=_finite)
    if type(frame) is not dict:
        raise ValueError("not an object")
    return frame


def read_request(line: bytes) -> dict:
    try:
        frame = decode(line)
    except (ValueError, RecursionError):
        raise End("frame") from None
    if type(frame.get("v")) is not int or frame["v"] != VERSION:
        raise End("version")
    act = frame.get("op") == "act"
    if shape(frame) != (REQUEST | {"action": dict} if act else REQUEST) or frame["op"] not in ("open", "act", "close"):
        raise End("frame")
    if act and (shape(frame["action"]) != {"name": str, "args": dict} or not NAME.fullmatch(frame["action"]["name"])):
        raise End("frame")
    if not NAME.fullmatch(frame["visit"]) or not 1 <= frame["deadline_ms"] <= DEADLINE_MAX_MS:
        raise End("frame")
    return frame


def last_answer(frame: dict | None, status: str, reason: str) -> bytes:
    """An answer that this program gives. With no frame, it refuses a stream that is not open."""
    known = frame or {"v": VERSION, "generation": "", "session": "", "visit": "", "seq": 0}
    return json.dumps({**{k: known[k] for k in IDENTITY}, "status": status, "reason": reason, "data": {}}).encode()


class Lines:
    """The lines that come from one file descriptor. `gone` and `bad` are the reasons when it ends or breaks a rule."""

    def __init__(self, fd: int, limit: int, gone: str, bad: str) -> None:
        self.fd, self.limit, self.gone, self.bad = fd, limit, gone, bad
        self.kept = b""

    def fill(self) -> None:
        try:
            chunk = os.read(self.fd, RESPONSE_BYTES)
        except ConnectionResetError:
            chunk = b""
        if not chunk:
            raise End(self.gone)
        self.kept += chunk

    def take(self) -> bytes | None:
        line, newline, rest = self.kept.partition(b"\n")
        if len(line) >= self.limit:
            raise End(self.bad)
        if not newline:
            return None
        self.kept = rest
        return line


def resident(pid: int) -> int:
    """The memory of a process in bytes, 0 when it is gone."""
    try:
        with open(f"/proc/{pid}/statm", encoding="ascii") as file:
            return int(file.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except OSError:
        return 0


class Stream:
    """One stream that has the player, from the line `open` to the end of the child."""

    def __init__(self, config: Config, sock: socket.socket, lock: int, stop: threading.Event) -> None:
        self.config, self.sock, self.lock, self.stop = config, sock, lock, stop
        self.client = Lines(sock.fileno(), REQUEST_BYTES, "gone", "frame")
        self.child: Lines | None = None
        self.proc: subprocess.Popen | None = None
        self.life_end = math.inf
        self.is_open = False
        self.owed: dict | None = None  # the request that has no answer yet
        self.given = False  # the child got that request

    def run(self) -> bytes | None:
        """Give the last line for the bot, if it waits for one. The child is gone when this returns."""
        begin = time.monotonic()
        try:
            last, reason = self._talk(), "close"
        except End as end:
            last, reason = None, str(end)
            if not self.is_open:
                last = last_answer(None, "refused", reason)
            elif self.owed:
                last = last_answer(self.owed, "unknown" if self.given else "refused", reason)
        finally:
            self._end_child()
        log(f"stream end reason={reason} seconds={time.monotonic() - begin:.1f}")
        return last

    def _talk(self) -> bytes:
        line = self._next(self.client, time.monotonic() + OPEN_WAIT)
        frame = read_request(line)
        if frame["op"] != "open" or frame["session"] or frame["seq"]:
            raise End("sequence")
        if frame["generation"] != self.config.generation:
            raise End("generation")
        self._start()
        frame["session"] = secrets.token_hex(16)
        who = {key: frame[key] for key in ("generation", "session", "visit")}
        seq, done, answer = 0, line, self._ask(frame, json.dumps(frame).encode())
        self.is_open = True
        while True:
            self.owed = None
            try:
                self.sock.sendall(answer + b"\n")
            except OSError:
                raise End("gone") from None
            line = self._next(self.client, math.inf)
            if line == done:
                continue  # the kept answer goes out again
            frame = read_request(line)
            self.owed, self.given = frame, False
            if any(frame[key] != value for key, value in who.items()):
                raise End("session")
            if frame["op"] == "open" or frame["seq"] != seq + 1:
                raise End("changed" if frame["seq"] == seq else "sequence")
            seq, done, answer = seq + 1, line, self._ask(frame, line)
            if frame["op"] == "close":
                return answer

    def _start(self) -> None:
        env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG") if key in os.environ}
        try:
            # stderr can have text of the server. The lock goes to the child, so that it lasts as long as the child.
            self.proc = subprocess.Popen(
                self.config.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0, env=env, pass_fds=(self.lock,), start_new_session=True)
        except OSError:
            raise End("start") from None
        self.life_end = time.monotonic() + self.config.life_seconds
        self.child = Lines(self.proc.stdout.fileno(), RESPONSE_BYTES, "died", "body_frame")

    def _ask(self, frame: dict, line: bytes) -> bytes:
        """Give one request to the child, and give its answer."""
        self.given = True
        until = time.monotonic() + frame["deadline_ms"] / 1000
        try:
            self.proc.stdin.write(line + b"\n")
        except BrokenPipeError:
            raise End("died") from None
        raw = self._next(self.child, until)
        try:
            answer = decode(raw)
        except (ValueError, RecursionError):
            raise End("body_frame") from None
        if (shape(answer) != ANSWER or any(answer[key] != frame[key] for key in IDENTITY)
                or answer["status"] not in ("ok", "refused", "partial", "unknown")
                or not REASON.fullmatch(answer["reason"]) or bool(answer["reason"]) == (answer["status"] == "ok")):
            raise End("body_frame")
        if answer["status"] == "unknown" or (frame["op"] == "open" and answer["status"] != "ok"):
            raise End(answer["reason"])
        return raw

    def _next(self, turn: Lines, until: float) -> bytes:
        """The next line of the side that has the turn. Each other event ends the stream."""
        sides = [side for side in (self.client, self.child) if side]
        while True:
            now = time.monotonic()
            if self.stop.is_set():
                raise End("stop")
            if now >= min(until, self.life_end):
                raise End("deadline" if until < self.life_end else "life")
            if self.proc and resident(self.proc.pid) > self.config.memory_mb * 1024 * 1024:
                raise End("memory")
            for side in sides:
                if side is not turn and side.kept:
                    raise End(side.bad)
            line = turn.take()
            if line is not None:
                return line
            ready, _, _ = select.select([side.fd for side in sides], [], [], min(TICK, until - now, self.life_end - now))
            for side in sides:
                if side.fd in ready:
                    side.fill()

    def _end_child(self) -> None:
        """End the child and each process of its group. Its number stays reserved until the last signal is sent."""
        if self.proc is None:
            return
        pid, kill_at = self.proc.pid, time.monotonic() + GRACE
        self.proc.stdin.close()
        os.killpg(pid, signal.SIGTERM)
        while time.monotonic() < kill_at and not os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG):
            time.sleep(0.02)
        os.killpg(pid, signal.SIGKILL)
        self.proc.wait()
        self.proc.stdout.close()


def log(text: str) -> None:
    print(f"world-body {text}", file=sys.stderr, flush=True)


def take_lock(path: str) -> int | None:
    """The lock of the player as a file descriptor, or None when a stream or a child has it."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def serve(config: Config, sock: socket.socket, stop: threading.Event) -> None:
    """One connection: who it is, the player, the stream, and the last answer."""
    with sock:
        sock.settimeout(1.0)
        uid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
        if uid != config.peer_uid:
            log(f"stream refused reason=peer uid={uid}")
            last = last_answer(None, "refused", "peer")
        elif (lock := take_lock(config.lock)) is None:
            log("stream refused reason=busy")
            last = last_answer(None, "refused", "busy")
        else:
            try:
                last = Stream(config, sock, lock, stop).run()
            finally:
                os.close(lock)
        with contextlib.suppress(OSError):
            if last:
                sock.sendall(last + b"\n")
            sock.shutdown(socket.SHUT_WR)
            # A close with unread data resets the socket, and the bot can lose the last answer.
            for _ in range(8):
                if not sock.recv(REQUEST_BYTES):
                    break


def listen(path: str) -> socket.socket:
    """The socket of mode 0660, in a folder where only the user of this program can replace it."""
    folder = os.stat(os.path.dirname(path))
    if folder.st_uid != os.geteuid() or folder.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise SystemExit("the folder of the socket must belong to the user of this program, and only that user can write in it")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    if os.path.lexists(path):
        if server.connect_ex(path) == 0 or not stat.S_ISSOCK(os.lstat(path).st_mode):
            raise SystemExit("the path of the socket is in use")
        os.unlink(path)
    old = os.umask(0o117)
    try:
        server.bind(path)
    finally:
        os.umask(old)
    server.listen(4)
    return server


def _on_signal(action) -> None:
    for each in (signal.SIGTERM, signal.SIGINT):
        signal.signal(each, action)


def _leave(*_signal) -> None:
    """The first signal ends the program. A second one must not stop the end of the child."""
    _on_signal(signal.SIG_IGN)
    sys.exit(0)


def main(argv: list[str]) -> int:
    try:
        with open(argv[0], encoding="utf-8") as file:
            config = Config(**json.load(file))
    except (IndexError, OSError, TypeError, ValueError) as error:
        raise SystemExit(f"config: {type(error).__name__}: {error}") from None
    server, stop = listen(config.socket), threading.Event()
    _on_signal(_leave)
    try:
        try:
            lock = take_lock(config.lock)
        except OSError as error:
            raise SystemExit(f"config: lock: {type(error).__name__}: {error}") from None
        if lock is not None:  # a body that a killed supervisor left can have it: then `open` gets `busy`
            os.close(lock)
        log("ready")
        while True:
            threading.Thread(target=serve, args=(config, server.accept()[0], stop)).start()
    finally:
        _on_signal(signal.SIG_IGN)  # also after an error, with no signal before
        stop.set()  # each stream ends its child; the program waits for the threads
        os.unlink(config.socket)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
