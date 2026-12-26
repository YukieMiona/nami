"""Watch a shared video link for real: download its start, look at it, listen to it.

She commented on a Bilibili link 19 s after it was posted, from its title
only. With this module she can watch the first WATCH_SECONDS of a public
video, then speak from what she saw and heard.

Limits: public Bilibili video pages only, at most 480p and 20 MB, the first 5
minutes, one download at a time. Frames go to the vision model she already
uses; the sound goes to the local speech-to-text service. No account is used
and nothing is posted. A result, or an empty tombstone after a failure, is
cached per link and locale.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs

import httpx

from .clip_frames import FFMPEG_SEM, FRAME_PX, TILE_COLS, TILE_ROWS, clip_seconds, sample_rate
from .db import Store
from .events import log_event
from .i18n import normalize_locale
from .input_checks import is_injection_memory
from .media_prompts import VISION_SYSTEM_EN, load_media_prompt
from .prompt_files import with_output_language
from .trace import text as trace_text
from .trace import trace

log = logging.getLogger(__name__)

WATCH_SECONDS = 300
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
DOWNLOAD_TIMEOUT = 120.0
_SOUND_PIECE_SECONDS = 30
# The sound of one link may take at most this long, from the start of its ffmpeg run;
# a piece that has not started by then is dropped. A reply holds a join batch in steps of
# 20 s (core.py): the frames and the vision call run at the same time as the sound.
# Measured on the production host (2026-11-15, 0.75 CPU; the speech service has 1 CPU):
# the cut of 2 pieces takes 1.8 s and one piece takes 12.1 s at the service (204 characters),
# so the first piece ends at about 14 s and the second starts only when it gave less than
# 200 characters. 30 s holds both.
_SOUND_BUDGET_SECONDS = 30.0
# Pieces sent to the speech service at the same time. The service has 1 CPU: two at once took
# 19.5 s in all, three at once each ran past the old 25 s budget and all failed. So one at a
# time; the code path for more stays.
_SOUND_PARALLEL = 1
# The sound of the first 2 pieces (60 s) is cut out: 1.8 s, against 6.9 s for 180 s.
_SOUND_MAX_PIECES = 2
# The vision call may take this long when the client has no image limit of its own; with one
# (LLM_IMAGE_TIMEOUT), the call may take that limit plus _VISION_PROBE_SECONDS for the colour probe.
_VISION_SECONDS = 45.0
_VISION_PROBE_SECONDS = 30.0
# Characters of the description in her note.
_DESCRIPTION_CHARS = 150
# Short: vision failed and nothing remains. Long: the video or frame extraction failed.
_RETRY_SHORT_SECONDS = 600
_RETRY_LONG_SECONDS = 6 * 3600
# A repeat link downloads the video again. Keep a partial note for one hour
# so a temporary model outage does not rule out a picture for six hours.
_RETRY_PARTIAL_VISION_SECONDS = 3600
# `read_page` on a video link: how long it waits for a watch that runs, and for the page facts.
_PAGE_WAIT_SECONDS = 6.0
_PAGE_FACTS_SECONDS = 20.0
_STT_CALL_SECONDS = 60.0
# Characters of the transcript kept in her note; transcription stops there.
_HEARD_CHARS = 200
_CACHE_RETRY_SECONDS = 6 * 3600
_FFMPEG = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"

# A letter, digit or CJK character: what a transcript needs to count as speech.
_WORD_RE = re.compile(r"[^\W_]")


def _is_speech(text: str | None) -> bool:
    """False for an empty transcript or one of punctuation only, such as "。 。"
    from game or music audio (2026-11-07)."""
    return bool(text) and len(_WORD_RE.findall(text)) >= 2

_LINK_RE = re.compile(
    r"https?://(?:(?:www\.|m\.)?bilibili\.com/video/(BV[0-9A-Za-z]{10})|b23\.tv/([0-9A-Za-z]{4,16}))",
    re.IGNORECASE,
)

_inflight: dict[str, asyncio.Task] = {}
one_at_a_time = asyncio.Semaphore(1)


@dataclass(frozen=True)
class Watched:
    """What she took in from one link: seconds watched, full length, and the note."""

    seconds: float
    total: float
    note: str
    # Epoch seconds; 0 for a final result. A result without the picture is made again after this time.
    retry_at: float = 0.0


def watchable_link(text: str) -> str:
    """The first public Bilibili video link in `text`, normalized, or ""."""
    match = _LINK_RE.search(text or "")
    if not match:
        return ""
    if match.group(1):
        return f"https://www.bilibili.com/video/{match.group(1)}"
    return f"https://b23.tv/{match.group(2)}"


# The options of each yt-dlp call. Only the readers of a Bilibili video, and of the series that a video page can lead to: the one
# for any web page follows each redirect.
YTDLP = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "allowed_extractors": ["BiliBili", "BiliBiliBangumi"],
    "socket_timeout": 15,
    # Few retries, so a stuck page cannot hold the one-at-a-time lock for minutes.
    "retries": 1,
    "extractor_retries": 1,
}


def video_page(url: str) -> str:
    """The address of the video page, as yt-dlp knows it: `url`, or where a b23.tv short link leads. yt-dlp refuses it when it is
    not a video. Synchronous; run in a thread."""
    if short := re.match(r"https?://(?:www\.)?b23\.tv/(\w+)", url, re.IGNORECASE):
        url = httpx.get(f"https://b23.tv/{short[1]}", timeout=15.0, follow_redirects=False).headers.get("location", "")
    return re.sub(r"^https?://(?:www\.|m\.)?bilibili\.com/", "https://www.bilibili.com/", url, flags=re.IGNORECASE)


def resolve_streams(url: str) -> dict[str, Any]:
    """Ask yt-dlp for the stream URLs only (no download). Synchronous; run in a thread."""
    import yt_dlp

    page = video_page(url)
    with yt_dlp.YoutubeDL({**YTDLP, "format": "bv*[height<=480]+ba/b[height<=480]/wv*+wa/w"}) as ydl:
        return ydl.extract_info(page, download=False) or {}


def _fetch(info: dict[str, Any], out: str) -> None:
    """Copy the first WATCH_SECONDS of the streams into `out` with our own ffmpeg.

    yt-dlp's own range download runs through its ffmpeg downloader, which
    enforces neither a deadline nor max_filesize. Here
    `-t` cuts the input, `-fs` caps the file at MAX_DOWNLOAD_BYTES, and the
    subprocess timeout kills ffmpeg at DOWNLOAD_TIMEOUT.
    """
    formats = info.get("requested_formats") or [info]
    inputs = [(f["url"], f.get("http_headers") or info.get("http_headers") or {}) for f in formats if f.get("url")]
    if not inputs:
        raise ValueError("no stream URL")
    cmd = [_FFMPEG, "-v", "error", "-y"]
    for stream_url, headers in inputs[:2]:
        header_text = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        if header_text:
            cmd += ["-headers", header_text]
        if stream_url.startswith("http"):
            # With no end, one of the video servers of Bilibili answers 403.
            cmd += ["-end_offset", str(MAX_DOWNLOAD_BYTES)]
        cmd += ["-t", str(WATCH_SECONDS), "-i", stream_url]
    if len(inputs) >= 2:
        cmd += ["-map", "0:v:0", "-map", "1:a:0"]
    # A fragmented MP4 stays readable when ffmpeg is killed at the deadline,
    # so a slow stream gives a shorter clip instead of nothing. A fragment ends
    # at a keyframe, so -fs can overshoot by one keyframe interval.
    cmd += ["-c", "copy", "-movflags", "frag_keyframe+empty_moov", "-fs", str(MAX_DOWNLOAD_BYTES), out]
    try:
        subprocess.run(cmd, capture_output=True, timeout=DOWNLOAD_TIMEOUT, check=True)
    except subprocess.TimeoutExpired:
        log.info("Link download cut at %d s; using the part that arrived", int(DOWNLOAD_TIMEOUT))
    if not os.path.exists(out) or os.path.getsize(out) == 0:
        raise ValueError("empty download")


def _contact_sheet(path: str, seconds: float) -> str:
    """Ten frames spread over the first `seconds`, as one PNG data URL (same tiles as media)."""
    out = path + ".png"
    cmd = [
        _FFMPEG, "-v", "error", "-y", "-t", f"{seconds:.3f}", "-i", path,
        "-vf", f"fps={sample_rate(seconds)},scale={FRAME_PX}:-1:flags=lanczos,tile={TILE_COLS}x{TILE_ROWS}",
        "-frames:v", "1", out,
    ]
    if seconds >= _KEYFRAME_MIN_SECONDS:
        # Decode keyframes only. On the production host (0.75 CPU, AV1 852x480 at 30 fps, 300 s)
        # the full decode took 67.8 s, past the 60 s timeout; keyframes only took 1.8 s.
        keyframes = [*cmd[:6], "-skip_frame", "nokey", *cmd[6:]]
        try:
            subprocess.run(keyframes, capture_output=True, timeout=60, check=True)
            if os.path.exists(out) and os.path.getsize(out) > 0:
                return _png_data_url(out)
        except subprocess.CalledProcessError:
            pass  # Only a command error permits another run. A timeout propagates to _look.
        log.warning("Link frames from keyframes only unavailable; the full decode runs")
    subprocess.run(cmd, capture_output=True, timeout=60, check=True)
    return _png_data_url(out)


# A shorter clip keeps the full decode: its keyframes can be too far apart for 10 frames.
_KEYFRAME_MIN_SECONDS = 60.0


def _png_data_url(out: str) -> str:
    with open(out, "rb") as handle:
        return "data:image/png;base64," + base64.b64encode(handle.read()).decode("ascii")


def _soundtrack(path: str, seconds: float) -> list[bytes]:
    """The first `seconds` of sound as 30-second 16 kHz mono Opus pieces.

    SenseVoice is built for short speech: one 300-second piece ran past a
    240 s timeout on this host (2026-11-05), so the sound goes in pieces.
    """
    pattern = path + ".part%02d.ogg"
    cmd = [
        _FFMPEG, "-v", "error", "-y", "-i", path, "-t", f"{seconds:.3f}", "-vn",
        "-ac", "1", "-ar", "16000", "-c:a", "libopus", "-b:a", "24k",
        "-f", "segment", "-segment_time", str(_SOUND_PIECE_SECONDS), pattern,
    ]
    subprocess.run(cmd, capture_output=True, timeout=60, check=True)
    folder = os.path.dirname(path)
    names = sorted(n for n in os.listdir(folder) if n.startswith(os.path.basename(path) + ".part"))
    pieces = []
    for name in names:
        with open(os.path.join(folder, name), "rb") as handle:
            pieces.append(handle.read())
    return pieces


def _fact(text: object, limit: int) -> str:
    """One line of untrusted web text, cut to `limit` characters; "" if it holds instruction text."""
    line = re.sub(r"\s+", " ", str(text or "")).strip()[:limit]
    return "" if is_injection_memory(line) else line


def _duration_words(seconds: float) -> str:
    """"61 minutes" or "40 seconds"."""
    if seconds < 90:
        return f"{int(seconds)} seconds"
    return f"{round(seconds / 60)} minutes"


def _total_seconds(info: dict[str, Any]) -> float:
    """The full length from the page info; 0.0 when it is missing, not a number or not finite."""
    try:
        total = float(info.get("duration") or 0)
    except (TypeError, ValueError):
        return 0.0
    return total if math.isfinite(total) and total > 0 else 0.0


def video_facts(info: dict[str, Any], seen_seconds: float = 0.0) -> str:
    """What yt-dlp's page info says for free, as short sentences (no model, no download).

    Title, uploader, full length, upload date and the start of the description.
    All of it is web text from the uploader: one line each, cut, and a line with
    instruction text is left out. The description is last, so a cut of the whole
    note (`_cache_payload`) takes it away first.
    """
    parts: list[str] = []
    title = _fact(info.get("title"), 80)
    if title:
        parts.append(f"Title: {title}.")
    uploader = _fact(info.get("uploader"), 30)
    if uploader:
        parts.append(f"Uploader: {uploader}.")
    total = _total_seconds(info)
    if total > 0:
        length = f"Length: {_duration_words(total)}"
        if seen_seconds > 0:
            length += f"; you watched {'all of it' if seen_seconds >= total else 'the first ' + _duration_words(seen_seconds)}"
        parts.append(length + ".")
    date = str(info.get("upload_date") or "")
    if re.fullmatch(r"\d{8}", date):
        parts.append(f"Uploaded: {date[:4]}-{date[4:6]}-{date[6:]}.")
    return " ".join(parts)


def video_description(info: dict[str, Any]) -> str:
    """The first _DESCRIPTION_CHARS of the description, or "" (no text, or instruction text)."""
    text = _fact(info.get("description"), _DESCRIPTION_CHARS)
    return f"Description: {text}" if _is_speech(text) else ""


def _note(info: dict[str, Any], seconds: float, seen: str, heard: str) -> str:
    """Her note: the free facts, then what she saw, what she heard, and the description last."""
    parts = [video_facts(info, seconds)]
    parts.append(f"What you saw: {seen.strip()[:260]}" if seen.strip() else "You could not see the picture this time.")
    if heard.strip():
        parts.append(f"What you heard: {heard.strip()[:_HEARD_CHARS]}")
    description = video_description(info)
    if description:
        parts.append(description)
    return " ".join(p for p in parts if p)


def _vision_wait(llm) -> float:
    """The seconds that the vision call may take: not less than one attempt at the image limit of the
    model client, and the probe before it. 90 seconds with the default image limit (60)."""
    limit = getattr(llm, "image_timeout", None)
    if isinstance(limit, (int, float)) and math.isfinite(limit) and limit > 0:
        return max(_VISION_SECONDS, limit + _VISION_PROBE_SECONDS)
    return _VISION_SECONDS


async def _look(path: str, seconds: float, title: str, *, llm, locale: str) -> tuple[str, str]:
    """The frames, then the vision call. Returns (what she saw, the step and error that failed or "")."""
    from .llm_types import LLMError

    try:
        async with FFMPEG_SEM:
            sheet = await asyncio.to_thread(_contact_sheet, path, seconds)
    except (subprocess.SubprocessError, OSError) as exc:
        return "", f"frames {type(exc).__name__}"
    prompt = with_output_language(
        f"These are 10 frames spread over the first {int(seconds)} seconds of a video titled "
        f"{title!r}. Describe what happens, in 2 or 3 sentences. Say only what the frames show.",
        locale,
        "the description",
        follow_chat=False,
    )
    system = load_media_prompt("media_vision", locale=locale) or VISION_SYSTEM_EN
    try:
        seen = await asyncio.wait_for(
            llm.describe_image(system=system, prompt=prompt, data_url=sheet, max_tokens=220),
            _vision_wait(llm),
        )
    except (LLMError, TimeoutError) as exc:
        return "", f"vision {type(exc).__name__}"
    seen = seen.strip() if isinstance(seen, str) else ""
    return (seen, "") if seen else ("", "vision Empty")


async def listen(path: str, seconds: float, *, settings) -> tuple[str, str]:
    """The sound of a clip file as text. Returns (what she heard, the step and error that failed or "").

    For a link (`_watch_run`) and for an uploaded video (`media.described_video`).

    Pieces go to the speech service at most _SOUND_PARALLEL at a time. The clock
    of _SOUND_BUDGET_SECONDS starts here; a piece that has not started when the
    budget ends, or when _HEARD_CHARS of speech are there, is dropped.

    The failed step is `sound` when ffmpeg gave no sound (usually a clip with no audio
    track), and `speech NoAnswer` when no piece gave speech and the speech service did
    not answer for one piece or more (it failed, or the budget ended first). With ""
    and no failed step, the service answered for each piece and found no speech.
    """
    from .speech import transcribe_voice

    started = time.monotonic()
    try:
        async with FFMPEG_SEM:
            pieces = await asyncio.to_thread(_soundtrack, path, min(seconds, _SOUND_PIECE_SECONDS * _SOUND_MAX_PIECES))
    except (subprocess.SubprocessError, OSError) as exc:
        # Usually a clip without an audio track: she still saw the frames.
        return "", f"sound {type(exc).__name__}"
    texts: dict[int, str] = {}
    slots = asyncio.Semaphore(_SOUND_PARALLEL)

    def chars() -> int:
        return len(" ".join(t for t in texts.values() if t))

    async def one(index: int, piece: bytes) -> None:
        async with slots:
            left = _SOUND_BUDGET_SECONDS - (time.monotonic() - started)
            if left <= 0 or chars() >= _HEARD_CHARS:
                trace("tools", "Link sound piece dropped", index=index, left=round(left, 1), chars=chars())
                return
            text = await transcribe_voice(
                piece,
                filename="watch.ogg",
                base_url=settings.stt_base_url,
                api_key=getattr(settings, "stt_api_key", "") or None,
                model=getattr(settings, "stt_model", "") or "sensevoice-small",
                # STT_LANGUAGE if it is set. If not, no language: a linked video is not
                # always in the language of the chat, so the service detects it.
                language=getattr(settings, "stt_language", "") or None,
                # A call cannot run past the budget for the sound of one link.
                timeout=max(1.0, min(_STT_CALL_SECONDS, left)),
            )
            if text is None:
                # No endpoint answered (`transcribe_voice`): not the same as no speech.
                trace("tools", "Link sound piece dropped", index=index, reason="no_answer")
                return
            texts[index] = text.strip() if _is_speech(text) else ""

    await asyncio.gather(*(one(i, p) for i, p in enumerate(pieces)))
    heard = " ".join(texts[i] for i in sorted(texts) if texts[i])
    if not heard and len(texts) < len(pieces):
        # No speech in the pieces that got an answer, and a piece with no answer: not "no speech".
        return "", "speech NoAnswer"
    if len(heard) > _HEARD_CHARS:
        trace("tools", "Link sound trimmed", chars=len(heard), limit=_HEARD_CHARS)
    return heard[:_HEARD_CHARS], ""


def cached_watch_title(store: Store, url: str, locale: str) -> str | None:
    """Reuse only the exact video or short code. A direct link with p= can name a different part."""
    page, _, query = url.partition("#")[0].partition("?")
    page = page.rstrip("/")
    match = _LINK_RE.fullmatch(page)
    if not match or (match[1] and "p" in parse_qs(query, keep_blank_values=True)):
        return None
    return store.media.caption(f"watch-title:{locale}:{watchable_link(page)}", retry_after=_RETRY_SHORT_SECONDS)


async def _watch_run(
    url: str, *, llm, settings, locale: str, store: Store | None = None,
) -> tuple[Watched | None, float]:
    """Download, look and listen. Returns (result, retry seconds); never raises.

    The frames and the vision call run at the same time as the sound. A part that
    fails does not lose the others: the note has the free facts, and what she saw
    and heard. A result without the picture has `retry_at` set, so it is made again
    later. With no result, `retry seconds` is how long the failure is remembered.
    """
    began = time.monotonic()
    step = "resolve"
    workdir = tempfile.mkdtemp(prefix="watch-")
    try:
        path = os.path.join(workdir, "v.mp4")
        async with one_at_a_time:
            info = await asyncio.to_thread(resolve_streams, url)
            resolved = time.monotonic()
            title = _fact(info.get("title"), 80)
            if store is not None:
                # The title survives a refused download. Stream addresses and headers stay out of the cache.
                try:
                    store.media.put_caption(f"watch-title:{locale}:{url}", title)
                except sqlite3.Error as exc:
                    log.warning("Link title cache write unavailable: %s", type(exc).__name__)
            step = "fetch"
            try:
                # The network copy does not take a media ffmpeg slot: it can last 120 s.
                await asyncio.to_thread(_fetch, info, path)
            except (subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
                # She did not watch: a failure. The free facts stay available to `read_page`.
                said = re.search(rb"Server returned (\w{3})", getattr(exc, "stderr", None) or b"")
                log.warning("Link watch unavailable step=fetch error=%s http=%s", type(exc).__name__, said[1].decode() if said else "-")
                return None, _RETRY_LONG_SECONDS
        fetched = time.monotonic()
        step = "frames"
        total = _total_seconds(info)
        seconds = min(await asyncio.to_thread(clip_seconds, path) or WATCH_SECONDS, WATCH_SECONDS)
        # Two ffmpeg runs at the same time: each takes one of the 2 media slots, and the
        # sheet and the sound read the file that is already on disk.
        looking = _look(path, seconds, title, llm=llm, locale=locale)
        if getattr(settings, "stt_base_url", ""):
            (seen, seen_err), (heard, heard_err) = await asyncio.gather(looking, listen(path, seconds, settings=settings))
        else:
            (seen, seen_err), (heard, heard_err) = await looking, ("", "")
        for failed in (seen_err, heard_err):
            if failed:
                log.warning("Link watch unavailable step=%s error=%s", *failed.split(" ", 1))
        note = _note(info, seconds, seen, heard)
        vision_failed = seen_err.startswith("vision")
        if not seen and not heard and not video_facts(info):
            return None, _RETRY_SHORT_SECONDS if vision_failed else _RETRY_LONG_SECONDS
        retry_at = 0.0
        if not seen:
            retry_at = time.time() + (_RETRY_PARTIAL_VISION_SECONDS if vision_failed else _RETRY_LONG_SECONDS)
        result = Watched(seconds=seconds, total=max(total, seconds), note=note, retry_at=retry_at)
        done = time.monotonic()
        log_event(
            log,
            "Link watch done took=%.1fs resolve=%.1fs fetch=%.1fs seen=%s heard_chars=%d total=%ds",
            done - began,
            resolved - began,
            fetched - resolved,
            "yes" if seen else "no",
            len(heard),
            int(total),
        )
        trace("tools", "Link watch note", note=trace_text(note))
        return result, 0.0
    except Exception as exc:
        # One catch-all for this background step (AGENTS.md rule 3): a missing
        # yt-dlp, a blocked stream or a bad file must not drop the chat's turns.
        log.warning("Link watch unavailable step=%s error=%s", step, type(exc).__name__)
        return None, _RETRY_LONG_SECONDS
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# Store.media.put_caption keeps 600 characters; a cut JSON would not load.
_CACHE_MAX_CHARS = 590


def _cache_payload(result: Watched) -> str:
    """JSON for the cache, with the note shortened until the whole text fits.

    The note is cut from its end. The description is the last part of the note,
    then what she heard; what she saw stays longest.
    """
    note = result.note
    body: dict[str, Any] = {"seconds": result.seconds, "total": result.total, "note": note}
    if result.retry_at:
        body["retry_at"] = int(result.retry_at)
    while True:
        payload = json.dumps(body, ensure_ascii=False)
        if len(payload) <= _CACHE_MAX_CHARS or not note:
            if len(note) != len(result.note):
                trace("tools", "Link note trimmed", before=len(result.note), kept=len(note))
            return payload
        note = note[: max(0, len(note) - (len(payload) - _CACHE_MAX_CHARS) - 1)]
        body["note"] = note


def _failure_payload(retry_seconds: float) -> str:
    """A cache entry for a failure that is tried again after `retry_seconds`."""
    return json.dumps({"failed": 1, "retry_at": int(time.time() + retry_seconds)})


def cached_watch(store: Store, url: str, locale: str | None) -> Watched | bool | None:
    """The stored result: a Watched, None after a failure, False when never tried."""
    raw = store.media.caption(f"watch:{normalize_locale(locale)}:{url}", retry_after=_CACHE_RETRY_SECONDS)
    if raw is None:
        return False
    if not raw:
        return None
    try:
        data = json.loads(raw)
        retry_at = float(data.get("retry_at") or 0)
        if not math.isfinite(retry_at):
            # 1e999 or nan from a damaged entry: not tried.
            return False
        if data.get("failed"):
            # A failure with its own retry time: None until then, then never tried.
            return None if time.time() < retry_at else False
        if retry_at and time.time() >= retry_at:
            # A result without the picture is made again.
            return False
        seconds, total = float(data["seconds"]), float(data["total"])
        if not (math.isfinite(seconds) and math.isfinite(total)):
            return False
        return Watched(seconds, total, str(data["note"]), retry_at=retry_at)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def watch_task(url: str, *, store: Store, llm, settings, locale: str | None) -> asyncio.Task:
    """One shared task per link. Callers shield it, so a new message never cancels a download."""
    loc = normalize_locale(locale)
    key = f"{loc}:{url}"
    task = _inflight.get(key)
    if task is not None and not task.done():
        return task

    async def run() -> Watched | None:
        try:
            result, retry = await _watch_run(url, llm=llm, settings=settings, locale=loc, store=store)
            try:
                store.media.put_caption(
                    f"watch:{loc}:{url}", _cache_payload(result) if result else _failure_payload(retry)
                )
            except Exception as exc:
                # Keep the result for this flush; the next one may download again.
                log.warning("Link watch cache write unavailable: %s", type(exc).__name__)
            return result
        finally:
            _inflight.pop(key, None)

    task = asyncio.create_task(run(), name=f"watch:{url[-12:]}")
    _inflight[key] = task
    return task


# Her note to herself when a watch ends after her reply went out (handlers.core._think_after_watch).
# The reply prompt and the follow-up of a private chat (proactive) find the note by this start.
WATCH_THOUGHT_HEAD = "You finished watching the video that "
# Characters of the watch note in that thought. The note is web text and model text.
WATCH_THOUGHT_NOTE_CHARS = 360


# (chat, link, member) for each note task that waits for a watch (handlers.core._think_after_watch).
# One note for one member and one link in one chat. The follow-up of a private chat waits while
# its chat has a task here (follow_up.FollowUpWorker._follow_up).
watch_thought_jobs: set[tuple[int, str, int]] = set()


def watch_thought_waiting(chat_id: int) -> bool:
    """Whether a note task of this chat still waits for its watch to end."""
    return any(job[0] == int(chat_id) for job in watch_thought_jobs)


def watch_thought_text(sharer: str, result: Watched) -> str:
    """The open thought for a watch that ended after her reply: who shared it, and her note, cut."""
    name = " ".join(str(sharer or "").split())[:40] or "someone"
    note = " ".join(result.note.split())[:WATCH_THOUGHT_NOTE_CHARS]
    return (
        f"{WATCH_THOUGHT_HEAD}{name} shared, after your reply (the first {int(result.seconds)} of"
        f" {int(result.total)} seconds). {note} You can say what you thought of it."
    )


PAGE_HEAD = "This is a video page. What is known about it: "


async def video_page_text(url: str, *, store: Store | None, locale: str | None,
                          on_facts: Callable[[str], None] | None = None) -> str:
    """What `read_page` tells her for a watchable video link; "" when `url` is not one.

    The stored watch note if there is one. A watch of the same link that runs is
    waited for up to _PAGE_WAIT_SECONDS, so no second download starts. Else the free
    facts from the page info (one yt-dlp lookup, under the one-at-a-time lock and
    _PAGE_FACTS_SECONDS). The text is web text from the uploader.
    """
    match = _LINK_RE.match((url or "").strip())
    link = watchable_link(match.group(0)) if match else ""
    if not link:
        return ""
    loc = normalize_locale(locale)
    key = f"{loc}:{link}"

    def stored() -> str:
        got = cached_watch(store, link, loc) if store is not None else False
        return got.note if isinstance(got, Watched) else ""

    note = stored()
    task = _inflight.get(key)
    if not note and task is not None and not task.done():
        await asyncio.wait([asyncio.shield(task)], timeout=_PAGE_WAIT_SECONDS)
        note = stored()
        if not note and not task.done():
            return f"{PAGE_HEAD}you are still watching it and have not finished; the facts are not known yet."
    if note:
        return f"{PAGE_HEAD}{note}"
    async def lookup() -> dict[str, Any]:
        # The lock is held until the thread ends, also when the caller stopped waiting:
        # this task is shielded, so two yt-dlp sessions never run at once.
        async with one_at_a_time:
            return await asyncio.to_thread(resolve_streams, link)

    looking = asyncio.ensure_future(lookup())
    try:
        info = await asyncio.wait_for(asyncio.shield(looking), _PAGE_FACTS_SECONDS)
    except TimeoutError:
        # Not the catch-all of the tool: the answer says that the page could not be asked.
        looking.add_done_callback(lambda t: t.cancelled() or t.exception())
        return f"{PAGE_HEAD}nothing yet; the page could not be asked in time."
    facts = " ".join(p for p in (video_facts(info), video_description(info)) if p)
    if facts and on_facts is not None:
        on_facts(f"{PAGE_HEAD}{facts}")
    return f"{PAGE_HEAD}{facts}" if facts else f"{PAGE_HEAD}nothing; the page gave no facts."
