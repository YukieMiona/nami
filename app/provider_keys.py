"""The API keys of the model providers that the owner set in the control app.

The keys are in `<DATA_DIR>/provider_keys.json`, a JSON object from a provider name to an entry, with
the mode 600. An entry is `{"host": "<host>", "key": "<key>"}`: the key is bound to the host of the base
URL of its provider when it was stored, and `Settings.load` uses it only while the provider has that host. An
entry of before 2026-12-04 is the key alone, a text: `Settings.load` binds it to the host of its provider of now and
writes the file one time (`bind`). It is a different file from the override file (`env_override.json`): the settings table
does not list it, and no answer gives its content. `Settings.load` reads it: a stored key wins over the
key of the environment, and with no stored key the key of the environment is used (`LLM_API_KEY`,
`LLM_FALLBACK_API_KEY`, `ANTHROPIC_API_KEY`, or the `key_env` of a provider of MODEL_PROVIDERS).

No function of this module puts a key into a log line, an exception text or a return value other than
the key itself. Each key that this module reads or writes is given to the log formatter
(`known_values`), which removes it from each line.

This module has no dependency on the bot: `config.Settings.load` and `settings_table` use it.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import stat
import tempfile

FILE = "provider_keys.json"
MODE = 0o600
#: A key has this many characters at least and at most.
KEY_MIN = 8
KEY_MAX = 512
#: The most providers in the file (the built-in providers and MODEL_PROVIDERS, `model_settings.PROVIDERS_MAX`).
MOST = 16
#: The last characters of a key that the control app can show, and the shortest key that shows them.
END_CHARS = 4
END_MIN_LENGTH = 16
#: A key goes into an HTTP header: visible ASCII only (no space, no control character, no newline).
_KEY = re.compile(r"[\x21-\x7e]+")
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
#: A host of an entry: the lower-case host name of a base URL (letters, digits, dot, dash; an IPv6 address
#: has colons and no brackets).
_HOST = re.compile(r"[a-z0-9.:-]{1,253}")

# Each key that this process read or wrote, for the log formatter (`app.main.RedactingFormatter`).
_known: set[str] = set()


class NotWritten(OSError):
    """The file was not written. The message has no key."""


def path(data_dir: str) -> str:
    return os.path.join(str(data_dir), FILE)


def key_problem(key: object) -> str:
    """Why `key` cannot be a key ("" when it can). The text has no part of the key."""
    if not isinstance(key, str):
        return "the key must be a text"
    if not KEY_MIN <= len(key) <= KEY_MAX:
        return f"a key has {KEY_MIN} to {KEY_MAX} characters"
    if not _KEY.fullmatch(key):
        return "a key has only visible ASCII characters: no space and no line break"
    return ""


def key_end(key: str) -> str:
    """The last `END_CHARS` characters of a key of `END_MIN_LENGTH` characters or more; else ""."""
    return key[-END_CHARS:] if len(key) >= END_MIN_LENGTH else ""


def known_values() -> frozenset[str]:
    """Each key that can be active in this process: each key that this module read or wrote, and each
    key of the environment that `remember` got (`Settings.load` gives them at each load)."""
    return frozenset(_known)


def remember(values: list[str] | tuple[str, ...]) -> None:
    """Add keys to `known_values`, for the log formatter. A value of less than `KEY_MIN` characters is
    left out, so that a short test value cannot blank a log line."""
    _known.update(value.strip() for value in values if isinstance(value, str) and len(value.strip()) >= KEY_MIN)


class NotRead(ValueError):
    """The file cannot be read, or it is not a JSON object. The message has no part of the file."""


def load(data_dir: str) -> tuple[dict[str, str], list[str]]:
    """`load_entries()` with no hosts: the keys by provider name, and the problems of the file."""
    keys, _hosts, problems = load_entries(data_dir)
    return keys, problems


def load_entries(data_dir: str) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """The keys of the file by provider name, the host of each bound key by provider name (an entry of before
    2026-12-04 has none), and the problems of the file (texts with no key). No file: no keys. An entry with a name, a
    key or a host that is not valid is left out. Raises NotRead when the file cannot be read or is not a JSON
    object: a change must not write over a file that it cannot read."""
    name = path(data_dir)
    problems: list[str] = []
    try:
        # O_NOFOLLOW: a link in place of the file (also a broken link, also a link to a folder) is refused
        # with ELOOP. The checks below read the open descriptor (fstat), not the path.
        handle = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return {}, {}, []
    except OSError as exc:
        # ELOOP: a link. The name of the error number only: the text of an OSError has the path.
        reason = errno.errorcode.get(exc.errno or 0, type(exc).__name__)
        raise NotRead(f"The provider key file {FILE} cannot be opened ({reason}); a link is not used") from None
    try:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode):
            raise NotRead(f"The provider key file {FILE} is not a regular file; it is not used")
        # Owner and mode are POSIX checks: Windows has no os.getuid, and its st_mode has no group bits.
        if os.name == "posix" and info.st_uid != os.getuid():
            raise NotRead(f"The provider key file {FILE} is not owned by the user of the process; it is not used")
        stream = os.fdopen(handle, encoding="utf-8")
    except BaseException as exc:
        # The descriptor belongs to no stream yet: close it on each error.
        os.close(handle)
        if isinstance(exc, OSError):
            raise NotRead(f"The provider key file {FILE} cannot be read ({type(exc).__name__})") from None
        raise
    try:
        with stream:
            data = json.load(stream)
    except (OSError, ValueError, RecursionError) as exc:
        # The text of a JSON error can quote a part of the file: the type only.
        raise NotRead(f"The provider key file {FILE} cannot be read ({type(exc).__name__})") from None
    if not isinstance(data, dict):
        raise NotRead(f"The provider key file {FILE} is not a JSON object")
    mode = info.st_mode & 0o777
    if os.name == "posix" and mode != MODE:
        problems.append(f"The provider key file {FILE} has the mode {mode:o}; it must be 600")
    if len(data) > MOST:
        problems.append(f"The provider key file {FILE} has more than {MOST} entries; the entries after {MOST} are not used")
    keys: dict[str, str] = {}
    hosts: dict[str, str] = {}
    for provider, entry in list(data.items())[:MOST]:
        key, host = (entry.get("key"), entry.get("host")) if isinstance(entry, dict) else (entry, None)
        if isinstance(key, str) and not key_problem(key):
            # A key that is not used must still not reach a log line.
            _known.add(key)
        bad_host = isinstance(entry, dict) and (not isinstance(host, str) or not _HOST.fullmatch(host))
        if not isinstance(provider, str) or not _NAME.fullmatch(provider) or key_problem(key) or bad_host:
            problems.append(f"The provider key file {FILE} has an entry that is not valid; it is not used")
            continue
        keys[provider] = key
        if isinstance(host, str):
            hosts[provider] = host
    return keys, hosts, problems


def read_entries(data_dir: str) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """`load_entries()` for the start: a file that cannot be read gives no keys and one problem."""
    try:
        return load_entries(data_dir)
    except NotRead as exc:
        return {}, {}, [f"{exc}; the keys of the environment are used"]


def bound(keys: dict[str, str], hosts: dict[str, str], now: dict[str, str]) -> dict[str, str]:
    """The hosts of `keys`: the stored host of each bound key, and for a key of before 2026-12-04 (no host) the host
    of its provider of now (`now`, by provider name). A key whose provider has no host of now stays unbound."""
    return {name: hosts.get(name) or now[name] for name in keys if hosts.get(name) or now.get(name)}


def usable(keys: dict[str, str], hosts: dict[str, str], now: dict[str, str]) -> dict[str, str]:
    """The keys that a provider can use: each key whose host is the host of its provider of now (`now`). A key
    of a provider that moved to another host is not sent there."""
    return {name: key for name, key in keys.items() if hosts.get(name) and hosts.get(name) == now.get(name)}


def write(data_dir: str, keys: dict[str, str], hosts: dict[str, str] | None = None) -> None:
    """Write `keys` to the file, each with its host of `hosts` (a key with no host is written as a text, as
    before 2026-12-04), with the mode 600, through a temporary file in the same folder (a reader never gets a part).
    No keys: the file is removed. Raises NotWritten."""
    hosts = hosts or {}
    name = path(data_dir)
    folder = os.path.dirname(name) or "."
    if len(keys) > MOST:
        raise NotWritten(f"more than {MOST} keys")
    for provider, key in keys.items():
        host = hosts.get(provider)
        if not _NAME.fullmatch(provider) or key_problem(key) or (host is not None and not _HOST.fullmatch(host)):
            raise NotWritten("an entry is not valid")
        _known.add(key)
    entries = {provider: {"host": hosts[provider], "key": key} if provider in hosts else key for provider, key in keys.items()}
    try:
        if not keys:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name)
            return
        os.makedirs(folder, exist_ok=True)
        # mkstemp makes the file with the mode 600; fchmod makes sure of it with any umask.
        handle, temp = tempfile.mkstemp(prefix=".provider_keys.", dir=folder)
    except OSError as exc:
        raise NotWritten(type(exc).__name__) from None
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            if os.name == "posix":  # Windows has no os.fchmod; the file then has the rights of its folder.
                os.fchmod(out.fileno(), MODE)
            json.dump(entries, out, ensure_ascii=True, indent=2, sort_keys=True)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, name)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise NotWritten(type(exc).__name__) from None
