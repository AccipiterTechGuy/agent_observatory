# licenses/voice — upstream licence and notice texts for the voice tiers

Addition 2026-11-10: `NVIDIA-Parakeet-v3.MODEL_CARD.md` was fetched verbatim
from https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3/raw/main/README.md.
Its SHA-256 is `7a4306a43f395e3a716e77f1d81c03db18a0a355d7b566bb1d6307213ba0302b`.
It declares CC-BY-4.0; the full agreement is already preserved in
`CC-BY-4.0.legalcode.txt`. NVIDIA is the upstream model creator; the installer's
int8 ONNX artifact is a conversion distributed by k2-fsa/sherpa-onnx. The
voice-in record retains the installed model's fingerprint and per-file hashes.

These files are **third-party texts**, copied verbatim (or, where marked, excerpted verbatim)
from the primary sources below on **2026-10-30**. They are not covered by this project's
GPL-3.0-only licence or its asset terms. They are committed so the licence record the
installer writes (`.suite_install_logs/licenses/<component>.json`, see
`suite_control/licenses.py`) and the local Credits page (`/credits/voice`) can be read
offline. What each licence asks of you is in `THIRD_PARTY_NOTICES.md` at the
repository root.

"Upstream revision" is the commit / release the text was taken from where one exists; "wheel"
means the text was copied out of the installed wheel's own `.dist-info`.

