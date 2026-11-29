# agent_observatory

A **strictly read-only** web dashboard over your PTY-backed AI-agent sessions, plus a few
narrow **write-surface engines** (Crew Deck, LLM Lab, HoloChat voice). The browser talks to the
observatory on **`:8131`**, which relays to the **ptyd** PTY daemon on **`:8132`**, which owns the
actual PTY children — so agents survive a dashboard restart. Everything that writes or spawns does
so only through gated surfaces; the observed agents are unaware it exists.

> **Full docs:** [`docs/INDEX.md`](docs/INDEX.md).

## Run it

```bash
cd agent_observatory                 # from the repository root
bash restart_observatory.sh          # self-contained: probes/builds ./.venv, binds 127.0.0.1:8131
```

Then open **http://127.0.0.1:8131/**. Loopback only — it surfaces raw transcript/pane text, so it
is never bound to `0.0.0.0`. The restart also brings up the rest of the suite in the background —
the PTY daemon (`../pty_terminal/`, ptyd, `:8132`) and, while Settings' "Start voice with the suite"
is on, the voice services. Services already running are never restarted.

Run the tests: the canonical gates are stated in ONE place —
[docs/testing.md, "Running the tests"](../docs/testing.md) — and they run on the
SYSTEM `python3`. This package's `.venv` is a production service venv and carries no pytest on
purpose; `.venv/bin/python -m pytest` failing with `No module named pytest` is an interpreter
error, not a gate result.

## Pages

| Route | Page | What it is |
|-------|------|------------|
| `/` | Current Live Sessions | the board: a left list of every open pane (agent or shell, with an animated state avatar) + a large live capture of the selected pane, plus the gated write box. |
| `/live_pty` | Terminal Page | the xterm.js PTY grid — full interactive terminals for the live panes. |
| `/crew` | Crew Deck | launch + watch multi-agent crews (character-select UI over the `crew/` engine). |
| `/train` | Crew Train | the spec-card board: a card rides the conveyor through coder → auditor → supervisor (`conveyor_engine/`, `bin/trainctl`). |
| `/talk` | HoloChat | face-to-face with one session: a state-driven 3D robot head (left = coding agent, right = local LLM), type-to-send, voice-out (Kokoro) + voice-in (mic → STT sidecar), and a Show-text toggle. |
| `/gallery` | Gallery | the media/bot-target gallery + terminal bindings. |
| `/gcg-gallery` | HGC Gallery | the head catalog — per-target head assignments, placeholders, and any head you install. |
| `/research` | Research | tree browser + Markdown reader over the research folders (`Research_main/` sessions, `Voice_playback_research/`, `Talking_head_research/`), path-safe read-only. |
| `/lab` | LLM Lab | local-model control plane (start/stop/switch llama.cpp, settings, chat) — a sibling app mounted at `/lab` + `/api/lab/*`. |
| `/closed` | Closed Sessions | the archive board of finished sessions. |
| `/settings` | Settings | operator settings (bot targets, bindings, presets). |
| `/space-hub` | Space Hub | the tab for the paid Space Hub add-on; says it is not installed when the add-on is absent. |
| `/gcf` | GCF | the tab for the paid Gamecraft Foundry add-on; "coming soon" when the add-on is absent. |

See [`docs/architecture/pages.md`](docs/architecture/pages.md) for the per-page route/template/JS/endpoint detail.
See [`docs/architecture/capacity.md`](docs/architecture/capacity.md) for how the pages stay usable with many working panes (executor lanes, admission bounds, bulk close, the timing lines in `obs.log`).

## Talking heads

The `/talk` heads are 3D GLB meshes under **`head_animator/heads/<slug>/`**, each with:

```
head.json            metadata (model + sleeping mesh, scale, palette)
mouth half open.glb  the talking mesh   ·   sleeping.glb   the long-idle mesh
preview.png          catalog thumbnail
```

Catalog as shipped: `lumencore` (white), `sagenode` (golden) and two empty `placeholder-*`
slots. Unzip an additional head into its own folder here, or add a head you made.
`head_animator/heads/target_assignments.json` maps the
`/talk` sides to heads (`cli → lumencore`, `local_llm → sagenode`); an assignment to a head that
is not installed falls back to the first head present. Head rendering is deterministic per side (the old IndexedDB
cross-feed bug is fixed).

