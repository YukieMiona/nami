# SenseVoice 语音转文字（本机）

本服务为 Nami 提供与 OpenAI 兼容的 `/v1/audio/transcriptions` 接口，和 Nami 运行在同一台主机上。本服务在 CPU 上通过 sherpa-onnx 运行 SenseVoice-Small（int8）。音频不离开本机。

支持的语言：中文、粤语、英语、日语、韩语。

## 测量结果（2 核、4 GB 的主机；容器有 1 个 CPU，内存上限 500 MB）

| 项目 | 数值 |
|---|---|
| 空闲进程，未加载模型 | 约 40 MB |
| 已加载模型 | 约 366 MB |
| 第一个请求（加载模型），5.6 秒语音 | 6.8 秒 |
| 之后的请求，同一段语音 | 1.7 秒 |
| 4.6 至 7.2 秒的片段，5 种语言 | 每段 0.7 至 1.5 秒 |
| 300 秒语音，30 秒窗口 | 61 秒，峰值约 490 MB |

第一个请求到达时，本服务加载模型。如果连续 `SENSEVOICE_IDLE_EXIT` 秒（默认 600 秒）没有请求，进程退出。容器设置 `restart: unless-stopped` 时，Docker 重新启动进程，新进程不加载模型。

## 构建

```bash
docker build -t nami-stt:<tag> ops/sensevoice
```

构建时从 Hugging Face（`csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17`）下载 `model.int8.onnx` 和 `tokens.txt`，并检查两个文件的 SHA-256。

## 和 Nami 一起运行

在 stack 中添加以下服务。不要发布端口。Nami 通过 stack 网络访问本服务。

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

Nami 的设置：`STT_BASE_URL=http://nami-stt:8000/v1`，`STT_API_KEY`（与上面的值相同），`STT_MODEL=sensevoice-small`。

## 限制

- 本服务一次只处理一个请求。本服务按 30 秒的窗口（`SENSEVOICE_WINDOW_SECONDS`）转写音频，所以长音频不会使内存无限增长。音频超过 `STT_MAX_SECONDS`（默认 300 秒）的部分不处理。
- 请求体超过 20 MB 时，本服务在接收过程中返回 413，不把文件写入磁盘。
- 本服务接受 `language` 和 `prompt` 参数，但不使用。SenseVoice 自动识别语言。
- 模型许可证：FunASR 模型许可证（https://github.com/modelscope/FunASR#license）。公开使用或商业使用前，必须检查此许可证。
