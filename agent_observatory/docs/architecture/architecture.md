# agent_observatory — Architecture Reference

> High-detail reference for the `agent_observatory` FastAPI app. Sourced from the
> real code (`app.py`, `api/**`, `runtime/**`, `common/**`, `observatory/**`,
> `README.md`, and the sibling `pty_terminal/` daemon). Where an older design (port 8011,
> tmux) differs from the as-built suite (port 8131, ptyd), the as-built code wins and is
> called out.

## What moved in the ARCH refactor

`app.py` used to hold every route handler directly (5,754 lines / 124 routes,
with the Gallery routes split across two distant clusters by append order). A
13-card campaign split it into:

- **`api/`** — every route, grouped by NOUN into one purpose-named module each
  (`train.py`, `crew.py`, `gallery.py`, `pane_live.py`, `pane_actions.py`, …).
- **`runtime/`** — the in-process machinery `app.py` used to hold inline:
  `guard.py` (the read-only startup self-check), `state.py` (the lifetime
  singletons — `_board`, `_pane_state`, `_session_store`, `templates`, `_asset_v`,
  `_tasks`), `loops.py` (the poller / archiver / crew-boot-autoresume background
  tasks).
- **`common/atomic.py`** — one atomic-file-write primitive, deduplicating ~8
  hand-rolled copies (gallery, chat-history, train, …).

`app.py` is now ~750 lines: imports + `app.include_router(...)` mounts, the
`_lifespan` context manager (kept here on purpose — see §5), and a handful of
routes that never got a dedicated module (`/api/settings`, `/api/loop_engine*`,
`/api/asset_v`, `/api/health`). Every moved module was moved **verbatim**
(zero behavior change) and re-exports its old `app.<name>` helper names from
`app.py`'s import block, so any pre-existing `app.<name>` call site (including
test monkeypatches) still resolves — see the comments beside each
`from api.X import ...` block in `app.py` for exactly what re-exports where.
`app:app` (the uvicorn process marker) never moved.

## Table of contents

