# Qwen3-Embedding-0.6B for memory recall (local)

An OpenAI-compatible `/v1/embeddings` endpoint on the same host, for recall by meaning. It uses llama.cpp's server with the official `Qwen3-Embedding-0.6B-Q8_0.gguf`. No memory text leaves the host.

## Measured values (a 2-core host with 4 GB; the container had 1 CPU)

| | Value |
|---|---|
| Model file | 639 MB |
| Memory in use, warm | about 350 MB |
| Memory after 20 s asleep | about 190 MB (most of it is the mapped model file, which the kernel can reclaim) |
| One text, warm | 0.3 to 1.4 s, depending on host load |
| First text after sleep | 3.4 s |

After `--sleep-idle-seconds` (600 here) without a request, the server unloads the model. The next request loads it again.

## Build

```bash
docker build -t nami-embed:<tag> ops/qwen-embed
```

The build downloads the model from Hugging Face and checks its SHA-256. The base image is pinned by digest.

## Run next to Nami

Add a service to the stack. Do not publish a port; Nami reaches it on the stack network.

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

Nami settings:

| Setting | Value |
|---|---|
| `MEMORY_VECTOR_ENABLED` | `true` |
| `EMBEDDING_BASE_URL` | `http://nami-embed:8080/v1` |
| `EMBEDDING_MODEL` | `qwen3-embedding-0.6b-256` (the name tags stored vectors; change it when the model or the dims change) |
| `EMBEDDING_DIMS` | `256` |
| `EMBEDDING_QUERY_PREFIX` | `Instruct: Given a group chat message, retrieve memories relevant to it\nQuery:` |
| `EMBEDDING_BACKFILL_INTERVAL` | `3` (seconds between backfill steps of 4 memories) |

## Why 256 dimensions

Qwen3-Embedding is trained so that the first values of a vector are still a good embedding. A recall scan over 8,772 memories takes about 0.2 s at 256 values and about 0.9 s at 1,024 values, with the store lock held.

## Limits

- The service has no authentication. Do not publish its port.
- A query that waits for the model to load (3.4 s) passes the 2 s timeout. That reply uses keyword recall only.
- Model licence: Apache 2.0 (Qwen3-Embedding).
