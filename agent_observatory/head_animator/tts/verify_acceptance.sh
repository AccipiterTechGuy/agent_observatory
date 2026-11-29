#!/usr/bin/env bash
# Re-run the card's acceptance checks from a FRESH SHELL, end to end, and print the evidence.
#
#   bash tts/verify_acceptance.sh
#
# Proves, in order:
#   1. stop.sh + start.sh bring the server up from cold and /health answers
#   2. the client emits a 24 kHz MONO wav on BOTH models (ffprobe output, not our word for it)
#   3. Rhubarb consumes a generated wav and emits mouth cues
#   4. a 50-request sequential loop completes without leaking VRAM (nvidia-smi before/after)
#   5. the live services (llama-server, VTT, sidecar, observatory) still answer
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
PY="${CHATTERBOX_VENV:-$HERE/.venv}/bin/python"
PORT="${CHATTERBOX_PORT:-8095}"
URL="http://127.0.0.1:$PORT"
HEAD="${EVAL_HEAD:-lumencore}"
OUT="$(mktemp -d)"
fail=0

hr() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
ok() { printf '   \033[32mPASS\033[0m %s\n' "$*"; }
no() { printf '   \033[31mFAIL\033[0m %s\n' "$*"; fail=1; }

hr "1. fresh start: stop.sh -> start.sh -> /health"
bash "$HERE/stop.sh" >/dev/null 2>&1
CHATTERBOX_BOOT_TIMEOUT=600 bash "$HERE/start.sh" | sed 's/^/   /'
curl -fsS --max-time 10 "$URL/health" | grep -q '"ok":true' \
  && ok "/health answers on :$PORT" || no "/health did not answer"
echo "   voices:"; $PY "$HERE/voice_tool.py" list | sed 's/^/     /'

hr "2. 24 kHz MONO wav on BOTH models (ffprobe)"
for model in original turbo; do
  $PY "$HERE/client.py" --head "$HEAD" --model "$model" \
      --text "All systems nominal. The observatory is online and listening." \
      --out "$OUT/$model.wav" >/dev/null 2>&1
  line=$(ffprobe -hide_banner "$OUT/$model.wav" 2>&1 | grep "Stream #0:0")
  echo "   [$model] $line"
  echo "$line" | grep -q "24000 Hz, 1 channels, s16" \
    && ok "$model -> 24 kHz mono s16" || no "$model is NOT 24 kHz mono s16"
done

hr "3. Rhubarb consumes a generated wav"
RH="${RHUBARB_BIN:-$ROOT/tools/Rhubarb-Lip-Sync-1.14.0-Linux/rhubarb}"
echo "   \$ $RH -f json -r phonetic $OUT/turbo.wav"
if "$RH" -f json -r phonetic "$OUT/turbo.wav" 2>/dev/null > "$OUT/cues.json"; then
  head -12 "$OUT/cues.json" | sed 's/^/     /'
  cues=$($PY -c "import json;print(len(json.load(open('$OUT/cues.json'))['mouthCues']))")
  [ "$cues" -gt 3 ] && ok "rhubarb emitted $cues mouth cues" || no "rhubarb emitted $cues cues"
else
  no "rhubarb failed"
fi

hr "4. 50-request loop — VRAM before/after (nvidia-smi)"
before=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits)
echo "   nvidia-smi before: ${before} MiB used"
t0=$(date +%s)
for i in $(seq 1 50); do
  curl -fsS -X POST "$URL/tts" -H 'content-type: application/json' \
    -d "{\"text\":\"Loop request number $i, all systems nominal.\",\"voice\":\"$HEAD\",\"model\":\"turbo\"}" \
    -o "$OUT/loop.wav" || { no "request $i failed"; break; }
  [ $((i % 10)) -eq 0 ] && echo "   ... $i/50"
done
t1=$(date +%s)
after=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits)
echo "   nvidia-smi after:  ${after} MiB used   (50 requests in $((t1 - t0))s)"
delta=$((after - before))
echo "   delta: ${delta} MiB"
# tolerance: a stable allocator wanders a little; a leak marches.
if [ "$delta" -lt 512 ] && [ "$delta" -gt -512 ]; then
  ok "no VRAM leak over 50 sequential requests (delta ${delta} MiB, tolerance +/-512)"
else
  no "VRAM moved ${delta} MiB over 50 requests — investigate"
fi

hr "5. live services untouched"
check() {
  code=$(curl -fsS --max-time 5 -o /dev/null -w "%{http_code}" "$2" 2>/dev/null)
  [ "$code" = "200" ] && ok "$1 -> 200" || no "$1 -> ${code:-no answer}"
}
check "observatory  :8131" "http://127.0.0.1:${OBSERVATORY_PORT:-8131}/"
check "llama-server :8090" http://127.0.0.1:8090/health
check "VTT          :8177" "http://127.0.0.1:${VTT_PORT:-8177}/"
check "voice sidecar:8178" "http://127.0.0.1:${STT_PORT:-8178}/tts_health"

rm -rf "$OUT"
hr "RESULT"
[ "$fail" -eq 0 ] && { echo "   ALL ACCEPTANCE CHECKS PASSED"; exit 0; }
echo "   SOMETHING FAILED — see above"; exit 1
