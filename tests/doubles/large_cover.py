"""A small sound file with a very large picture in it, and the memory that each child process took."""

from __future__ import annotations

import contextlib
import os
import resource
import struct
import zlib
from collections.abc import Iterator
from unittest.mock import patch


def mp3(seconds: float, kbit: int = 128) -> bytes:
    """Silence as MP3 frames of 26 ms with no Xing header, so files with another `kbit` can be joined."""
    index = {32: 1, 128: 9}[kbit]
    size = 144 * kbit * 1000 // 44100
    return (bytes((0xFF, 0xFB, index << 4, 0x64)) + bytes(size - 4)) * round(seconds * 44100 / 1152)


def covered_mp3(side: int = 9000) -> bytes:
    """2 seconds of MP3 with a PNG cover of `side` x `side`: about 500 KB, and `side` * `side` * 6 bytes for a decoder."""
    block, raw = 1 << 20, side * (side * 6 + 1)
    packer = zlib.compressobj(9)
    start = packer.compress(b"") + packer.flush(zlib.Z_FULL_FLUSH)
    zeros = packer.compress(bytes(block)) + packer.flush(zlib.Z_FULL_FLUSH)
    end = packer.compress(bytes(raw % block)) + packer.flush()
    # The checksum of `raw` zeros: the packer saw fewer of them.
    pixels = start + zeros * (raw // block) + end[:-4] + struct.pack(">HH", raw % 65521, 1)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 16, 2, 0, 0, 0)) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    picture = b"\0image/png\0\x03\0" + png
    tag = b"APIC" + struct.pack(">IH", len(picture), 0) + picture
    size = bytes(len(tag) >> shift & 0x7F for shift in (21, 14, 7, 0))
    return b"ID3\x03\0\0" + size + tag + mp3(2)


@contextlib.contextmanager
def child_peaks() -> Iterator[list[int]]:
    """The peak memory in MB of each child process that ends in the block, or 0 when it is not above the peak of this process:
    Linux starts the count of a child at the peak of its parent. So this process must stay below what `covered_mp3` takes."""
    peaks: list[int] = []
    own = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    if own > 450:
        raise RuntimeError(f"this process took {own} MB: a decoder that takes 515 MB is hard to see")

    def waitpid(pid: int, options: int) -> tuple[int, int]:
        done, status, usage = os.wait4(pid, options)
        if done:
            peak = usage.ru_maxrss // 1024
            peaks.append(peak if peak > own + 10 else 0)
        return done, status

    with patch.object(os, "waitpid", waitpid):
        yield peaks
