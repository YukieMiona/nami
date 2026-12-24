# Faster-Whisper 私有语音转文字服务

## 概述
这是为 Nami 机器人提供的轻量、高性能、与 OpenAI 兼容的语音转文字（STT）服务，基于 `faster-whisper`。
本目录的 compose 文件只用 CPU 运行服务。它用于第二台机器，Nami 通过 Tailscale 访问这台机器。如果服务要和 Nami 运行在同一台主机上，使用 [`ops/sensevoice`](../sensevoice/README_CN.md)。

## 部署说明

### 1. 用 Docker Compose 运行
```bash
cd ops/faster_whisper
docker compose up -d
```

### 2. 通过 Tailscale 暴露服务
用 Tailscale Serve 或子网路由暴露接口：
```bash
# 用 Tailscale Serve 暴露 8000 端口
tailscale serve --bg 8000
```

### 3. 接入 Nami VPS
在 Nami 的 `.env` 里设置：
```ini
# 方案 A：Tailscale Serve（HTTPS 反向代理，标准端口 443）
STT_BASE_URL=https://<node-name>.<tailnet>.ts.net/v1
# 方案 B：直接使用 Tailscale 子网 IP（绑定到主机接口时）
# STT_BASE_URL=http://100.x.y.z:8000/v1

STT_MODEL=Systran/faster-whisper-large-v3
STT_CONNECT_TIMEOUT=3.0
STT_TIMEOUT=15.0
STT_FALLBACK_BASE_URL=https://api.groq.com/openai/v1
STT_FALLBACK_API_KEY=gsk_...
# 可选；默认值是 whisper-large-v3，不是 STT_MODEL
# STT_FALLBACK_MODEL=whisper-large-v3-turbo
```