| File | What it covers | Source (primary) | Upstream revision |
|---|---|---|---|
| `kokoro-onnx.LICENSE` | kokoro-onnx Python wrapper (MIT, © 2025 thewh1teagle) | https://raw.githubusercontent.com/thewh1teagle/kokoro-onnx/main/LICENSE | main @ `3596b26764286a7de9d90c363e988d50578918e5` |
| `taylorchu-kokoro-onnx.LICENSE` | taylorchu/kokoro-onnx — the ONNX conversion `kokoro-v1.0.onnx` was optimised from (MIT, © 2025 taylorchu) | https://raw.githubusercontent.com/taylorchu/kokoro-onnx/master/LICENSE | master (release `v0.2.0`, 2025-01-28) |
| `hexgrad-Kokoro-82M.MODEL_CARD.md` | Kokoro-82M model card: Apache-2.0 weights, CC BY training-data acknowledgements | https://huggingface.co/hexgrad/Kokoro-82M/raw/main/README.md | `f3ff3571791e39611d31c381e3a41a3af07b4987` |
| `hexgrad-Kokoro-82M.VOICES.md` | per-voice provenance incl. the CC BY koniwa / SIWIS voices | https://huggingface.co/hexgrad/Kokoro-82M/raw/main/VOICES.md | `f3ff3571791e39611d31c381e3a41a3af07b4987` |
| `koniwa.LICENSE_EXCERPT.md` | koniwa `tnc` subset row + licence section (excerpt, verbatim) | https://github.com/koniwa/koniwa/blob/master/README.md | master (retrieved 2026-10-30) |
| `SIWIS.ATTRIBUTION.md` | SIWIS French Speech Synthesis Database attribution (written from the dataset record) | https://datashare.ed.ac.uk/handle/10283/2353 | dataset handle 10283/2353 |
| `CC-BY-3.0.legalcode.txt` | Creative Commons Attribution 3.0 Unported legal code (koniwa `tnc` audio) | https://creativecommons.org/licenses/by/3.0/legalcode.txt | — |
| `CC-BY-4.0.legalcode.txt` | Creative Commons Attribution 4.0 International legal code (SIWIS) | https://creativecommons.org/licenses/by/4.0/legalcode.txt | — |
| `Apache-2.0.txt` | Apache License 2.0 (Kokoro-82M weights) | https://www.apache.org/licenses/LICENSE-2.0.txt | — |
| `espeak-ng.COPYING` | espeak-ng, GPL-3.0-or-later (bundled as `libespeak-ng.so` 1.52.0 + data by espeakng-loader) | https://raw.githubusercontent.com/espeak-ng/espeak-ng/master/COPYING | master @ `ba90c8e9f440ad544f674a790bb5f53878b6ffc5` |
| `espeak-ng.COPYING.APACHE` | espeak-ng files under Apache-2.0 | https://raw.githubusercontent.com/espeak-ng/espeak-ng/master/COPYING.APACHE | same |
| `espeak-ng.COPYING.BSD2` | espeak-ng files under BSD-2-Clause | https://raw.githubusercontent.com/espeak-ng/espeak-ng/master/COPYING.BSD2 | same |
| `espeak-ng.COPYING.UCD` | espeak-ng's Unicode Character Database data | https://raw.githubusercontent.com/espeak-ng/espeak-ng/master/COPYING.UCD | same |
| `espeakng-loader.LICENSE` | espeakng-loader wrapper (MIT, © 2025 thewh1teagle) — the 0.2.4 wheel ships no licence file | https://raw.githubusercontent.com/thewh1teagle/espeakng-loader/main/LICENSE | main @ `0ddc87adf77e5850d7eeb542ac8a87d421b64daa` |
| `phonemizer-fork.LICENSE` | phonemizer-fork 3.3.2, GPL-3.0 text | wheel: `phonemizer_fork-3.3.2.dist-info/licenses/LICENSE` | 3.3.2 |
| `chatterbox.LICENSE` | chatterbox-tts software (MIT, © 2025 Resemble AI) | https://raw.githubusercontent.com/resemble-ai/chatterbox/master/LICENSE | master @ `5de7a54aa4e5e2baadb0182dde554908b48b85c2` |
| `ResembleAI-chatterbox.MODEL_CARD.md` | Chatterbox (original) model card — `license: mit`, PerTh watermark statement | https://huggingface.co/ResembleAI/chatterbox/raw/main/README.md | `5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18` |
| `ResembleAI-chatterbox-turbo.MODEL_CARD.md` | Chatterbox-Turbo model card — `license: mit`, PerTh watermark statement | https://huggingface.co/ResembleAI/chatterbox-turbo/raw/main/README.md | `749d1c1a46eb10492095d68fbcf55691ccf137cd` |
| `resemble-perth.LICENSE` | resemble-perth watermarker incl. its bundled weights (MIT, © 2025 Resemble AI) | https://raw.githubusercontent.com/resemble-ai/Perth/master/LICENSE | master @ `ff1c8ac55a976971245cdd53c18d6131ca00d993` (identical to wheel 1.0.1's licence file) |
| `pykakasi.COPYING` | pykakasi 2.3.0 (a chatterbox-tts dependency), GPL-3.0 text | wheel: `pykakasi-2.3.0.dist-info/COPYING` | 2.3.0 |
| `libsndfile.COPYING` | libsndfile (bundled in the soundfile wheel as `libsndfile_x86_64.so`, 1.2.2), LGPL-2.1 | https://raw.githubusercontent.com/libsndfile/libsndfile/master/COPYING | master (retrieved 2026-10-30) |
| `python-soundfile.LICENSE` | python-soundfile wrapper (BSD-3-Clause) | https://raw.githubusercontent.com/bastibe/python-soundfile/master/LICENSE | master (retrieved 2026-10-30) |
| `LGPL-2.1.txt` | GNU LGPL 2.1 text | https://www.gnu.org/licenses/old-licenses/lgpl-2.1.txt | — |
| `libsoxr.LICENSE` | libsoxr (linked into the soxr wheel), LGPL-2.1-or-later | wheel: `soxr-1.1.0.dist-info/licenses/LICENSE-libsoxr.txt` | soxr 1.1.0 |
| `python-soxr.LICENSE` | python-soxr wrapper | wheel: `soxr-1.1.0.dist-info/licenses/LICENSE.txt` | soxr 1.1.0 |
| `pffft.LICENSE` | PFFFT (inside libsoxr) | wheel: `soxr-1.1.0.dist-info/licenses/LICENSE-PFFFT.txt` | soxr 1.1.0 |

Not copied (large, and already shipped inside the installed wheel itself, so the record points
at the installed copy): onnxruntime 1.27.0 `LICENSE` and `ThirdPartyNotices.txt`
(https://raw.githubusercontent.com/microsoft/onnxruntime/v1.27.0/ThirdPartyNotices.txt), the torch /
torchaudio / NVIDIA wheels' own licence files. The GPL-3.0 text is also the project's own
`LICENSE` at the repository root.
