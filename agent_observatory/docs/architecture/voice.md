# HoloChat Voice — reference

> **2026-10-30 — the browser half of this document is HISTORICAL.** The browser HologramChat
> (`templates/talk.html`, `startTalk` in `static/app.js`, and the playback / microphone code in
> `static/voice.js`) was retired. Conversation,
> microphone capture and playback now belong to the desktop app (`heads/`, see
> `heads/README.md`); `/talk` is its activation/setup/status page. Sections 2.2–2.3, 3.6 and the
> `verify_talk_live_pipeline.py` procedure below describe the retired browser path and are kept as
> the record of the behaviour the desktop app ported. The **sidecar** sections (`/speak`,
> `/tts_health`, `/tts_catalog`, `/transcribe`, the engines) remain current.

> **Speech settings (current, 2026-10-30):** the speaking engine (`kokoro` | `chatterbox`), the
> transcription engine (`""` = service default | `parakeet` | `nemotron`) and the hands-free
> pause (0.4–6 s) are ONE server-owned preference in `operator_settings.yaml` (`holo` block),
> shared by the Station, the floating heads, the HGC Gallery and web Settings (`/api/settings`,
> `/api/heads/voice_settings`). The old browser localStorage keys (`holo_tts_engine`,
> `obs.talk.voiceEngine`, `obs.talk.vadSilenceMs`) and the app's `config.json` values are
> imported once, then ignored. Engine readiness and the allowlisted install/start door are in
> `api/voice_service.py` → `suite_control/voice_ops.py`. Licences: `/credits/voice`.

The **`/talk`** page ("HoloChat") turned one selected live coding-agent session into a
face-to-face: a state-driven robot head, type-to-send, a big red Esc/Ctrl-C STOP, and **voice**.
This document is the high-detail reference for the voice subsystem.

Source files this doc describes (all paths under `agent_observatory/`):

| Concern | File |
|---|---|
| Desktop voice loop (capture, send, playback) — current | `heads/voice_loop.py`, `heads/audio.py`, `heads/controller.py` |
| Head-voice rule for the HGC Gallery — current | `static/voice.js` (`window.HoloVoice.resolveVoicePick`, `globalVoicePick`) |
| `/talk` desktop activation page — current | `templates/talk_station.html` (`api/pages.py`) |
| ~~Browser voice module, `startTalk`, `talk.html`~~ | retired 2026-10-30 (git history before train 2026-10-30_0001) |
| Latest-reply endpoint (voice-OUT source) | `api/pane_live.py` → `GET /api/session_log/{addr}/latest_reply` |
| Voice-tools status probe | `observatory/voice_status.py` → `api/voice.py` → `GET /api/voice/status` |
| Installer presets (gated paste) | `observatory/actions.py` (`_PASTE_PRESETS`, `open_paste`) + `install/voice_deps.json` |
| **STT/TTS sidecar** (separate process) | `voice/stt_sidecar.py`, `voice/tts_kokoro.py`, `voice/tts_chatterbox.py`, `voice/vtt_client.py`, `voice/run_sidecar.sh`, `voice/requirements.txt`, `voice/holo-stt-sidecar.service` |
| TTS-engine evaluation archive | `Voice_playback_research/` (see [Pointers](#5-pointers)) |

---

## 1. Overview — two voice directions

HoloChat voice has two independent directions:

- **Voice-OUT** (ships in P1) — the browser **speaks the agent's latest reply** aloud. The page
  polls the read-only `latest_reply` endpoint, and when a reply is *final and stable* it is spoken
  via either the local neural TTS sidecar (preferred) or the browser's `speechSynthesis` (fallback).
  See §2.

- **Voice-IN** (P2) — a **microphone → speech-to-text** path: the browser records mic audio, POSTs
  it to a small **STT sidecar**, gets back a transcript, and either auto-sends it as a prompt or
  matches a spoken **stop-word** (✋ Esc / ⛔ Ctrl-C). See §3.

The hard architectural rule: **the observatory core is read-only.** The startup AST
self-check (`runtime/guard._scan_ast_for_mutation`, scanning `app.py` + `observatory/**` +
`api/**` + `runtime/**`) bans subprocess, `shutil`, write-mode `open`, etc. in everything
scanned. Voice-IN inherently needs to *write* (a temp audio file) and *transcribe* (call a
model service), so it cannot live inside the observer. It is split out:

- The browser-side voice code (`static/voice.js`) runs in the page — no server mutation.
- The status **probe** (`observatory/voice_status.py`) is imported by `api/voice.py` (inside
  the scanned tree), so it is held to the read-only invariant: it does **no** subprocess /
  `shutil` / writes (see §4).
- The **STT/TTS sidecar** (`voice/`) is a *sibling* of `observatory/`, deliberately **not
  imported by the scanned tree**, so it is free to write a temp file and load heavy models.
  It runs as its own process on its own loopback port (see §3).

Everything is **loopback + offline**. TTS goes to the local sidecar (`127.0.0.1`) or the in-browser
engine; STT goes to the local sidecar → local Parakeet/VTT service. Nothing leaves the machine.

---

## 2. Voice-OUT — speaking the agent's reply

### 2.1 Getting the reply: `GET /api/session_log/{addr}/latest_reply`

Defined in `api/pane_live.py` (handler `api_session_log_latest_reply`, helper
`_latest_reply_from_lines`); `app.py` re-exports both under their original names.
Strictly read-only. Two sources, chosen per pane:

1. **Provider records (a codex pane the provider registry governs, `effective_source:
   provider`).** `chat_history/provider_reply.py` `pane_reply` finds the pane's rollout:
   - **bound** — `provider_sessions.json` → `transcript_path` (`bound_via: "registry"`);
   - **not bound yet** — the coordinator persists a fresh pane's binding a few seconds after its
     first prompt (8.1 s measured on 2026-10-20). Meanwhile `_discover_unbound_codex` runs the
     coordinator's OWN deterministic open-fd discovery (`adapters/codex.py`
     `discover_codex_binding`) **read-only**: nothing is persisted, minted or marked — the
     coordinator stays the only registry writer and binds on its own tick. Only the `via: "fd"`
     verdict counts (exactly one session held by the pane's process tree, its `session_meta`
     agreeing with any held lock); a wait, an ambiguity, a conflict, a ledger-assisted verdict or
     no pane pid reads as "not yet". ~25 ms per walk, cached 0.5 s (`bound_via: "fd_discovery"`).
   It reads that rollout's tail (cached on size+mtime, re-read from the last prompt's byte
   offset) and `adapters/codex.py` `latest_turn_reply_codex` picks the reply of the
   turn after the last real prompt: the `phase: "final_answer"` message — available the moment
   codex writes it — or, for an untagged rollout, the last assistant message once
   `event_msg/task_complete` ended the turn. A `phase: "commentary"` note is returned as
   `progress` (display only) and is **never** the reply. Memory-citation trailers
   (`<oai-mem-citation>…</oai-mem-citation>`, whole-line blocks only) are stripped.
