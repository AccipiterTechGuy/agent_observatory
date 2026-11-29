#!/usr/bin/env bash
# One-shot setup for the Chatterbox TTS harness — a thin wrapper, NOT an installer.
#
# The venv and the model weights are owned by the TRANSACTIONAL suite installer (P2/P3):
#   venv    : head_animator/tts/.venv (repo-contained; CHATTERBOX_VENV overrides)
#   weights : agent_observatory/voice/models/hf_cache — warmed at install time,
#             validated (both models), so the RUNTIME stays fully offline
# This script only delegates to `suitectl install --tier gpu-tts` and then fetches
# Rhubarb Lip Sync, which the suite installer does not own. Rhubarb is Linux/x86_64
# only today — any other platform/arch is reported unsupported honestly (ledger #16).
#
# Eval extras (WER/speaker-similarity benchmarking) are a separate opt-in:
#   head_animator/tts/.venv/bin/pip install -r head_animator/tts/requirements-eval.txt
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
TOOLS="${TOOLS_DIR:-$ROOT/tools}"
RHUBARB_VERSION="1.14.0"

echo "== chatterbox venv + model weights (transactional suite installer)"
python3 "$ROOT/suitectl.py" install --tier gpu-tts

echo "== rhubarb lip sync $RHUBARB_VERSION (MIT)"
OS="$(uname -s)"; ARCH="$(uname -m)"
if [[ "$OS" != "Linux" || "$ARCH" != "x86_64" ]]; then
  echo "rhubarb: unsupported on $OS/$ARCH — lip-sync cues degrade gracefully; no fetch" >&2
else
  RHUBARB_DIR="$TOOLS/Rhubarb-Lip-Sync-$RHUBARB_VERSION-Linux"
  if [[ ! -x "$RHUBARB_DIR/rhubarb" ]]; then
    mkdir -p "$TOOLS"
    ZIP="$TOOLS/rhubarb.zip"
    curl -sSL -o "$ZIP" \
      "https://github.com/DanielSWolf/rhubarb-lip-sync/releases/download/v$RHUBARB_VERSION/Rhubarb-Lip-Sync-$RHUBARB_VERSION-Linux.zip"
    unzip -q -o "$ZIP" -d "$TOOLS"
    rm -f "$ZIP"
    chmod +x "$RHUBARB_DIR/rhubarb"
  fi
  "$RHUBARB_DIR/rhubarb" --version
fi

VENV="${CHATTERBOX_VENV:-$HERE/.venv}"
cat <<EOF

installed.

  start   : python3 $ROOT/suitectl.py start chatterbox   (http://127.0.0.1:8095/health)
  voices  : $VENV/bin/python $HERE/voice_tool.py list
  speak   : $VENV/bin/python $HERE/client.py --head lumencore --text "Hello." --out /tmp/a.wav

No head has a voice yet? Prove the path with a public-domain stand-in clip:
  $VENV/bin/python $HERE/voice_tool.py standin --head lumencore
EOF
