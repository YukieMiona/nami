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


class JobError(RuntimeError):
    """The host job cannot start or finish its database work."""


def _trusted_parent(path: Path, uid: int) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid == uid or info.st_mode & 0o022:
        raise JobError(f"Make {path} a real host directory, not writable by the bot, group or others.")


def _transfer(path: Path, uid: int, gid: int) -> None:
    # Only the host can replace this directory entry. Never walk the files below it.
    with contextlib.suppress(FileExistsError):
        path.mkdir(mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise JobError(f"Use a real directory for {path}.")
    if info.st_uid == 0:
        os.chown(path, uid, gid, follow_symlinks=False)
    elif info.st_uid != uid:
        raise JobError(f"Check ownership of {path}; expected uid={uid}.")


def _prepare(uid: int, gid: int, destination: str | None) -> None:
    _trusted_parent(HOME, uid)
    backups = HOME / "backups"
    if destination and Path(destination).absolute() == backups and not backups.is_symlink():
        _transfer(backups, uid, gid)
    temp = HOME / "000 temp"
    with contextlib.suppress(FileExistsError):
        temp.mkdir(mode=0o711)
        temp.chmod(0o711)  # A restrictive cron umask must not block traversal of the new parent.
    _trusted_parent(temp, uid)
    _transfer(temp / "trashbin", uid, gid)


def _notice(text: str) -> None:
    print(text, file=sys.stderr)


def run(
    action: Callable[[], dict[str, Any]], *, write: bool = False,
    destination: str | None = None, notice: Callable[[str], None] = _notice,
) -> dict[str, Any]:
    """Fork after imports: the bot does not need permission to read the host scripts."""
    if os.name != "posix":
        return action()
    if os.geteuid() != 0:
        notice(f"Database job keeps uid={os.geteuid()} (non-root caller)")
        return action()
    try:
        data = (HOME / "data").lstat()
        if not stat.S_ISDIR(data.st_mode):
            raise JobError("Use a real data directory next to ops, not a link.")
        uid, gid = data.st_uid, data.st_gid
        if uid == 0:
            notice("Database job keeps uid=0 (root owns data)")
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
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
            os.umask(0o077)
            if write and not os.access(HOME / "000 temp/trashbin", os.W_OK | os.X_OK | os.R_OK):
                raise PermissionError("The data owner cannot use the trash directory")
            result = action()
            with os.fdopen(writer, "w", encoding="utf-8") as pipe:
                json.dump(result, pipe)
            sys.stdout.flush()
            sys.stderr.flush()
            code = 0
        except Exception as exc:
            print(f"Database worker stopped: {type(exc).__name__}", file=sys.stderr, flush=True)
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
        raise JobError(f"Check that uid={uid} can traverse the deploy root and access data, backups and trash.")
    return json.loads(message)
