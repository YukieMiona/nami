# Faster-Whisper Private Audio Transcription Service

## Overview
Lightweight, high-performance OpenAI-compatible STT service based on `faster-whisper` for Nami Bot.
The compose file in this folder runs the service on the CPU only. It is for a second machine that Nami reaches through Tailscale. For a service on the same host as Nami, use [`ops/sensevoice`](../sensevoice/README.md).

## Deployment Instructions

### 1. Run with Docker Compose
```bash
cd ops/faster_whisper
docker compose up -d
```

### 2. Tailscale Exposure
Expose the endpoint through Tailscale Serve or subnet routing:
```bash
# Expose port 8000 via Tailscale Serve
tailscale serve --bg 8000
```

### 3. Nami VPS Integration
In Nami `.env` configuration:
```ini
# Option A: Tailscale Serve (HTTPS reverse proxy, standard port 443)
STT_BASE_URL=https://<node-name>.<tailnet>.ts.net/v1
# Option B: Direct Tailscale Subnet IP (if binding to host interface)
# STT_BASE_URL=http://100.x.y.z:8000/v1

STT_MODEL=Systran/faster-whisper-large-v3
STT_CONNECT_TIMEOUT=3.0
STT_TIMEOUT=15.0
STT_FALLBACK_BASE_URL=https://api.groq.com/openai/v1
STT_FALLBACK_API_KEY=gsk_...
# Optional; defaults to whisper-large-v3, not STT_MODEL
# STT_FALLBACK_MODEL=whisper-large-v3-turbo
```
