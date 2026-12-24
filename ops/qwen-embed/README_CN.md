# 用于记忆召回的 Qwen3-Embedding-0.6B（本机）

本服务在同一台主机上提供与 OpenAI 兼容的 `/v1/embeddings` 接口，用于按语义召回记忆。本服务使用 llama.cpp 的 server 和官方的 `Qwen3-Embedding-0.6B-Q8_0.gguf`。记忆文本不离开本机。

## 测量结果（2 核、4 GB 的主机；容器有 1 个 CPU）

| 项目 | 数值 |
|---|---|
| 模型文件 | 639 MB |
| 预热后的内存占用 | 约 350 MB |
| 休眠 20 秒后的内存占用 | 约 190 MB（大部分是映射的模型文件，内核可以回收） |
| 一段文本，已预热 | 0.3 至 1.4 秒，取决于主机负载 |
| 休眠后的第一段文本 | 3.4 秒 |

如果连续 `--sleep-idle-seconds` 秒（此处为 600 秒）没有请求，server 卸载模型。下一个请求到达时，server 重新加载模型。

## 构建

```bash
docker build -t nami-embed:<tag> ops/qwen-embed
```

构建时从 Hugging Face 下载模型，并检查模型的 SHA-256。基础镜像按 digest 固定。

## 和 Nami 一起运行

在 stack 中添加以下服务。不要发布端口。Nami 通过 stack 网络访问本服务。

```yaml
  nami-embed:
    image: nami-embed:<tag>
    pull_policy: never
    container_name: nami-embed
    restart: unless-stopped
    mem_limit: 700m
    memswap_limit: 700m
    cpus: 1
    security_opt:
      - no-new-privileges:true
```

Nami 的设置：

| 设置 | 值 |
|---|---|
| `MEMORY_VECTOR_ENABLED` | `true` |
| `EMBEDDING_BASE_URL` | `http://nami-embed:8080/v1` |
| `EMBEDDING_MODEL` | `qwen3-embedding-0.6b-256`（此名称标记已存储的向量；更换模型或维数时，必须更改此名称） |
| `EMBEDDING_DIMS` | `256` |
| `EMBEDDING_QUERY_PREFIX` | `Instruct: Given a group chat message, retrieve memories relevant to it\nQuery:` |
| `EMBEDDING_BACKFILL_INTERVAL` | `3`（两次补录之间的秒数，每次补录 4 条记忆） |

## 为什么使用 256 维

Qwen3-Embedding 的训练方式使向量的前若干个值仍然是有效的嵌入。对 8,772 条记忆的一次召回扫描，在 256 维时约需 0.2 秒，在 1,024 维时约需 0.9 秒。扫描期间持有 store 锁。

## 限制

- 本服务没有认证。不要发布本服务的端口。
- 如果查询必须等待模型加载（3.4 秒），查询超过 2 秒的超时。这次回复只使用关键词召回。
- 模型许可证：Apache 2.0（Qwen3-Embedding）。
