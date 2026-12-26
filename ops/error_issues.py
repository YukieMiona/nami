#!/usr/bin/env python3
"""Make one GitHub issue for each class of production error.

`ERROR_ISSUES_REPO` in the `.env` of the deploy root names the repository (`OWNER/NAME`). It has no default:
with no value the program does nothing. So the errors of a bot go only where its own operator wants them.
Use a private repository: the filters below hide IDs and names, but a bug report of hers is free text.

A cron job runs this program from `ops/` (`install_watchdog.sh`, each 30 minutes). It reads the new
`ERROR` lines of `errors.log` since the last run (a state file in `run/` of the deploy root),
groups them by class, and for each class makes one issue with the label `production-error`, or adds
one comment with the new count to the open issue of that class.

The class of a line is its logger and the words of its message before the first `key=` or ` - `
(for example `app.handlers.core: Reply flush failed`). The issue has counts, times, turn IDs, and
for the newest turn its recorder lines (the dump that `app/trace.py` writes after its head line
`recorder: dump lines=N turn=<id>`). Each line is made safe first:
- `safe_line` (the recorder lines): a quoted part, a value that is not a short token, and each value
  of a name or text key become their length; a number of 6 digits or more (a chat, user or message
  ID of production, rule 9 of AGENTS.md) becomes `<id>`; a line is cut at the first character that
  is not ASCII;
- `safe_sample` (the `ERROR` line): only its class, its safe `key=value` pairs and the names of
  exceptions; no other text of the message.
The log rules of `AGENTS.md` keep chat text out of these lines; this is a second guard.

Her bug reports: `app/report_bug.py` keeps each report that it sent to the owners in
one plans row of `bot.db` (kind `bug_report`, key `sent`). This program opens the database read-only
(`mode=ro`), and posts each report one time as an issue with the label `from-nami`. The issue has the
place, what she expected, what went wrong, the kind of chat (group, private or none; not the chat ID),
the turn ID and the time. `report_refusal` refuses a report that has a URL, an @mention, 6 digits or
more (with single spaces or "-" between them), a display name or a username of a member in the store,
a name that a member who used /forgetme had, a name of MUTED_NAMES (`.env` and
`data/env_override.json`), or a finding of `verify_open_source_clean.scan_text_content`. A refused
report is not posted and is not tried again: the owners have it as a direct message already. The state
file keeps the outcome of each report under `reports` (report ID -> `posted #<n>` or
`refused <reason>`), and drops a report that is not in the database any more. Each post and each
refusal prints one line with the report ID and no text of the report.

    python3 ops/error_issues.py --dry-run          # print what would be posted; change nothing

The paths come from `OPS_HOME` (default `/opt/nami/ops`): the log is `<root>/data/logs/errors.log`,
the database `<root>/data/bot.db` and the state `<root>/run/error_issues.json`, where `<root>` is the
folder above `OPS_HOME`. The program needs only the standard library and `gh` (signed in for the user
of the cron job).
"""

from __future__ import annotations

import argparse
import builtins
import dataclasses
import hashlib
import importlib.util
import inspect
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

try:
    if __package__:
        from . import backup_user
    else:
        import backup_user
except ImportError:
    backup_user = None

# Two 10 MiB logs can expand to 120 MiB when JSON escapes each byte as six ASCII bytes.
# Leave another 8 MiB for the line list and cursor. Check the limit before parsing the pipe.
MAX_READ_BYTES = 128 * 1024 * 1024
REPO_KEY = "ERROR_ISSUES_REPO"
REPO_NAME = re.compile(r"[a-z0-9][\w-]*/(?!\.\.?$)[\w.-]+", re.ASCII | re.IGNORECASE)
LABEL = "production-error"
LABEL_COLOR = "B60205"
#: At most this many issues or comments in one run; the other classes stay in the state for the next run.
MAX_POSTS = 10
#: At most this many turn IDs and recorder lines in one issue or comment.
MAX_TURNS = 5
MAX_RECORDER = 20
LINE = re.compile(r"^(\d\d-\d\d \d\d:\d\d:\d\d) (ERROR|WARNING|WARN)\s+([\w.]+): (.*)$")
TURN = re.compile(r" turn=([0-9a-f]{8})$")
DUMP = re.compile(r"^recorder: dump lines=(\d+) turn=([0-9a-f]{8}|-)")
PAIR = re.compile(r"(\w+)=(\S+)")
#: The names of exceptions (aiogram, httpx, the model client): CamelCase with one of these endings.
EXCEPTION = re.compile(r"\b[A-Z][A-Za-z0-9]*(?:Error|Exception|BadRequest|RetryAfter|Exceeded|Timeout|Conflict|Forbidden|NotFound)\b")
#: A value that can stay in an issue: a short token with no spaces.
TOKEN = re.compile(r"^[\w.:/+@-]{1,48}$")
#: Keys whose value is a name or a text also when it is short: only its length goes out.
TEXT_KEYS = frozenset({"name", "names", "user_name", "username", "nick", "title", "text", "query", "caption",
                       "content", "prompt", "answer", "reply", "note", "word", "words"})
