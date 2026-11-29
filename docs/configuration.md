# Configuration

Back to the [README](../README.md).

`suitectl.py` is the process backend used by the existing launchers. It provides `install`, `start`, `stop`,
`restart`, `status`, `doctor`, `repair`, `open`, `agents`, `update`, `verify` and
`uninstall`. A named service
may follow lifecycle commands, for example `python3 suitectl.py restart observatory` or
`python3 suitectl.py start chatterbox`.

Machine-local configuration belongs in `suite.local.toml` (copy
`suite.local.toml.example`). Values resolve field by field in this order: defaults, legacy
`.suite.local.env`, TOML, the launching process environment, then CLI flags. `doctor` prints the
winning value and source for every field. The legacy env file remains supported on POSIX,
including shell PATH setup; `suite.extra_path` is its portable TOML equivalent.

Generate relocatable Linux launchers with resolved paths (including roots containing spaces):

```bash
python3 suitectl.py repair --desktop-dir "$HOME/Desktop"
```

All ports are environment-overridable (defaults shown):

| Var | Default | What |
|-----|---------|------|
| `OBSERVATORY_PORT` | `8131` | dashboard HTTP/WS port |
| `PTYD_PORT`        | `8132` | ptyd daemon port |
| `PTYD_MAX_SESSIONS`| `32`   | concurrent PTY cap |
| `VTT_PORT`         | `8177` | best-effort voice-in service |
| `STT_PORT`         | `8178` | best-effort browser voice bridge |
| `CHATTERBOX_PORT`  | `8095` | opt-in GPU TTS service |

Voice-in and the browser voice bridge preserve the launcher's best-effort defaults: failures are
reported but never block the core dashboard. Chatterbox GPU TTS is first-class; the installer asks
whether to install it (or `tiers.gpu_tts = true`). Hologram avatar assets ship with the repo.

## Which voice services start

Which voice services START is a Settings switch, not an install choice: **Settings → HologramChat —
Speech-to-text → "Start voice with the suite"** (default on). `start`, the desktop launcher and every
observatory restart (`restart_observatory.sh`, the Restart UI button, a train landing) bring up
ptyd and — while the switch is on — the voice services, Chatterbox included when installed.