2. **Stored clean chat (every other covered pane).** The pane's chat_history `.md` →
   `❯ user` / `● assistant` markers → *all* assistant text after the last user marker.
   `complete` is the terminal's own busy pattern. Only a pane the provider registry does NOT
   govern may fall back to parsing the live screen when the stored chat has no reply yet. A
   provider pane whose records this door cannot read — health-stopped, another CLI, or a codex
   pane neither bound nor discoverable by fd yet — is `pending`: it waits for its stored chat and
   never takes the screen fallback (the screen parse is what spoke a previous turn's tool output
   on 2026-10-20).

The read-side Conversation stream (`store._markers_from_turns_detail`) strips the same citation
blocks from `provider_codex` assistant sections, so the Live/Talk conversation views never show
them; the stored `.md` and the rollout keep them verbatim.

Response shape:

```json
{ "addr": "...", "role": "assistant" | "none",
  "text": "<full reply text>",
  "hash": "<16-hex sha1 of text>",
  "complete": true,
  "final": true,
  "source": "claude" | "codex" | "none",
  "covered": true,
  "turn": "codex:<prompt message id>" | "<stamp>#<input_seq>",
  "prompt": "<the prompt codex recorded>", "prompt_at": 1792477977.208,
  "input_seq": 7,
  "progress": "<latest commentary while no final exists>",
  "reply_source": "provider_record" | "stored_chat" | "screen",
  "bound_via": "registry" | "fd_discovery" }
```

- **`hash`** — short stable sha1 of `text`; used by the page for **dedupe** (don't speak the same
  reply twice) and **stability detection**.
- **`complete`** — provider records: a final answer exists or the turn ended. Stored chat: `True`
  when the pane is **not** actively working (no `esc to interrupt`).
- **`final`** — provider records only: `text` is the turn's final answer by record, so the page
  speaks it on its first read.
