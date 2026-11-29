# Third-party notices

This project is licensed under GPL-3.0-only (see [LICENSE](LICENSE)). **That covers
the code written for this project and nothing else.** Everything listed below belongs
to other people, is used under its own licence, and is not claimed by this project in
any way.

The list is split by how a component reaches you, because that largely determines what is
owed — but "fetched rather than committed" is a statement about **this repository**, not a
blanket exemption. Whoever copies the fetched files onward (a container image, a copied venv,
an offline wheelhouse, a machine image, a zip of an installed tree) is redistributing them and
takes on each one's notice and, for the copyleft items, source obligations.

| Section | How it reaches you | Notice obligation |
|---|---|---|
| [1. Bundled](#1-bundled-in-this-repository) | shipped inside this repository | **Yes** — notices must travel with the files |
| [2. Installed](#2-installed-at-runtime-not-distributed-here) | the installer's `pip` fetches it from PyPI onto your machine | None for this source tree as published; **yes** for anyone who redistributes an installed tree (see the notes) |
| [3. Models](#3-models-downloaded-at-install-not-distributed-here) | the installer downloads it from upstream onto your machine | Same as 2; the CC BY items also need attribution when shared — given in this file |
| [4. External programs](#4-external-programs-this-software-launches) | you install them yourself | None on this project |

Sections 2–4 are listed for credit and so that anyone building a redistributable bundle knows
what it would contain. The voice tiers have committed upstream
licence texts in [`licenses/voice/`](licenses/voice/SOURCES.md), and an installed, offline
licence record per tier (`.suite_install_logs/licenses/<tier>.json`, shown at `/credits/voice`).

---

## 1. Bundled in this repository

These files are committed here, so this project distributes them and their licence
notices must be preserved. All are MIT.

| File(s) | Component | Version | Licence | Upstream |
|---|---|---|---|---|
| `agent_observatory/static/vendor/xterm.js`, `xterm.css`<br>`pty_terminal/static/vendor/xterm.js`, `xterm.css` | xterm.js | 5.5.0 | MIT | https://github.com/xtermjs/xterm.js |
| `*/static/vendor/addon-fit.js` | @xterm/addon-fit | 0.10.0 | MIT | https://github.com/xtermjs/xterm.js |
| `agent_observatory/static/vendor/marked.min.js` | marked | 14.0.0 | MIT | https://github.com/markedjs/marked |
| `agent_observatory/head_animator/shell_lab/vendor/three.min.js` | three.js | r128 | MIT | https://github.com/mrdoob/three.js |
| `agent_observatory/head_animator/shell_lab/vendor/GLTFLoader.js` | three.js `examples/js` | r128 | MIT | https://github.com/mrdoob/three.js |

Per-directory detail, including SHA-256 provenance for the three.js files, is in each
`vendor/VENDOR.md`. The full MIT text for three.js is reproduced at
`agent_observatory/head_animator/shell_lab/vendor/LICENSE.three.js`.

---

## 2. Installed at runtime (not distributed here)

Your own `pip` fetches these from PyPI under their own licences. This project does
not redistribute them.

**Core** — fastapi (MIT) · uvicorn (BSD-3-Clause) · starlette (BSD-3-Clause) ·
pydantic, pydantic_core (MIT) · jinja2 (BSD-3-Clause) · pyyaml (MIT) · httpx
(BSD-3-Clause) · websockets (BSD-3-Clause) · pillow (MIT-CMU) · psutil (BSD-3-Clause) ·
**pyte (LGPL-3.0-only)**

**Voice (TTS)** — kokoro-onnx (MIT) · onnxruntime (MIT; its wheel carries its own
`ThirdPartyNotices.txt`) · python-multipart (Apache-2.0) · **phonemizer-fork
(GPL-3.0-or-later)** · **espeakng-loader (MIT shim wrapping a GPL-3.0-or-later espeak-ng 1.52.0
binary + data; the wheel ships no licence file)** · colorlog (MIT) · numpy (BSD-3-Clause and
others) · phonemizer-fork's own dependencies (segments, csvw, rdflib, … — permissive, listed
with versions in the voice review's closure evidence)

**Voice-in (ASR)** — sherpa-onnx (Apache-2.0) · **av (BSD-3-Clause + bundled FFmpeg,
see note)** · yt-dlp (Unlicense)

**GPU TTS** — chatterbox-tts 0.1.7 (MIT) · resemble-perth (MIT, ships the PerTh watermark
network weights) · torch / torchaudio (BSD-3-Clause) · **NVIDIA CUDA runtime wheels
(`nvidia-*-cu12`, NVIDIA proprietary licence — pulled by torch on Linux x86-64)** · transformers,
diffusers, s3tokenizer, safetensors, tokenizers (Apache-2.0) · librosa (ISC) · **soxr
(LGPL-2.1-or-later, links libsoxr)** · **pykakasi (GPL-3.0-or-later)** · gradio (Apache-2.0;
a hard dependency of chatterbox-tts 0.1.7, not used by the server) · certifi, tqdm (MPL-2.0
components) · **soundfile (BSD-3-Clause, bundling libsndfile 1.2.2, LGPL-2.1-or-later)** ·
requests (Apache-2.0).
**Lab** — **litellm (MIT core; the `[proxy]` extra pulls proprietary code, see note)**

**Optional / tooling** — faster-whisper (MIT) · jiwer (Apache-2.0) · Resemblyzer
(Apache-2.0) · rapidocr-onnxruntime (Apache-2.0) · **opencv-python-headless (MIT +
Apache-2.0 + LGPL-2.1 components)** · pytest (MIT) · setuptools (MIT)

### Notes on the copyleft and proprietary items

This repository does not convey these components — its installer has your own machine fetch
them — so the obligations below do not attach to the published source tree. They attach to
anyone who builds a redistributable bundle, container image, copied venv or installer that
*ships* the fetched files, and each must then be honoured for the exact files shipped.

- **pyte — LGPL-3.0-only.** Used as a library by the terminal daemon. LGPL copyleft
  triggers on conveying, not on use.
- **phonemizer-fork — GPL-3.0-or-later.** A hard dependency of `kokoro-onnx`, so every
  voice-tier install pulls GPLv3+ Python source. Compatible with this project's
  GPL-3.0-only licence.
- **espeak-ng — GPL-3.0-or-later.** The `espeakng-loader` 0.2.4 wheel is an MIT shim that
  ships a compiled `libespeak-ng.so` 1.52.0 plus its dictionaries (built, per its upstream build
  workflow, from espeak-ng tag `1.52.0`) — and ships **no licence text or source offer** for
  them. Anyone distributing a bundle containing that binary takes on GPLv3 obligations for it
  (licence text plus corresponding source). The texts are in `licenses/voice/espeak-ng.*`.
- **pykakasi — GPL-3.0-or-later**, and **soxr / libsoxr — LGPL-2.1-or-later** (gpu-tts only):
  hard dependencies of `chatterbox-tts` 0.1.7 and `librosa`. Same bundle-only reasoning as
  above; the texts are in `licenses/voice/`.
- **NVIDIA CUDA wheels — proprietary.** `torch` pulls `nvidia-*-cu12` wheels under NVIDIA's
  licence. Fetching them onto your own machine is between you and NVIDIA; a bundle that ships
  them must satisfy NVIDIA's redistribution terms, which this project has not reviewed.
- **`litellm[proxy]` — pulls proprietary code.** The `[proxy]` extra hard-requires
  `litellm-enterprise`, which declares `LicenseRef-Proprietary` and conditions
  production use on its own terms. It is *not* redistributable. Only the optional
  `lab` tier is affected.
- **av (PyAV) — bundled FFmpeg.** The published wheels embed an FFmpeg build whose
  configuration enables `libx264`/`libx265` without `--enable-gpl`, so the shipped
  binary's stated LGPL terms are internally inconsistent with its contents. This is an
  upstream packaging matter; it affects anyone redistributing those wheels.
- **soundfile / opencv-python-headless** — permissive Python wrappers around native
  libraries carrying LGPL components.

---

## 3. Models downloaded at install (not distributed here)

No model weights, voices, or audio are committed to this repository. The installer
fetches them from upstream at install time; each is governed by its own licence.

| Model | Used by | Licence | Upstream |
|---|---|---|---|
| Kokoro-82M (original weights) | voice / TTS | Apache-2.0 | https://huggingface.co/hexgrad/Kokoro-82M |
| `kokoro-v1.0.onnx` (FP32 ONNX conversion by taylorchu, MIT tooling), `voices-v1.0.bin` | voice / TTS | Apache-2.0 weights (see note) | https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.0 |
| NVIDIA Parakeet TDT 0.6b v3 | voice-in / ASR | **CC-BY-4.0** | https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3 |
| Chatterbox / Chatterbox Turbo weights | gpu-tts | MIT (model-card metadata) | https://huggingface.co/ResembleAI/chatterbox, https://huggingface.co/ResembleAI/chatterbox-turbo |
| Whisper large-v3 (CTranslate2 build) | eval harness | MIT | https://huggingface.co/Systran/faster-whisper-large-v3 |
| espeak-ng data files | voice / TTS | GPL-3.0-or-later | https://github.com/espeak-ng/espeak-ng |
| Silero VAD | voice-in | MIT | https://github.com/snakers4/silero-vad |
| PP-OCR ONNX models | OCR extra | Apache-2.0 | https://github.com/RapidAI/RapidOCR |
| pyannote segmentation 3.0 | diarization extra | MIT (gated download) | https://huggingface.co/pyannote/segmentation-3.0 |
| 3D-Speaker ERes2Net embeddings | diarization extra | Apache-2.0 toolkit; model terms unconfirmed | https://github.com/modelscope/3D-Speaker |

**Notes.**

- **Parakeet is CC-BY-4.0**, which is an attribution licence. This notice is where that
  attribution is given: *NVIDIA Parakeet TDT 0.6b v3, © NVIDIA, licensed CC-BY-4.0.*
- **`voices-v1.0.bin` is a single bundle of all Kokoro voices.** The Kokoro-82M model card
  licenses the weights Apache-2.0 and separately acknowledges CC BY audio in the training set;
  its `VOICES.md` attributes `jf_gongitsune`, `jf_nezumi`, `jf_tebukuro` and `jm_kumo` to the
  koniwa `tnc` readings (audio **CC BY 3.0**, read by TNC テレビ西日本 announcers; texts public
  domain) and `ff_siwis` to the SIWIS French Speech Synthesis Database (Yamagishi, Honnet,
  Garner, Lazaridis; University of Edinburgh CSTR; **CC BY 4.0**). Attribution for those sources
  is given here and in `licenses/voice/`. Whether CC BY reaches a style vector derived from that
  audio is not settled by any upstream statement; attributing it is the conservative reading.
  No upstream source places a licence on speech *generated* with these voices, and none is
  claimed here.
- **pyannote segmentation 3.0 is gated upstream** — downloading it requires accepting
  upstream's conditions and supplying a HuggingFace token. This project does not
  bypass that.
- **The model downloads themselves carry no licence file** (the Kokoro release assets are
  bare files; the Chatterbox snapshots the installer fetches contain weights and tokenizers,
  not the model card). The upstream licence texts and model cards for the voice models are
  therefore committed in `licenses/voice/`, and the installer's per-tier licence record ties
  them to the installed files' sha256 / snapshot revision.
- **Chatterbox output is watermarked** by Resemble AI's PerTh watermarker inside
  `chatterbox-tts`'s own `generate()`; this project calls that path unchanged and does not
  disable it.
- **Custom voice-reference audio** (a head's `voice/ref.wav`) is operator material, never
  committed (gitignored). Cloning a voice, using the generated speech, and redistributing either
  depend on permissions this project cannot see; the voice review records what evidence exists
  for each local reference.

---

## 4. External programs this software launches

### Optional externally supplied Nemotron speech recognition

Added 2026-11-10: NVIDIA **Nemotron 3.5 ASR streaming 0.6b** is a separate
model, not Parakeet or Kokoro. Its current upstream model card identifies
**OpenMDW-1.1**: [NVIDIA model card](https://huggingface.co/nvidia/nemotron-3.5-asr-streaming-0.6b)
and [license text](https://openmdw.ai/license/1-1/). The optional engine uses
[NVIDIA NeMo](https://github.com/NVIDIA/NeMo) (Apache-2.0), PyTorch and CUDA,
each under its own terms. The suite installer does not provision this model
or NeMo. Its current runtime requires Linux and NVIDIA CUDA; it does not run
on macOS. Refer to the license and notices accompanying the actual checkpoint
you obtain. If redistributing model materials, OpenMDW-1.1 requires retaining
its agreement and applicable copyright and origin notices. This project does
not claim ownership of NVIDIA's work or automatically accept its terms for you.

The dashboard can spawn these as subprocesses. It does not bundle, redistribute, or
modify any of them — you install and authenticate each yourself.

| Program | Owner | Licence | Docs |
|---|---|---|---|
| Claude Code (`claude`) | Anthropic | proprietary, per Anthropic's terms | https://code.claude.com/docs/en/overview |
| Codex CLI (`codex`) | OpenAI | Apache-2.0 | https://github.com/openai/codex |
| opencode | opencode | MIT | https://opencode.ai/docs/ |
| Qwen Code (`qwen`) | Alibaba / QwenLM | Apache-2.0 | https://github.com/QwenLM/qwen-code |
| Antigravity (`agy`) | Google | proprietary, per Google's terms | https://antigravity.google/docs/cli/overview |
| Hermes (`hermes`) | Nous Research | MIT | https://hermes-agent.nousresearch.com/ |
| Grok (`grok`) | xAI | Apache-2.0 | https://docs.x.ai/build/overview |
| llama.cpp / `llama-server` | ggml-org | MIT | https://github.com/ggml-org/llama.cpp |
| LiteLLM proxy | BerriAI | MIT core (see §2 note) | https://github.com/BerriAI/litellm |

**Trademarks.** All product names, logos and brands above are the property of their
respective owners. They are named here solely to describe what this software
interoperates with — referential use, permitted as nominative fair use and under EU
Trade Mark Regulation 2017/1001 Art. 14(1)(c). **This project is not affiliated with,
endorsed by, or sponsored by any of them.**

---

## Corrections

If anything here is wrong, out of date, or under-attributed, please open an issue —
getting attribution right matters more than getting it quickly.