1. [What it is](#1-what-it-is)
2. [The read-only invariant + startup self-check](#2-the-read-only-invariant--startup-self-check)
3. [Process / port map](#3-process--port-map)
4. [Full endpoint reference](#4-full-endpoint-reference)
5. [Lifespan / background tasks](#5-lifespan--background-tasks)
6. [The sibling-package pattern](#6-the-sibling-package-pattern)

---

## 1. What it is

`agent_observatory` is a **strictly READ-ONLY observer dashboard** over PTY-backed AI
coding-agent sessions. It lists every running agent terminal, mirrors each one live in
the browser (an xterm.js grid with full ANSI fidelity, plus a classic text-mirror
fallback), surfaces each agent's on-disk transcript (the History view), and exposes a
**single, narrow, gated write surface** (send keys / spawn / stop / close) — everything
else it does is pure observation.

The observer core (`app.py` + the `api/` + `runtime/` + `observatory/` packages) never
writes a file, never spawns a process of its own, and never drives an agent. Those
capabilities are quarantined in exactly one module (`observatory/actions.py`) and in
unscanned **sibling packages** (`crew/`, `llm_lab/`, `voice/`, `gallery_store/`,
`train_store`/`conveyor_engine`, `chat_history/`, `recorder/`, `common/`, …). See §2
and §6.

### Data flow

The terminal layer is **ptyd**, a long-lived PTY daemon — there is **no tmux dependency**
at all. (`observatory/holo_terminal.py` is the read-adapter; the historical names
`pty_adapter.py`/`tmux.py` no longer exist in the tree — `holo_terminal.py` IS the
module, not a shim over one. The "pane"/"tmux" vocabulary survives in route/variable
names for historical reasons.)

```
                 HTTP (pages, JSON API)         HTTP  (read: /sessions, /snapshot;
 ┌─────────┐     WS   (/ws board deltas)        │      write: /input, /resize, DELETE)
 │ browser │◄──────────────────────────────►┌───┴──────────────┐      ┌──────────────┐
 │ xterm.js│     WS /ws/{sid}  (live PTY)    │ agent_observatory │─────►│  ptyd daemon │──► PTY child
 │  + UI   │◄──────────relayed──────────────│      :8131        │ WS   │    :8132     │    (the agent:
 └─────────┘                                └───┬──────────────┘ /attach└──────────────┘     claude / codex
                                                │                  /{sid}                     / bash / …)
                       ┌────────────────────────┼───────────────────────────┐
                       │ reads (all read-only)  │ writes (gated)            │
                       ▼                        ▼                           ▼
            on-disk agent transcripts   observatory/actions.py      sibling packages
            (per-kind screen parsers    (send / spawn / stop /      crew/ · llm_lab/ · voice/
            in observatory/*_transcript │      close — the ONE      gallery_store/ · train_store ·
            .py), chat_history/,        │      write surface)       conveyor_engine/ · chat_history/
            git status --porcelain      │                           recorder/ · common/ (siblings)
                                         ▼
                            api/*.py (routes) · runtime/*.py
                            (lifetime state, background loops,
                             the read-only self-check itself)
```

Key properties of the flow:

- **Browser → observatory (:8131).** All pages (Jinja2 templates) and the JSON API are
  served here. The board streams live deltas over one WebSocket `/ws`. Each live xterm.js
  terminal attaches over `/ws/{sid}`.
- **observatory → ptyd (:8132).** `/ws/{sid}` is a bidirectional **relay**: the browser
  socket is bridged to ptyd's `/attach/{sid}` PTY stream (keystrokes/resize up, live output
  down). Polling reads (`/api/terminals`, `/api/pane`, snapshots) go over ptyd's HTTP API
  (`GET /sessions`, `GET /sessions/{id}/snapshot`). Writes (`/input`, `/resize`, `DELETE`)
  go through `observatory/actions.py`.
- **ptyd → PTY child.** ptyd owns the actual PTYs via `pty.fork()` in a **separate
  long-lived process**, so the agents survive an observatory restart.

---

## 2. The read-only invariant + startup self-check

This is the **central design constraint** of the whole app. The observer must be provably
incapable of mutating anything — it must not write files, must not spawn processes, and
must not drive an agent — *except* through the single audited write surface.

### What is enforced

At **import time** (and re-affirmed at lifespan startup, see §5), `app.py` runs an
**AST-based self-check** — now living in `runtime/guard.py` (moved verbatim off `app.py`,
which re-exports its names) — that refuses to construct the app if any runtime source
performs a forbidden mutation. The two functions:

| Function | Role |
|---|---|
| `_scan_ast_for_mutation(path, text)` | Parses one file's AST and returns a list of human-readable offence strings. Operates on the **AST**, not raw text, so a docstring/comment that merely *names* a forbidden operation does not trip it — only a real call/write does. |
| `_runtime_sources(pkg_root)` | Returns the `.py` files the service actually imports: `app.py` + everything under `observatory/**`, `api/**`, `runtime/**` (excluding `__pycache__`). **Deliberately excludes** `tests/`, `.venv/`, and — crucially — every sibling package (`crew/`, `train_store/`, `conveyor_engine/`, `chat_history/`, `recorder/`, `common/`, …), which legitimately write. |
| `_self_check_sources(pkg_root)` | Reads every runtime source (`open('r')`), scans each, and raises `RuntimeError` (refusing to start) if any offence is found. |

The check runs at module top-level: `_self_check_sources(_PKG_ROOT)` executes during
`import app`, so uvicorn's `app:app` import fails loudly on an unsafe build.

The A1 ARCH-refactor card **widened** the scan from `app.py` + `observatory/**` to
also cover `api/**` + `runtime/**` (the route split would otherwise have silently
voided the invariant — moving a route into an unscanned `api/` package would make it
invisible to the check with every test still green). `common/atomic.py` is
**deliberately NOT scanned** even though it lives directly under the package root: it
contains real file-write code (`atomic_write_text`'s `os.replace`/`tempfile` calls) and
is only ever imported by write-owning sibling packages (`chat_history/`,
`gallery_store/`, `train_store/`, …) — never by `observatory/`, `api/`, or `runtime/` —
so it is a sibling in every sense that matters even though its path doesn't say so.

### What counts as a forbidden mutation

`_scan_ast_for_mutation` flags, as actual executed operations:

- **(a) Write-mode `open()`** — `open(..., 'w'/'a'/'x'/'+')` or `x.open('w'...)`. The
  mutating flags are `_WRITE_MODE_FLAGS = set("waxWAX+")`. Only `'r'` / `'rb'` are allowed.
- **(b) Mutating module APIs** — the `os` removal/rename family
  (`_FORBIDDEN_CALL_ATTRS`: `os.remove`, `os.rename`, `os.unlink`, `os.rmdir`,
  `os.replace`, `os.mkdir`, `os.makedirs`, `os.symlink`) and **any** `shutil.*` call
  except `shutil.which` (`_READONLY_SHUTIL_ATTRS = {"which"}` — a pinned exemption:
  `which` only reads `$PATH`, mutates nothing, and is the only PATHEXT-aware way to
  find a CLI on Windows).
- **(c) Path-style write mutators** — method names in `_FORBIDDEN_METHOD_NAMES`:
  `write_text`, `write_bytes`, `rmtree`, `rmdir`. (Generic names like `replace`/`rename`
  are *excluded* on purpose — `str.replace`/`datetime.replace` are legitimate; real
  filesystem renames are caught by the `os.*` rule in (b).)

Unlike the pre-refactor version, `runtime/guard.py`'s scan no longer inspects
privileged-tmux string tokens (`send-keys`/`kill-pane`) — the allowlisted write surface
now expresses its writes purely through `ptyd_client`/`holo_terminal` calls (HTTP to
ptyd), so the guard's job is exactly the filesystem-mutation checks above.

### The one allowlisted write surface

`observatory/actions.py` is the module the rest of the package treats as the **ONLY**
place permitted to drive a pane (type into it / kill it) — it performs zero filesystem
writes itself (every "write" is an HTTP call to ptyd via `observatory/ptyd_client.py`),
so it passes the same read-only AST scan as everything else in `observatory/`.

All write endpoints (`/api/pane/{addr}/send`, `/close`, `/stop`, `/api/terminal/new`,
`/api/local_agent/*`, `/api/shell/open_paste` — now in `api/pane_actions.py`) lazily
`from observatory import actions` and delegate — the route handlers themselves contain no
filesystem mutation, so the self-check stays green.

### Why siblings live OUTSIDE the scan

`_runtime_sources` scans **only** `app.py` + `observatory/**` + `api/**` + `runtime/**`.
The sibling packages — `crew/`, `llm_lab/`, `voice/`, `gallery_store/`, `train_store/`,
`conveyor_engine/`, `chat_history/`, `tool_calls/`, `code_history/`, `recorder/`,
`common/`, `operator_settings/`, `loop_engine/` — are **not** scanned, by design — they
are allowed to write files and spawn processes (crew orchestration drives agents, the lab
runs a `llama-server` subprocess and writes transcripts, gallery_store mutates media files,
chat_history/train_store/conveyor_engine own their own atomic writes via `common/atomic.py`).
They are kept as siblings precisely so the observer's read-only proof holds while still
letting the app host genuinely mutating features. `app.py`/`api/*.py` only ever *import +
mount/delegate* to them with a plain `include_router` / lazy import — no forbidden
mutation crosses into the scanned tree. See §6.

> Net guarantee: an unsafe build of the observer core literally cannot boot. The only
> mutation path that crosses INTO the scanned tree is `observatory/actions.py`'s HTTP
> calls to ptyd (never a filesystem write); every real file write happens in a
> deliberately-quarantined sibling package.

---

## 3. Process / port map

Everything binds **`127.0.0.1` only** — the WebSocket runs commands in a real PTY, an RCE
surface if ever exposed. All ports are environment-overridable.

| Process | Port (default) | Env var | Owns | Survives observatory restart? |
|---|---|---|---|---|
| **agent_observatory** (FastAPI / uvicorn) | **8131** | `OBSERVATORY_PORT` (`config.PORT`) | The dashboard: pages, JSON API, board WS `/ws`, PTY relay `/ws/{sid}`, the gated write surface. Stateless w.r.t. PTYs. | n/a (this is the process being restarted) |
| **ptyd** (PTY daemon, separate process) | **8132** | `PTYD_PORT` / `config.PTYD_BASE` (`http://127.0.0.1:8132`) | The actual PTYs (`pty.fork()`), the per-session ring buffers, spawn/input/resize/kill, and the `/attach/{id}` live stream. | **Yes** — agents keep running across an observatory restart because ptyd is a distinct long-lived process. `PTYD_MAX_SESSIONS=96` cap (suite default). |
| **llama-server** (LLM Lab backend) | **8090** | `llm_lab/config.py` (`port: 8090`) | A `llama-server` child loaded with a GGUF model, OpenAI-compatible. Started/stopped on demand by `llm_lab/server_ctl.py` (tracked subprocess, no systemd). | Independent; owned by the Lab sibling, not the observer. |
| **LiteLLM** (local-LLM proxy) | **4000** | `config.LOCAL_LLM_BASE_URL` (`http://localhost:4000`) | Anthropic-compatible front for the local stack: routes the claude harness's `ANTHROPIC_BASE_URL` → llama-server. Used by `/api/local_agent/*` spawns. Lives under `../local_llm/`. | Independent / external. |

Notes:

- **observatory ⇄ ptyd URLs.** HTTP reads use `config.PTYD_BASE`; the live relay uses
  `config.PTYD_WS_BASE` (`ws://127.0.0.1:8132`, derived from `PTYD_BASE`). The ptyd HTTP
  API surface (from `observatory/ptyd_client.py`): `GET /sessions`,
  `GET /sessions/{id}/snapshot`, `POST /sessions` (spawn), `POST /sessions/{id}/input`
  (write), `POST /sessions/{id}/resize`, `DELETE /sessions/{id}`, and the WS `/attach/{id}`.
- **Historical drift.** Older notes mention `8011` (an early observatory) and the
  standalone `pty_terminal/` sandbox has its own pair, now `8121/8122`. The **as-built
  suite** uses **8131 / 8132**.
- **No `80xx` ports.** Notes written for an earlier version name `80xx` ports. The suite owns
  the `81xx` namespace and must never bind or dial an `80xx` one; `suite_control/ports.py`
  refuses to start if the resolved configuration names one.
- **Local LLM stack must already be up.** `/api/local_agent/lab` returns 409 if the Lab has
  no model loaded; the spawns assume LiteLLM :4000 → llama-server :8090 are running.

---

## 4. Full endpoint reference

130 route decorators + 1 middleware, spread across `app.py` (8 routes + the middleware —
the ones that never got a dedicated `api/` module) and 17 route modules under `api/`.
Every path below was `grep`-verified against the decorator in its named file. All read
paths are read-only; the write paths delegate to `observatory/actions.py` (the
allowlisted surface) or to a sibling package.

### Middleware

| Method | Path | Purpose |
|---|---|---|
| `middleware("http")` | `_no_stale_static` (`app.py`) | Sets `Cache-Control` on `/static/*`: `public, max-age=31536000, immutable` when the URL carries a `?v=<mtime>` cache-bust token, else `no-cache, must-revalidate` (prevents a stale cached `app.js` → blank page). |

### Pages (Jinja2 HTML) — `api/pages.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | **LIVE** — classic text-mirror of every open pane (list + big terminal + write box). |
| GET | `/live_text` | Alias of `/` (explicit text-mirror fallback). |
| GET | `/live_pty` | **NEW UI** — grid of real xterm.js terminals, one per ptyd session, each attached to the live PTY stream over `/ws/{sid}`. Full ANSI/alt-screen fidelity. |
| GET | `/gallery` | CLI Gallery: terminal-agent media sets and bot-target assignments. |
| GET | `/gcg-gallery` | GCG Gallery: HologramChat avatar heads, meshes, and preview images. |
| GET | `/gallery_legacy` | Legacy alias retained for old browser tabs. |
| GET | `/talk` | **HoloChat** — one selected live coding-agent session as a face-to-face: state-driven robot head that speaks the agent's replies (browser TTS), type-to-send, big red Esc STOP. |
| GET | `/plan`, `/plan/{slug}` | **410 tombstone** for the retired `/plan` review desk (deliberate, test-guarded — a 410 is not a dead route). |
| GET | `/closed` | **CLOSED** — archive board: units with no live terminal (workflows). |
| GET | `/settings` | Operator settings page. |

The **CREW** page (`GET /crew`) lives in `api/crew.py`, not `api/pages.py` (it needs the
same crew-package imports as the rest of that router). The GCG avatar-head catalog page
data (`/api/gcg-gallery/heads`, `/api/talk/heads`, `/head_animator/{path}`) lives in
`api/gcg_gallery.py`, alongside `/api/gallery/holochat-avatars` in `api/gallery.py`.

> **Removed pre-ARCH** (not part of this refactor, but load-bearing history for anyone
> who remembers it): the old pair-session `/session/{unit_id}` detail page and the
> `/api/sessions`, `/api/sessions/{unit_id}` board-payload endpoints no longer exist —
> stripped in commit `d89b3b7` ("strip dead pair-board UI, repoint closed transcript to
> workflows"). The board is workflow-only now (`/api/workflows*`, below).

### Terminals / panes (read-only) — `api/pane_live.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/terminals` | LIVE page data: every open pane (agent + shell), enriched with `state` (PROCESSING/IDLE/WAITING from `PaneState`), `since_s`, `finished_s`, `talk_kind` (transcript-proven claude/codex), and any cross-referenced pair metadata. |
| GET | `/api/pane/{addr}` | On-demand fresh capture of a pane: `{addr, lines}`. `?lines=N` (≤2000), `?scrollback=M` (≤5000) for the large view. `addr` may be an address or a `%N` pane_id. |
| GET | `/api/pane/{addr}/changes` | Read-only git changes **scoped to this session**: which files the agent edited (from its own transcript) + a git diff/status restricted to those paths. `scoped=False` for Codex / when no edits attributable. |
| GET | `/api/pane/{addr}/tool_calls` | This pane's stored tool-call log: `{addr, chat_id, calls:[{ts,tool,target,status}, …]}`. |
| GET | `/api/pane/{addr}/code_history` | This pane's stored code-change log: `{addr, chat_id, markdown}`. |
| GET | `/api/pane/{addr}/prompt` | Parse the on-screen numbered choice menu so the UI can offer clickable options: `{asking, options, current, multi, submit}`. |
| GET | `/api/closed/session_history/{session_id}` | A CLOSED pane's parsed history: no `kind` → `{ok, session_id, chat_ids, kinds, has_history}`; with `?kind=` → that kind's parsed content. |

### Session log / transcript (History view, read-only) — `api/pane_live.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/session_log/{addr}` | History feed: resolve the pane to its agent transcript (screen-scraped per kind), reflowed full-width; falls back to the rendered visible screen / RAM accumulator for shells. `?tail=N`, `?tools=0`. |
| GET | `/api/session_log/{addr}/latest_reply` | The **complete** latest assistant reply for TTS (HoloChat voice-out): all assistant text after the last user message, tool blocks stripped. Returns `{addr, role, text, hash, complete, source}`; `complete` is True when the pane isn't actively working. |

### Write surface — send / spawn / stop / close (gated) — `api/pane_actions.py`

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/pane/{addr}/send` | **Write.** Body `{session_id?, pane_id?, text?, key?, enter?, keys?}`. The one PTY-write route; delegates to `observatory/actions.py`. 200 sent / 409 refused / 400 bad input. |
| POST | `/api/pane/{addr}/close` | **Destructive.** Body `{pane_id?}` (or path `addr`). Kills a ptyd session after an existence gate. 200 / 409 / 500. |
| POST | `/api/pane/{addr}/stop` | **Server-gated stop.** Body `{pane_id?, hard?}`. Recomputes PROCESSING server-side and sends Esc / Ctrl-C atomically only if still working (closes the TOCTOU window for the destructive Ctrl-C). `{ok, stopped, processing}`. 200 / 409 / 500. |
| POST | `/api/terminal/new` | **Spawn.** Body `{agent: "claude"\|"codex", split?}`. Runs only the configured open tool, never registers into a pair. 200 / 400 / 500. |
| GET | `/api/local_agent/models` | List local-LLM claude variants the operator can spawn (from `config.LOCAL_AGENT_VARIANTS`). Read-only. |
| POST | `/api/local_agent/new` | Spawn the claude harness driven by a **local LLM**. Body `{model}` (a key from `LOCAL_AGENT_VARIANTS`). Server injects `ANTHROPIC_BASE_URL/AUTH_TOKEN/MODEL` (LiteLLM → llama.cpp). Opt-in; never a crew default. 200 / 400 / 500. |
| POST | `/api/local_agent/lab` | Spawn the claude harness bound to the model the **Lab currently has loaded** — model resolved server-side (no client-supplied model/env). 409 if no model loaded; 200 / 400 / 500. |
| POST | `/api/shell/open_paste` | Open a shell pane and type a **server-approved preset** command into it **without Enter** (human reviews + runs). Body `{preset}` — key only, never command text. 200 / 400 / 500. |

### Crew orchestration (→ `crew/` sibling) — `api/crew.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/crew` | CREW page: pick robots, assign roles, Send-Pair, watch the orchestration. |
| GET | `/api/crew/presets` | Available crew presets (`crew.presets.PRESETS`) + default. |
| GET | `/api/crew/roster` | Available robots (`get_registry().roster`). |
| GET | `/api/crew/briefing-files` | `*.md` files attachable as a role's custom brief (path-contained). |
| GET | `/api/crew/prompt_boxes` | All crew-engine prompt boxes: per preset, per role slot, body + both default sources. **Must be routed above `/api/crew/{crew_id}`** or that path param would eat "prompt_boxes". |
| POST | `/api/crew/prompt_boxes` | Save ONE box: `{preset, role, body}`. |
| GET | `/api/crew` | List crew states. |
| POST | `/api/crew` | Create a crew (preset, goal, assignments, engine, target_repo, base_ref, briefings; or spawn-per-role `spawn`/`runtime`). |
| POST | `/api/crew/{crew_id}/send_pair` | Send-pair / brief the crew. |
| GET | `/api/crew/{crew_id}` | One crew: state + `aboard`/`missing` + `log_tail`. |
| POST | `/api/crew/{crew_id}/abort` | Abort a running crew. |
| POST | `/api/crew/{crew_id}/resume` | Resume a BLOCKED crew — flip it back to running and re-drive the engine from the role that stalled. |
| POST | `/api/crew/{crew_id}/close` | Close (kill) a FINISHED crew's agent panes; refuses a still-running crew. |
| POST | `/api/crew/{crew_id}/nudge` | Send a free-text nudge to one role. |

### Holy Center (→ `crew/`/local-chat sibling) — `api/holy.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/holy/lanes` | The two Holy Center operator lanes: `planning_enabled` / `crew_sending_enabled`. |
| GET | `/api/holy/system-prompt` | Read the active idea-baker prompt (local override or built-in default). |
| GET | `/api/holy/system-prompt/default` | Read the immutable built-in idea-baker prompt for the "Load default" action. |
| PUT | `/api/holy/system-prompt/default` | Replace the active saved prompt with the immutable built-in default. |
| PUT | `/api/holy/system-prompt` | Persist the active local override; never modifies the built-in default. |
| POST | `/api/holy/chat` | Persona-wired local chat WITH the allowlisted `/talk` tool loop. |

### Crew Train (→ `train_store`/`conveyor_engine` siblings) — `api/train.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/train` | Crew Train board: 5 columns, drag-and-drop spec cards. |
| GET | `/api/train/state` | Full board state: cards (sorted), board flags, launch-sequence config, current run. |
| POST | `/api/train/calibration/clear` | Dismiss the current departure calibration error. |
| POST | `/api/train/maiden_played` | Mark the maiden-departure banner video as played — ONCE EVER, server-enforced. |
| GET/POST | `/api/train/settings` | The T3 auto-feed + T5 merge/push toggles' state (`{"autofeed": bool}` / `{"merge_on_pass": bool}`). |
| GET | `/api/train/agent_config` | Read-only role-defaults + per-agent switch surface for Settings display. |
| POST | `/api/train/agent_config/role_defaults` | Save operator-edited per-role loadout defaults. |
| POST | `/api/train/calibrate/{agent}` | Calibrate one agent's real `/model` + `/effort` switch surface and store it. |
| GET/POST | `/api/train/prompts` | The three editable role-briefing bodies (CO/AU/SU) + default sources; partial `{co?, au?, su?}` save ok. |
| GET | `/api/train/card/{slug}` | One card's full detail plus its latest run's meta (status/verdict). |
| POST | `/api/train/card` | Mint a new spec card in DESIGNING (title + optional spec/spec_file/roles). |
| POST | `/api/train/card/{slug}/update` | Patch a card's editable fields (title/spec/spec_file/loadout/track/repo_path/sealed/verdict/merge_hash/crew_id). |
| POST | `/api/train/card/{slug}/move` | Drag a card to a column at a position (status + order index). |
| POST | `/api/train/stop` | **⏹ STOP** the active train run: halt the loop, Esc + tell its panes, free the card. |
| POST | `/api/train/card/{slug}/delete` | Remove a card from the board. |
| GET | `/train_history` | Deep-link redirect: the Train History browser now lives on `/closed`'s tab strip. |
| GET | `/api/train/history` | Every train run's meta, newest-first. |
| GET | `/api/train/history/{run_id}` | One run's meta + log text + raw `run.json`. 400 malformed id, 404 missing. |

Every handler here **validates + delegates**: the actual filesystem mutation lives in
the `train_store`/`conveyor_engine` siblings, never in `api/train.py` itself — that
separation is what keeps this module green under the widened (A1) self-check scan.

### Service self-control — `api/system.py`

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/ui/restart` | Restart this loopback UI via the fixed package launcher (`restart_observatory.sh`), forked so the child survives the port cleanup. 200 / 500. |

### Self-update — `api/update.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/update/status` | Current/remote commit, behind/ahead, dirty/diverged — never blocks on the network. |
| POST | `/api/update/run` | Start the safe-update pipeline (pull + deps resync + restart) in a detached helper — **button-only**, never scheduled. |

### LLM Lab (→ `llm_lab/` sibling)

| Method | Path | Purpose |
|---|---|---|
| — | `/lab`, `/api/lab/*` | Mounted via `app.include_router(lab_router)` at startup (wrapped so a Lab import failure can't abort the observer). All Lab subprocess (llama-server) + transcript-write code lives under `llm_lab/`, outside the scan. |

### Gallery editor write surface (→ `gallery_store/` sibling) — `api/gallery.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/gallery/state` | Schema-v2 media sets, target assignments, pending preview, and inbox. |
| GET | `/api/gallery/holochat-avatars` | Read-only HoloChat avatar catalog for the Gallery page. |
| POST | `/api/gallery/inbox` | Add a dropped/downloaded file to the inbox (raw body bytes, `?name=`). |
| DELETE | `/api/gallery/inbox/{name:path}` | Remove an inbox file. |
| GET | `/api/gallery/inbox/{inbox_id}/content` | Preview validated inbox media without exposing the data directory as static. |
| POST | `/api/gallery/sets`, `/api/gallery/sets/{set_id}/stage`, `/api/gallery/sets/{set_id}/commit` | Create / stage / commit a media set. |
| POST | `/api/gallery/assignments/stage`, `/api/gallery/assignments/commit` | Stage / commit a target's set assignment. |
| POST | `/api/gallery/discard-all` | Discard every pending staged change. |
| POST | `/api/gallery/import/scan`, `/api/gallery/import/commit` | Legacy-video import scan (dry run) / commit. |
| POST | `/api/gallery/stage` | Stage an inbox item for a slot (pending; live slot unchanged until save). |
| POST | `/api/gallery/commit` | Save one staged slot — the only call that changes what the Gallery shows. |
| POST | `/api/gallery/commit_all` | Save all staged slots. |
| POST | `/api/gallery/discard` | Discard one staged slot. |
| POST | `/api/gallery/export` | Copy a live slot's current media back into the inbox. |
| GET/PUT | `/api/gallery/bindings` | Read / save terminal-to-target bindings (`operator_settings.yaml`). |
| PUT | `/api/gallery/runtime-map` | Save which runtimes auto-target each bot card (machine-local YAML). |
| POST | `/api/gallery/targets` | Stage creation of a new bot target with a generated slug ID. |
| PATCH | `/api/gallery/targets/{target_id}` | Stage a label rename or set assignment for an existing target. |
| DELETE | `/api/gallery/targets/{target_id}` | Stage deletion of a bot target (refused if it has a YAML terminal binding). |
| POST | `/api/gallery/targets/commit` | Commit all staged target changes (creates, renames, deletions, set assignments). |

> All gallery handlers delegate to `gallery_store.store.*`/`operator_settings`; none
> performs a filesystem mutation itself, so the observer core stays read-only.

### GCG avatar heads (→ `head_animator`/`gallery_store` siblings) — `api/gcg_gallery.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/gcg-gallery/heads` | Read-only HologramChat/GCG avatar catalog. |
| POST | `/api/gcg-gallery/heads/{slug}/asset` | Upload a GCG avatar mesh or preview image. |
| POST | `/api/gcg-gallery/heads/{slug}/voice` | Assign (or clear) a head's voice for one engine: `{"engine": kokoro\|chatterbox, "id": …}`. |
| POST | `/api/gcg-gallery/targets/{target_id}/head/{slug}` | Persist the leading/default HologramChat head for a target. |
| GET | `/api/talk/heads` | List selectable Local-LLM heads from `head_animator/heads/`. |
| GET | `/head_animator/{path:path}` | Serve bundled LumenCore avatar assets under `head_animator/` only. |

### Local image picker / filesystem (read-only) — `api/fs.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/fs/list` | Folders + the newest image inside `?dir=` (clamped to the `$HOME` tree). Powers the photo picker. |
| GET | `/api/fs/image` | Serve a single image file for the picker preview (`$HOME` tree only, 403/404 otherwise). |

### Research corpus (read-write, jailed to configured roots) — `api/research.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/research` | Research page: browse + read the project's research `.md` files. |
| GET | `/api/research/tree` | Grouped listing of every research `.md` file across the configured roots. |
| GET | `/api/research/file` | Return the text of one research `.md` file. 403 on any path that escapes the jail. |
| POST | `/api/research/file` | Save edited text back to one research `.md` file (edit-existing only — no path creation). |
| POST | `/api/research/delete` | Delete a research folder (recursively) or a single text file; jailed. |
| POST | `/api/research/upload` | Drag-drop upload into `Research_main/` (hand-rolled multipart parser, preserved verbatim from `app.py`). |

### Voice status (read-only, → `voice/` sibling probes) — `api/voice.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/voice/status` | Which external voice-in tools are missing (PATH scan + sub-second HTTP probes, zero subprocess/writes). Powers the HoloChat installer badge. |

### Chat History panel (→ `chat_history/` sibling) — `api/chat_history.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/chat_history` | Newest-first metadata for the most recent chat-history files (cap 20). |
| GET | `/api/chat_history/{chat_id}` | Full markdown + parsed turns for one chat (preview / inject source). 404 if unknown. |
| POST | `/api/chat_history/{chat_id}/inject` | Inject a past chat into a LIVE pane's input box for the operator to review + submit. |
| DELETE | `/api/chat_history/{chat_id}` | Delete a chat-history file. Refused (409) while the chat's pane is still LIVE. |
| PATCH | `/api/chat_history/{chat_id}` | Set (or clear) a chat's operator display name (label only, never content). |

### Pane recordings (→ `recorder/` sibling) — `api/recordings.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/recordings` | All pane recordings' meta, newest first, each flagged open/closed. |
| GET | `/recordings/{sid}` | Server-rendered minimal page for one recording (pty-parsed transcript if parseable). |

### Workflows (read-only) — `api/workflows.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/workflows` | Workflow units only: `{units:[…]}`. |
| GET | `/api/workflows/{unit_id}` | One workflow unit + its agents: `{unit, agents:[…]}`. |

> **The workflow board is currently dormant.** `observatory/snapshot.py`'s
> `build_snapshot()` unconditionally `return {}` — the legacy workflow board parsed
> Claude Code's on-disk `~/.claude/projects` journals (an agent-folder read with no
> terminal equivalent) and was retired. `runtime/loops.py`
> still calls it every poll tick, so `_board.units` is always empty: both routes
> above always answer `{"units": []}` / `{"unit": null, "agents": []}`, and the `/ws`
> snapshot below is always `{"units":[]}`. The parsers
> (`normalize.discover_workflows`/`snapshot._build_workflow`) remain in the tree,
> uncalled, for an operator who wants to opt the journal board back in explicitly.

### WebSockets — `api/ws.py`

| Method | Path | Purpose |
|---|---|---|
| WS | `/ws` | **Board delta socket.** On connect: full `{"type":"snapshot","units":[…]}` (currently always empty — see the workflow-board note above) → then `{"type":"upsert"\|"remove","id","payload"}` deltas pushed by the poller. Client never sends; the read loop only detects disconnect. |
| WS | `/ws/{sid}` | **Live PTY relay.** Bridges the browser socket to ptyd's `/attach/{sid}` both directions (keystrokes/resize up, output down). Gate-on-connect: refuse unless the session currently exists in ptyd. |

### Loose ends still in `app.py`

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/asset_v` | The current frontend build token — the UPDATE BEACON's server side (`{ok, v}`). |
| GET/POST | `/api/settings` | Operator settings snapshot / save (delegates to `operator_settings`). |
| GET | `/api/loop_engine` | Current loop-engine settings + the effective watched live panes. |
| POST | `/api/loop_engine/pane/{pane_id}` | Toggle one live pane's keep-alive enrollment (CAS `revision`). |
| GET/POST | `/api/loop_engine/rules` | The loop-engine's defined rule list / apply one operator edit to a rule. |
| GET | `/api/health` | `{ok, generated_at, now, pairs, workflows, live_panes, ws_clients, poll_s}`. Also feeds the footer health strip and is the supervisor's deploy probe. `pairs`/`workflows` are counted from `_board.units`, which is always empty (see the workflow-board note in §4's Workflows section), so both currently always read `0`. |

---

## 5. Lifespan / background tasks

The app uses an `asynccontextmanager` lifespan (`_lifespan`) instead of deprecated
`@app.on_event` hooks. `_lifespan` **stays in `app.py`** (the A4 card deliberately left
it there — it is the ASGI app's own wiring). Task handles are held in
`runtime.state._tasks` (re-exported as `app._tasks`) so shutdown can cancel them cleanly.

**On startup**, `_lifespan`:

1. Re-runs `runtime.guard._self_check_sources(_PKG_ROOT)` (belt-and-suspenders; it
   already ran at import). A violation here aborts startup.
2. Starts **five** background tasks, in this exact order (the order is load-bearing —
   the poller must populate `_board` before anything downstream reads it):
   - **`_poller_loop()`** (`runtime/loops.py`) — every `config.HOLO_TERMINAL_POLL_S`
     (**10.0 s**): rebuild the snapshot, diff against the held board, broadcast deltas
     to all `/ws` clients. Primes the board once immediately so the first client gets
     data. The heavy work (`build_snapshot`, the history refresh) runs off the event
     loop via `asyncio.to_thread`; `_build_snapshot_safe` degrades to keeping the
     previous board on a catastrophic failure.
   - **`_chat_history_archiver_loop()`** (`runtime/loops.py`) — every
     `config.CHAT_HISTORY_ARCHIVE_INTERVAL_S` (≥2s, default 8s): sweeps every live
     stable-history agent pane's rendered screen through its per-kind parser into
     `chat_history`, so a turn that finishes while the pane is never opened in the UI
     still gets archived. A per-pane change-watcher (`_archive_watch`) skips any pane
     whose captured screen is byte-identical to the last sweep (the fix for a 555 MB
     chat-file feedback loop).
   - **`_crew_autoresume()`** (`runtime/loops.py`) — runs ONCE at boot: reconstructs
     each still-running crew's registry/abort/close/UI bindings. **Never auto-drives**
     an engine — the operator runs send_pair manually when they judge it safe (an obs
     restart used to orphan live crews; this fixed the reconstruction half without
     reintroducing the "keystrokes into a live pane at boot" risk).
   - **`loop_engine_runner.supervisor_loop(gather_panes)`** — the loop-engine's own
     keep-alive supervisor, handed `runtime.loops.gather_panes` (the live-pane view,
     including the ownership guard that excludes crew/train-owned panes).
   - **`conveyor_engine.autofeed.autofeed_loop()`** — the Crew Train's own supervisor,
     toggle-armed (`crew_train.autofeed`, default OFF, read per-tick so the Settings
     checkbox needs no restart). Departs 🚉 ON RAILS cards by itself when armed.

**On shutdown**, `_lifespan`:

1. Best-effort `from crew import get_registry; await get_registry().shutdown()` — stops any
   running crew engines first, so no final keystroke lands in a live pane.
2. Cancels and awaits every task in `_tasks`, then clears the list.

**Lifetime singletons** (`runtime/state.py`, re-exported as `app._board` /
`app._pane_state` / `app._session_store` / `app.templates` / `app._asset_v`): must
persist across polls, so the reconnection fast-path and the IDLE heuristic accumulate
state. `_pane_state` (`holo_terminal.PaneState`, per-pane tail-hash + last-change/
finished timestamps, self-bounding in RAM) has its prompt-submitted hook wired up right
beside its construction in `runtime/state.py` — separating the hook from the singleton
would silently stop prompt-mark recording. The `Board` object holds the latest
`dict[id → UnitOfWork]`, the `generated_at` stamp, and the set of connected WS clients
(dead sockets are dropped on broadcast).

---

## 6. The sibling-package pattern

The observer core is `app.py` + `api/` + `runtime/` + `observatory/`. Anything that
legitimately needs to **write files or spawn processes** is factored into a **sibling
package** that lives *next to* these (not under them), so the §2 read-only self-check —
which scans only `app.py` + `observatory/**` + `api/**` + `runtime/**` — never sees it.

```
agent_observatory/
├── app.py                 ← scanned: mounts every router, the lifespan, a handful of loose routes
├── api/                   ← scanned: routes grouped by noun (train.py, crew.py, gallery.py, pane_live.py, …)
├── runtime/               ← scanned: guard.py (the self-check itself) · state.py (lifetime singletons)
│                              · loops.py (poller / archiver / crew-boot-autoresume)
├── observatory/           ← scanned: actions.py (the ONE allowlisted write path — HTTP to ptyd, never
│   │                            a filesystem write) · holo_terminal.py (ptyd-backed read adapter)
│   │                            · ptyd_client.py · snapshot.py · normalize.py · transcript*.py · config.py · …
├── common/                ← SIBLING (unscanned despite the flat path): atomic.py (the one atomic-write
│                              primitive), codex_service.py, popups.py, repo_path.py, … — imported by the
│                              write-owning siblings below; in the scanned tree only by observatory/actions.py
│                              (codex_service, popups), the one allowlisted write path
├── crew/                  ← SIBLING (unscanned): multi-agent orchestration engine
├── llm_lab/               ← SIBLING (unscanned): llama-server lifecycle + chat proxy + transcripts
├── voice/                 ← SIBLING (unscanned): STT/TTS sidecars (stt_sidecar, tts_kokoro)
├── gallery_store/         ← SIBLING (unscanned): holo-media editor file mutations
├── train_store.py · conveyor_engine/ · train/  ← SIBLING (unscanned): Crew Train card store, the
│                              train's own auto-feed supervisor loop, role prompts + per-agent config
├── chat_history/ · tool_calls/ · code_history/ · recorder/  ← SIBLINGS (unscanned): the archive stores
│                              the background loops sync into
├── operator_settings/ · loop_engine/  ← SIBLINGS (unscanned): operator config store + the keep-alive
│                              nudge engine
├── attachment_store/ · Local_AI_Chat/  ← SIBLINGS (unscanned): images attached to agent turns · the
│                              Holy Center idea-baker
└── heads/ · head_animator/  ← SIBLINGS (unscanned): the HologramChat desktop app · the 3D talking
                               heads and their avatar pages
```

**How `app.py`/`api/*.py` mount / call each sibling — always with a plain import, never a
forbidden mutation in the scanned tree:**

- **`crew/`** — `api/crew.py` route handlers do **no** file writes; they lazily
  `from crew import get_registry` (and `presets`/`manifest`/`sensing`/`models`) and
  delegate. The crew engine drives agents **only through `observatory.actions`**, so the
  self-check is unaffected. Lifespan shutdown also calls `get_registry().shutdown()`.
- **`llm_lab/`** — mounted at startup as a router:
  `from llm_lab.router import lab_router; app.include_router(lab_router)` (wrapped in
  try/except so a Lab import problem never aborts the observer — the ONLY router mounted
  this way; every core `api/*` router mounts unconditionally, since a silently-skipped
  core router is a live service missing routes). It exposes `/lab` +
  `/api/lab/*` and owns its own `llama-server` subprocess + transcript writes.
  `/api/local_agent/lab` reads the Lab's loaded-model id via `llm_lab.server_ctl` +
  `llm_lab.router._cfg`, but the **spawn** itself goes through `observatory.actions`.
- **`voice/`** — the observer only *probes* it read-only via `api/voice.py` +
  `observatory/voice_status.py` (PATH scan + HTTP probes) at `/api/voice/status`. The
  actual STT/TTS sidecars run as separate processes outside the observer (off by default).
- **`gallery_store/`** — every `/api/gallery/*` handler (`api/gallery.py`) lazily
  `from gallery_store import store as gstore` and delegates the file mutation; the handler
  itself never mutates the filesystem.
- **`train_store/`/`conveyor_engine/`** — every `/api/train/*` handler (`api/train.py`)
  validates then delegates; the card store and the conveyor's own auto-feed supervisor
  loop own every write. `conveyor_engine/` is a sibling TRAIN package, deliberately never
  imported by `crew/` (documented policy — the two orchestrators must not couple).
- **`chat_history/`/`tool_calls/`/`code_history/`/`recorder/`** — the background archiver
  (`runtime/loops.py`) and the on-view read handlers (`api/pane_live.py`,
  `api/chat_history.py`, `api/recordings.py`) call into these siblings for every write;
  none of the scanned modules writes directly.

The pattern is uniform: **the scanned tree imports and orchestrates; the unscanned siblings
hold every write/spawn.** That is what lets a single FastAPI app host genuinely mutating
features (crew, train, lab, gallery, chat history, spawn/close) while keeping a *provable*
read-only core.

# Managed Gallery Media

The saved source of truth is `gallery_store/data/gallery_manifest.json` (schema v2).
Committed bytes live only below `static/holo/library/<set-id>/`; manifest paths are
relative, containment checked, and content-addressed with SHA-256 metadata. Pending edits
live in `gallery_manifest.pending.json` and use revision checks, so stale saves return 409.

`PaneState` remains the only process-lifetime per-pane memory. Alongside raw sensing state
it holds `visual_state`, prompt/work timestamps, reasons, and a bounded visual history.
`/api/terminals` resolves the saved target assignment and media once on the server. Live,
Crew, and HoloChat render those fields and do not translate raw states independently.

Runtime rendering is photo first. A muted video is layered above its poster only after
`play()` succeeds; errors, stalls, autoplay rejection, missing video, and reduced-motion
all leave the photo visible.

## Migration and rollback

Run from `agent_observatory` with its environment on `PYTHONPATH`:

```bash
python -m gallery_store.importer scan
python -m gallery_store.importer archive                 # dry run
python -m gallery_store.importer archive --commit
python -m gallery_store.importer import --approve-audio-strip \
  --approve-robot3 --robot4-idle idle_vid.mp4
python -m gallery_store.importer rollback \
  gallery_store/data/archive/legacy-videos-<UTC>/inventory.json
```

The scan never mutates its source and excludes the exact trailing-space directory
`Do not use `. Robot 3 working/finished pairs and the Robot 4 idle choice require visual
review. Source audio also requires explicit strip approval. Rollback restores only paths
listed in the chosen inventory and verifies each hash; it never guesses destinations.
