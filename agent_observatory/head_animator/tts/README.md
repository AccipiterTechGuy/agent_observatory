# tts — Chatterbox zero-shot voice for the talking heads

> **Note:** written for an earlier port layout. Where this page names `80xx` ports, today's are
> observatory **:8131**, ptyd **:8132**, standalone web **:8121** / ptyd **:8122**, VTT **:8177**,
> STT sidecar **:8178**.

The voice stage of the avatar pipeline:

```
text ──▶ chatterbox (this server) ──▶ 24 kHz mono WAV ──▶ Rhubarb ──▶ three.js morph head
```

Every head gets its own character voice by **cloning a 10–20 s reference clip** — zero-shot,
no training, no fine-tune. Drop a clip in, the head speaks with that voice.

The honest measurements (WER, voice drift, gibberish rate, speed, VRAM) live in
[`../docs/TTS_ZERO_SHOT_EVAL.md`](../docs/TTS_ZERO_SHOT_EVAL.md). **Read that before trusting
this for anything user-facing** — it says exactly where zero-shot holds up and where it does not.

---

## Quick start

```bash
bash tts/install.sh                                  # suitectl install --tier gpu-tts + rhubarb
python tts/voice_tool.py standin --head lumencore    # a stand-in voice, until the real seed lands
bash tts/start.sh                                    # server on 127.0.0.1:8095
python tts/client.py --head lumencore --text "All systems nominal." --out /tmp/line.wav --rhubarb
bash tts/stop.sh
```

The venv and the model weights are owned by the transactional suite installer
(`python suitectl.py install --tier gpu-tts`): the venv is repo-contained at
`head_animator/tts/.venv` (runtime deps only, pinned in `requirements.txt`), and both
model snapshots are warmed into the repo HF cache and validated at install time, so the
**runtime never downloads** (see "Offline runtime" below).
`client.py`/`voice_tool.py` run on that venv: `head_animator/tts/.venv/bin/python`.

Eval extras (WER round-trip, speaker-similarity — `requirements-eval.txt`) are an
explicit opt-in, layered onto the runtime venv:

```bash
head_animator/tts/.venv/bin/pip install -r head_animator/tts/requirements-eval.txt
```

(Re-running `suitectl install --tier gpu-tts` rebuilds the venv runtime-only —
re-apply the eval file afterwards if you need it again.)

---

## The two models (both MIT, both English, both 24 kHz)

