#!/usr/bin/env bash
# claude_local.sh — run the `claude` CLI on the LOCAL model the LLM Lab has loaded.
#
#   ./local_llm/claude_local.sh            # interactive claude, on the local model
#   ./local_llm/claude_local.sh -p "hi"    # one-shot (any claude args are passed through)
#
# It: (1) checks a model is loaded on the lab server (:8090), (2) makes sure the
# LiteLLM Anthropic-proxy is up (:4000), (3) launches claude pointed at it. The pane
# is the real Claude Code harness — driven by your local model, not Anthropic's API.
set -euo pipefail
cd -- "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd -P)/.."

LAB_PORT="${LLM_LAB_PORT:-8090}"
PROXY_PORT="${LOCAL_LLM_PROXY_PORT:-4000}"

# 1. a model must be loaded on the lab server
loaded="$(curl -fsS --max-time 4 "http://127.0.0.1:${LAB_PORT}/v1/models" 2>/dev/null \
  | grep -oE '"id"[: ]+"[^"]+"' | head -1 | sed -E 's/.*"id"[: ]+"([^"]+)".*/\1/')"
if [ -z "${loaded:-}" ]; then
  echo "No model is loaded on :${LAB_PORT}. Open the LLM Lab (/lab) and Start a model first." >&2
  exit 1
fi
echo "[claude-local] local model on :${LAB_PORT} = ${loaded}"

# 2. ensure the LiteLLM Anthropic proxy is up (self-builds + starts if needed)
if ! curl -fsS --max-time 3 "http://127.0.0.1:${PROXY_PORT}/v1/models" >/dev/null 2>&1; then
  echo "[claude-local] LiteLLM proxy not up on :${PROXY_PORT} — starting it…"
  ./local_llm/start_local_llm.sh
fi

# 3. launch claude on the local model (model name = the loaded id, for a correct label)
echo "[claude-local] launching claude on the local model (Ctrl-D / /exit to quit)"
exec env \
  ANTHROPIC_BASE_URL="http://127.0.0.1:${PROXY_PORT}" \
  ANTHROPIC_AUTH_TOKEN=local \
  ANTHROPIC_MODEL="${loaded}" \
  claude "$@"
