# Agent Observatory — Documentation Index

The complete map of `agent_observatory`: a strictly **read-only** web dashboard over PTY-backed
AI-agent sessions (browser → observatory `:8131` → ptyd `:8132` → PTY child), plus its
write-surface engines (Crew Deck, LLM Lab, HoloChat voice). Everything writes/spawns *only*
through narrow, gated surfaces — see [architecture](architecture/architecture.md).

> New here? Read in this order: **[architecture](architecture/architecture.md)** → **[pages](architecture/pages.md)** →
> then the engine you care about (**[crew](architecture/crew.md)** / **[lab](../llm_lab/README.md)** /
> **[voice](architecture/voice.md)**) → **[backend](architecture/backend.md)** for the module-level detail.

---

## The living doc set

| Doc | Covers |
|-----|--------|
| **[LINUX_OBSERVATORY_TEST_GUIDE.md](LINUX_OBSERVATORY_TEST_GUIDE.md)** | **Linux-in-Linux VM test (try this).** |
| **[operations/inotify-budget.md](operations/inotify-budget.md)** | Linux inotify instance budget for concurrent CLI panes: incident symptom, install/live verification, and exact rollback. |
| **[architecture.md](architecture/architecture.md)** | Whole-app design: the read-only invariant + AST startup self-check, the process/port map (`:8131`/`:8132`), the full endpoint reference (now per `api/` route module), the lifespan/poller, the sibling-package pattern. |
| **[CAPTURE_PATH_AND_TEARING.md](architecture/CAPTURE_PATH_AND_TEARING.md)** | **The output path child → PTY → ring → render → capture → parser, and where screen damage actually comes from.** Torn rows, fused regions and dropped spaces are defects of our own render path, not of the CLIs or the PTY — reproduced in-process, with the three fixes and what they would retire. |
| **[backend.md](architecture/backend.md)** | Every module in the read-only core `observatory/` (config, ptyd_client, actions, holo_terminal, the 9 per-CLI transcript-parser families, snapshot, session_store, changes, voice_status, …) plus the `runtime/` + `common/` layers the ARCH refactor split out of `app.py`. |
| **[pages.md](architecture/pages.md)** | Every web page — `/`, `/live_pty`, `/crew`, `/talk`, `/gallery`, `/closed`, `/lab` — route, template, JS, and the API/WS endpoints each calls. |
| **[space_hub_tab.md](architecture/space_hub_tab.md)** | The **Space Hub tab** (`/space-hub`): the boundary with the paid add-on, what each page state shows, how Start works on Mac, Windows and Linux, and how to debug it. |
| **[crew.md](architecture/crew.md)** | The **Crew Deck** engine (`crew/`): the engines, verdict tokens + gates + completeness contract, per-file reference, the crew lifecycle, and the `crewctl` CLI. |
| **[../llm_lab/README.md](../llm_lab/README.md)** | The **LLM Lab** (`llm_lab/`, mounted at `/lab`): local-model control plane — start/stop/switch llama.cpp, settings, chat, MoE offload tuning. |
| **[voice.md](architecture/voice.md)** | **HoloChat voice**: voice-OUT (Kokoro TTS speaks the reply) + voice-IN (mic → STT sidecar), the `voice/` sidecar, `voice_status.py`. |
| **[ADD_A_NEW_AGENT.md](architecture/ADD_A_NEW_AGENT.md)** | The recipe (and traps) for wiring a new agent CLI runtime into the observatory. |

Related local-LLM piece: **[../../local_llm/README.md](../../local_llm/README.md)** — the LiteLLM
proxy + `claude_local.sh` that run the Claude harness on a local model.

## Living design / as-built references

Two of these live at the package root (`agent_observatory/`, not under `docs/`) and stay there
because live code cites them by that exact path.
| Doc | Cited by | Covers |
|-----|----------|--------|
| **[../SPEC_PANE_RECORDER.md](../SPEC_PANE_RECORDER.md)** | `recorder/`, `crew/service.py`, `config.py`, tests | Spec for the observatory-owned per-pane recorder + crew boot auto-resume. |


---

## The two invariants to remember

1. **Read-only except one surface.** `app.py` + `observatory/**` + `api/**` + `runtime/**` are
   AST-scanned at startup for forbidden filesystem mutations (widened from just `app.py` +
   `observatory/**` by the ARCH refactor's A1 card, when the route split introduced `api/`/
   `runtime/`). The only allowlisted write path is `observatory/actions.py` (HTTP to ptyd, never
   a file write). Anything that must write files or spawn servers lives in a **sibling package**
   (`crew/`, `llm_lab/`, `voice/`, `recorder/`, `gallery_store/`, `train_store`/`conveyor_engine`,
   `chat_history/`, `common/`) the scan never touches.
2. **Identity gate = pane-id existence.** ptyd session ids are stable UUIDs, never reused, so
   before typing into any pane `actions.py` re-confirms the target pane-id still exists in
   `holo_terminal.list_panes()` — so a key can never land in a pane that's already gone. (The
   pre-ptyd "content = identity" marker-scan this invariant used to describe — `pane_session()` /
   `Reconnector` matching a session-id token in the pane's scrollback — no longer exists; see the
   `actions.py` section of [backend.md](architecture/backend.md).)

---

## Layout

- **[architecture/](architecture/)** — the living reference set (architecture, backend, pages, crew, voice, add-a-new-agent).

---

*If a doc and the code disagree, the code wins — file a fix. Last regenerated 2026-07-19.*
