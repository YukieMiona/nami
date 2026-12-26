"""Run the database part of a host job with the credentials of the data directory."""

from __future__ import annotations

import contextlib
import json
import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

HOME = Path(__file__).resolve().parent.parent
TEMP = HOME / "000 temp"


class JobError(RuntimeError):
    """The host job cannot start or finish its database work."""


def _identity(*, write: bool) -> tuple[int, int, str]:
    """Only host layout can keep the original identity. Never retry a worker failure as root."""
    caller, group = os.geteuid(), os.getegid()
    if caller:
        return caller, group, "non-root caller"
    try:
        data = (HOME / "data").stat()
    except FileNotFoundError:
        if (HOME / "data").is_symlink():
            raise JobError(f"Check the data link under {HOME}.") from None
        return caller, group, f"no data directory at {HOME / 'data'}"
    if not stat.S_ISDIR(data.st_mode):
        raise JobError(f"Use a directory for {HOME / 'data'}.")
    uid, gid = data.st_uid, data.st_gid or data.st_uid
    if uid == 0:
        return caller, group, "root owns data"
    for path in (HOME, *HOME.parents):
        info = path.stat()
        search = 0o100 if info.st_uid == uid else 0o010 if info.st_gid == gid else 0o001
        if not info.st_mode & search:
            return caller, group, f"uid={uid} cannot traverse {path}"
    for path in ((HOME, TEMP) if write else (HOME,)):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue  # The host creates the trash parent on the first write.
        if not stat.S_ISDIR(info.st_mode):
            raise JobError(f"Use a real directory for {path}.")
        if info.st_uid == uid or info.st_mode & 0o002 or (info.st_gid == gid and info.st_mode & 0o020):
            return caller, group, f"uid={uid} can change entries in {path}"
    return uid, gid, ""


def _transfer(path: Path, uid: int, gid: int) -> None:
    # Only the host can replace this directory entry. Never walk the files below it.
    with contextlib.suppress(FileExistsError):
        path.mkdir(mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise JobError(f"Use a real directory for {path}.")
    if info.st_uid != uid:
        os.chown(path, uid, gid, follow_symlinks=False)


def _prepare(uid: int, gid: int, destination: str | None) -> None:
    if destination:
        path = Path(destination)
        if path.name == "backups" and path.parent.resolve() == HOME and not (HOME / "backups").is_symlink():
            _transfer(HOME / "backups", uid, gid)
    with contextlib.suppress(FileExistsError):
        TEMP.mkdir(mode=0o711)
    info = TEMP.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise JobError(f"Use a real directory for {TEMP}.")
    if not info.st_mode & (0o010 if info.st_gid == gid else 0o001):
        TEMP.chmod(stat.S_IMODE(info.st_mode) | 0o011)
    _transfer(TEMP / "trashbin", uid, gid)


def _notice(text: str) -> None:
    print(text, file=sys.stderr)


def run(
    action: Callable[[], dict[str, Any]], *, write: bool = False,
    destination: str | None = None, notice: Callable[[str], None] = _notice,
) -> dict[str, Any]:
    """Fork after imports: the bot does not need permission to read the host scripts."""
    if os.name != "posix":
        return action()
    try:
        uid, gid, reason = _identity(write=write)
        if reason:
            notice(f"Database job keeps uid={uid} ({reason})")
            return action()
        if write:
            _prepare(uid, gid, destination)
        sys.stdout.flush()
        sys.stderr.flush()
        reader, writer = os.pipe()
        try:
            pid = os.fork()
        except OSError:
            os.close(reader)
            os.close(writer)
            raise
    except OSError as exc:
        raise JobError(f"Check data, backups and trash directory ownership: {exc}") from exc
    if pid == 0:
        code = 1
        try:
            os.close(reader)
            empty = os.open(os.devnull, os.O_RDONLY)
            if empty != 0:
                os.dup2(empty, 0)
                os.close(empty)
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
            if write and not os.access(TEMP / "trashbin", os.W_OK | os.X_OK | os.R_OK):
                raise PermissionError(f"The data owner cannot use {TEMP / 'trashbin'}")
            result = action()
            with os.fdopen(writer, "w", encoding="utf-8") as pipe:
                json.dump(result, pipe)
            sys.stdout.flush()
            sys.stderr.flush()
            code = 0
        except Exception as exc:
            print(f"Database worker stopped at {HOME}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        finally:
            os._exit(code)
    # Close our writer for EOF. Drain the pipe before waitpid, even for a long result.
    os.close(writer)
    try:
        with os.fdopen(reader, encoding="utf-8") as pipe:
            message = pipe.read()
    finally:
        _, status = os.waitpid(pid, 0)
    if status != 0:
        raise JobError(f"Check that uid={uid} can access data, backups and trash under {HOME} (status={status}).")
    return json.loads(message)