| name | model | size | what it is for |
|---|---|---|---|
| `original` | [`ResembleAI/chatterbox`](https://huggingface.co/ResembleAI/chatterbox) | 0.5B | hero lines — the best quality it can produce |
| `turbo` | [`ResembleAI/chatterbox-turbo`](https://huggingface.co/ResembleAI/chatterbox-turbo) | 350M | the live loop — several times faster than realtime |

**Both are loaded at once** ("dual-mounted") and chosen per request with `"model": "original"`.
No restart, no engine swap. Turbo also understands paralinguistic tags — `[laugh]`, `[cough]`,
`[chuckle]` — inline in the text.

**Turbo is the default**, because the eval says so: it is twice as fast, *more* intelligible
(0.8% vs 2.0% WER), holds the voice steadier between takes, and is the only one of the two that
reliably manages a short "Oh!" — Original invents a word instead 70% of the time. Reach for
Original only for 500+ character passages you are not going to `chunk`. The reasoning, with
numbers, is in [the eval](../docs/TTS_ZERO_SHOT_EVAL.md#e-verdict).

---

## Ports

**8095** (127.0.0.1 only). Override with `CHATTERBOX_PORT`.

Already taken on this box, do not use: 8001, 8002, 8011, 8022, 8031, 8032, 8077, 8078, 8080,
8090, 8101 (and 8099 = the head_animator static server, 8124 = a live sidecar).

---

## The per-head voice contract

```
heads/<slug>/voice/ref.wav      10–20 s clean English speech, 24 kHz mono   ← GITIGNORED
heads/<slug>/voice/voice.json   optional per-head defaults (committed)
heads/<slug>/voice/SOURCE.txt   where ref.wav came from + its licence       ← GITIGNORED
```

**Audio is never committed.** The clips are somebody's voice, they are big, and the real seeds
are exported per box by the operator.

### Where the operator drops the real seed

Export the ElevenLabs Voice Design seed for a head, then — for each head, one command:

```bash
python tts/voice_tool.py install --head lumencore --from ~/seeds/lumencore.wav
```

It converts anything (wav/mp3/flac/m4a) to the 24 kHz mono contract, **rejects clips outside
10–20 s** (`--force` to override), and records the provenance. Nothing else to configure —
the server picks it up on the next request.

```bash
python tts/voice_tool.py list      # every head: real seed / stand-in / missing
```

### Until then: the stand-in

No ElevenLabs seeds exist yet, so `voice_tool.py standin --head <slug>` installs a
**public-domain LibriVox clip** (Public Domain Mark 1.0) purely to prove the path end to end.

> **A stand-in is NOT the character's voice.** Every head using one is stamped `STAND-IN` in
> `SOURCE.txt` and flagged by `voice_tool.py list`. The eval's absolute voice-similarity numbers
> are stand-in numbers and will move when the real seeds land.

### Per-head defaults (optional)

`heads/<slug>/voice/voice.json` — the server merges these into every request for that head:

```json
{ "model": "turbo", "exaggeration": 0.4, "cfg_weight": 0.5, "temperature": 0.8 }
```

---

## API

| endpoint | what it does |
|---|---|
| `GET /health` | `{ok, device, sr, models_available, models_loaded}` |
| `GET /voices` | every head + whether it has a reference clip (and its duration/rate) |
| `GET /vram` | torch allocated/reserved + `nvidia-smi` total/used/free |
| `POST /tts` | **the one that matters** — JSON in, `audio/wav` out |
| `POST /load/{model}` | pull a model into VRAM |
| `POST /unload/{model}` | drop a model, give the VRAM back |

`POST /tts`

```jsonc
{
  "text": "All systems nominal.",   // required
  "voice": "lumencore",             // head slug -> heads/<slug>/voice/ref.wav
  "ref_path": "/abs/clip.wav",      // ...or a clip directly (overrides "voice")
  "model": "turbo",                 // "original" | "turbo"   (default: turbo — see the eval)
  "exaggeration": 0.5,              // omit to use each model's own default —
  "cfg_weight": 0.5,                //   Original and Turbo have DIFFERENT defaults
  "temperature": 0.8,
  "seed": 42,                       // set for reproducible output
  "chunk": false                    // split long text on sentence boundaries (see below)
}
```

Returns **24 kHz mono PCM-16 WAV** — always, whatever the model emits — plus `X-*` headers:
`x-model`, `x-gen-seconds`, `x-audio-seconds`, `x-rtf`, `x-peak-vram-mib`, `x-chunks`.

```bash
curl -s -X POST http://127.0.0.1:8095/tts -H 'content-type: application/json' \
  -d '{"text":"All systems nominal.","voice":"lumencore","model":"turbo"}' -o line.wav
```

### Long text

Turbo starts to come apart past ~350 characters (measured — see the eval). The server does
**not** silently clamp: it returns the audio you asked for, plus a warning header. Pass
`"chunk": true` to split on sentence boundaries and concatenate, which is the mitigation.

---

## Rhubarb (the next stage)

`client.py --rhubarb` runs the generated WAV straight through Rhubarb Lip Sync and prints the
mouth cues, which is the proof that TTS output drops into the avatar pipeline unchanged:

```bash
$ python tts/client.py --head lumencore --model turbo --text "All systems nominal." \
    --out /tmp/line.wav --rhubarb
rhubarb: 28 mouth cues over 3.56s
  0.00 ->   0.08  X
  0.08 ->   0.22  E
  ...
```

Rhubarb (MIT) is installed by `install.sh` to
`<repo>/tools/Rhubarb-Lip-Sync-1.14.0-Linux/rhubarb` (`RHUBARB_BIN` to move it).
The lookup is OS/arch-aware (`platform_support.rhubarb_lookup`): only **Linux/x86_64**
ships a provisioned binary today — upstream publishes macOS/Windows zips but without
checksums, so on any other platform/arch the client reports
`rhubarb: unsupported on <os>/<arch>` and skips the mouth cues gracefully instead of
failing on a path that could never exist.

---

## The shared GPU

The RTX 3090 is **shared with live services** (llama-server on :8090, the VTT sidecar on :8077).
This harness is a guest on that GPU:

- Generation is serialized under one lock — one request on the GPU at a time.
- Both models resident costs ~6.3 GiB. `CHATTERBOX_PRELOAD=original` (or `=""`) loads less,
  or nothing, and models then load lazily on first use.
- `POST /unload/{model}` gives VRAM back without stopping the server. The eval uses this to
  hand the GPU to Whisper and take it back afterwards.
- `stop.sh` stops **by port**, never `pkill -f server.py` — a name match would also kill the
  shell that launched it.

Measured VRAM (at rest, during generation, and after a 50-request leak check) is in the eval doc.

---

## Environment

| var | default | |
|---|---|---|
| `CHATTERBOX_PORT` | `8095` | |
| `CHATTERBOX_HOST` | `127.0.0.1` | loopback only |
| `CHATTERBOX_VENV` | `head_animator/tts/.venv` | repo-contained, installer-owned (gitignored) |
| `CHATTERBOX_PRELOAD` | `original,turbo` | which models to hold in VRAM |
| `CHATTERBOX_ONLINE` | unset | `1` = explicitly re-enable model downloads (see below) |
| `CHATTERBOX_URL` | `http://127.0.0.1:8095` | for `client.py` |
| `RHUBARB_BIN` | `<repo>/tools/…/rhubarb` | overrides the OS/arch-aware lookup |
| `HEAD_ANIMATOR_HEADS` | `../heads` | where the head folders live |

## Offline runtime

Under `suitectl` the server is spawned with `HF_HOME`/`HF_HUB_CACHE` pointing at the
repo cache the installer warmed (`agent_observatory/voice/models/hf_cache`) plus
`HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1` — set in the **environment of the
spawned process**, before torch/transformers are imported, and **forced, not
defaulted**: an inherited shell environment pointing at a foreign cache or exporting
`HF_HUB_OFFLINE=0` cannot defeat it (`suite_control/services.chatterbox_launch_env`).
With a warm cache both models load locally; with a missing/incomplete cache
**startup fails fast** with `run: python suitectl.py install --tier gpu-tts` instead
of silently downloading multi-GB weights. `CHATTERBOX_ONLINE=1` is the **only**
escape hatch: it re-enables downloads for that spawn — into the same repo cache (the
cache layout is a contract, not a preference). `/health` reports both the chosen
`device` (cuda → mps on macOS → cpu, honestly probed) and the `offline` state.

---

## Licensing (all commercial-safe, verified against the live repos on 2026-07-11)

| thing | licence |
|---|---|
| `chatterbox-tts` 0.1.7 (engine) | MIT — Resemble AI |
| `ResembleAI/chatterbox` weights (0.5B) | MIT |
| `ResembleAI/chatterbox-turbo` weights (350M) | MIT |
| Rhubarb Lip Sync 1.14.0 | MIT |
| faster-whisper / jiwer / Resemblyzer (**eval only**, not shipped) | MIT / Apache-2.0 / Apache-2.0 |
| stand-in reference clip (LibriVox) | Public Domain Mark 1.0 |

**Output is watermarked.** Chatterbox runs every generation through Resemble's Perth
watermarker (imperceptible, part of the MIT package, applied by the upstream engine itself).
It ships in the audio; it does not restrict use.

### Why not `devnen/Chatterbox-TTS-Server`

Verified live (MIT, ~1.3k stars, actively pushed) and it does support all three Chatterbox
models — but on Linux it supports **Python 3.10 only** ("Python 3.10 must be installed on the
system"; this box has 3.12), it **hot-swaps** one engine at a time rather than holding both,
and it ships a Gradio web UI this pipeline has no use for. This harness wraps the **same MIT
`chatterbox-tts` engine** underneath and adds what the card actually needs: both models
resident at once, per-request model choice, VRAM load/unload, and a 24 kHz-mono contract that
is verified rather than assumed. If the Gradio UI or the OpenAI-compatible route is ever
wanted, devnen remains the drop-in alternative.

---

## Known pain points (measured, not assumed)

Numbers in [the eval](../docs/TTS_ZERO_SHOT_EVAL.md). In short:

- **Short interjections are an *Original* problem, not a Chatterbox problem.** Original returned
  "Oh!" as *"Muga."* and "Sure." as *"Voodoo."* — 7 of 10 interjections came back as invented
  words. Turbo got 9 of 10 right. This is the single strongest reason Turbo is the default.
- **Voice drift between takes is real but modest** (0.92 gen-to-gen similarity, worst case 0.83).
  Two consecutive lines are recognisably the same character with a slightly different delivery.
  Set `seed` to pin a take; leave it unset for live dialogue, where the variation reads as human.
- **Turbo's long-text cliff is at ~500–700 chars, not the documented 350.** Turbo is clean
  through 500 chars (2.3% WER) and collapses by 700 (25% WER, and a third of the text simply
  never gets spoken). The server still *warns* past 350; `chunk: true` sidesteps the cliff.
- **Trailing noise is a non-issue** — 1 blip in 100 clips across both models.

---

## Low-spec tier — NOT built here, this is the plan

This card deliberately builds the 3090-class tier only. If the avatar ever has to run on a box
without a usable GPU:

1. **Kokoro** (Apache-2.0) — already on this box at `agent_observatory/voice/tts_kokoro.py`,
   riding `kokoro-onnx` with `af_heart` / `am_michael`. CPU-only, offline, and it is what the
   `/talk` page speaks with today. **No voice cloning** — a head gets one of Kokoro's stock
   voices, not its own character voice. That is the trade the low tier makes.
   *(This slot named **Piper** when the eval was written. TTS-1 moved kokoro onto ONNX Runtime,
   which put it in the same weight class with a better voice, and TTS-2 removed piper on
   2026-07-16 — also because upstream relicensed MIT → GPL-3.0. The reasoning below is
   unchanged; only the engine filling the slot is.)*
2. **Quantized GGUF** — if a GGUF/ONNX Chatterbox export matures (`ResembleAI/chatterbox-turbo-ONNX`
   already exists upstream), Turbo is the one to quantize: it is the small model, it is already
   one-step, and it is the one this eval recommends for the live loop.

The client's contract (text + head slug → 24 kHz mono WAV) is the seam a fallback would plug
into, so nothing above the WAV boundary has to change.
