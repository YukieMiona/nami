"""Small files that take much memory in a decoder, and the memory that each child process took."""

from __future__ import annotations

import contextlib
import os
import re
import struct
import subprocess
import zlib
from collections.abc import Iterator
from unittest.mock import patch


def mp3(seconds: float, kbit: int = 128) -> bytes:
    """Silence as MP3 frames of 26 ms with no Xing header, so files with another `kbit` can be joined."""
    index = {32: 1, 128: 9}[kbit]
    size = 144 * kbit * 1000 // 44100
    return (bytes((0xFF, 0xFB, index << 4, 0x64)) + bytes(size - 4)) * round(seconds * 44100 / 1152)


def covered_mp3(count: int = 10, side: int = 2176) -> bytes:
    """2 seconds of MP3 with `count` covers: 38 KB and 38 MB in a decoder for each one, and each one is below the frame limit."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    head = struct.pack(">IIBBBBB", side, side, 16, 6, 0, 0, 0)  # 16 bits, RGBA
    pixels = zlib.compress(bytes(side * (side * 8 + 1)), 9)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    pictures = (b"\0image/png\0\x03%d\0" % number + png for number in range(count))
    tag = b"".join(b"APIC" + struct.pack(">IH", len(picture), 0) + picture for picture in pictures)
    size = bytes(len(tag) >> shift & 0x7F for shift in (21, 14, 7, 0))
    return b"ID3\x03\0\0" + size + tag + mp3(2)


def late_streams(folder: str, count: int = 5) -> str:
    """The path of an MPEG-PS file with `count` H.264 streams of one grey picture of 7008x7008: 192 KB, and 75 MB in a decoder, for
    each one. ffmpeg finds these streams after the file is open, so the frame limit of the command does not reach them."""
    picture = b"\x65\x88\x84" + b"\x93" * (438 * 438) + b"\xc0"  # one byte is one macroblock
    raw, path = os.path.join(folder, "late.h264"), os.path.join(folder, "late.vob")
    with open(raw, "wb") as handle:
        handle.write(b"".join(b"\0\0\0\1" + unit for unit in (bytes.fromhex("6742003eda006d8036d9"), bytes.fromhex("68ce3880"), picture)))
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", raw, *["-map", "0"] * count, "-c", "copy", "-f", "vob", path], check=True, timeout=60)
    return path


@contextlib.contextmanager
def child_peaks() -> Iterator[list[int]]:
    """The peak memory in MB of each child process that ends in the block, or 0 when it is not above the memory of this process:
    Linux starts the count of a child at the peak of its parent. That peak is set back to the present memory first."""
    peaks: list[int] = []
    with contextlib.suppress(OSError), open("/proc/self/clear_refs", "w", encoding="ascii") as handle:
        handle.write("5")
    with open("/proc/self/status", encoding="utf-8") as handle:
        own = int(re.search(r"VmHWM:\s+(\d+)", handle.read())[1]) // 1024
    if own > 330:
        raise RuntimeError(f"this process has {own} MB: a decoder that takes 420 MB is hard to see")

    def waitpid(pid: int, options: int) -> tuple[int, int]:
        done, status, usage = os.wait4(pid, options)
        if done:
            peak = usage.ru_maxrss // 1024
            peaks.append(peak if peak > own + 10 else 0)
        return done, status

    with patch.object(os, "waitpid", waitpid):
        yield peaks
