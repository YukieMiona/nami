"""Run the data part of a host job with the credentials of the data directory."""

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


def _host_destination(destination: str, data: Path) -> Path | None:
    """Stop at the mount, even when a link below it points back out."""
    path = Path("/")
    parts = list(reversed(Path(destination).absolute().parts[1:]))
    links = 0
    while parts:
        part = parts.pop()
        path = path.parent if part == ".." else path / part
        if path in (HOME / "data", data):
            return None
        if path.is_symlink():
            links += 1
            if links > 40:
                raise JobError(f"Check the destination links at {path}.")
            target = path.readlink()
            path = Path("/") if target.is_absolute() else path.parent
            parts.extend(reversed(target.parts[1:] if target.is_absolute() else target.parts))
    return path


def _identity(*, write: bool, folder: Path | None, home: Path) -> tuple[int, int, str]:
    """Only host layout can keep the original identity. Never retry a worker failure as root."""
    caller, group = os.geteuid(), os.getegid()
    if caller:
        return caller, group, "non-root caller"
    mount = home / "data"
    try:
        data = mount.stat()
    except FileNotFoundError:
        if mount.is_symlink():
            raise JobError(f"Check the data link under {home}.") from None
        return caller, group, f"no data directory at {mount}"
    if not stat.S_ISDIR(data.st_mode):
        raise JobError(f"Use a directory for {mount}.")
    uid, gid = data.st_uid, data.st_gid or data.st_uid
    if uid == 0:
        return caller, group, "root owns data"
    # The data owner can change its group. Never use it to select host privileges.
    mount = mount.resolve(strict=True)
    # The job makes a missing destination in the nearest folder that is there.
    place = next((p for p in (folder, *folder.parents) if p.exists()), None) if folder is not None else None
    for path in dict.fromkeys((home, *home.parents, *mount.parents, *(place.parents if place else ()))):
        info = path.stat()
        search = 0o100 if info.st_uid == uid else 0o001
        if not info.st_mode & search:
            return caller, group, f"uid={uid} cannot traverse {path}"
    for path in ((home, TEMP) if write else (home,)):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue  # The host creates the trash parent on the first write.
        if stat.S_ISLNK(info.st_mode):
            return caller, group, f"host directory {path} is a link"
        if not stat.S_ISDIR(info.st_mode):
            raise JobError(f"Use a real directory for {path}.")
        # Only group zero is excluded for every possible worker group.
        if info.st_uid == uid or info.st_mode & 0o002 or (info.st_gid and info.st_mode & 0o020):
            return caller, group, f"check write permissions on {path}"
    if place is not None:
        info = place.stat()
        if folder == HOME / "backups":
            if place == folder and info.st_uid not in (0, uid):
                return caller, group, f"another account owns {folder}"
        elif info.st_uid != uid and info.st_mode & 0o003 != 0o003:
            return caller, group, f"uid={uid} cannot write to {place}"
    return uid, gid, ""


def _transfer(path: Path, uid: int, gid: int) -> None:
    # Only the host can replace this directory entry. Never walk the files below it.
    with contextlib.suppress(FileExistsError):
        path.mkdir(mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise JobError(f"Use a real directory for {path}.")
    if info.st_uid != uid and (info.st_uid == 0 or path == TEMP / "trashbin"):
        os.chown(path, uid, gid, follow_symlinks=False)


def _prepare(uid: int, gid: int, folder: Path | None) -> None:
    if folder == HOME / "backups":
        _transfer(folder, uid, gid)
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
    max_bytes: int | None = None, read_home: Path = HOME,
) -> dict[str, Any]:
    """Fork after imports: the bot does not need permission to read the host scripts."""
    if os.name != "posix":
        return action()
    try:
        folder = None
        if write and destination and os.geteuid() == 0:
            folder = _host_destination(destination, (HOME / "data").resolve())
        uid, gid, reason = _identity(write=write, folder=folder, home=HOME if write else read_home)
        if reason:
            notice(f"Database job keeps uid={uid} ({reason})")
            return action()
        if write:
            _prepare(uid, gid, folder)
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
            # SQLite and decoding errors can quote private row values. An error of the file system or of
            # these jobs (RuntimeError: a stopped move to the trash) has only paths.
            detail = f": {exc}" if isinstance(exc, (OSError, RuntimeError)) else ""
            print(f"Database worker stopped at {HOME}: {type(exc).__name__}{detail}", file=sys.stderr, flush=True)
        finally:
            os._exit(code)
    # Close our writer for EOF. Drain the pipe before waitpid, even for a long result.
    os.close(writer)
    try:
        with os.fdopen(reader, "rb") as pipe:
            message = pipe.read() if max_bytes is None else pipe.read(max_bytes + 1)
            if max_bytes is not None and len(message) > max_bytes:
                raise JobError("The data worker response exceeds the size limit.")
    finally:
        _, status = os.waitpid(pid, 0)
    if status != 0:
        raise JobError(f"Check that uid={uid} can access data, backups and trash under {HOME} (status={status}).")
    return json.loads(message)