LONG_NUMBER = re.compile(r"(?<![\w.])-?\d{6,}(?!\w)")
MARK = "<!-- error-class: {} -->"

#: Her bug reports: the plans row that `app/report_bug.py` writes (keep the names the same).
REPORT_KIND = "bug_report"
REPORT_KEY = "sent"
REPORT_LABEL = "from-nami"
REPORT_COLOR = "1D76DB"
REPORT_MARK = "<!-- nami-report: {} -->"
REPORT_PLACES = frozenset({"world", "phone", "tool", "reply", "other"})
#: The same limits as `app/report_bug.py` (WHAT_CHARS, EXPECTED_CHARS).
REPORT_CHARS = {"what": 300, "expected": 200}
REPORT_ID = re.compile(r"^[0-9a-f]{12}$")
#: The plans kind of the members who used /forgetme (`app/db/tables.py`, `OPTOUT_KIND`).
OPTOUT_KIND = "profile_optout"
URL = re.compile(r"[a-z][a-z0-9+.-]*://|\bwww\.|\bt\.me/|\b[\w-]+\.[a-z]{2,}/\w|\b[\w-]+\.(?:com|net|org|io|me|cn|jp|tw|hk|ru|co|page|dev|app|xyz|top|info)\b",
                 re.IGNORECASE)
MENTION = re.compile(r"@\w")
#: 6 digits or more, also with one space or "-" between them (an ID, a phone number).
DIGITS = re.compile(r"\d(?:[ -]?\d){5,}")


@dataclass
class ErrorClass:
    key: str
    count: int = 0
    first: str = ""
    last: str = ""
    sample: str = ""
    turns: list[str] = field(default_factory=list)
    recorder: list[str] = field(default_factory=list)

    def merge(self, other: ErrorClass) -> None:
        """Add the lines of a later run."""
        self.count += other.count
        self.first = self.first or other.first
        self.last = other.last or self.last
        self.sample = other.sample or self.sample
        self.turns = (self.turns + [t for t in other.turns if t not in self.turns])[-MAX_TURNS:]
        self.recorder = other.recorder or self.recorder


def _safe_pair(found: re.Match[str]) -> str:
    """One `key=value`: the value stays when it is a short token and the key is not one of a name or a
    text (`TEXT_KEYS`); else only its length stays. A quoted part that was already made its length stays."""
    key, value = found.group(1), found.group(2)
    if re.fullmatch(r"<\d+_chars>", value):
        return found.group(0)
    if key.lower() not in TEXT_KEYS and TOKEN.match(value):
        return found.group(0)
    return f"{key}=<{len(value)} chars>"


def _ascii_only(text: str) -> str:
    for index, char in enumerate(text):
        if ord(char) > 127:
            return text[:index] + "<cut: not ASCII>"
    return text


def safe_line(text: str, limit: int = 240) -> str:
    """The line with each value that is not a short token replaced by its length, cut at the first
    character that is not ASCII, and at most `limit` characters."""
    # Quoted parts can hold text: only their length stays (one token, so the next step keeps it).
    out = re.sub(r"'[^']*'|\"[^\"]*\"", lambda m: f"<{len(m.group(0)) - 2}_chars>", _ascii_only(text))
    out = PAIR.sub(_safe_pair, out)
    out = LONG_NUMBER.sub("<id>", out)
    return out[:limit]


