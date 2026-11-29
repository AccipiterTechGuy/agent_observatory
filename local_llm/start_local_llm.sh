#!/usr/bin/env bash
# start_local_llm.sh — start the LiteLLM proxy (:4000) that fronts llama.cpp with
# the Anthropic API, so the `claude` CLI can run on a LOCAL model (HoloChat
# "+ Gemma (local)"). Self-building: creates ./.proxy-venv from requirements.txt
# on first run. The LLM Lab does NOT need this — it talks to llama-server directly.
set -euo pipefail
cd -- "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd -P)/.."

PROXY_VENV="./.proxy-venv"
CONFIG="local_llm/litellm_local.yaml"
PORT="${LOCAL_LLM_PROXY_PORT:-4000}"
LOG="local_llm/litellm.log"

# 1. ensure the proxy venv (lazy build, like restart_observatory.sh)
if ! "$PROXY_VENV/bin/litellm" --version >/dev/null 2>&1; then
  echo "[local_llm] building $PROXY_VENV from local_llm/requirements.txt …"
  rm -rf "$PROXY_VENV"   # self-heal a half-built/corrupted venv instead of patching in place
  python3 -m venv "$PROXY_VENV"
  "$PROXY_VENV/bin/python" -m pip install --upgrade pip >/dev/null
  "$PROXY_VENV/bin/python" -m pip install -r local_llm/requirements.txt
fi

# 2. free only our port (never a broad pkill)
fuser -k "${PORT}/tcp" 2>/dev/null || true
sleep 0.3

# 3. start the proxy
echo "[local_llm] starting LiteLLM proxy on 127.0.0.1:${PORT} (config: $CONFIG)"
"$PROXY_VENV/bin/litellm" --config "$CONFIG" --host 127.0.0.1 --port "$PORT" >"$LOG" 2>&1 &
echo $! > local_llm/litellm.pid
sleep 3
if kill -0 "$(cat local_llm/litellm.pid)" 2>/dev/null; then
  echo "[local_llm] proxy up (pid $(cat local_llm/litellm.pid)) — log: $LOG"
  echo "[local_llm] load a model on :8090 via the Lab (/lab), then point claude at it:"
  echo "            ANTHROPIC_BASE_URL=http://localhost:${PORT} ANTHROPIC_AUTH_TOKEN=local ANTHROPIC_MODEL=<model> claude"
else
  echo "[local_llm] FAILED to start; see $LOG"; tail -n 20 "$LOG"; exit 1
fi
