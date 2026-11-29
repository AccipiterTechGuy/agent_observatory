# Platform support

Back to the [README](../README.md).

## Operating systems

- **Linux** (Ubuntu / Debian 24.04+ recommended): verified end to end, including a clean
  install on Ubuntu 26.04 with Python 3.14. See [Install on Linux](install-linux.md).
- **macOS:** verified on one Intel Mac (Sonoma 14.8, Python 3.13). The shared POSIX PTY
  backend and core Observatory lifecycle are wired into the hosted macOS CI job. Linux-only
  `/proc`, inotify, bwrap, and desktop capabilities report unsupported; native service
  self-restart remains unsupported. See [Install on macOS](install-macos.md).
- **Windows:** not tested. **WSL2** runs the Linux Observatory path and may work, but no one has
  run the suite on Windows or WSL2 yet; WSL1 is unsupported. Native Windows has a kernel32 ConPTY
  backend, but native PTY acceptance is not currently claimed until a hosted Windows lane can
  execute it; the native Windows capability set is otherwise unverified, including `/proc`,
  inotify, bwrap, desktop launchers, and native service restart. See
  [Windows (WSL2)](install-windows-wsl.md).

## Install tiers

| Tier | What it is | 3.11 – 3.13 | 3.14 |
|---|---|---|---|
| `core` | dashboard + ptyd | ✅ | ✅ |
| `voice` | Kokoro TTS + STT sidecar | ✅ | ✅ |
| `voice-in` | Parakeet speech-to-text | ✅ | ✅ |
| `lab` | LiteLLM proxy (`local_llm/`) | ✅ | ✅ |
| `gpu-tts` | Chatterbox GPU TTS (asked at install) | ✅ | ❌ — see below |

A default `./install.sh` builds everything: `core` + `voice` + `voice-in` + `lab`. It then asks
whether to add `gpu-tts` (Chatterbox — PyTorch + weights, several GB, NVIDIA GPU); the question is
only asked in a terminal (`--gpu-voice yes|no` answers it up front, `tiers.gpu_tts = true` always
includes it). Once installed, `gpu-tts` stays in every update. When the disk is short, a default
install drops `gpu-tts`, then `lab`, before it would refuse; it still refuses when even `core` +
voice do not fit.

On an Intel Mac the `lab` tier needs OpenSSL 3 (see the
[macOS prerequisites](install-macos.md#1-install-the-prerequisites-once)).

> **`gpu-tts` is still 3.13-or-older.** `chatterbox-tts==0.1.7` pulls `spacy-pkuseg`, which
> publishes **no cp314 wheel at all**. That tier is opt-in and GPU-only, so it does not affect a
> normal install; if you need it, build that venv on a 3.13 interpreter.

If an install ever does fail, the transactional installer rolls the tier back and leaves the
previous envs untouched — read the per-component log it names under `.suite_install_logs/`.
