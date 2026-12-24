"""The format of a memory vector in SQLite: float32 values packed with struct "f" (a BLOB).

The Store writes the vectors in this format (`Store.memories.add`), and the recall ranking
(app/recall.py) and the embedding client (app/embedding.py) read and check them. This module
imports nothing of the app, so the Store does not import the embedding client.
"""

from __future__ import annotations

import math
import struct
from collections.abc import Sequence

# The largest finite float32: the store packs each vector with struct "f".
_FLOAT32_MAX = 3.4028234663852886e38


def _is_float32(x: object) -> bool:
    """True for an int or float (not a bool) that float32 can hold as a finite number.

    A JSON integer such as 10**400 makes math.isfinite raise OverflowError, and
    a finite value above _FLOAT32_MAX makes struct.pack raise.
    """
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    try:
        return math.isfinite(x) and abs(x) <= _FLOAT32_MAX
    except OverflowError:
        return False


def is_finite_vector(vec: Sequence[float]) -> bool:
    """Check that each element is a number that float32 can hold as a finite value."""
    if not vec:
        return False
    return all(_is_float32(x) for x in vec)


def vector_to_bytes(vec: Sequence[float]) -> bytes:
    """Pack a floating-point sequence into compact binary format for SQLite BLOB storage."""
    if not vec or not is_finite_vector(vec):
        return b""
    return struct.pack(f"{len(vec)}f", *vec)


def bytes_to_vector(data: bytes) -> list[float]:
    """Unpack compact binary SQLite BLOB back into list of floats."""
    if not data or len(data) < 4 or len(data) % 4 != 0:
        return []
    count = len(data) // 4
    try:
        floats = list(struct.unpack(f"{count}f", data))
        if not all(math.isfinite(x) for x in floats):
            return []
        return floats
    except struct.error:
        return []
