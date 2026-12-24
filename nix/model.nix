# The model that search by meaning uses, and llama-server's arguments to run
# it on a Unix socket: shared by the service (server.nix) and the measurement
# of search quality (meaning-check.nix). A different model, or other
# arguments that change its vectors, need a new MODEL in
# ../src/brain_meaning.py.
{
  lib,
  fetchurl,
  llama-cpp,
}: rec {
  # EmbeddingGemma 2, text part, 8 bits a weight (Google, Apache-2.0).
  file = fetchurl {
    url = "https://huggingface.co/ggml-org/embeddinggemma-2-GGUF/resolve/6ea3e3a309d12a4779cfda98b8c19800d2d5da71/embeddinggemma-2-Q8_0.gguf";
    hash = "sha256-IYisHeykt33/79YDwndqnXbZ107AGEE5KYLruECwkTU=";
  };
  # Without BLAS: it takes over every multiplication of 32 tokens or more, and
  # for a model of 8-bit weights unpacks them to floats each time, on threads
  # of its own that --threads does not bound (ggml/src/ggml-blas in its source).
  server = llama-cpp.override {blasSupport = false;};
  command = threads: socket:
    lib.escapeShellArgs [
      "${server}/bin/llama-server"
      "--model" "${file}"
      "--embedding"
      "--pooling" "mean"
      "--host" socket
      "--threads" (toString threads)
      "--threads-batch" (toString threads)
      # Two requests at once, each of up to 2048 tokens, in one batch. A
      # search that comes while the worker's text is read is read next.
      "--parallel" "2"
      "--ctx-size" "4096"
      "--batch-size" "2048"
      "--ubatch-size" "2048"
      "--no-webui"
      "--no-slots"
      "--log-disable"
    ];
}
