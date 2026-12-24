"""Standard OpenAI-compatible transcription server powered by faster-whisper.

Designed for self-hosted deployment on home server / LAN device, exposed to VPS via Tailscale.
Endpoints:
- POST /v1/audio/transcriptions: Standard OpenAI-compatible transcription endpoint.
- GET /health: Health check probe for container orchestrator and Tailscale ping.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import os
import tempfile
from typing import Annotated

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse

try:
    from faster_whisper import WhisperModel
except ImportError:
    WhisperModel = None

MODEL_ALIASES = {
    "large-v3": "Systran/faster-whisper-large-v3",
    "whisper-large-v3": "Systran/faster-whisper-large-v3",
    "medium": "Systran/faster-whisper-medium",
    "whisper-medium": "Systran/faster-whisper-medium",
    "small": "Systran/faster-whisper-small",
    "whisper-small": "Systran/faster-whisper-small",
}
MODEL_SIZE = MODEL_ALIASES.get(
    os.environ.get("WHISPER_MODEL", "Systran/faster-whisper-large-v3"),
    os.environ.get("WHISPER_MODEL", "Systran/faster-whisper-large-v3"),
)
DEVICE = os.environ.get("WHISPER_DEVICE", "cpu")
COMPUTE_TYPE = os.environ.get("WHISPER_COMPUTE_TYPE", "int8")

# Security, payload size, and concurrency bounds
API_KEY = os.environ.get("WHISPER_API_KEY") or os.environ.get("STT_API_KEY", "")
# MAX_UPLOAD_SIZE is the name the first version of this file read; keep it working.
MAX_UPLOAD_BYTES = int(
    os.environ.get("WHISPER_MAX_UPLOAD_BYTES") or os.environ.get("MAX_UPLOAD_SIZE") or 25 * 1024 * 1024
)
MAX_CONCURRENCY = int(os.environ.get("WHISPER_MAX_CONCURRENCY", 2))
_READ_CHUNK = 1024 * 1024

log = logging.getLogger("faster_whisper")
if not API_KEY:
    log.warning("WHISPER_API_KEY is not set: /v1/audio/transcriptions accepts unauthenticated requests")

app = FastAPI(title="Faster-Whisper Private Transcription Service", version="1.0.0")

_model = None
_semaphore: asyncio.Semaphore | None = None


def get_model():
    global _model
    if _model is None:
        if WhisperModel is None:
            raise RuntimeError("faster-whisper package is not installed.")
        _model = WhisperModel(MODEL_SIZE, device=DEVICE, compute_type=COMPUTE_TYPE)
    return _model


def get_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(MAX_CONCURRENCY)
    return _semaphore


async def verify_auth(authorization: Annotated[str | None, Header()] = None) -> None:
    """Verify the Bearer token when an API key is configured."""
    if not API_KEY:
        return
    scheme, _, token = (authorization or "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="Missing or malformed Authorization header")
    # Constant-time compare, so response timing does not leak the key prefix.
    if not hmac.compare_digest(token.encode(), API_KEY.encode()):
        raise HTTPException(status_code=401, detail="Invalid API key")


async def _save_upload(file: UploadFile, suffix: str) -> str:
    """Copy the upload to a temp file in chunks and return its path.

    Stops with 413 as soon as the running size passes MAX_UPLOAD_BYTES, so an
    oversized upload is never held in memory as one bytes object.
    """
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        try:
            size = 0
            while chunk := await file.read(_READ_CHUNK):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Audio file exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit",
                    )
                tmp.write(chunk)
        except BaseException:
            tmp.close()
            with contextlib.suppress(OSError):
                os.unlink(tmp.name)
            raise
    return tmp.name


@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "model": MODEL_SIZE,
        "device": DEVICE,
        "auth_enabled": bool(API_KEY),
        "max_concurrency": MAX_CONCURRENCY,
        "max_upload_bytes": MAX_UPLOAD_BYTES,
    }


@app.post("/v1/audio/transcriptions", dependencies=[Depends(verify_auth)])
async def transcribe_audio(
    file: Annotated[UploadFile, File(...)],
    model: Annotated[str, Form()] = "whisper-large-v3",
    language: Annotated[str | None, Form()] = None,
    prompt: Annotated[str | None, Form()] = None,
    temperature: Annotated[float, Form()] = 0.0,
):
    suffix = os.path.splitext(file.filename or "audio.ogg")[1] or ".ogg"
    tmp_path = await _save_upload(file, suffix)

    def _do_transcribe():
        lang = language.strip() if language and language.strip().lower() not in ("auto", "none") else None
        initial_prompt = prompt.strip() if prompt and prompt.strip() else None
        segments, info = whisper.transcribe(
            tmp_path,
            language=lang,
            initial_prompt=initial_prompt,
            temperature=temperature,
            beam_size=5,
        )
        full_text = "".join(seg.text for seg in segments).strip()
        return full_text, info.language, info.duration

    try:
        whisper = get_model()
        # Enforce bounded concurrency to prevent CPU/GPU memory exhaustion
        sem = get_semaphore()
        async with sem:
            full_text, detected_lang, duration = await asyncio.to_thread(_do_transcribe)
            return JSONResponse(
                {
                    "text": full_text,
                    "language": detected_lang,
                    "duration": duration,
                }
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Transcription failed: {exc}") from exc
    finally:
        if os.path.exists(tmp_path):
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
