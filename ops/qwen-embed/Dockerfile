FROM ghcr.io/ggml-org/llama.cpp:server@sha256:0bdbfe8a95b3dfb83830697b688eaf14dbd2ca890eab3eb88626d7d42e28d1e9
ARG HF=https://huggingface.co/Qwen/Qwen3-Embedding-0.6B-GGUF/resolve/main
RUN mkdir /model && curl -fsSL -o /model/qwen3-embedding-0.6b-q8_0.gguf "$HF/Qwen3-Embedding-0.6B-Q8_0.gguf" \
    && echo "06507c7b42688469c4e7298b0a1e16deff06caf291cf0a5b278c308249c3e439  /model/qwen3-embedding-0.6b-q8_0.gguf" | sha256sum -c -
EXPOSE 8080
# One thread, small context: memories are short. The model leaves memory after 10 idle minutes.
CMD ["-m", "/model/qwen3-embedding-0.6b-q8_0.gguf", "--embedding", "--pooling", "last", "-t", "1", "-c", "512", \
     "--host", "0.0.0.0", "--port", "8080", "--sleep-idle-seconds", "600"]
