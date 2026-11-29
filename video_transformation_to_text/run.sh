#!/usr/bin/env bash
# Convenience wrapper: runs transcribe.py with the project's venv python.
# Usage: ./run.sh "<video url or file>" [options]
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$DIR/.venv/bin/python"
if [ ! -x "$PY" ]; then
  echo "[run.sh] venv not found at $PY; falling back to python3" >&2
  PY="python3"
fi
exec "$PY" "$DIR/transcribe.py" "$@"
