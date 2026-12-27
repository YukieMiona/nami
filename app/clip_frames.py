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
import tempfile
from collections.abc import Sequence

FFMPEG = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
FFPROBE = shutil.which("ffprobe") or "/usr/bin/ffprobe"
FPS = 4
TILE_COLS = 5
TILE_ROWS = 2
FRAME_PX = 224
FFMPEG_TIMEOUT = 25.0
# The largest frame that a decoder opens (`media_command`). It takes memory for the size that the file declares: a GIF of 296
# bytes with a canvas of 9000x9000 took more than 600 MB. The decoder rounds the width up to a multiple of 64 and the height to
# 16 or more before it compares, so a phone recording of 1440x3200 needs 4.71 million. A clip with a larger frame has no contact
# sheet, and the caller uses the thumbnail.
_MAX_PIXELS = 4_800_000

# Limit concurrency to at most 2 ffmpeg subprocesses to protect CPU and memory resources.
FFMPEG_SEM = asyncio.Semaphore(2)


def media_command(*inputs: Sequence[str], then: Sequence[str], probe: bool = False) -> list[str]:
    """The command of ffmpeg, or of ffprobe with `probe`, for files of another person. Each call of the two in `app/` is made
    here, and `tests/offline_guard.py` refuses another one.

    An input is its options and then its address. Each one gets the limit of the decoder: ffprobe, a copy and a run for the
    sound alone also decode the first picture of a file, such as the cover of an MP3. `then` has the options after the inputs.
    """
    cmd = [FFPROBE if probe else FFMPEG, "-v", "error"]
    for *options, source in inputs:
        cmd += [*options, "-max_pixels", str(_MAX_PIXELS), "-i", source]
    return [*cmd, *then]


def clip_seconds(path: str) -> float:
    """Length of a clip in seconds, or 0.0 if ffprobe cannot tell."""
    if not os.path.exists(FFPROBE):
        return 0.0
    cmd = media_command((path,), then=("-show_entries", "format=duration", "-of", "default=nw=1:nk=1"), probe=True)
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=FFMPEG_TIMEOUT, check=False)
        seconds = float((done.stdout or b"").strip() or 0)
    except (subprocess.SubprocessError, OSError, RuntimeError, ValueError):
        return 0.0
    return seconds if math.isfinite(seconds) and seconds > 0 else 0.0


def sound_seconds(data: bytes, most: float) -> float:
    """Length of the sound that a speech service hears in a file, in seconds. The decoder stops at `most`.

    The header can give another length: an MP3 with a variable rate and no Xing header gave 200 s for 100 s, and 200 Ogg files
    in one gave the length of the first. So the sound is decoded, to 1000 samples of 1 byte for a second.
    0.0: the decoder found no sound. Infinity: it did not end in time.
    """
    # 256 samples at a time: a file can declare 1 sample for a second, and then a frame of it becomes many MB at 1000.
    out = ("-af", "asetnsamples=n=256:p=0", "-ac", "1", "-ar", "1000", "-f", "u8", "-fs", str(int(most * 1000)), "pipe:1")
    try:
        with tempfile.NamedTemporaryFile(prefix="sound-") as handle:
            handle.write(data)
            handle.flush()
            cmd = media_command(("-threads", "1", handle.name), then=out)
            done = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=FFMPEG_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        return math.inf
    except (subprocess.SubprocessError, OSError):
        return 0.0
    return len(done.stdout or b"") / 1000


def sheet_filter(seconds: float) -> str:
    """The ffmpeg filter of a contact sheet: ten frames, spread over `seconds` of the clip.

    Each frame fits into FRAME_PX x 2 * FRAME_PX, so the sender does not decide the size of the sheet: with a limit for the width
    only, a clip of 16x4096 made a sheet of 1120x114688. The height is double because a 9:16 clip then keeps its full width
    (224x398). In a square box it is 126 pixels wide, and a small caption in it cannot be read.
    """
    box = f"scale={FRAME_PX}:{2 * FRAME_PX}:force_original_aspect_ratio=decrease:flags=lanczos"
    return f"fps={sample_rate(seconds)},{box},tile={TILE_COLS}x{TILE_ROWS}"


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