def class_of(logger: str, message: str) -> str:
    """The logger and the words of the message before the first `key=` or ` - `."""
    head = re.split(r" \w+=| - ", TURN.sub("", message), maxsplit=1)[0]
    head = re.sub(r"\d+", "N", head).strip()
    return safe_line(f"{logger}: {head}", 120)


def safe_sample(logger: str, message: str) -> str:
    """An ERROR line with no free text: its class, its safe `key=value` pairs, the names of exceptions."""
    text = _ascii_only(TURN.sub("", message))
    pairs = [_safe_pair(found) for found in PAIR.finditer(text)]
    names = sorted(set(EXCEPTION.findall(text)))
    return LONG_NUMBER.sub("<id>", " ".join([class_of(logger, message), *pairs, *names]))[:240]


def _root() -> Path:
    return Path(os.environ.get("OPS_HOME", "/opt/nami/ops")).resolve().parent


def _paths() -> tuple[Path, Path]:
    root = _root()
    return root / "data" / "logs" / "errors.log", root / "run" / "error_issues.json"


def read_new(log: Path, state: dict) -> tuple[list[str], dict]:
    """The lines after the offset of `state`, and the new offset. When the file was rotated (another
    inode, or a file shorter than the offset), the rest of the old file (`<log>.1` with the old inode)
    is read first, then the new file from its start. Only whole lines: a line that is being written
    waits for the next run."""
    stat = log.stat()
    old_inode, offset = state.get("inode"), int(state.get("offset", 0))
    lines: list[str] = []
    if old_inode == stat.st_ino and stat.st_size >= offset:
        start = offset
    else:
        start = 0
        rotated = log.with_name(log.name + ".1")
        if old_inode is not None and rotated.exists() and rotated.stat().st_ino == old_inode:
            with rotated.open("rb") as handle:
                handle.seek(offset)
                lines = handle.read().decode("utf-8", errors="replace").splitlines()
    with log.open("rb") as handle:
        handle.seek(start)
        data = handle.read()
    end = data.rfind(b"\n") + 1
    lines += data[:end].decode("utf-8", errors="replace").splitlines()
    return lines, {"inode": stat.st_ino, "offset": start + end}


def group(lines: list[str]) -> dict[str, ErrorClass]:
    """The classes of the ERROR lines, each with the recorder lines of its newest turn."""
    classes: dict[str, ErrorClass] = {}
    recorder: dict[str, list[str]] = {}
    dump_turn, dump_left = "", 0
    for line in lines:
        found = LINE.match(line)
        if not found:
            continue
        when, level, logger, message = found.groups()
        if level != "ERROR":
            if not message.startswith("recorder: "):
                continue
            head = DUMP.match(message)
            if head:
                dump_left, dump_turn = int(head.group(1)), head.group(2) if head.group(2) != "-" else ""
            elif dump_left > 0:
                dump_left -= 1
                if dump_turn:
                    recorder.setdefault(dump_turn, []).append(safe_line(message[len("recorder: "):]))
            continue
        turn = TURN.search(message)
        key = class_of(logger, message)
        item = classes.setdefault(key, ErrorClass(key=key, first=when))
        item.count += 1
        item.last = when
        item.sample = safe_sample(logger, message)
        if turn and turn.group(1) not in item.turns:
            item.turns.append(turn.group(1))
    for item in classes.values():
        item.turns = item.turns[-MAX_TURNS:]
        newest = next((turn for turn in reversed(item.turns) if recorder.get(turn)), "")
        item.recorder = recorder.get(newest, [])[-MAX_RECORDER:]
        if newest:
            item.recorder.insert(0, f"turn {newest}")
    return classes


def digest(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def text_of(item: ErrorClass, *, new: bool) -> str:
    """The body of a new issue, or of a comment on the issue of the class."""
    parts = [
        (f"Class: `{item.key}`\n\n" if new else "")
        + f"{item.count} new `ERROR` line(s), {item.first} to {item.last} (log time of the bot).",
        f"Newest line (class, safe values, exceptions): `{item.sample}`",
    ]
    if item.turns:
        parts.append("Turn IDs: " + ", ".join(f"`{turn}`" for turn in item.turns)
                     + " (`python tests/eval/nami_cli.py logs --turn <id> --dir <log folder>`)")
    if item.recorder:
        parts.append(f"Recorder lines of {item.recorder[0]} ({len(item.recorder) - 1}):\n```\n" + "\n".join(item.recorder[1:]) + "\n```")
    if new:
        parts.append("Made by `ops/error_issues.py`. Metadata only: each value that is not a short token is shown as its length.")
        parts.append(MARK.format(digest(item.key)))
    return "\n\n".join(parts)


def gh(args: list[str]) -> str:
    """One `gh` command; its output. An error of `gh` goes to the caller."""
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True, timeout=60).stdout


