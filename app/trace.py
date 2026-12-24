"""A debug log with topics that can be turned on and off (2026-11-11).

On 2026-11-11 three of four bubbles of a reply were not sent, and no log line
said so: the cause was found from the rows in the database. `app.log` and
`events.log` say what happened. This log says why: the values that a decision
used.

- `DEBUG_TOPICS` is a list of topics with commas, or `all`. Empty: off.
- The lines go to `debug.log` in LOG_DIR, and to no other log. The file goes
  to `debug.log.1` at 10 MB or when its first line is older than FILE_AGE
  (one day). `debug.log.start` keeps the write time of that first line across
  restarts, and a rotated file gets it as its mtime. `enforce_age` (at the
  start and every 10 minutes, also with the topics off) rotates an old file
  that gets no line, and deletes a rotated file when its first line is older
  than KEEP_DAYS. So no line stays longer than KEEP_DAYS and 10 minutes while
  the bot runs. With no LOG_DIR they go to stdout, with no chat text.
- A debug line has IDs, counts, lengths, scores and the branch that the code
  took. It also has text (what the model answered, a bubble, the arguments of
  a tool), cut to VALUE_CHARS: decision (2026-11-11): a DEBUG
  line shows the text by default. This text can be the words of a member, and
  /forgetme does not reach a log. So the debug log is off until a topic is
  on, the older files of the debug log are deleted after KEEP_DAYS days,
  secrets are removed as in the other logs, and `DEBUG_TEXT=false` gives the
  lines with the length of each text only.
- `trace` never raises: a debug line must not break a reply.
- Turn ID: `turn(kind)` opens a turn (a reply, a proactive tick, a visit, ...). Each log
  line that is written inside it, from `trace` or from `logging`, ends with `turn=<id>`
  (8 hex characters). Tasks that the turn starts have the same ID.
- Flight recorder: `trace` also puts each line in a ring buffer of RECORDER_LINES lines, for
  each topic, also when the topic is off. The buffer has no chat text: a `text()` value is its
  length only. When a line of level ERROR is written, `RecorderHandler` writes the buffer
  lines of that turn to `errors.log` as WARN lines that start with `recorder:`.
- Activity: `turn()` of a kind of `activity.KINDS` opens a summary in `app/activity.py`, each
  `trace` line of a decision adds a step to it, and an ERROR line inside the turn marks it. The page
  Activity of the control app reads it. Also when each topic is off; no chat text.

Topics:
- `reply`: the gates of a reply (rate windows, the bubble limit), what the
  model answered, the bubbles after the parse, and each bubble that was sent
  or was not sent.
- `sticker`: the emotion, the candidates with their scores, and the pick.
- `tools`: each tool call with its arguments, and the start of its result.
- `prompt`: the size of each section of the system message of a reply, and of the newest turns. Each
  section that changes between replies with its text (cut to PROMPT_CHARS), and a hash of each section
  that does not (the persona, the guidance, the tools: `digest`).
- `proactive`: why she wrote first, or why she did not; the note, activity and link IDs in
  her prompt, what the model answered, each bubble with its message ID; each note event
  (`note created`, `note passed`, `note closed how=tag|topic|same_topic|let_go|reset`).
- `world`: each action of a visit to her world (the action name and its
  result), her note, her wish and her goal at the end of the visit.
- `phone`: each screen of a turn on her phone (the app in front and the
  element list), each action with its arguments and its result, and her note.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import hashlib
import json
import logging
import math
import os
import secrets
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from . import activity

TOPICS = ("reply", "sticker", "tools", "prompt", "proactive", "world", "phone")
ALL = "all"
VALUE_CHARS = 400
#: The cap of a prompt section and of the member texts of a batch: `text(value, limit=PROMPT_CHARS)`.
#: Other values keep VALUE_CHARS.
PROMPT_CHARS = 2000
FILE_NAME = "debug.log"
FILE_BYTES = 10 * 1024 * 1024
KEEP_DAYS = 7
#: The oldest first line of `debug.log`, in seconds, before the file goes to `debug.log.1`.
FILE_AGE = 86400
#: A file rotates at the latest one day after its first line and goes KEEP_DAYS after it, so KEEP_DAYS files
#: hold a week; one more for the files that rotate at FILE_BYTES.
FILE_COUNT = KEEP_DAYS + 1
#: `debug.log.start` holds the write time of the first line of `debug.log`.
START_SUFFIX = ".start"
RECORDER_LINES = 200
#: With no turn, a dump has the newest lines of this count.
RECORDER_NO_TURN_LINES = 50
#: At most one dump in this time (seconds).
RECORDER_GAP = 60.0
#: The prefix of a dump line. It has no word that the test runner reads as a failure.
RECORDER_PREFIX = "recorder:"
RECORDER_LOGGER = "nami.recorder"
_TURNS_KEPT = 256
#: The time at the start of each line of `debug.log`, with the year and the zone: `2026-12-05 21:15:47+0800`.
#: The other logs keep `MM-DD HH:MM:SS`: `ops/error_issues.py` reads that form in `errors.log`.
DATE_FORMAT = "%Y-%m-%d %H:%M:%S%z"
LINE_FORMAT = "%(asctime)s %(message)s"

_log = logging.getLogger("nami.trace")
# Not to the root logger: these lines must stay out of app.log and events.log.
_log.propagate = False
_on: frozenset[str] = frozenset()
_with_text = False


def parse_topics(value: Any) -> frozenset[str]:
    """The known topics in `value` (text with commas, or a list). `all` is each topic."""
    if isinstance(value, str):
        value = value.replace(" ", ",").split(",")
    try:
        names = {str(name).strip().casefold() for name in value or ()}
    except TypeError:
        return frozenset()
    return frozenset(TOPICS) if ALL in names else frozenset(names & set(TOPICS))


def _start_file(base: Path) -> Path:
    """The file that keeps the write time of the first line of `debug.log` across restarts."""
    return base.with_name(base.name + START_SUFFIX)


def _rotated(base: Path) -> list[Path]:
    """`debug.log.1` ... `debug.log.<FILE_COUNT>`: the names that a rotation gives."""
    return [base.with_name(f"{base.name}.{n}") for n in range(1, FILE_COUNT + 1)]


def _read_start(base: Path, now: float) -> float | None:
    """The write time of the first line of `base`, from `debug.log.start`. None: the file has no line.

    A file with lines and no valid start file (a file from before 2026-11-30, a start file that was not
    written, a time after `now`) gets its mtime, and that value goes to the start file at once, so a
    restart does not move it again. The mtime is not older than the first line: such a file can keep
    a line up to its mtime minus its first line longer. Decision (2026-11-30): the lines that are
    in production at the deploy are not deleted at once; they follow the 7 days from their last change.
    """
    try:
        stat = base.stat()
    except FileNotFoundError:
        return None
    except OSError:
        return 0.0
    if not stat.st_size:
        return None
    try:
        value = float(_start_file(base).read_text(encoding="ascii").strip())
        if math.isfinite(value) and 0.0 <= value <= now:
            return value
    except (OSError, ValueError, UnicodeDecodeError):
        pass
    value = min(stat.st_mtime, now)
    try:
        _write_start(base, value)
    except OSError as exc:
        logging.getLogger(__name__).warning("Debug log start time not written error=%s", type(exc).__name__)
    return value


def _write_start(base: Path, value: float) -> None:
    fd = os.open(_start_file(base), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as out:
        out.write(repr(float(value)))


def _clear_start(base: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        _start_file(base).unlink()


def _rotate(base: Path, started: float) -> None:
    """Move `base` to `debug.log.1`, with the write time of its first line as its mtime.

    `purge_old` reads that mtime as the age of the oldest line of the file. The older files move up
    only to the first free number, so a second call after a failed one deletes no older file.
    """
    names = _rotated(base)
    # Before a rename: if this fails, nothing moved. A rename keeps the mtime.
    os.utime(base, (started, started))
    # The first free number; with none free, the oldest file goes.
    free = next((n for n, path in enumerate(names) if not path.exists()), len(names) - 1)
    with contextlib.suppress(FileNotFoundError):
        names[free].unlink()
    for n in range(free, 0, -1):
        names[n - 1].rename(names[n])
    base.rename(names[0])


def purge_old(log_dir: str | Path, *, now: float | None = None, keep_days: int = KEEP_DAYS) -> int:
    """Delete the older files of the debug log (`debug.log.1`, ...) whose first line is older than `keep_days`
    days. The mtime of such a file is the write time of its first line (`_rotate`). Returns the count."""
    limit = (time.time() if now is None else now) - keep_days * 86400
    removed = 0
    try:
        # Only `debug.log.<ASCII digits>`: not `debug.log.start`, not `debug.log.backup.1`.
        files = [
            p for p in Path(log_dir).glob(f"{FILE_NAME}.*")
            if (rest := p.name.removeprefix(f"{FILE_NAME}.")).isascii() and rest.isdigit()
        ]
    except OSError:
        return 0
    for path in files:
        try:
            if path.is_file() and not path.is_symlink() and path.stat().st_mtime < limit:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


class _AgedFileHandler(RotatingFileHandler):
    """A `RotatingFileHandler` that also rotates when the first line of the file is older than `max_age`
    seconds. The write time of the first line is in `debug.log.start`, so a restart does not reset it."""

    def __init__(self, filename: str | Path, *, max_age: float, **kwargs: Any) -> None:
        super().__init__(filename, **kwargs)
        self.max_age = float(max_age)
        self.started = _read_start(Path(self.baseFilename), time.time())

    def aged(self, now: float) -> bool:
        return self.started is not None and now - self.started > self.max_age

    def shouldRollover(self, record: logging.LogRecord) -> int:
        if self.aged(record.created):
            return 1
        return super().shouldRollover(record)

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None  # type: ignore[assignment]
        base = Path(self.baseFilename)
        _rotate(base, 0.0 if self.started is None else self.started)
        # Before the open: if the open fails, the next line opens an empty file and does not rotate again.
        self.started = None
        _clear_start(base)
        if not self.delay:
            self.stream = self._open()

    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        # The first line that is in the file sets its age. A line that `emit` could not write sets nothing.
        if self.started is not None or self.stream is None:
            return
        try:
            written = self.stream.tell() > 0
        except (OSError, ValueError):
            return
        if not written:
            return
        self.started = record.created
        try:
            _write_start(Path(self.baseFilename), record.created)
        except OSError as exc:
            # After a restart the file then has no start time, and it rotates at once.
            logging.getLogger(__name__).warning("Debug log start time not written error=%s", type(exc).__name__)


def enforce_age(log_dir: str | Path | None, *, now: float | None = None) -> int:
    """Rotate `debug.log` when its first line is older than FILE_AGE, and delete the older files whose first
    line is older than KEEP_DAYS. It works with the topics off and when no line comes.
    The start and the maintenance loop of `app/main.py` call it. Returns the count of deleted files."""
    if not log_dir:
        return 0
    now = time.time() if now is None else now
    base = Path(log_dir) / FILE_NAME
    handler = next(
        (h for h in list(_log.handlers)
         if isinstance(h, _AgedFileHandler) and h.baseFilename == os.path.abspath(base)),
        None,
    )
    try:
        if handler is not None:
            # The purge runs under the lock of the handler too: a rotation of a trace() line moves
            # the files between the test of the age and the unlink otherwise.
            handler.acquire()
            try:
                if handler.aged(now):
                    handler.doRollover()
                return purge_old(log_dir, now=now)
            finally:
                handler.release()
        else:
            started = _read_start(base, now)
            if started is None:
                _clear_start(base)
            elif now - started > FILE_AGE:
                _rotate(base, started)
                _clear_start(base)
    except OSError as exc:
        logging.getLogger(__name__).warning("Debug log not rotated error=%s", type(exc).__name__)
    return purge_old(log_dir, now=now)


def configure(
    topics: Any,
    log_dir: str | Path | None = None,
    formatter: logging.Formatter | None = None,
    *,
    with_text: bool = False,
) -> frozenset[str]:
    """Turn the topics on, and send the lines to `debug.log` in `log_dir`. Returns the topics that are on.

    `with_text` is DEBUG_TEXT (on by default in the settings): the lines can hold chat text.
    """
    global _on, _with_text
    for handler in list(_log.handlers):
        _log.removeHandler(handler)
        handler.close()
    _states.clear()
    _on = parse_topics(topics)
    _with_text = bool(with_text)
    enforce_age(log_dir)
    if not _on:
        return _on
    handler: logging.Handler | None = None
    if log_dir:
        try:
            Path(log_dir).mkdir(parents=True, exist_ok=True)
            handler = _AgedFileHandler(
                Path(log_dir) / FILE_NAME, max_age=FILE_AGE, maxBytes=FILE_BYTES, backupCount=FILE_COUNT,
                encoding="utf-8",
            )
        except OSError as exc:
            logging.getLogger(__name__).warning("Debug log in %s unavailable: %s; it goes to stdout", log_dir, type(exc).__name__)
    if handler is None:
        handler = logging.StreamHandler(sys.stdout)
        # The 7 days and the 10 MB are limits of the file. Stdout has no such limit, so it gets no chat text.
        _with_text = False
    handler.setFormatter(formatter or logging.Formatter(LINE_FORMAT, datefmt=DATE_FORMAT))
    _log.addHandler(handler)
    _log.setLevel(logging.DEBUG)
    return _on


def set_topics(topics: Any) -> frozenset[str]:
    """Change the topics while the bot runs. The file stays the same. Returns the topics that are on."""
    global _on, _with_text
    wanted = parse_topics(topics)
    if wanted and not _log.handlers:
        # Never configured (DEBUG_TOPICS was empty at the start): the lines go to stdout, with no chat text.
        _with_text = False
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter(LINE_FORMAT, datefmt=DATE_FORMAT))
        _log.addHandler(handler)
        _log.setLevel(logging.DEBUG)
    _on = wanted
    return _on


def topics_on() -> frozenset[str]:
    return _on


def tracing(topic: str) -> bool:
    """True when `topic` is on. Use it before work that only a debug line needs."""
    return topic in _on


class _Text:
    """A value that can be chat text. `trace` shows it, or only its size with DEBUG_TEXT=false.

    The work is done when the line is written, so a call site pays nothing when its topic is off.
    """

    __slots__ = ("limit", "value")

    def __init__(self, value: Any, limit: int = VALUE_CHARS) -> None:
        self.value = value
        self.limit = limit

    def __str__(self) -> str:
        if _with_text:
            return clip(self.value, self.limit)
        return hidden(self.value)


def hidden(value: Any) -> str:
    """Chat text as its size only: `<12 chars>` for a string, `<list>` for other values."""
    if isinstance(value, str):
        return f"<{len(value)} chars>"
    return f"<{type(value).__name__}>"


def text(value: Any, *, limit: int = VALUE_CHARS) -> _Text:
    """Mark a value as chat text for a debug line (a string, or a list or a dict that holds text).

    `limit` is the cut in characters: VALUE_CHARS, or PROMPT_CHARS for a prompt section or the texts of a batch."""
    return _Text(value, limit)


def digest(value: str) -> str:
    """A short hash of a text that does not change between lines (a stable prompt section): the first 12 hex
    characters of its SHA-256. Two lines with the same hash had the same text."""
    return hashlib.sha256(str(value).encode("utf-8", "replace")).hexdigest()[:12]


def clip(value: Any, limit: int = VALUE_CHARS) -> str:
    """A value on one line, cut to `limit` characters. Lists and dicts as JSON."""
    try:
        if isinstance(value, (dict, list, tuple)):
            text = json.dumps(value, ensure_ascii=False, default=str)
        else:
            text = str(value)
    except (TypeError, ValueError, RecursionError):
        text = f"<{type(value).__name__}>"
    text = " ".join(text.split())
    return text if len(text) <= limit else f"{text[:limit]}…(+{len(text) - limit})"


# --- Turn ID -----------------------------------------------------------------------------

#: (id, kind) of the turn that the running task is in. asyncio copies the context into each
#: task that is created, so a task that a turn starts has the ID of that turn.
_TURN: contextvars.ContextVar[tuple[str, str, int | None] | None] = contextvars.ContextVar("nami_turn", default=None)


def turn_id() -> str:
    """The ID of the turn that the code runs in, or an empty string."""
    current = _TURN.get()
    return current[0] if current else ""


def turn_kind() -> str:
    current = _TURN.get()
    return current[1] if current else ""


@contextlib.contextmanager
def turn(kind: str, chat: int | None = None) -> Iterator[str]:
    """Open a turn of `kind` (`reply`, `proactive`, `visit`, `hobby`, `diary`, ...). Gives its ID.

    The lines that the code writes inside get `turn=<id>`. `chat` (the chat ID, if the turn has
    one) is in the header of a recorder dump.
    """
    new_id = secrets.token_hex(4)
    token = _TURN.set((new_id, str(kind), chat))
    activity.begin(new_id, str(kind), chat)
    failed = cancelled = False
    try:
        yield new_id
    except BaseException as exc:
        # The summary of the page Activity tells how the turn ended; the exception goes on.
        cancelled = type(exc).__name__ == "CancelledError"
        failed = not cancelled
        raise
    finally:
        _TURN.reset(token)
        activity.end(new_id, failed=failed, cancelled=cancelled)


def in_turn(kind: str) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """Decorator for a coroutine function: it runs in a turn of `kind`.

    When the caller is already in a turn of the same kind, the function joins that turn: a
    reply that goes through `_flush_later`, `_flush_and_assess` and `_flush` has one ID.
    """

    def wrap(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @functools.wraps(func)
        async def run(*args: Any, **kwargs: Any) -> Any:
            if turn_kind() == kind:
                return await func(*args, **kwargs)
            with turn(kind):
                return await func(*args, **kwargs)

        return run

    return wrap


_make_record = logging.getLogRecordFactory()


def _record_with_turn(*args: Any, **kwargs: Any) -> logging.LogRecord:
    """Put `turn=<id>` at the end of each message that is made inside a turn (any logger, any level)."""
    record = _make_record(*args, **kwargs)
    current = _TURN.get()
    if current is not None:
        record.turn_id = current[0]
        record.turn_kind = current[1]
        record.turn_chat = current[2]
        record.msg = f"{record.msg} turn={current[0]}"
        if record.levelno >= logging.ERROR:
            activity.error(current[0])
    return record


if getattr(logging.getLogRecordFactory(), "_nami_turn", False) is False:
    _record_with_turn._nami_turn = True  # type: ignore[attr-defined]  # noqa: SLF001 - a mark on our own function
    logging.setLogRecordFactory(_record_with_turn)


# --- Flight recorder ----------------------------------------------------------------------

#: (time, turn ID, topic, what, ((key, value), ...)). Chat text is already a length.
_buffer: deque[tuple[float, str, str, str, tuple[tuple[str, Any], ...]]] = deque(maxlen=RECORDER_LINES)
_recording = True
_dumped_turns: deque[str] = deque(maxlen=_TURNS_KEPT)
_last_dump = float("-inf")
_SCALARS = (int, float, bool, type(None))


def _kept(value: Any) -> Any:
    """A value for the buffer. It must be cheap: the work of the format is done at the dump."""
    if isinstance(value, (*_SCALARS, str)):
        return value
    if isinstance(value, _Text):
        return hidden(value.value)
    if isinstance(value, (list, tuple)):
        return tuple(value)
    if isinstance(value, dict):
        return dict(value)
    return clip(value, 120)


def set_recorder(on: bool) -> None:
    """Turn the buffer on or off (off with LOG_LEVEL=NONE). Off also empties it."""
    global _recording
    _recording = bool(on)
    if not _recording:
        _buffer.clear()


def recorder_reset() -> None:
    """Empty the buffer and forget the dumps (for tests)."""
    global _last_dump
    _buffer.clear()
    _dumped_turns.clear()
    _last_dump = float("-inf")


def recorded() -> list[tuple[float, str, str, str, tuple[tuple[str, Any], ...]]]:
    return list(_buffer)


def _line_of(entry: tuple[float, str, str, str, tuple[tuple[str, Any], ...]]) -> str:
    _, _, topic, what, pairs = entry
    parts = " ".join(f"{key}={clip(value, 120)}" for key, value in pairs)
    return f"[{topic}] {what}{f' {parts}' if parts else ''}"


def dump_recorder(turn: str = "", kind: str = "", reason: str = "", chat: int | None = None) -> list[str]:
    """The lines to write for an ERROR line of `turn`; the lines leave the buffer.

    Empty when the turn was dumped before, when a dump was made less than RECORDER_GAP seconds
    ago, or when the buffer has no line for it. With no `turn`: the newest RECORDER_NO_TURN_LINES.
    """
    global _last_dump
    now = time.monotonic()
    if now - _last_dump < RECORDER_GAP or (turn and turn in _dumped_turns):
        return []
    if turn:
        picked = [entry for entry in list(_buffer) if entry[1] == turn]
    else:
        picked = list(_buffer)[-RECORDER_NO_TURN_LINES:]
    if not picked:
        return []
    _last_dump = now
    if turn:
        _dumped_turns.append(turn)
    for entry in picked:
        with contextlib.suppress(ValueError):
            _buffer.remove(entry)
    head = f"{RECORDER_PREFIX} dump lines={len(picked)} turn={turn or '-'} kind={kind or '-'} chat={chat if chat is not None else '-'} after={reason or '-'}"
    return [head] + [f"{RECORDER_PREFIX} -{max(0.0, now - e[0]):.1f}s {_line_of(e)}" for e in picked]


class RecorderHandler(logging.Handler):
    """On a line of level ERROR, write the recorder lines of its turn to `target` (`errors.log`) as WARN lines."""

    def __init__(self, target: logging.Handler) -> None:
        super().__init__(level=logging.ERROR)
        self.target = target

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == RECORDER_LOGGER or not _recording:
            return
        try:
            lines = dump_recorder(
                getattr(record, "turn_id", ""), getattr(record, "turn_kind", ""), record.name,
                getattr(record, "turn_chat", None),
            )
            for line in lines:
                self.target.handle(
                    logging.LogRecord(RECORDER_LOGGER, logging.WARNING, __file__, 0, line, None, None)
                )
        except Exception:
            return


#: (topic, what, key) -> [the state of the last line that went to the file, the lines not written since, the time of
#: that line]. `trace_change` reads it; `configure` empties it.
_states: dict[tuple[str, str, Any], list[Any]] = {}
#: At most this many keys; the oldest goes first (a key is a chat).
_STATES_KEPT = 4096


def trace_change(topic: str, what: str, key: Any, state: str, **values: Any) -> None:
    """`trace`, but the line goes to `debug.log` only when `state` differs from the last line of `key`.

    For a line that a loop writes on each tick (`Gate stopped` of each chat each minute). The flight recorder and
    the page Activity get each line, as from `trace`. A line that goes to the file after some that did not has
    `repeats=` (the lines not written) and `for_seconds=` (since the last line of the key that was written).
    `forget_change(topic, what, key)` makes the next line of the key go to the file. Never raises.
    """
    try:
        slot = (topic, what, key)
        now = time.time()
        last = _states.get(slot)
        if last is not None and last[0] == state:
            last[1] += 1
            # The buffer and the Activity steps, with no file line: `trace` with the topic off writes nothing.
            activity.observe(turn_id(), topic, what, values)
            if _recording:
                _buffer.append((
                    time.monotonic(), turn_id(), topic, what,
                    tuple((k, _kept(v)) for k, v in values.items()),
                ))
            return
        extra: dict[str, Any] = {}
        if last is not None and last[1]:
            extra = {"repeats": last[1], "for_seconds": int(now - last[2])}
        if len(_states) >= _STATES_KEPT and slot not in _states:
            _states.pop(next(iter(_states)))
        _states[slot] = [state, 0, now]
        trace(topic, what, **values, **extra)
    except Exception:
        return


def forget_change(topic: str, what: str, key: Any) -> None:
    """The next `trace_change` line of `key` goes to the file (a gate opened, so a new stop is news)."""
    _states.pop((topic, what, key), None)


def trace(topic: str, what: str, **values: Any) -> None:
    """One debug line: the topic, what happened, and the values that the decision used. Never raises.

    A value that can be chat text must go through `text()`. Each call also fills the flight
    recorder (a `text()` value as its size only) and the steps of the page Activity
    (`app/activity.py`), also when the topic is off.
    """
    try:
        activity.observe(turn_id(), topic, what, values)
        if _recording:
            _buffer.append((
                time.monotonic(), turn_id(), topic, what,
                tuple((key, _kept(value)) for key, value in values.items()),
            ))
        if topic not in _on:
            return
        # A `text()` value cuts itself one time; it is not cut again here.
        parts = " ".join(
            f"{key}={value if isinstance(value, _Text) else clip(value)}" for key, value in values.items()
        )
        _log.debug("[%s] %s%s", topic, what, f" {parts}" if parts else "")
    except Exception:
        return
