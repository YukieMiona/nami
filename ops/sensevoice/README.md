# SenseVoice speech-to-text (local)

An OpenAI-compatible `/v1/audio/transcriptions` endpoint for Nami, on the same host. It uses SenseVoice-Small (int8) through sherpa-onnx on CPU. No audio leaves the host.

Languages: Chinese, Cantonese, English, Japanese, Korean.

## Measured values (a 2-core host with 4 GB; the container had 1 CPU and a 500 MB limit)

| | Value |
|---|---|
| Idle process, model not loaded | about 40 MB |
| Model loaded | about 366 MB |
| First request (loads the model), 5.6 s voice note | 6.8 s |
| Later requests, same note | 1.7 s |
| Clips of 4.6–7.2 s, 5 languages | 0.7–1.5 s each |
| 300 s of speech, 30 s windows | 61 s, peak about 490 MB |

The model loads on the first request. After `SENSEVOICE_IDLE_EXIT` seconds (default 600) with no request, the process exits; with `restart: unless-stopped`, Docker starts it again without the model.

## Build

```bash
docker build -t nami-stt:<tag> ops/sensevoice
```

The build downloads `model.int8.onnx` and `tokens.txt` from Hugging Face (`csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17`) and checks their SHA-256.

## Run next to Nami

Add a service to the stack. Do not publish a port; Nami reaches it on the stack network.

```yaml
  nami-stt:
    image: nami-stt:<tag>
    pull_policy: never
    container_name: nami-stt
    restart: unless-stopped
    environment:
      - STT_API_KEY=${STT_API_KEY}
    mem_limit: 640m
    memswap_limit: 640m
    cpus: 1
    security_opt:
      - no-new-privileges:true
```

Nami settings: `STT_BASE_URL=http://nami-stt:8000/v1`, `STT_API_KEY` (the same value), `STT_MODEL=sensevoice-small`.

## Limits

- One request at a time. Audio is transcribed in 30-second windows (`SENSEVOICE_WINDOW_SECONDS`), so a long upload keeps memory bounded. Audio after `STT_MAX_SECONDS` (default 300) is not used.
- A request body above 20 MB gets 413 while it arrives; the file is not written to disk.
- `language` and `prompt` are accepted and ignored: SenseVoice detects the language itself.
- Model licence: FunASR model licence (https://github.com/modelscope/FunASR#license). Check it before any public or commercial use.