- **`turn` / `input_seq` / `prompt` + `prompt_at`** — the identity of the user turn the reply
  answers; the page matches them to the message it sent (§2.2 step 5).
- Degrades to `role:"none"` / empty text on any error; never raises.

### 2.2 Deciding when to speak: `pollReply()` in `startTalk` (`static/app.js`)

The page polls `latest_reply` for the selected pane. The speak gate is intentionally conservative
so it never blurts the wrong thing:

Reads are serialized. While a sent message is awaiting speech, the next read starts 200 ms after
the previous response; otherwise the delay is 1600 ms. Sending or refocusing checks immediately
when no read is already in flight. A late response from a different selected pane is discarded.

1. **Voice toggle** — the `🔊 Voice` button (`#talk-tts`, persisted in this browser) must be on
   (`HoloVoice.setEnabled`). When off, the current reply is *consumed* (its hash becomes the
   dedupe baseline) and the head is disarmed, so toggling Voice back on never replays an old reply.
2. **Final only** — requires `role === "assistant"`, non-empty `text`, and `complete === true`.
   While codex has only a commentary note, the panel shows it in italics as `progress`.
3. **Baseline** — on opening `/talk` (or switching sessions) `baselineSession()` seeds
   `lastSpokenHash` from the reply that *already* exists, so a pre-existing reply is **not** read
   aloud — only replies arriving afterwards (a changed hash).
4. **Armed** — it only speaks a reply to a message the `/talk` user actually sent (the head is
   "armed" by sending). An unsolicited reply advances the hash but is not spoken.
