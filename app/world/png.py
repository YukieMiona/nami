"""A small PNG writer and a canvas of RGB pixels, with only `zlib` and `struct` (no image library)."""

from __future__ import annotations

import struct
import zlib

Colour = tuple[int, int, int]


def encode(width: int, height: int, pixels: bytearray) -> bytes:
    stride = width * 3
    raw = b"".join(b"\x00" + bytes(pixels[row * stride:(row + 1) * stride]) for row in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")


def shade(colour: Colour, factor: float) -> Colour:
    r, g, b = colour
    return min(255, int(r * factor)), min(255, int(g * factor)), min(255, int(b * factor))


class Canvas:
    def __init__(self, width: int, height: int, background: Colour) -> None:
        self.width, self.height = width, height
        self.pixels = bytearray(bytes(background) * (width * height))

    def span(self, y: int, x0: int, x1: int, colour: Colour) -> None:
        if not 0 <= y < self.height:
            return
        x0, x1 = max(0, x0), min(self.width, x1)
        if x1 > x0:
            start = (y * self.width + x0) * 3
            self.pixels[start:start + (x1 - x0) * 3] = bytes(colour) * (x1 - x0)

    def rect(self, x: int, y: int, w: int, h: int, colour: Colour) -> None:
        x0, x1 = max(0, x), min(self.width, x + w)
        if x1 <= x0:
            return
        run = bytes(colour) * (x1 - x0)
        for row in range(max(0, y), min(self.height, y + h)):
            start = (row * self.width + x0) * 3
            self.pixels[start:start + len(run)] = run

    def rows(self, y: int, line: bytes, count: int) -> None:
        """Put the same full row of pixels (`line`, width * 3 bytes) in `count` rows from row y."""
        for row in range(max(0, y), min(self.height, y + count)):
            start = row * self.width * 3
            self.pixels[start:start + len(line)] = line

    def png(self) -> bytes:
        return encode(self.width, self.height, self.pixels)


# Digits (3 by 5 dots) and N (5 by 5 dots: two legs and a diagonal, so it does not read as H or M), for
# the numbers of the places and the north mark.
_GLYPHS = {
    "0": "111101101101111", "1": "010110010010111", "2": "111001111100111", "3": "111001111001111",
    "4": "101101111001001", "5": "111100111001111", "6": "111100111101111", "7": "111001010010010",
    "8": "111101111101111", "9": "111101111001111", "N": "1000111001101011001110001",
}


def glyph_width(char: str) -> int:
    """The width of a character in dots (5 for N, 3 for a digit)."""
    return len(_GLYPHS.get(char, "")) // 5


def text(canvas: Canvas, x: int, y: int, label: str, colour: Colour, scale: int = 2) -> None:
    """Digits and N, 5 dots high, `scale` pixels for each dot, one dot between characters; other characters
    are left out."""
    for char in label:
        glyph = _GLYPHS.get(char)
        if glyph is None:
            continue
        width = len(glyph) // 5
        for k, bit in enumerate(glyph):
            if bit == "1":
                canvas.rect(x + (k % width) * scale, y + (k // width) * scale, scale, scale, colour)
        x += (width + 1) * scale