## Scripts

- **`scripts/screenshot_gpu.sh`** — the visual-evidence standard: real-GPU headless WebGL
  screenshots (`chromium --headless=new --use-angle=gl-egl`, so the 3D heads actually render;
  plain `--disable-gpu` shows no heads).
- **`scripts/chat_history_harness.py`** — chat-history extraction harness.

## Crew Deck (crewctl)

Launch one crew at a time from the repo root:

```bash
agent_observatory/bin/crewctl start --preset S1 --runtime claude \
  --repo /path/to/your/project \
  --goal-file agent_observatory/docs/<goal-file>.md
```

Crews appear live on `/crew`. Engine, verdict tokens, gates, and the CLI are documented in
[`docs/architecture/crew.md`](docs/architecture/crew.md).

## How it stays correct

- **Read-only, enforced at boot.** An AST startup self-check scans `app.py` + `observatory/**`
  + `api/**` + `runtime/**` and refuses to start if any forbidden mutation exists (write-mode
  `open()`, subprocess, the `os` remove/rename/mkdir/symlink family, `shutil.*` except
  `shutil.which`, and `write_text`/`write_bytes`/`rmtree`/`rmdir`). The only allowlisted write
  surface is `observatory/actions.py` (HTTP to ptyd — send keys, spawn, stop, close — never a
  file write). Anything that must write files or spawn servers lives in a **sibling package**
  (`crew/`, `conveyor_engine/`, `llm_lab/`, `voice/`, `recorder/`, `gallery_store/`,
  `chat_history/`, `common/`, …) that the scan never touches.
- **Identity = pane-id existence.** ptyd session ids are stable UUIDs that are never reused, so
  before typing into any pane `actions.py` re-confirms that pane id still exists — a key can
  never land in a terminal that is already gone.

## Layout

```
app.py                    FastAPI app: mounts every router, the lifespan, the AST self-check
api/ · runtime/           the route surface · lifetime state, background loops, the self-check itself
observatory/              the read-only core (config, ptyd_client, actions, transcript parsers, snapshot, …)
templates/                one Jinja2 page per route above (+ recordings, credits_voice, talk_station)
static/                   app.css · app.js · voice.js · crew.js · lab_indicator.js · holo/ avatar art
head_animator/heads/      the 3D talking heads (LumenCore, SageNode; per-slug GLB + head.json)
heads/                    the HologramChat desktop app (station + floating heads) — see heads/README.md
crew/ · bin/crewctl       Crew Deck engine and its CLI
conveyor_engine/ · train/ Crew Train conveyor, role prompts, per-agent config · bin/trainctl
llm_lab/                  LLM Lab (mounted at /lab) — see llm_lab/README.md
voice/                    STT/TTS sidecar (Kokoro) — see docs/architecture/voice.md
recorder/                 observatory-owned per-pane transcripts — see SPEC_PANE_RECORDER.md
Local_AI_Chat/            Holy Center idea-baker + crew-launch bridge
scripts/                  screenshot_gpu.sh · chat_history_harness.py · other dev tools
docs/                     the deep docs — start at docs/INDEX.md
tests/                    pytest suite
```
app.py                    FastAPI app: page routes + JSON API + WS + background poller + AST self-check
observatory/              the read-only core (config, ptyd_client, actions, transcript parsers, snapshot, …)
templates/                live · live_pty · crew · talk · gallery · gcg_gallery · research · closed · settings (Jinja2)
static/                   app.css · app.js · voice.js (head-voice rule) · crew.js · lab_indicator.js · holo/ assets
head_animator/heads/      the 3D talking-head catalog (per-slug GLB + head.json) + target_assignments.json
crew/                     Crew Deck engine + bin/crewctl
llm_lab/                  LLM Lab (mounted at /lab) — see llm_lab/README.md
voice/                    STT/TTS sidecar (Kokoro) — see docs/voice.md
recorder/                 observatory-owned per-pane transcripts — see SPEC_PANE_RECORDER.md
Local_AI_Chat/  Holy Center idea-baker + crew-launch bridge
scripts/                  screenshot_gpu.sh · chat_history_harness.py
tests/                    pytest suite
```
