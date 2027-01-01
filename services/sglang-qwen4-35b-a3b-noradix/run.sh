#!/usr/bin/env bash
# SGLang Qwen4-35B-A3B (RadixArk NVFP4) on one DGX Spark.
# DGX Spark recipe from docs.sglang.io/cookbook/autoregressive/Qwen/Qwen4-35B-A3B:
#   NVFP4: --no-ple-offload-embedding + --mem-fraction-static 0.65 (27-31 GiB
#   free RAM headroom), QSA indexer fp8_e4m3, FlashInfer GDN prefill/decode,
#   NEXTN/MTP 3-1-4, radix cache on (prefix caching). Vision tower on.
set -euo pipefail

NAME="${SGLANG_NAME:-qwen38-sglang}"
IMAGE="${SGLANG_IMAGE:-lmsysorg/sglang:qwen4}"
MODEL="${SGLANG_MODEL:-/models/radixark/qwen4-35b-a3b-nvfp4}"
PORT="${SGLANG_PORT:-8000}"
MEM_FRAC="${SGLANG_MEM_FRACTION:-0.65}"
MAX_RUNNING="${SGLANG_MAX_RUNNING:-8}"
CTX="${SGLANG_CTX:-262144}"
SERVED="${SGLANG_SERVED_NAME:-RadixArk/Qwen4-35B-A3B-NVFP4}"
LANGUAGE_ONLY="${SGLANG_LANGUAGE_ONLY:-0}"
IMAGE_MAX_PIXELS="${SGLANG_IMAGE_MAX_PIXELS:-3686400}"
MM_PER_REQUEST='{"image":4,"video":1}'

usage() { echo "usage: $0 {up|down|status|logs|pull}"; }

up() {
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  [[ -f "$MODEL/config.json" ]] || { echo "missing weights at $MODEL" >&2; exit 1; }
  local mm_args=()
  if [[ "$LANGUAGE_ONLY" == "1" || "$LANGUAGE_ONLY" == "true" ]]; then
    mm_args+=(--language-only)
  else
    mm_args+=(--mm-process-config "{\"image\":{\"max_pixels\":${IMAGE_MAX_PIXELS}},\"video\":{\"max_pixels\":${IMAGE_MAX_PIXELS}}}")
    mm_args+=(--limit-mm-data-per-request '{"image":4,"video":1}')
  fi
  docker run -d --name "$NAME" \
    --gpus all --ipc=host --network host \
    --memory 100g --memory-swap 100g \
    -v "$MODEL:/model:ro" \
    --env SGLANG_DISABLE_FA3_PREFILL=1 \
    --env SGLANG_IMAGE_MAX_PIXELS="$IMAGE_MAX_PIXELS" \
    "$IMAGE" \
    sglang serve \
      --trust-remote-code \
      --model-path /model \
      --served-model-name "$SERVED" \
      "${mm_args[@]}" \
      --tp 1 \
      --qsa-indexer-dtype fp8_e4m3 \
      --linear-attn-prefill-backend flashinfer \
      --linear-attn-decode-backend flashinfer \
      --mamba-ssm-dtype bfloat16 \
      --no-ple-offload-embedding \
      --disable-radix-cache \
      --mem-fraction-static "$MEM_FRAC" \
      --context-length "$CTX" \
      --max-running-requests "$MAX_RUNNING" \
      --speculative-algorithm NEXTN \
      --speculative-num-steps 3 \
      --speculative-eagle-topk 1 \
      --speculative-num-draft-tokens 4 \
      --reasoning-parser qwen4 \
      --tool-call-parser qwen4 \
      --host 0.0.0.0 \
      --port "$PORT"
  echo "started $NAME on :$PORT (model $SERVED, nvfp4, MTP 3/1/4, ctx=$CTX, vision=$([[ "$LANGUAGE_ONLY" == 1 ]] && echo off || echo on))"
}

down() { docker rm -f "$NAME" >/dev/null 2>&1 || true; echo "stopped $NAME"; }
status() {
  if docker ps --format '{{.Names}}' | grep -qx "$NAME"; then
    echo "container: up"
    curl -fsS --max-time 3 "http://127.0.0.1:${PORT}/v1/models" || echo "api: not ready"
  else
    echo "container: down"; return 1
  fi
}

case "${1:-status}" in
  up) up ;;
  down) down ;;
  status) status ;;
  logs) docker logs --tail 80 "$NAME" ;;
  pull) docker pull "$IMAGE" ;;
  *) usage; exit 2 ;;
esac
