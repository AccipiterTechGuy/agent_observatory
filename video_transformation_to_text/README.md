# video_transformation_to_text

Turn **any video into a text transcript**. Give it a URL (TikTok, YouTube,
Instagram, X, … anything [yt-dlp](https://github.com/yt-dlp/yt-dlp) supports)
or a local video/audio file. It pulls the audio, runs speech-to-text, and
writes a transcript into a **per-platform, per-video folder**.

By default it uses the **Parakeet** engine (NVIDIA NeMo Parakeet TDT 0.6b **v3**
via [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)) — a fast, CPU/ONNX
transducer covering **25 European languages** that structurally can't fall into
the repetition loops of attention-decoder ASR. v3 detects the language
internally and can neither force nor report it, so `--language` is
**requested/asserted metadata, never a model detection** (see
[Languages](#engines)). The optional **Nemotron** engine (NeMo, Linux + CUDA)
serves comparisons. There is **no fallback engine**: a request this install
can't serve gets an honest error, never a silent engine swap (the Whisper
fallback was removed 2026-07-16). See [Engines](#engines) below.

> No system `ffmpeg` needed — yt-dlp grabs a single (progressive) stream and
> the vtt-owned decoder (`vtt/audio_decode.py`) reads it through the bundled
> PyAV (ffmpeg) libraries.

## Output layout

```
output/
├── INDEX.md                         browsable library of every transcribed video
├── tiktok/    <title>__<id>/   transcript.txt  subtitles.srt  subtitles.vtt
│                               meta.json  summary.txt   (+ audio.* / video.*)
├── youtube/   <title>__<id>/   …same set…
├── instagram/ <title>__<id>/   …
├── x_twitter/ <title>__<id>/   …
└── local/     <filename>/      …
```

Each source platform gets its own folder, and **each video gets its own
subfolder** holding:

- `transcript.txt` — metadata header + plain text + timestamped segments
- `subtitles.srt` / `subtitles.vtt` — subtitle files (omitted when no speech)
- `meta.json` — source/platform/title/id + yt-dlp fields (duration, uploader, channel,
  description, tags, hashtags, chapters, view/like/comment counts, …)
- `info.md` — human-readable "what is this video about": title, uploader, date, stats,
  hashtags, description, chapters, and (with `--comments N`) the top comments (skip with `--no-info-md`)
- `summary.txt` — one-paragraph + bullet summary (when a local LLM is reachable)
- `segments.json` — machine-readable segment + per-word timings + confidence (with `--word-timestamps`)
- `subtitles.words.vtt` — word-synced/karaoke subtitles (with `--karaoke`)
- `onscreen_text.txt` — timestamped on-screen text (captions/overlays/memes) from frame OCR (with `--ocr`)
- `speakers.json` + `transcript.speakers.txt` — who-spoke-when speaker labels (with `--diarize`)
- optionally the kept `audio.*` / `video.*`

The platform is detected from yt-dlp's extractor. A top-level `output/INDEX.md`
is regenerated each run from every `meta.json`.

## Quick start

```bash
# transcribe a TikTok / YouTube / etc. by URL
./run.sh "https://www.tiktok.com/@user/video/1234567890"

# also keep the FULL video file next to the transcript
./run.sh "<youtube-url>" --video

# keep just the audio
./run.sh "<url>" --keep-audio

# transcribe a local file, asserting the language code in the metadata
# (requested/asserted — v3 auto-detects internally and cannot be forced)
./run.sh /path/to/clip.mp4 --language en

# transcribe many at once (one URL/path per line, # comments allowed)
./run.sh --batch urls.txt
```

## Options

| flag | default | meaning |
|---|---|---|
| `--video` | off | also download AND keep the **full video** (single progressive stream — no ffmpeg merge; YouTube caps ~720p without ffmpeg) |
| `--keep-audio` | off | keep the downloaded audio file in the video's folder |
| `--engine` | `parakeet` | ASR engine: `parakeet` (default; 25 European languages, CPU/ONNX) or `nemotron` (NeMo/CUDA; takes its own target language). Anything else is an unknown-engine error. See [Engines](#engines). |
| `--parakeet-model-dir` | `models/parakeet/…` | directory holding the Parakeet ONNX model (override the auto-download location) |
| `--nemotron-model-dir` | `/home/user/models/nemotron-asr/nemotron-3.5-asr-streaming-0.6b` | directory holding the local Nemotron `.nemo` checkpoint (override with `$VTT_NEMOTRON_DIR`) |
| `--language` | auto | language code to RECORD in the transcript metadata, e.g. `de`. Parakeet v3 detects the language internally and can neither force nor verify a code, so this is **requested/asserted — NOT model-detected or enforced**; a code outside v3's 25-language set is refused before decode with an honest `unsupported language` error. |
| `--batch` | — | file with one URL/path per line (`#` comments allowed) |
| `--no-timestamps` | off | write plain text only |
| `--no-summary` | off | skip the local-LLM summary |
| `--force` | off | re-transcribe even if a transcript already exists (default skips) |
| `--word-timestamps` | off | also emit `segments.json` with per-word start/end + confidence |
| `--karaoke` | off | also write `subtitles.words.vtt` (word-synced); implies `--word-timestamps` |
| `--captions-first` | off | reuse the platform's existing captions when available (skips download+STT); falls back to STT |
| `--captions-langs` | `en` | preferred caption languages for `--captions-first`, comma-separated |
| `--no-info-md` | off | skip the `info.md` sidecar |
| `--comments` | `0` | fetch up to **N** top comments into `info.md`/`meta.json` (opt-in; `0`=off — comment extraction is slow; YouTube-centric, a no-op on sources without comments) |
| `--comment-sort` | `top` | comment ordering when `--comments > 0` (`top` / `new`) |
| `--ocr` | off | also extract on-screen text (captions/overlays/memes) by sampling frames + OCR → `onscreen_text.txt` (forces a video download; needs the [OCR extra](#on-screen-text-ocr)) |
| `--ocr-every` | `2.0` | OCR: seconds between sampled frames |
| `--ocr-max-frames` | `60` | OCR: cap on total sampled frames (so a long video can't explode) |
| `--ocr-min-conf` | `0.5` | OCR: drop recognized lines below this confidence |
| `--diarize` | off | also label **who spoke when** → `speakers.json` + `transcript.speakers.txt` (STT path only; needs the [diarization extra](#speaker-diarization-optional) + two ONNX models) |
| `--diarize-model-dir` | `models/diarization/` | directory holding the two diarization ONNX models (segmentation + embedding) |
| `--num-speakers` | `0` | fixed number of speakers for diarization (`0` = auto-detect) |

> **Re-enriching existing videos:** skip-if-exists keys on `transcript.txt`, so adding a
> flag (e.g. `--word-timestamps`) to an already-transcribed video needs `--force` to
> regenerate its folder.

The transcript file holds: a metadata header (source, language, duration,
model), the full plain-text transcript, and a timestamped-segments section.

> **Comments are opt-in (`--comments N`) and slower.** Comment extraction is the only
> slow part of yt-dlp, so it's off by default; when on, up to N top comments
> (`--comment-sort top`/`new`) land in `meta.json` + a `## Top comments` section in
> `info.md`. It's YouTube-centric and a clean no-op (no comments added) on sources that
> don't expose comments — it never blocks a transcript.

### Engines

Two speech-to-text engines back the transcriber; the router picks one per video
(the **Whisper fallback engine was removed 2026-07-16** — see the note below):

- **Parakeet (default)** — NVIDIA NeMo Parakeet TDT 0.6b **v3** (int8) run through
  [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) (CPU/ONNX — **no PyTorch, no
  HuggingFace token**, the same package as `--diarize`). Being a greedy transducer,
  it **structurally cannot** produce the repetition loops attention-decoder ASR
  falls into on quiet/long audio (beam search is deliberately not used — it
  hallucinates on NeMo TDT, k2-fsa #3267). **25 European languages** (CC-BY-4.0
  model): bg hr cs da nl en et fi fr de el hu it lv lt mt pl pt ro sk sl es sv
  ru uk.

  **Language semantics (v3, honest by design):** the model auto-detects the
  language internally and can neither force nor report it (`result.lang` is
  empty; NVIDIA: only Canary can). So the default is **auto** (metadata says
  `auto` — never a guessed code, never a fabricated confidence), and a
  `--language` code from the 25-set is **requested/asserted — NOT
  model-detected or enforced** (aliases like `english`, `en-US`, `pt_BR`
  normalize). A code outside the set (ja/zh/ar/…) is refused **before decode**
  with an error listing the 25 codes — out-of-set audio would otherwise be
  mis-transcribed silently. Known limitation: out-of-set **audio** under auto
  mode cannot be detected without a separate LID stage (planned follow-up).

  **Measured v2→v3 cost on this install (VTT-3 gate, 2026-07-17 — stated, not
  hidden):** on a frozen real-speech English set (LibriSpeech dev-clean-2, 114
  clips / 2 276 ref words, identical manifest + normalization for both engines)
  the int8 v3 build costs **+0.75 pp WER vs v2** (1.36 % → 2.11 %; a synthetic
  Piper-TTS stressor set shows a larger +1.57 pp with occasional word
  drops/merges — reproduced at the raw sherpa-onnx layer, i.e. model-level, not
  pipeline). RTF is at parity or better (v3 0.064 vs v2 0.089 on the same
  real-speech run) and peak RSS grows ~+15 MiB. Additionally, on real native
  **Spanish** recordings v3's internal LID can intermittently drop English
  function words into auto-mode transcripts ("in", "and", "was") while the
  content stays intact and usable; German/French showed no such intrusions.
  The retained v2 dir + `$VTT_PARAKEET_DIR` is the documented instant rollback
  if English accuracy matters more than multilingual on your install.
- **Nemotron** — NVIDIA Nemotron 3.5 ASR streaming 0.6b through NeMo `ASRModel`
  on CUDA (Linux), selected with `--engine nemotron`; it takes the target
  language itself (`target_lang` prompt). The checkpoint is not
  copied into this repo; by default it is read from
  `/home/user/models/nemotron-asr/nemotron-3.5-asr-streaming-0.6b`. See
  [`docs/NEMOTRON_RUNTIME.md`](docs/NEMOTRON_RUNTIME.md) for the NeMo/CUDA runtime
  install commands used during validation.

> **No fallback engine, honest errors** (decision 2026-07-16, VTT-2): the Whisper
> engine — previously the silent catch-all for `--translate`, non-English audio and
> any engine failure — was removed entirely (engine, flags, deps, ~5 GB of model
> caches). Where it used to absorb a request invisibly, the service now says what it
> cannot do: `--translate` is gone, a non-English request without Nemotron fails as
> `unsupported language: X — English (parakeet) only on this install`, an engine that
> can't run reports its real reason (HTTP 503 on the lab server), and `--engine
> whisper` is an unknown-engine error. Multilingual support returned 2026-07-17
> with Parakeet v3 (VTT-3): 25 European languages on the default engine, and the
> old non-English→Nemotron reroute was removed with it — `--engine nemotron`
> remains the explicit way to run Nemotron.

The Parakeet model is **never downloaded at runtime**. The suite installer
provisions it transactionally (pinned archive sha256 verified before extraction,
all four inner file sha256s verified, and a load smoke that decodes the bundled
`en.wav` — from the suite root):

```bash
./suitectl.py install --tier voice-in
```

Manual fallback (same pinned artifact — see `requirements-parakeet.txt` for the
checksum line):

```bash
pip install -r requirements-parakeet.txt   # = the same sherpa-onnx as --diarize
mkdir -p models/parakeet && cd models/parakeet
curl -L -o pk.tar.bz2 https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8.tar.bz2
tar xf pk.tar.bz2 && rm pk.tar.bz2
```

It lands in `models/parakeet/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8/`
(override with `--parakeet-model-dir` or `$VTT_PARAKEET_DIR` — pointing that at
the retained v2 dir is the documented instant rollback). If the model or package
is missing, the run fails with a one-line hint naming exactly what to install — there
is no fallback engine to hide it. Force a specific engine any time with
`--engine parakeet` / `--engine nemotron`.

### Summaries

If a local OpenAI-compatible LLM is reachable (llama.cpp on `:8080`, else Ollama
on `:11434`), each video also gets a `summary.txt`. Override with `VTT_LLM_URL`
(a `/v1` base) and/or `VTT_LLM_MODEL`. Use `--no-summary` to skip it.

### Lab HTTP server

A tiny localhost-only web wrapper for manual **paste-URL → transcript** in the
browser (stdlib only, no extra deps):

```bash
python -m vtt.server          # or the `vtt-server` console script
# -> open http://127.0.0.1:8177, paste a URL, pick an engine/model, hit Transcribe
```

Paste a video URL, choose an engine/model and a couple of
options (captions-first, no-vad, translate), and it runs the same pipeline as
the CLI and shows the transcript + summary inline.

Summaries here use **the lab LLM only** — an OpenAI-compatible server at
`http://127.0.0.1:8090/v1` (override with `VTT_LAB_LLM_URL`, or `--lab-url`).
When the lab is up, each run gets a summary; when it's down, the summary is
simply skipped. The cook's `:8080` is **never** used by this server. Change the
bind with `--host` / `--port` (default `127.0.0.1:8177`); `GET /health` reports
whether the lab LLM is reachable.

### On-screen text (OCR)

`--ocr` captures the text *on the screen* — captions, overlays, meme text — which on
TikTok/Shorts is often where the message lives, not in the speech. It samples one frame
every `--ocr-every` seconds (capped at `--ocr-max-frames`) through the bundled PyAV (no
system ffmpeg), OCRs each via [RapidOCR](https://github.com/RapidAI/RapidOCR) (CPU/ONNX,
pip-only — no torch, no system tesseract), drops lines below `--ocr-min-conf`, de-dups the
overlays that persist across frames, and writes a timestamped `onscreen_text.txt`.

It's an **optional extra** — install it once:

```bash
pip install -r requirements-ocr.txt
```

If the OCR engine isn't installed, `--ocr` logs a one-line hint and skips cleanly (the
transcript is unaffected). `--ocr` forces a video download for frame sampling, but only
**keeps** the video on disk when `--video` is also set. (The `--captions-first` fast path
deliberately skips the download, so OCR is not run on that path.)

### Speaker diarization (optional)

`--diarize` labels **who spoke when** — handy for interviews and podcasts. It decodes the
audio (via the bundled PyAV) and runs [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)
`OfflineSpeakerDiarization` (CPU/ONNX — **no PyTorch, no HuggingFace token**): a pyannote
segmentation 3.0 model + a speaker-embedding model + fast clustering. Each transcript
segment is assigned the speaker whose turns overlap it most, and two **additive sidecars**
are written (`transcript.txt`/`.srt`/`.vtt` are never changed):

- `speakers.json` — `{num_speakers, turns:[{start,end,speaker}], segments:[…]}`
- `transcript.speakers.txt` — `[HH:MM:SS.mmm -> HH:MM:SS.mmm] SPEAKER_xx: text` lines

`meta.json` gains `diarized: true` + `num_speakers`. It's an **optional extra** — install
the package once, then drop two ONNX models into `models/diarization/`:

```bash
pip install -r requirements-diarize.txt
```

The two models are **not auto-downloaded** — `requirements-diarize.txt` lists the download
URLs (sherpa-onnx model repo) and the extract-into-`models/diarization/` steps. `--diarize`
auto-discovers them by globbing that dir for the two `.onnx` files (the one whose name
contains "segmentation" is the segmentation model; the other is the embedding). Pass
`--num-speakers N` to fix the count, or leave it `0` to auto-detect, and
`--diarize-model-dir` to point elsewhere.

If the package or either model is missing — or anything fails at runtime — `--diarize` logs
a one-line hint and skips cleanly; the transcript and the batch are unaffected. Diarization
needs real audio, so it runs on the **STT path only** — it's skipped (with a note) on the
`--captions-first` fast path, which downloads no media.

## Install

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e .                 # core (sherpa-onnx + PyAV + yt-dlp)
pip install -e ".[ocr]"          # + on-screen text (--ocr)
pip install -e ".[diarize]"      # + speaker diarization (--diarize)
```

Once installed, run it as the `transcribe` console script or via `python -m vtt`
(both equivalent to `./run.sh`):

```bash
transcribe "<video url or file>" [options]
python -m vtt "<video url or file>" [options]
./run.sh "<video url or file>" [options]
```

Prefer the raw requirements files (`pip install -r requirements.txt`,
`-r requirements-ocr.txt`, `-r requirements-diarize.txt`)? They still work and
install the same pins.

## Notes / limits

- Parakeet (default engine) needs its model downloaded once (see [Engines](#engines));
  nothing is downloaded from Hugging Face at runtime — a missing model is an honest
  error naming the one-time download, never a silent fallback.
- `--video` keeps the best **single** stream (no ffmpeg merge). TikTok serves a
  full-quality mp4; YouTube high-res (>720p) would need ffmpeg to merge.
- TikTok/Instagram occasionally change their sites; if a download fails, update
  yt-dlp: `.venv/bin/pip install -U yt-dlp`.
- CPU `base` transcribes roughly real-time-ish; use `--device cuda` when the GPU
  is free, or `--model tiny` for speed.
