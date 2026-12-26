FROM ghcr.io/ggml-org/llama.cpp:server@sha256:c0a11067c72bb1eb330b8bddbf9869274c195e596bf4fae55fd527102e644b85
ARG HF=https://huggingface.co/Qwen/Qwen3-Embedding-0.6B-GGUF/resolve/main
RUN mkdir /model && curl -fsSL -o /model/qwen3-embedding-0.6b-q8_0.gguf "$HF/Qwen3-Embedding-0.6B-Q8_0.gguf" \
    && echo "06507c7b42688469c4e7298b0a1e16deff06caf291cf0a5b278c308249c3e439  /model/qwen3-embedding-0.6b-q8_0.gguf" | sha256sum -c -
EXPOSE 8080
# One thread, small context: memories are short. The model leaves memory after 10 idle minutes.
CMD ["-m", "/model/qwen3-embedding-0.6b-q8_0.gguf", "--embedding", "--pooling", "last", "-t", "1", "-c", "512", \
     "--host", "0.0.0.0", "--port", "8080", "--sleep-idle-seconds", "600"]
