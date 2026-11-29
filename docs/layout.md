# Repository layout

Back to the [README](../README.md).

```
agent_observatory/
├── suitectl.py                    # lifecycle CLI: start · stop · status · doctor · repair
├── install.sh / setup.sh          # one-time install (builds a venv per component)
├── start_suite.sh / stop_suite.sh / restart_ptyd.sh
├── observatory_launch.sh · *.desktop        # desktop launchers (open / stop the dashboard)
├── suite.local.toml.example       # per-machine overrides — copy to suite.local.toml
├── agent_observatory/             # the dashboard — expanded below
├── pty_terminal/                  # ptyd: the daemon that OWNS the terminals, + xterm.js renderer
├── suite_control/                 # cross-platform process management behind suitectl
├── holo_army/                     # wavefront — the local-model agent runtime
├── Local_AI_Testing_Arena/        # Linux only: the bubblewrap sandbox the Crew Deck's
│                                  #   `local` agent runs and builds in
├── local_llm/                     # launchers for local model servers
├── video_transformation_to_text/  # local speech-to-text service
├── docs/                          # install + platform guides (the deep docs live in
│                                  #   agent_observatory/docs/ — start at its INDEX.md)
├── LICENSE · ASSETS_LICENSE.md    # GPL-3.0-only for the code; the reserved artwork
├── THIRD_PARTY_NOTICES.md · licenses/       # every bundled or installed third-party component
└── skills/ · scripts/ · assets/ · tests/
```

Most of the feature surface lives inside the dashboard:

```
agent_observatory/
├── app.py                         # FastAPI app; refuses to boot if the read-only self-check fails
├── api/                           # the HTTP/WS route surface
├── observatory/                   # read-only core: per-CLI screen parsers, ptyd client, capture
├── runtime/                       # background sweeps that archive panes and sync the stores
├── common/                        # shared helpers: atomic writes, Codex service, popups, paths
├── crew/                          # Crew Deck — presets S1–S7 (build) and R8/R9 (research)
├── conveyor_engine/ · train/ · train_*.py   # Crew Train — board card → coder/auditor/supervisor → shipped
├── Local_AI_Chat/                 # the Holy Center idea-baker: turns an idea into a train card
├── chat_history/ code_history/ tool_calls/  # the three-way transcript split, one store per CLI
├── attachment_store/              # images attached to agent turns
├── loop_engine/                   # autonomous keep-alive and nudge rules
├── llm_lab/                       # /lab — run and compare local models
├── voice/ · recorder/             # voice sidecar (speech in / out) · per-pane recording
├── heads/ · head_animator/        # HologramChat desktop app · the 3D talking heads (LumenCore, SageNode)
├── gallery_store/                 # avatar media behind /gallery
├── bin/                           # operator CLIs: crewctl (crews), trainctl (the train board), heads
├── docs/ · tests/                 # the deep docs (start at docs/INDEX.md) · the pytest suite
└── templates/ · static/           # the pages, listed below
```

Pages: `/` live sessions · `/live_pty` terminal grid · `/crew` Crew Deck · `/train` Crew Train ·
`/closed` closed sessions · `/gallery` CLI gallery · `/gcg-gallery` head gallery · `/talk`
HologramChat · `/lab` LLM Lab · `/research` · `/settings` · `/space-hub` and `/gcf` (the two
paid add-ons' tabs — "coming soon" when the add-on is not installed).
