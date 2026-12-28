"""OpenAI-compatible speech-to-text for Nami, with SenseVoice-Small (int8) on CPU.

POST /v1/audio/transcriptions takes a multipart `file` and returns {"text": ...}.
GET /health reports whether the model is loaded.

The model loads on the first request (about 6 s, about 330 MB). After
SENSEVOICE_IDLE_EXIT seconds without a request the process exits, so Docker
restarts it as a small process without the model. Voice messages are rare,
and this host has little free memory.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import os
import subprocess
import tempfile
import threading
import time
from typing import Annotated

import numpy as np
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse

MODEL_DIR = os.environ.get("SENSEVOICE_MODEL_DIR", "/model")
API_KEY = os.environ.get("STT_API_KEY", "")
MAX_UPLOAD_BYTES = int(os.environ.get("STT_MAX_UPLOAD_BYTES") or 20 * 1024 * 1024)
MAX_SECONDS = int(os.environ.get("STT_MAX_SECONDS") or 300)
IDLE_EXIT = int(os.environ.get("SENSEVOICE_IDLE_EXIT") or 600)
THREADS = int(os.environ.get("SENSEVOICE_THREADS") or 1)
WINDOW_SECONDS = int(os.environ.get("SENSEVOICE_WINDOW_SECONDS") or 30)
SAMPLE_RATE = 16000
# The containers of a voice or audio message (`SOUND_FILE` of the bot). With no list, a playlist or a list of files makes ffmpeg
# open other files.
SOUND_FORMATS = "ogg,mp3,mov,matroska,wav,flac,aac,amr,aiff,asf,caf"
_READ_CHUNK = 1024 * 1024

log = logging.getLogger("sensevoice")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
if not API_KEY:
    log.warning("STT_API_KEY is not set: requests are not authenticated")

class _TooLarge(Exception):
    pass


class BodyLimit:
    """Reject a request body over the limit while it arrives, before multipart parsing.

    Content-Length is checked first; a chunked body is counted as it streams,
    so an oversized upload is never spooled to disk in full.
    """

    def __init__(self, app, limit: int) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = False

        async def reject() -> None:
            await send({"type": "http.response.start", "status": 413,
                        "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": b'{"detail":"Request body is too large"}'})

        for name, value in scope.get("headers") or []:
            if name == b"content-length" and value.isdigit() and int(value) > self.limit:
                return await reject()
        received = 0
        too_large = False

        async def limited_receive():
            nonlocal received, too_large
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.limit:
                    too_large = True
                    raise _TooLarge
            return message

        async def tracked_send(message):
            # The multipart parser may catch _TooLarge and answer 400; answer 413 instead.
            nonlocal started
            if too_large:
                if not started:
                    started = True
                    await reject()
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _TooLarge:
            if not started:
                await reject()


app = FastAPI(title="SenseVoice transcription", version="1.0.0")
# Room for the multipart headers around the file.
app.add_middleware(BodyLimit, limit=MAX_UPLOAD_BYTES + 64 * 1024)

_model = None
_model_lock = threading.Lock()
_busy = asyncio.Semaphore(1)
_last_use = time.monotonic()


def get_model():
    global _model
    with _model_lock:
        if _model is None:
            import sherpa_onnx

            started = time.monotonic()
            _model = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=os.path.join(MODEL_DIR, "model.int8.onnx"),
                tokens=os.path.join(MODEL_DIR, "tokens.txt"),
                num_threads=THREADS,
                use_itn=True,
                language="auto",
            )
            log.info("Model loaded in %.1f s", time.monotonic() - started)
        return _model


async def verify_auth(authorization: Annotated[str | None, Header()] = None) -> None:
    if not API_KEY:
        return
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token.strip().encode(), API_KEY.encode()):
        raise HTTPException(status_code=401, detail="Invalid API key")


def decode_audio(path: str) -> np.ndarray:
    """Any audio that ffmpeg reads (OGG/Opus voice notes, MP4 audio) as 16 kHz mono float32."""
    cmd = [
        "ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file", "-format_whitelist", SOUND_FORMATS,
        "-i", path, "-t", str(MAX_SECONDS),
        "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-",
    ]
    # A damaged file decides how much error text there is, so none is kept.
    done = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60, check=False)
    if done.returncode != 0:
        raise ValueError(f"ffmpeg failed code={done.returncode}")
    return np.frombuffer(done.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def windows(samples: np.ndarray, seconds: int = 30) -> list[np.ndarray]:
    """Cut audio into pieces of at most `seconds`.

    SenseVoice is built for short speech. One 300-second piece filled the
    500 MB limit and ran for minutes on this host (2026-11-05), and every later
    request waited behind it. Short pieces keep memory and time bounded.
    """
    step = max(1, int(seconds * SAMPLE_RATE))
    return [samples[i : i + step] for i in range(0, len(samples), step)] or [samples]


def transcribe(path: str) -> tuple[str, float]:
    samples = decode_audio(path)
    model = get_model()
    parts = []
    for piece in windows(samples, WINDOW_SECONDS):
        stream = model.create_stream()
        stream.accept_waveform(SAMPLE_RATE, piece)
        model.decode_stream(stream)
        text = stream.result.text.strip()
        if text:
            parts.append(text)
    return " ".join(parts), len(samples) / SAMPLE_RATE


async def _save_upload(file: UploadFile) -> str:
    suffix = os.path.splitext(file.filename or "audio.ogg")[1] or ".ogg"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        try:
            size = 0
            while chunk := await file.read(_READ_CHUNK):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="Audio file is too large")
                tmp.write(chunk)
        except BaseException:
            tmp.close()
            with contextlib.suppress(OSError):
                os.unlink(tmp.name)
            raise
    return tmp.name


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "model_loaded": _model is not None, "auth_enabled": bool(API_KEY)}


@app.post("/v1/audio/transcriptions", dependencies=[Depends(verify_auth)])
async def transcriptions(
    file: Annotated[UploadFile, File(...)],
    model: Annotated[str, Form()] = "sensevoice-small",
    language: Annotated[str | None, Form()] = None,
    prompt: Annotated[str | None, Form()] = None,
):
    global _last_use
    path = await _save_upload(file)
    try:
        async with _busy:
            text, seconds = await asyncio.to_thread(transcribe, path)
        return JSONResponse({"text": text, "duration": seconds})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Cannot decode audio: {exc}") from exc
    finally:
        _last_use = time.monotonic()
        with contextlib.suppress(OSError):
            os.unlink(path)


async def _exit_when_idle() -> None:
    """Free the model's memory: exit after IDLE_EXIT s without a request; Docker restarts the process."""
    while True:
        await asyncio.sleep(30)
        if _model is not None and not _busy.locked() and time.monotonic() - _last_use > IDLE_EXIT:
            log.info("Idle for %d s, exiting to free the model", IDLE_EXIT)
            os._exit(0)


@app.on_event("startup")
async def _start_idle_watch() -> None:
    asyncio.get_running_loop().create_task(_exit_when_idle())