def open_issues(run: Callable[[list[str]], str], repo: str) -> dict[str, int]:
    """The open issue of each class: digest -> number."""
    found = json.loads(run(["issue", "list", "--repo", repo, "--label", LABEL, "--state", "open",
                            "--limit", "200", "--json", "number,body"]) or "[]")
    out = {}
    for issue in found:
        mark = re.search(r"<!-- error-class: ([0-9a-f]{12}) -->", str(issue.get("body") or ""))
        if mark:
            out[mark.group(1)] = int(issue["number"])
    return out


def post_one(item: ErrorClass, known: dict[str, int], run: Callable[[list[str]], str], repo: str) -> str:
    """Make or update the issue of one class. Returns what was done."""
    number = known.get(digest(item.key))
    if number:
        run(["issue", "comment", str(number), "--repo", repo, "--body", text_of(item, new=False)])
        return f"comment #{number} count={item.count} class={digest(item.key)}"
    run(["label", "create", LABEL, "--repo", repo, "--color", LABEL_COLOR, "--force",
         "--description", "A class of production error (ops/error_issues.py)"])
    title = f"Production error: {item.key}"[:120]
    out = run(["issue", "create", "--repo", repo, "--label", LABEL, "--title", title, "--body", text_of(item, new=True)])
    number = re.search(r"/issues/(\d+)", out or "")
    if number:
        known[digest(item.key)] = int(number.group(1))
    return f"issue count={item.count} class={digest(item.key)}"


def save(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, path)


# The names that a report must not have come from these sources. No report goes out while one of them is broken.
BROKEN_FILTERS = {
    "env_override.json": "the owner of data must be able to read it, and it must be a JSON object in UTF-8 with no BOM; MUTED_NAMES is a text or not there",
    OPTOUT_KIND: "a row of the table plans has no JSON list of names; restore the row, or that member sends /rememberme and then /forgetme",
}


class ReadError(Exception):
    """A host diagnostic or a fixed source name. Never a row or a JSON parser message."""


def _read(action, notice) -> dict:
    def collect():
        try:
            return action()
        except ReadError as exc:
            return {"failure": str(exc)}
        except (sqlite3.Error, OSError) as exc:
            return {"failure": type(exc).__name__}

    reader = getattr(backup_user, "run", None)
    options = {"max_bytes": MAX_READ_BYTES, "notice": notice, "read_home": _root()}
    try:
        inspect.signature(reader).bind(collect, **options)
    except (TypeError, ValueError):
        raise ReadError("copy the full ops/ folder") from None
    try:
        data = reader(collect, **options)
    except backup_user.JobError as exc:
        raise ReadError(str(exc)) from exc
    except (ValueError, RecursionError) as exc:
        raise ReadError("invalid data worker response") from exc
    # The host can also run collect directly when it keeps its original credentials.
    if not isinstance(data, dict) or len(json.dumps(data)) > MAX_READ_BYTES:
        raise ReadError("invalid data worker response")
    if "failure" in data:
        reason = data["failure"]
        if isinstance(reason, str) and reason in BROKEN_FILTERS:
            raise ReadError(f"{reason}: {BROKEN_FILTERS[reason]}")
        kind = getattr(builtins, reason, None) or vars(sqlite3).get(reason) if isinstance(reason, str) else None
        if isinstance(kind, type) and issubclass(kind, (OSError, sqlite3.Error)):
            raise ReadError(reason)
        raise ReadError("invalid data worker response")
    return data


def _read_log(log: Path, state: dict) -> dict:
    if not log.exists():
        return {}
    lines, cursor = read_new(log, state)
    return {"lines": lines, **cursor}


def _strings(value) -> bool:
    return isinstance(value, list) and all(isinstance(s, str) for s in value)


