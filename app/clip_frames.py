"""The frame and ffmpeg limits that a sticker, an uploaded video and a link video share.

`app/media.py` and `app/watch.py` both cut a clip into frames. They share these constants and helpers so
that `watch` imports no name of `media` (no import cycle, `ops/import_layers.py`).
"""

from __future__ import annotations

import asyncio
import math
import os
import shutil
import subprocess

FFPROBE = shutil.which("ffprobe") or "/usr/bin/ffprobe"
FPS = 4
TILE_COLS = 5
TILE_ROWS = 2
FRAME_PX = 224
FFMPEG_TIMEOUT = 25.0

# Limit concurrency to at most 2 ffmpeg subprocesses to protect CPU and memory resources.
FFMPEG_SEM = asyncio.Semaphore(2)


def clip_seconds(path: str) -> float:
    """Length of a clip in seconds, or 0.0 if ffprobe cannot tell."""
    if not os.path.exists(FFPROBE):
        return 0.0
    cmd = [FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path]
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=FFMPEG_TIMEOUT, check=False)
        seconds = float((done.stdout or b"").strip() or 0)
    except (subprocess.SubprocessError, OSError, RuntimeError, ValueError):
        return 0.0
    return seconds if math.isfinite(seconds) and seconds > 0 else 0.0


def sample_rate(seconds: float) -> str:
    """Frame rate that spreads the tiles over the whole clip.

    At the fixed rate the ten tiles cover only the first 2.5 seconds. A
    longer clip gets a lower rate, so the last tile is near its end. A short
    clip, or a clip of unknown length, keeps the fixed rate.
    """
    tiles = TILE_COLS * TILE_ROWS
    if seconds <= tiles / FPS:
        return str(FPS)
    return f"{tiles}/{seconds:.3f}"
