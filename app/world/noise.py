"""Deterministic numbers from a seed: the same seed gives the same world on each machine.

Only integer arithmetic and the four basic float operations are used here.
`hash()` changes between runs, and `random` and `math.sin` can differ between
Python versions or C libraries; this code uses none of them.
"""

from __future__ import annotations

from .blocks import SIZE_X, SIZE_Y

_MASK = 0xFFFFFFFF


def mix(seed: int, *values: int) -> int:
    """A 32-bit number from the seed and the values (murmur3 finalizer steps)."""
    h = (seed * 0x9E3779B1 + 0x7F4A7C15) & _MASK
    for value in values:
        h ^= value & _MASK
        h = (h * 0x85EBCA6B) & _MASK
        h ^= h >> 13
        h = (h * 0xC2B2AE35) & _MASK
        h ^= h >> 16
    return h


def unit(seed: int, *values: int) -> float:
    """A number in [0, 1) from the seed and the values."""
    return mix(seed, *values) / 4294967296.0


def chance(seed: int, percent: int, *values: int) -> bool:
    """True for about `percent` of the value tuples."""
    return mix(seed, *values) % 100 < percent


def _smooth(t: float) -> float:
    return t * t * (3.0 - 2.0 * t)


def _octave(seed: int, salt: int, cell: int) -> list[float]:
    """Value noise in [0, 1) for each column, with corners `cell` columns apart."""
    corners_x = SIZE_X // cell + 2
    corners_y = SIZE_Y // cell + 2
    grid = [unit(seed, salt, cell, cx, cy) for cy in range(corners_y) for cx in range(corners_x)]
    out = [0.0] * (SIZE_X * SIZE_Y)
    for y in range(SIZE_Y):
        cy, fy = divmod(y, cell)
        ty = _smooth(fy / cell)
        row0 = cy * corners_x
        row1 = row0 + corners_x
        for x in range(SIZE_X):
            cx, fx = divmod(x, cell)
            tx = _smooth(fx / cell)
            top = grid[row0 + cx] + (grid[row0 + cx + 1] - grid[row0 + cx]) * tx
            low = grid[row1 + cx] + (grid[row1 + cx + 1] - grid[row1 + cx]) * tx
            out[y * SIZE_X + x] = top + (low - top) * ty
    return out


def field(seed: int, salt: int, cell: int, octaves: int = 2) -> list[float]:
    """Smooth noise in [0, 1) for each column: `octaves` layers, each with half the cell size."""
    total = [0.0] * (SIZE_X * SIZE_Y)
    weight = 1.0
    weights = 0.0
    for layer in range(octaves):
        size = max(2, cell >> layer)
        values = _octave(seed, salt + layer * 7919, size)
        for index, value in enumerate(values):
            total[index] += value * weight
        weights += weight
        weight *= 0.5
    return [value / weights for value in total]