def run_once(log: Path, state_path: Path, run: Callable[[list[str]], str], repo: str, *,
             dry_run: bool = False, limit: int = MAX_POSTS, notice=print) -> tuple[int, list[str]]:
    """One run: read, group, post. Returns the exit code and the lines to print. The state is saved
    after each post, with the classes that are not posted yet: a failure or the limit loses nothing,
    and nothing is posted two times."""
    state = load_state(state_path)
    try:
        packet = _read(lambda: _read_log(log, state), notice)
    except ReadError as exc:
        return 1, [f"error_issues: log not read error={exc}"]
    if not packet:
        return 0, [f"error_issues: no log at {log} (set OPS_HOME, or give --log)"]
    lines = packet.pop("lines", None)
    if (not _strings(lines) or packet.keys() != {"inode", "offset"}
            or any(type(n) is not int or not 0 <= n < 2**64 for n in packet.values())):
        return 1, ["error_issues: invalid log data; state unchanged"]
    offset = packet
    # The state of the reports (`run_reports`) stays as it is in each save of this function.
    offset = {**{k: state[k] for k in ("reports",) if k in state}, **offset}
    if "inode" not in state and not dry_run:
        # The first run starts at the end of the file: the errors of the past are not posted.
        save(state_path, {**offset, "pending": []})
        return 0, [f"error_issues: first run, state at offset {offset['offset']}; nothing posted"]
    classes = {item["key"]: ErrorClass(**item) for item in state.get("pending", []) if isinstance(item, dict)}
    for key, item in group(lines).items():
        if key in classes:
            classes[key].merge(item)
        else:
            classes[key] = item
    ordered = sorted(classes.values(), key=lambda c: -c.count)
    if dry_run:
        shown = [f"--- class={digest(c.key)} count={c.count}\n{text_of(c, new=True)}\n" for c in ordered]
        return 0, [*shown, f"error_issues: dry run, {len(ordered)} class(es) in {len(lines)} new line(s)"]
    pending = list(ordered)
    save(state_path, {**offset, "pending": [dataclasses.asdict(c) for c in pending]})
    done: list[str] = []
    if not pending:
        return 0, done
    try:
        known = open_issues(run, repo)
        for item in ordered[:limit]:
            done.append(post_one(item, known, run, repo))
            pending.remove(item)
            save(state_path, {**offset, "pending": [dataclasses.asdict(c) for c in pending]})
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return 1, [*[f"error_issues: {line}" for line in done],
                   f"error_issues: gh failed error={type(exc).__name__}; {len(pending)} class(es) wait for the next run"]
    if pending:
        done.append(f"{len(pending)} class(es) wait for the next run (limit {limit})")
    return 0, [f"error_issues: {line}" for line in done]


def load_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


# ------------------------------------------------------------------ her bug reports

def read_reports(db: Path) -> list[dict]:
    """The reports in the plans row, oldest first. The database is opened read-only."""
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    try:
        row = conn.execute("SELECT payload FROM plans WHERE kind = ? AND key = ?", (REPORT_KIND, REPORT_KEY)).fetchone()
    finally:
        conn.close()
    try:
        items = json.loads(row[0] or "[]") if row else []
    except ValueError:
        return []
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def read_names(db: Path) -> tuple[frozenset[str], frozenset[str]]:
    """(the names of the members, the names that the members who used /forgetme had). A member name is
    a display name or a username in `profiles`, or a name on a message. Read-only."""
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    try:
        members = {str(n or "") for (n,) in conn.execute("SELECT name FROM profiles")}
        members |= {str(n or "").strip().lstrip("@") for (n,) in conn.execute("SELECT username FROM profiles")}
        members |= {str(n or "") for (n,) in conn.execute("SELECT DISTINCT name FROM messages")}
        kept = conn.execute("SELECT payload FROM plans WHERE kind = ?", (OPTOUT_KIND,)).fetchall()
    finally:
        conn.close()
    forgotten: set[str] = set()
    for (payload,) in kept:
        if payload == "":  # /rememberme clears the stored names this way.
            continue
        try:
            names = json.loads(payload)
        except (ValueError, TypeError, RecursionError):
            raise ReadError(OPTOUT_KIND) from None
        if not _strings(names):
            raise ReadError(OPTOUT_KIND)
        forgotten.update(names)
    return (frozenset(" ".join(n.split()) for n in members) - {""},
            frozenset(" ".join(n.split()) for n in forgotten) - {""})