5. **The reply to THAT message** — the send response carries ptyd's committed ledger event
   (`input_events[]`: `seq`, `text`, `at`); `armTurn` keeps it with the reply turn showing at send
   time. `replyAnswersSent` then accepts only: the stored newest user turn with that `input_seq`;
   or a provider prompt equal to the committed text and recorded **at or after the commit**
   (codex records the prompt only after ptyd committed it — measured +54…+754 ms over 24 live
   turns, never before — so the allowance is 50 ms of timestamp rounding, which also refuses an
   earlier identical prompt); or, with no identity (the ⏎ answer key), a turn newer than the one
   at send. An earlier turn's reply is neither spoken nor consumed while ours is awaited.
   - **Fast final before the acknowledgement.** A final can be read before the `/send` response
     arrives, while unarmed, and is then consumed. `spokenTurn` (actually spoken) is kept apart
     from that consumption: once the ack arms the turn, a reply **bound** to the commit
     (`sentReplyBound`: the ledger seq, or the committed text plus record time) is spoken exactly
     once.
   - **Cancellation survives a pending send.** Voice-off and every selection change (the
     `<select>` handler and the picker's detach / re-attach) bump `cancelEpoch`; `autoSend` and
     the ⏎ key arm only if the epoch is unchanged when their acknowledgement lands, so muting or
     switching away (even A→B→A) while a send is in flight cancels its autoplay. A turn consumed
     while muted is `cancelledTurn` and is never revived by the bound exception. Re-enabling Voice
     or returning to the pane speaks the NEXT genuine reply only.
6. **Settled** — a provider `final` is spoken on its first read; any other reply needs the same
   hash on two consecutive reads. The mic must not be recording (`!micOn`, avoid self-trigger),
   and this lane's TTS must not already be speaking.

When all gates pass it calls `HoloVoice.speak(d.text)` and records `lastSpokenHash`. If speech does
not actually start (e.g. empty after cleaning, or unsupported), it disarms immediately so a later
reply is never blurted.

### 2.3 Speaking: `HoloVoice.speak()` (`static/voice.js`)

`window.HoloVoice` is a standalone ES5 module (kept out of `app.js`/`startTalk` so a future
Local-LLM page can reuse it). Public API:

```
supported()        -> bool (speechSynthesis present)
speak(text)        -> speak text now; returns bool
cancel()           -> stop + clear (aborts in-flight /speak and any clip playback)
setEnabled(on)/isEnabled()
isSpeaking()
usingNeuralTts()   -> is the local sidecar neural voice in use (vs browser fallback)
onStart(fn)/onEnd(fn)  -> drive the head 'talking' state
getVoices()/setVoice(uri)  -> voice picker (browser voices)
matchStop(text)    -> voice-IN stop-word matcher (see §3)
createMic(opts)    -> voice-IN mic controller (see §3)
probeTts()         -> re-probe the sidecar (after a voice-setup install)
```

`speak(text)` pipeline:

1. **Clean** — strip code fences (→ "code block"), inline backticks, markdown links/images, URLs
   (→ "link"), and markdown punctuation, so TTS reads the prose, not the syntax.
2. **Cap** — a single spoken reply is hard-capped at `MAX_SPEAK = 4000` chars (don't read a huge dump).
3. **Cancel-before-speak** — `cancel()` first, so a new reply never overlaps a stale one.
4. **Backend choice** — if the sidecar reports a neural engine is ready (`ttsReady`), use the
   **Kokoro sidecar** path; else fall back to the **browser `speechSynthesis`** path. If
   neither is available, `speak` returns `false`.

**Sidecar (neural) path — `speakSidecar()`:**
- `POST http://127.0.0.1:8178/speak` with `{ "text": ... }`, expecting `audio/wav` bytes, then
  plays them via an `<audio>` element + object URL.
- For Kokoro, split the cleaned reply at sentences/words into a short first clip (normally at most
  100 characters) and later clips (normally at most 180). Play the first as soon as it is ready and
  prefetch at most one following clip. An unbroken word is kept intact. Keep the speaking state and
  mouth callbacks alive until the entire reply ends; cancellation discards both playback and prefetch.
  Chatterbox retains its server-side chunking. If an unassigned voice falls back after an earlier
  clip played, browser speech reads only the remaining text.
- Per-utterance epoch (`ttsGen`) + `AbortController`: a newer `speak()`/`cancel()` supersedes any
  in-flight fetch/playback continuation, and barge-in cancels cleanly (object URL revoked, no leak).
- Per-utterance timeout `TTS_TIMEOUT_MS = 20000` aborts a hung sidecar so `onEnd` always fires
  (the head/armed state never wedges).
- HTTP semantics: `204` = empty/no-audio text (nothing to play); `503` = engine genuinely absent →
  demote `ttsReady` and re-probe; other non-2xx → fall back **once** for this reply but keep
  `ttsReady`. A genuine *playback* error fails over to the browser voice so the reply is never silent.

**Browser path — `startBrowser()`:**
- Chunks the text into ≤200-char pieces (some engines stall/truncate on one long utterance) and
  speaks them in sequence via `SpeechSynthesisUtterance`.
- A `keepAlive` timer nudges `synth.resume()` every 8s (Chrome silently pauses long TTS ~15s).
- `onerror`/`onend` advance the queue so a single bad utterance never wedges it.

**Sidecar detection:** at page load `probeTts()` fetches `GET /tts_health`; `ttsReady` is set when
the response reports `available` (the engine-agnostic flag — never a per-engine key; it used to be
OR-ed with `piper`, which TTS-2 deleted). `scheduleProbe()` re-probes (every 15s, up to ~10
tries) in case the sidecar comes up after the page — and the page can call `HoloVoice.probeTts()`
again right after a voice-setup install.

### 2.4 The voice picker (P3)

`#talk-voice` (`<select>`, hidden until populated) lets the user pick a **browser** TTS voice.
`startTalk` fills it from `HoloVoice.getVoices()` (the OS `speechSynthesis` voices), persists the
choice locally, and applies it with `HoloVoice.setVoice(uri)`. The picked voice is applied per
utterance in `speakNext()`; with no selection the system default is used. (This picker affects the
browser fallback path; the sidecar's neural voice is chosen by the sidecar's env — see §3.3.)

### 2.5 Head state

`HoloVoice.onStart`/`onEnd` drive the talking head: `startTalk` sets `ttsSpeaking` true on start and
false on end, and **disarms** after speaking (so the next reply requires a fresh user message).

---

## 3. The STT/TTS sidecar (`voice/`)

### 3.1 What it is and why it's separate

`voice/stt_sidecar.py` is a small **FastAPI** app that runs **outside** the read-only observer. It
serves two purposes:

- **voice-IN bridge** — the browser cannot call the Parakeet/VTT transcription service (`:8177`)
  directly: that service only accepts JSON `{"url": "<local-path>"}` (it reads the file itself), has
  **no upload route** and **no CORS**. The sidecar bridges: it receives the mic blob upload, saves it
  to a **temp file**, calls `:8177` with that path, returns `{ok, text}`, and **always deletes the
  temp file**.
- **voice-OUT synthesis** — `POST /speak` synthesizes WAV with a local neural engine (Kokoro),
  a natural-sounding offline upgrade over the browser's `speechSynthesis`.

It lives at `voice/` — a *sibling* of `observatory/`, **not imported by the scanned tree** — precisely so it
is **not** bound by the observer's read-only AST self-check; it legitimately writes a temp file and
loads heavy ML deps. The pure bridge logic is factored into `vtt_client.py` (stdlib only, no
FastAPI) so it stays unit-testable in venvs without the sidecar's `python-multipart`/ML deps.

It **binds `127.0.0.1` only**, and CORS is locked to the observatory page origin (never a wildcard).

### 3.2 Process / port / venv

- **Port:** `127.0.0.1:8178`. This is the canonical port — used by `voice.js` (`TTS_BASE`),
  `voice_status.py` (`_STT_URL`), `install/voice_deps.json`, `voice/run_sidecar.sh`, and
  `holo-stt-sidecar.service`.
- **Separate venv:** `voice/run_sidecar.sh` creates/uses `voice/.venv/bin/python` and installs the
  minimal FastAPI upload deps when needed, so it never depends on system `uvicorn`. The full setup
  preset installs `voice/requirements.txt` into the same venv for optional neural TTS. Sidecar deps
  are **never** added to the observatory core. Run from anywhere: `bash voice/run_sidecar.sh`, or directly
  `uvicorn stt_sidecar:app --host 127.0.0.1 --port 8178`.
- **systemd (optional):** `voice/holo-stt-sidecar.service` is a `--user` unit (symmetric with the
  VTT service) so voice-in auto-starts and survives reboot. (Its `WorkingDirectory`/`ExecStart`
  paths point at the `agent_early_build` copy of the tree — adjust to the live
  `agent_observatory/agent_observatory/voice` path before installing.)
- **Dependencies** (`voice/requirements.txt`): `fastapi`, `uvicorn`, `python-multipart` (for the
  multipart mic upload), `kokoro-onnx==0.4.9` + `onnxruntime` (the neural TTS — ONNX Runtime,
  **no torch**). Kokoro's model + voices files are provisioned by `suitectl install --tier voice`;
  nothing is fetched at runtime. `piper-tts` was the fallback engine until TTS-2 (2026-07-16)
  removed it (see §3.5).

### 3.3 Sidecar routes

| Route | Purpose |
|---|---|
| `GET /health` | liveness: `{ok, service, vtt}` (also the readiness probe target for `voice_status.py`) |
| `POST /transcribe` | multipart `audio` upload → temp file → VTT `:8177` → `{ok, text}` |
| `GET /tts_health` | `{ok, engine, available, voice, kokoro, chatterbox}` — drives the browser's `ttsReady` |
| `POST /speak` | `{text}` → `audio/wav` via the active engine |

**`/transcribe`** (`stt_sidecar.transcribe`): rejects non-`audio/*` (415), caps the body at
**25 MB** (413, enforced both by a Content-Length middleware *and* an in-handler read cap), rejects
empty (400). Writes a `holo-rec-*.webm` temp file, calls `vtt_client.transcribe_path` off the event
loop (`asyncio.to_thread`), and **always** removes the temp file in `finally`. Returns 502 on a
bridge error.

**`/speak`** (`stt_sidecar.speak`): validates `text` is a string (400), caps at
`_MAX_TTS_CHARS = 6000`, then synthesizes off the event loop. Engine selection is a **chain**:
the configured `$TTS_ENGINE` (default `kokoro`) first, then any others. **Since TTS-2 the implicit
chain is `kokoro` alone** — an explicit `engine` pick (the only door to chatterbox) is tried in
front of it, and the loop shape remains for that. It tries each *available* engine and falls through
if one fails **at synth time** — returning `503` when **no** engine is available (browser then uses
`speechSynthesis`), `204` for empty/no-audio text, and `502` if **every** engine fails.

With piper gone there is no silent demotion to a second CPU engine: a kokoro failure is an honest
`502`/`503`, which is precisely the cue the browser already demotes to `speechSynthesis` on.

### 3.4 The VTT bridge — `voice/vtt_client.py`

Pure-stdlib bridge to the local Parakeet/VTT transcription service at
`http://127.0.0.1:8177/transcribe`. `transcribe_path(path)`:

- POSTs `{"url": <path>, "language": <VTT_LANGUAGE>, "no_summary": true, "force": true}`. The VTT
  service returns HTTP 200 even on failure, so it checks the `ok` flag and raises on `ok:false`.
- **Language is forced** (default `en`, override `$VTT_LANGUAGE`) because auto-detect was guessing
  Finnish for English speech on a Finnish-locale box.
- **`_clean_transcript`** extracts just the spoken body from the VTT `transcript.txt` format (which
  bundles a header + `TRANSCRIPT` body + `TIMESTAMPED SEGMENTS`), so the agent receives clean speech
  rather than metadata + duplicates. Returns `""` for the "(no speech detected)" sentinel.
- **`_cleanup_folder`** best-effort deletes the durable corpus folder the VTT service writes for our
  temp clip, **hard-guarded** to directories resolving under `$VTT_OUTPUT_ROOT` whose leaf name
  starts with `holo-rec-` (no traversal), so a voice chat does not litter the VTT library.
- `VTT_TIMEOUT_S = 300` covers the first call loading the ASR model.

### 3.5 The TTS engine wrappers

`tts_kokoro.py` and `tts_chatterbox.py` share the same contract: `available() -> bool` and
`synthesize_wav(text) -> bytes` (in-memory WAV; **nothing written to disk**). Heavy deps are
imported **lazily inside the functions**, so the modules byte-compile and unit-test where the deps
aren't installed.

- **`tts_kokoro.py`** — **the guaranteed voice** (TTS-2). Rides **`kokoro-onnx`** (ONNX Runtime), not the `kokoro` torch
  package: same Kokoro-82M model and voices, without torch/CUDA/nvidia/triton/spaCy (that stack was
  ~4.9 GB of a 5.3 GB venv) and cross-platform by construction, since espeak-ng ships prebuilt in
  the `espeakng-loader` wheel — no system package, no G2P model to fetch. Lazy-builds the ONNX
  session once (thread-safe), emits 24 kHz mono PCM16. The session's intra-op pool is
  `KOKORO_THREADS` (default 16 on a host with more than 16 CPUs, else the runtime default): ORT's
  own default of one thread per logical CPU made a 45-character reply 1.88 s on the 48-thread host
  under its usual load, 16 threads 0.70 s, with the same audio (max sample difference 1.2e-6). Two files do all the work, both provisioned
  at install time under `voice/models/kokoro_onnx/`:
  `kokoro-v1.0.onnx` (the model, **pure fp32**, ~310 MiB) and `voices-v1.0.bin` (**every** voice's
  style vector, ~27 MB — so adding a voice is config, not a download). Shipped voices: `af_heart`
  (default) and `am_michael` (male). **FP32 ONLY — this is artifact identity, not a speed
  preference.** The release's `kokoro-v1.0.fp16.onnx` contains **zero float16 tensors**: counted in
  this tree it is 709 FLOAT / 128 UINT8 / 100 INT8 — a mixed uint8/int8 quantized graph wearing an
  fp16 name. An earlier pass of this card benchmarked it as "fp16" and shipped it; it was comparing
  two quantized files and calling one of them fp16. A *genuine* fp16 graph is not the alternative
  either — on a host without AVX512-FP16 it yields all-NaN output at zero speedup. So the installer
  runs a **Tier-0 dtype census** (`_kokoro_identity_defect`) on every install and REFUSES a
  quantized/mixed artifact, failing the install rather than degrading: **a checksum proves which
  bytes you got, never what they are** — the sha256 pin matched that mislabelled file perfectly.
  Env-overridable: `KOKORO_VOICE`, `KOKORO_LANG` (`a` =
  American English, mapped to espeak's `en-us`; `b` → `en-gb`), `KOKORO_SPEED`, `KOKORO_MODEL`,
  `KOKORO_VOICES_FILE`. `available()` uses `find_spec` **and** checks both files are on disk (the
  package alone reporting available is what made `/speak` pick Kokoro and then 502 instead of
  falling back). **Fail-closed:** a missing asset **raises**, naming `suitectl install --tier voice`
  (→ an honest 502, then the browser voice) — the runtime never downloads. There are no HF/offline env flags to set because
  there is no hub in the path at all. An unknown per-head voice degrades to the default.
  - **Install the suite at a path shorter than ~120 chars.** espeak-ng copies its data path into a
    fixed **160-byte** buffer, so if `<venv>/lib/python3.12/site-packages/espeakng_loader/espeak-ng-data`
    reaches 160 chars it is silently truncated, espeak finds no data, and it falls back to the path
    compiled in on the *wheel's CI builder* — reporting
    `Error processing file '/home/runner/work/espeakng-loader/.../phontab'`, which names neither the
    real cause nor this machine. Measured exactly: **≤159 phonemizes, ≥160 fails.** The live tree
    (`agent_observatory/agent_observatory/voice/.venv`, 121 chars) has ~38 chars of headroom, but
    the installer stages at `<venv>.incoming` (+9), so a deep checkout trips the STAGED smoke first.
    `suite_control/install.py`'s smoke preflights this and reports the real cause. **Since TTS-2 this
    FAILS the voice tier** rather than degrading: kokoro is the guaranteed voice, so there is nothing
    beneath it to degrade to, and a "successful" install that cannot speak is the outcome the
    guaranteed-voice rule exists to prevent.
  - Non-empty text that phonemizes to zero audio (emoji/symbols) is treated as empty (→ caller
    `204`) rather than 502, so one odd reply never demotes the engine for the session.

**Piper was removed by TTS-2 (2026-07-16).** It had been the guaranteed voice — a lightweight
CPU-only ONNX engine with its own `voice/piper_voices/*.onnx` models. Once TTS-1 moved kokoro onto
`kokoro-onnx`, piper was a redundant *second* CPU engine in the same weight class but with a worse
voice; upstream had also relicensed **MIT → GPL-3.0**, which mattered while this repo was MIT, and
is openly short on maintainers. The guaranteed-voice **design** did not change — only the engine
carrying it. See §3.5's kokoro entry for the anchor that replaced it.

> **The licence half of that reasoning is now void, twice over** (2026-08-02). This repo is itself
> GPL-3.0-only, so it carries GPL fine; and `kokoro-onnx` hard-requires `phonemizer-fork`, which is
> GPL-3.0-or-later, so the voice tier pulls GPLv3+ either way. **The decision still stands** on the
> reasons that were always the substantive ones: a redundant second CPU engine in the same weight
> class, a worse voice, and a thin upstream. Do not re-add piper on licence grounds alone.

### 3.6 voice-IN: the browser side (`static/voice.js` + `startTalk`)

- **`HoloVoice.createMic(opts)`** — mic controller. `getUserMedia` with `echoCancellation` +
  `noiseSuppression` on; records `audio/webm;codecs=opus` via `MediaRecorder`. On stop it drops
  near-silence (`blob.size < 1400` bytes, never POSTed), else POSTs the blob as multipart `audio`
  to `sttUrl + "/transcribe"` and emits `onTranscript({text, error})`. State callbacks:
  `onState("recording"|"thinking"|"idle")`, `onError(code)`. It makes **no policy decision** — the
  page runs the stop-gate / auto-send.
- **`HoloVoice.matchStop(text)`** — pure spoken stop-word matcher. Two tiers: **soft** ("stop",
  "wait", "hold on", "pause", …) → Esc (interrupt); **hard** ("abort", "cancel", "kill it",
  "emergency stop", …) → Ctrl-C (abort). Leading-token / exact-utterance match, longest phrase
  first (so "stop stop" beats "stop"). Returns `{tier, phrase}` or `null`.
- **Page wiring (`startTalk`):** two mic controls — `🎤 Hold to talk` (push-to-talk, `#talk-mic`)
  and `🎙️ Voice channel` (hands-free tap-on/tap-off toggle, `#talk-mic-toggle`). Both are disabled
  until `/api/voice/status` reports ready. `handleTranscript`:
  - **Pins** the utterance to the pane selected when recording began (`listenPaneId`) — an STT-latency
    session switch must not send to the wrong pane.
  - Always shows what STT heard; suppresses empty/too-short/garbled.
  - Runs `matchStop` **before** auto-send. A stop fires the **server-gated** `POST /api/pane/{id}/stop`
    (the server recomputes PROCESSING and sends Esc/Ctrl-C atomically — no client TOCTOU for the
    destructive Ctrl-C), with a cooldown. A stop-word that interrupted is never also typed; a
    stop-word to a *confirmed-idle* agent ("stop the server") is dictated normally.
  - Otherwise `autoSend(text)` routes through the existing gated send.
  - **Barge-in:** opening the mic cancels any in-flight TTS so you can talk over the bot (and the bot
    going quiet prevents the mic self-triggering on its own voice).

---

## 4. `voice_status.py` — the 🔧 voice-setup badge

`observatory/voice_status.py` powers **`GET /api/voice/status`** (handler `api_voice_status` in
`api/voice.py`). It tells the HoloChat page which voice-in tools are present, so it can show a
hidden installer badge when something is missing and enable the mic only when ready.

**It is imported by `api/voice.py` (inside the scanned tree), so it MUST pass the read-only
self-check.** Consequences, all
documented in the module: **no** subprocess, **no** `shutil` (including `shutil.which`), **no**
write-mode `open`, **no** `os` mutation. Detection is stdlib reads only:

- **Binary on `$PATH`** — `_which()` walks `os.environ['PATH']` with `os.path.isfile` +
  `os.access(X_OK)` (a read-only stand-in for the blanket-banned `shutil.which`). Used for `ffmpeg`.
- **Service reachable** — `_http_ok()` does a `urllib.request.urlopen` with a **sub-second** timeout
  (`_PROBE_TIMEOUT_S = 0.4`), run off the event loop via `asyncio.to_thread` so a stalled socket
  can never hang the request. Probes the **VTT** service `http://127.0.0.1:8177/health` and the
  **STT sidecar** `http://127.0.0.1:8178/health`. Any HTTP response (even 4xx/5xx) counts as
  "listening".
- **OS + package manager** — `platform.system()` (covers macOS→brew / Windows→winget) then
  `/etc/os-release` `ID`/`ID_LIKE` mapped to apt/dnf/pacman/zypper/apk.

**Required vs optional:** `_REQUIRED = ("vtt", "stt")`. Both must be reachable for `ready=True`.
**`ffmpeg` is optional** — the VTT service bundles its own decoder (PyAV — `vtt/audio_decode.py`) — so it's
reported but never blocks readiness.

Response shape (never raises; degrades to all-missing):

```json
{ "ready": false, "missing": ["vtt", "stt"], "os": "ubuntu", "pkg_mgr": "apt",
  "tools": [ { "key": "ffmpeg"|"vtt"|"stt", "label": "...", "present": false,
              "optional": true|false, "needs_sudo": false,
              "install": { "preset": "...", "cmd": "...", "copy_only": true } } ] }
```

### 4.1 Paste-presets (gated installer)

The per-tool install metadata is read **read-only** from `install/voice_deps.json` (the source of
truth). Each missing tool's `install` entry carries a **`preset`** (a KEY) and a display `cmd`. The
browser only ever echoes back the **preset KEY** — never a command string.

In `app.js` (`buildVoicePanel` / `runInstall`), the badge `🔧 voice setup (N)` reveals a panel of
"Install →" buttons. Clicking one `POST`s the preset key to **`/api/shell/open_paste`**
(`actions.open_paste`), which:

1. resolves the key against the server-side `_PASTE_PRESETS` table (unknown key → refused),
2. re-checks the resolved command against `_PASTE_BLOCKED` (e.g. `rm -rf`, `kill-server`) at runtime,
3. spawns a **new shell pane** and **pastes** the command with **`enter=False`** — the human reviews
   it and presses Enter themselves (and types any sudo password).

The presets (`observatory/actions.py`):

| Preset key | Installs | Notes |
|---|---|---|
| `install_ffmpeg_apt` / `_dnf` / `_pacman` / `_brew` | FFmpeg | optional; `needs_sudo` |
| `start_vtt_service` | Parakeet/VTT service on `:8177` | `systemctl --user enable --now vtt-transcript.service`, else launch `vtt.server` directly |
| `make_sidecar_venv` | STT sidecar venv + run | `python3 -m venv voice/.venv && pip install -r requirements.txt && bash run_sidecar.sh` |

`copy_only` tools (e.g. Windows/winget, or any entry without a preset) show a **Copy command**
button instead of spawning a pane. After an install the page re-checks status (`refreshVoiceStatus`)
and, once ready, hides the badge and enables the mic buttons.

---

## 5. Pointers

- **`Voice_playback_research/`** — the TTS-engine evaluation archive: 28 web-verified deep-dives
  (one file per engine, `NN-<slug>.md`) plus `SUMMARY.md` (a fit-ranked comparison table) and
  `00_INDEX.md` (the shallow landscape). It surveys free/local TTS engines as candidate voice-OUT
  backends, ranked by fit for an offline sidecar. Top local picks were **Kokoro-82M** (★★★★★,
  Apache-2.0 — the shipped default) and **MeloTTS** (★★★★★, MIT). **Piper** (★★★★★) ranked here too
  and shipped as the fallback until TTS-2 removed it — its GPL-3.0 relicensing is part of why; the
  browser **Web Speech API** is the baseline fallback. Read those for the
  license/hardware/latency rationale behind the engine choices in §3.5 — this doc does not duplicate it.
- **Ports at a glance:** observatory web `:8131` (page origin / CORS) · STT+TTS sidecar `:8178`
  (canonical; note `run_sidecar.sh`'s 8038 default in §3.2) · Parakeet/VTT service `:8177`.
