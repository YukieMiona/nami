"""The limits of ffmpeg for each file of another person: a sticker, a video, the video of a link, a voice message.

`app/media.py` and `app/watch.py` both cut a clip into frames. They share these constants and helpers so
that `watch` imports no name of `media` (no import cycle, `ops/import_layers.py`).
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Sequence
from dataclasses import dataclass

log = logging.getLogger(__name__)

FFMPEG = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
FFPROBE = shutil.which("ffprobe") or "/usr/bin/ffprobe"
FPS = 4
TILE_COLS = 5
TILE_ROWS = 2
FRAME_PX = 224
FFMPEG_TIMEOUT = 25.0
# The memory of one ffmpeg or ffprobe (`media_command`). A file has more ways to ask for memory than a list of checks can name: 60
# covers, 8 video streams that appear late, 1 sample for a second. So the operating system limits the process. It is the limit of the
# data and not of the address space: with the libraries and the arenas of the threads, a GIF of 1080x1920 needs 602 MB of address
# space, and takes 131 MB of memory. The ordinary clip that needs most (HEVC, 1440x3200, 10 bits) needs 212 MB. 3 processes (2 of
# `FFMPEG_SEM` and the copy of a link) fit next to the bot in 1 GB. Before Linux 4.7, this limit does not count the large blocks.
_MEMORY_BYTES = 256 << 20
# `choom`: when the container has no memory left, for example on a server with no swap, the kernel stops the largest process. With
# this limit, that is the bot. So ffmpeg offers itself first.
_PROCESS_LIMITS = [shutil.which("choom"), "-n", "1000", "--", shutil.which("prlimit"), f"--data={_MEMORY_BYTES}", "--"]
_LIMITED = None not in _PROCESS_LIMITS
# The largest frame that a decoder opens. The decoder rounds the width up to a multiple of 64 and the height to 16 or more before it
# compares, so a phone recording of 1440x3200 needs 4.71 million. A clip with a larger frame has no contact sheet, and the caller uses
# the thumbnail. A sound with a large cover keeps its sound.
_MAX_PIXELS = 4_800_000

# Limit concurrency to at most 2 ffmpeg subprocesses to protect CPU and memory resources.
FFMPEG_SEM = asyncio.Semaphore(2)


# How a caller runs a command of `media_command`. The error text goes nowhere: a damaged clip of 3.4 MB writes 93 MB of it, and the
# bot would hold that in its own memory, where no limit of ffmpeg counts it.
QUIET = {"stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL}


@dataclass(frozen=True)
class Source:
    """What one input of ffmpeg or ffprobe can be: the demuxers that can read it, and the protocols of its address.

    With no list, the bytes choose the demuxer. A playlist or a list of files then makes ffmpeg open other addresses.
    """

    formats: str
    protocols: str = "file"


# A video, a video note, a GIF, a video sticker and the copy of a link: MP4 and MOV, WebM and Matroska, GIF.
CLIP_FILE = Source("mov,matroska,gif")
# A voice or audio message.
SOUND_FILE = Source("ogg,mp3,mov,matroska,wav,flac,aac,amr,aiff,asf,caf")
# A stream of the video site: DASH segments are MP4, and an old video can be FLV. The server gives the address, so it cannot be a file.
LINK_STREAM = Source("mov,flv", "http,https,httpproxy,tcp,tls")
# The WAV of a speech service, and the samples that `own_sound` decoded.
WAV_PIPE = Source("wav", "pipe")
PCM_PIPE = Source("s16le", "pipe")
# The error text that `run_for_errors` keeps.
ERROR_BYTES = 4096


def media_command(*inputs: tuple, then: Sequence[str], probe: bool = False) -> list[str]:
    """The command of ffmpeg, or of ffprobe with `probe`, for files of another person. Each call of the two in `app/` is made
    here, and `tests/offline_guard.py` refuses another one.

    An input is its `Source`, its options and then its address. `then` has the options after the inputs. The process has a memory limit, and one
    thread for each step: with the 16 threads of a large computer, a clip of 1920x1080 needs 745 MB and not 122. Both programs
    decode the first picture of a file, also for its length or its sound alone. `choom` and `prlimit` become the program that they
    start, so a time-out ends ffmpeg.
    """
    cmd = [*_PROCESS_LIMITS] if _LIMITED else []
    cmd += [FFPROBE] if probe else [FFMPEG, "-filter_threads", "1"]
    cmd += ["-v", "error"]
    for source, *options, address in inputs:
        cmd += ["-protocol_whitelist", source.protocols, "-format_whitelist", source.formats]
        cmd += [*options, "-threads", "1", "-max_pixels", str(_MAX_PIXELS), "-i", address]
    return [*cmd, *(() if probe else ("-threads", "1")), *then]


def run_for_errors(cmd: list[str], timeout: float) -> None:
    """Run a command of `media_command` whose caller reads the error text. It raises as `subprocess.run(check=True)` does, and
    `stderr` of the error has the last ERROR_BYTES of the text. No more of it stays in memory."""
    tail = bytearray()
    with subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
        def keep() -> None:
            while chunk := process.stderr.read(ERROR_BYTES):
                tail.extend(chunk)
                del tail[:-ERROR_BYTES]

        reader = threading.Thread(target=keep, daemon=True)
        reader.start()
        try:
            code = process.wait(timeout)
        finally:
            process.kill()  # Does nothing after the end of the process.
            reader.join()
    if code:
        raise subprocess.CalledProcessError(code, cmd, stderr=bytes(tail))


def missing_program() -> str:
    """What the start of the bot tells the owner about a program that is not on this computer, or ""."""
    if not os.path.exists(FFMPEG):
        return "ffmpeg not found; animations, videos and voice messages are not read"
    return "" if _LIMITED else "prlimit or choom not found; ffmpeg has no memory limit, so a file of a member can take all of the memory"


def clip_seconds(path: str) -> float:
    """Length of a clip in seconds, or 0.0 if ffprobe cannot tell."""
    if not os.path.exists(FFPROBE):
        return 0.0
    cmd = media_command((CLIP_FILE, path), then=("-show_entries", "format=duration", "-of", "default=nw=1:nk=1"), probe=True)
    try:
        done = subprocess.run(cmd, **QUIET, timeout=FFMPEG_TIMEOUT, check=False)
        seconds = float((done.stdout or b"").strip() or 0)
    except (subprocess.SubprocessError, OSError, RuntimeError, ValueError):
        return 0.0
    return seconds if math.isfinite(seconds) and seconds > 0 else 0.0


# The sound for a speech service: Ogg Opus. The services work with 16 kHz mono. No tag and no chapter of the file goes with it: the
# video of a phone can name the place where it was made.
SPEECH_OGG = ("-map_metadata", "-1", "-map_chapters", "-1", "-ac", "1", "-ar", "16000", "-c:a", "libopus", "-b:a", "24k")
_PCM = ("-f", "s16le", "-ac", "1", "-ar", "16000")
_PCM_SECOND = 32_000

def own_sound(data: bytes, most: int) -> tuple[bytes, float]:
    """The first sound stream of a file as an Ogg Opus file of ours, and its length in seconds. The decoder stops at `most`.

    The speech service gets this sound and not the file, so it hears what was measured. A header can give another length, and a
    file can have a second sound stream. The length is the number of the decoded samples. The sound is b"" when the file has
    none (0.0 seconds), or more than `most`.
    """
    out = ("-map", "0:a:0", *_PCM, "-fs", str(most * _PCM_SECOND), "pipe:1")
    try:
        # Closed before ffmpeg reads it: on Windows, no other process can open a temporary file that is open here.
        with tempfile.NamedTemporaryFile(prefix="sound-", delete_on_close=False) as handle:
            handle.write(data)
            handle.close()
            samples = _output(media_command((SOUND_FILE, handle.name), then=out))
        seconds = len(samples) / _PCM_SECOND
        encode = media_command((PCM_PIPE, *_PCM, "pipe:0"), then=(*SPEECH_OGG, "-f", "ogg", "pipe:1"))
        return _output(encode, samples) if 0 < seconds < most else b"", seconds
    except (subprocess.SubprocessError, OSError) as exc:
        log.warning("Sound not read error=%s code=%s", type(exc).__name__, getattr(exc, "returncode", "-"))
        return b"", 0.0


def _output(cmd: list[str], data: bytes = b"") -> bytes:
    return subprocess.run(cmd, input=data, **QUIET, timeout=FFMPEG_TIMEOUT, check=True).stdout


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