def env_values(root: Path, name: str) -> list[str]:
    """Each value of the key `name` in `<root>/.env`. No other key is read."""
    try:
        lines = (root / ".env").read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except FileNotFoundError:
        return []
    except OSError:
        raise ReadError(".env") from None
    pairs = [line.strip().removeprefix("export ").partition("=") for line in lines]
    return [value.strip().strip("'\"") for key, _, value in pairs if key.strip() == name]


def _split_names(raw: list[str]) -> frozenset[str]:
    return frozenset(part for value in raw for chunk in value.split(",") for part in chunk.split() if part)


def muted_names(root: Path, *, include_env: bool = True) -> frozenset[str]:
    """The names of MUTED_NAMES in `<root>/.env` and in `<root>/data/env_override.json` (both: a name
    in one of them is enough)."""
    raw = env_values(root, "MUTED_NAMES") if include_env else []
    try:
        override = json.loads((root / "data" / "env_override.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        override = {}
    except (OSError, ValueError, RecursionError):
        raise ReadError("env_override.json") from None
    if not isinstance(override, dict) or not isinstance(override.get("MUTED_NAMES", ""), str):
        raise ReadError("env_override.json")
    raw.append(override.get("MUTED_NAMES", ""))
    return _split_names(raw)


def _name_forms(name: str) -> set[str]:
    """The name, and each part of 3 characters or more of a Latin name with spaces ("Mio Tanaka": "Tanaka")."""
    name = " ".join(name.split()).casefold()
    forms = {name}
    if " " in name and name.isascii():
        forms |= {part for part in name.split(" ") if len(part) >= 3}
    return {form for form in forms if len(form) >= 2}


def has_name(text: str, names: frozenset[str] | set[str]) -> bool:
    """True when `text` has one of `names`, without case. An end of a name that is an ASCII letter, digit
    or "_" matches only at a word end ("Mio" in "Mio said", "Mio说" and "mio_t", not in "premio"); a Chinese or
    Japanese name matches anywhere. A name of 1 character is not matched. The ends are those of `_word_edge` in
    `app/names.py`: this program runs with no `app` next to it."""
    low = " ".join(text.split()).casefold()
    for name in names:
        for form in _name_forms(name):
            first, last = (
                "" if not re.match("[0-9a-z_]", char) else "a-z" if len(form) > 2 and char.isalpha() else "0-9a-z"
                for char in (form[0], form[-1])
            )
            head = f"(?<![{first}])" if first else ""
            tail = f"(?![{last}])" if last else ""
            if re.search(head + re.escape(form) + tail, low):
                return True
    return False


def _deny_scan() -> Callable[[str, str], list[str]] | None:
    """`scan_text_content` of `verify_open_source_clean.py` next to this file, or None."""
    path = Path(__file__).with_name("verify_open_source_clean.py")
    try:
        spec = importlib.util.spec_from_file_location("_nami_verify_open_source_clean", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except (OSError, ImportError, SyntaxError):
        return None
    return getattr(module, "scan_text_content", None)


def report_refusal(item: dict, names: frozenset[str], forgotten: frozenset[str], muted: frozenset[str],
                   scan: Callable[[str, str], list[str]] | None) -> str:
    """The reason why the report must not be posted, or "". The row is model output that the bot
    checked; it is checked here again (AGENTS.md rule 4)."""
    for key, limit in REPORT_CHARS.items():
        value = item.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            return "bad_row"
    ts = item.get("ts")
    if (not isinstance(item.get("place"), str) or item["place"] not in REPORT_PLACES
            or item.get("chat") not in ("group", "private", "none")
            or not isinstance(ts, int) or isinstance(ts, bool) or not 0 < ts < 2**40
            or not isinstance(item.get("turn", ""), str) or not re.fullmatch(r"[0-9a-f]{8}|", item.get("turn", ""))):
        return "bad_row"
    text = f"{item['what']}\n{item['expected']}"
    if URL.search(text):
        return "url"
    if MENTION.search(text):
        return "mention"
    if DIGITS.search(text):
        return "digits"
    if has_name(text, forgotten):
        return "forgotten_name"
    if has_name(text, muted):
        return "muted_name"
    if has_name(text, names):
        return "member_name"
    if scan is None:
        return "denylist_unavailable"
    if scan(text, "report"):
        return "denylist"
    return ""


def report_title(item: dict) -> str:
    what = item["what"] if len(item["what"]) <= 60 else item["what"][:59] + "…"
    return f"From Nami ({item['place']}): {what}"


def report_body(item: dict) -> str:
    """The body of the issue of one report: only the fields that `report_refusal` checked."""
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(item["ts"]))

    def quote(text: str) -> str:
        return "> " + text.replace("<", "&lt;").replace(">", "&gt;")

    turn = f"`{item['turn']}`" if item.get("turn") else "none"
    return "\n\n".join([
        f"Place: `{item['place']}`. Chat: {item['chat']}. Turn ID: {turn}. Time: {when}.",
        "What went wrong, in her words:\n" + quote(item["what"]),
        "What she expected:\n" + quote(item["expected"]),
        "Made by `ops/error_issues.py` from her `report_bug` tool. The owners got the same report as a "
        "direct message. To read the lines of the turn: `python tests/eval/nami_cli.py logs --turn <id> --dir <log folder>`.",
        REPORT_MARK.format(item["id"]),
    ])


def posted_reports(run: Callable[[list[str]], str], repo: str) -> dict[str, int]:
    """The issue of each report that is on GitHub already: report ID -> number."""
    found = json.loads(run(["issue", "list", "--repo", repo, "--label", REPORT_LABEL, "--state", "all",
                            "--limit", "200", "--json", "number,body"]) or "[]")
    out = {}
    for issue in found:
        mark = re.search(r"<!-- nami-report: ([0-9a-f]{12}) -->", str(issue.get("body") or ""))
        if mark:
            out[mark.group(1)] = int(issue["number"])
    return out


def _filter_roots(root: Path | None, db: Path) -> tuple[Path, ...]:
    """Trust the deployment link and the operator's directory, never a database file link."""
    if root is None:
        return ()
    mount = root / "data"
    directory = db.absolute().parent
    if directory.is_relative_to(mount) or directory.is_relative_to(mount.resolve()):
        directory = mount
    other = directory.resolve().parent
    return (root,) if other == root else (root, other)


def _report_data(db: Path, done: dict, roots: tuple[Path, ...]) -> dict:
    if not db.exists():
        return {}
    fields = ("id", "what", "expected", "ts", "place", "chat", "turn")
    items = [{key: row[key] for key in fields if key in row} for row in read_reports(db)
             if isinstance(row.get("id"), str) and REPORT_ID.fullmatch(row["id"])]
    names = forgotten = muted = frozenset()
    if any(item["id"] not in done for item in items):
        names, forgotten = read_names(db)
        for base in roots:
            muted |= muted_names(base, include_env=False)
    return {"items": items, "names": list(names), "forgotten": list(forgotten), "muted": list(muted)}


def run_reports(db: Path, state_path: Path, run: Callable[[list[str]], str], repo: str, *,
                muted: frozenset[str] = frozenset(), dry_run: bool = False, limit: int = MAX_POSTS,
                scan: Callable[[str, str], list[str]] | None = None, notice=print,
                root: Path | None = None) -> tuple[int, list[str]]:
    """Post each new report of the database one time, or refuse it. Returns the exit code and the
    lines to print (no text of a report, except the issue body in a dry run). The state is saved
    after each post, so nothing is posted two times; a report that waits stays for the next run."""
    state = load_state(state_path)
    done = state.get("reports") if isinstance(state.get("reports"), dict) else {}
    try:
        roots = _filter_roots(root, db)
        for base in roots:
            muted |= _split_names(env_values(base, "MUTED_NAMES"))
        packet = _read(lambda: _report_data(db, done, roots), notice)
    except ReadError as exc:
        return 1, [f"error_issues: reports not read error={exc}"]
    except OSError as exc:
        return 1, [f"error_issues: reports not read error={type(exc).__name__}"]
    if not packet:
        return 0, []
    items = packet.get("items")
    if (not isinstance(items, list) or len(items) > 30  # app/report_bug.py: KEEP_REPORTS
            or any(not isinstance(it, dict) or not isinstance(it.get("id"), str) or not REPORT_ID.fullmatch(it["id"]) for it in items)
            or not all(_strings(packet.get(key)) for key in ("names", "forgotten", "muted"))):
        return 1, ["error_issues: invalid report data; state unchanged"]
    names, forgotten = frozenset(packet["names"]), frozenset(packet["forgotten"])
    muted |= frozenset(packet["muted"])
    new = [item for item in items if item["id"] not in done]
    # A report that is not in the database any more is not needed in the state.
    done = {key: value for key, value in done.items() if any(item["id"] == key for item in items)}
    scan = scan if scan is not None else _deny_scan()
    out: list[str] = []
    posts: list[dict] = []
    for item in new:
        reason = report_refusal(item, names, forgotten, muted, scan)
        if reason:
            done[item["id"]] = f"refused {reason}"
            out.append(f"report refused id={item['id']} reason={reason}")
        else:
            posts.append(item)
    if dry_run:
        shown = [f"--- report={item['id']}\n{report_title(item)}\n{report_body(item)}\n" for item in posts]
        return 0, [*shown, *[f"error_issues: {line}" for line in out],
                   f"error_issues: dry run, {len(posts)} report(s) to post"]
    save(state_path, {**load_state(state_path), "reports": done})
    try:
        known = posted_reports(run, repo) if posts else {}
        if posts and not known.keys() >= {item["id"] for item in posts}:
            run(["label", "create", REPORT_LABEL, "--repo", repo, "--color", REPORT_COLOR, "--force",
                 "--description", "A bug report that Nami sent with report_bug (ops/error_issues.py)"])
        for item in posts[:limit]:
            number = known.get(item["id"])
            if number:
                out.append(f"report found id={item['id']} issue=#{number}")
            else:
                answer = run(["issue", "create", "--repo", repo, "--label", REPORT_LABEL, "--title", report_title(item),
                              "--body", report_body(item)])
                found = re.search(r"/issues/(\d+)", answer or "")
                number = int(found.group(1)) if found else 0
                out.append(f"report posted id={item['id']} place={item['place']} issue=#{number}")
            done[item["id"]] = f"posted #{number}"
            save(state_path, {**load_state(state_path), "reports": done})
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        waiting = len([item for item in posts if item["id"] not in done])
        return 1, [*[f"error_issues: {line}" for line in out],
                   f"error_issues: gh failed error={type(exc).__name__}; {waiting} report(s) wait for the next run"]
    if len(posts) > limit:
        out.append(f"{len(posts) - limit} report(s) wait for the next run (limit {limit})")
    return 0, [f"error_issues: {line}" for line in out]


def main(argv: list[str] | None = None) -> int:
    log, state = _paths()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--log", type=Path, default=log)
    parser.add_argument("--state", type=Path, default=state)
    parser.add_argument("--db", type=Path, default=_root() / "data" / "bot.db", help="the database of her bug reports (read-only)")
    parser.add_argument("--repo", help=f"OWNER/NAME; the default is {REPO_KEY} in the .env of the deploy root")
    parser.add_argument("--dry-run", action="store_true", help="print what would be posted; change nothing")
    args = parser.parse_args(argv)
    # The `.env` of the deploy root, also when `--db` or a link gives a database in another folder.
    try:
        repo = args.repo if args.repo is not None else (env_values(_root(), REPO_KEY) or [""])[-1]
    except ReadError as exc:
        print(f"error_issues: repository not read error={exc}", file=sys.stderr)
        return 1
    if repo and not REPO_NAME.fullmatch(repo):
        print(f"error_issues: {REPO_KEY} is not OWNER/NAME; nothing posted", file=sys.stderr)
        return 1
    if not repo and not args.dry_run:
        return 0
    notices: set[str] = set()

    def notice(text: str) -> None:
        if text not in notices:
            print(text, file=sys.stderr)
            notices.add(text)

    code, lines = run_once(args.log, args.state, gh, repo, dry_run=args.dry_run, notice=notice)
    for line in lines:
        print(line, file=sys.stderr if code else sys.stdout)
    report_code, report_lines = run_reports(args.db, args.state, gh, repo, root=_root(), dry_run=args.dry_run, notice=notice)
    for line in report_lines:
        print(line, file=sys.stderr if report_code else sys.stdout)
    return code or report_code


if __name__ == "__main__":
    sys.exit(main())
