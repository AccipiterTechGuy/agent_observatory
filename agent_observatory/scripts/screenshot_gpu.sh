#!/usr/bin/env bash
# GPU-rendered headless screenshot — WebGL pages render for real (3D heads included).
# The key: --headless=new + --use-angle=gl-egl = Chrome's WebGL via NVIDIA EGL (no X needed).
# Usage: scripts/screenshot_gpu.sh [URL] [OUT.png] [WAIT_MS]
#   default: http://127.0.0.1:8131/talk -> /tmp/talk_gpu.png, 25s virtual time (GLB heads need ~15s+)
set -euo pipefail
URL="${1:-http://127.0.0.1:${OBSERVATORY_PORT:-8131}/talk}"
OUT="${2:-/tmp/talk_gpu.png}"
WAIT="${3:-25000}"
timeout 90 google-chrome --headless=new --use-angle=gl-egl --disable-dev-shm-usage \
  --virtual-time-budget="$WAIT" --hide-scrollbars \
  --screenshot="$OUT" --window-size=1920,1080 "$URL" 2>/dev/null || true
[ -s "$OUT" ] && echo "OK $OUT ($(du -h "$OUT" | cut -f1))" || { echo "FAILED"; exit 1; }
