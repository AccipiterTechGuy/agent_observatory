# Agent Observatory — Web Pages Reference

A page-by-page reference for the Agent Observatory web UI. Each section lists the
route + nav label, what the page shows and lets you do, the template + JS that drive
it, and the API/WS endpoints it polls or calls. Sourced from the real templates
(`templates/`), JS (`static/`), and route handlers (mostly `api/pages.py`, with
`/crew` in `api/crew.py` — see the "what moved in the ARCH refactor" note in
[architecture.md](architecture.md)).

All HTML routes are FastAPI `@pages_router.get(..., response_class=HTMLResponse)`
handlers in `api/pages.py` (`/crew` is the one exception, in `api/crew.py`; both
routers are mounted onto `app` in `app.py`) that render a Jinja template via
`templates.TemplateResponse`. Every template
is injected with `asset_v` (`_asset_v()`, a cache-busting `?v=` query appended to every
`/static/...` URL); page-specific values are noted per page.

---

## Read-only-with-gated-writes model

The observatory is a **read-only mirror** of running ptyd/PTY panes. It renders no
external/CDN assets (everything under `/static/` is local). The only state-changing
actions are a small, explicit set of **gated writes**, each its own POST endpoint:

- **Send keys / text** — `POST /api/pane/{addr}/send` (a typed line, or one allowlisted
  key: `enter`, `escape`, `up`, `down`, `left`, `right`, `space`, `ctrl-c`).
- **Spawn** — `POST /api/terminal/new` (new Claude/Codex/bash/python/top pane) and
  `POST /api/local_agent/new` (a Claude harness driven by a local LLM).
- **Stop (soft interrupt)** — `POST /api/pane/{addr}/stop` (sends Esc; the big red STOP).
- **Close (kill)** — `POST /api/pane/{addr}/close` (destructive).
- **Restart UI** — `POST /api/ui/restart` (restarts the observatory service itself).
- **Crew writes** — `POST /api/crew`, `/api/crew/{id}/send_pair|abort|close|nudge`.

Reads (pane content, transcripts, terminal lists, states) are GETs and a broadcast
WebSocket. The server re-checks pane existence before honoring any send/close.

---

## Navigation map

Every page carries the same `.health` header with a `.nav` strip; the current page's
link has `class="nav-link active"`. The shared link set (in DOM order) is:

```
Current Live Sessions ( / )
Terminal Page         ( /live_pty )
Crew                  ( /crew )
Closed Sessions       ( /closed )
CLI Gallery           ( /gallery )
HGC Gallery           ( /gcg-gallery )
HologramChat          ( /talk )
LAB                   ( /lab )
Research              ( /research )
Settings              ( /settings )
```

Notes on the nav set:

- `/` (live.html) and `/live_pty` (live_pty.html) show the full nav **including
  Terminal Page**.
- The other pages omit the **Terminal Page** link (their nav goes Current Live Sessions →
  Crew Deck → Crew Train → Space Hub → GCF → Closed Sessions → CLI Gallery → HGC Gallery →
  HologramChat → LAB → Research → Settings; the order is `templates/_navbar.html`).
- **LAB** (`/lab`) is a separate sibling app (the LLM Lab) documented in
  [`../../llm_lab/README.md`](../../llm_lab/README.md). It is mounted via `include_router`
  and is intentionally outside the read-only self-check.
Two header widgets recur across pages:

- **⚙ Colors** — a theme/color panel stored in the browser's `localStorage`; the server
  writes nothing.
- **Restart UI** — wired by `obs_header.js` (or app.js) to `POST /api/ui/restart`; also
  polls `GET /api/health` for the header status.

The **LAB pill** (`#lab-indicator`) on `/` and `/live_pty` is driven by
`lab_indicator.js`, which polls `GET /api/lab/ping` to show whether a local model is
loaded in VRAM, and gates the **+ Local LLM** spawn button (`POST /api/local_agent/lab`
to discover the loaded model).

---

## `/` — Current Live Sessions (the board)

**Nav label:** Current Live Sessions · **Template:** `templates/live.html` ·
**JS:** `static/app.js` (`Observatory.startLive`) + `static/lab_indicator.js` ·
**Handler:** `live_page()` in `api/pages.py` (`@pages_router.get("/")`).
Also served verbatim at `/live_text` (`live_text_page()` → `live_page`), kept as the
text-mirror fallback to the xterm grid at `/live_pty`.

**What it shows / what you can do:**
The terminal-centric mirror of the ptyd panes. Layout is a left **term-list** (`#term-list`, every
open pane) and a large right **term-view** with one selected terminal's scrollback
(`#term-screen`). Header stats: `terminals`, `active`, and an `asking` count that appears
only when an agent is waiting on input.

- **Transcript filter** (`#tx-filter`): 💬 Conversation (messages only) vs ≡ All (incl.
  tool calls/results).
- **Pane state** chip + address shown per selection.
- **Composer** (`#composer`, shown only when the pane id exists): a text input + **Send ⏎**,
  plus a key grid — Enter, Esc, ↑ ↓ ← →, ␣ Space; **📷 photo** (single-click drops the
  newest image path into the input for review; double-click chooses a folder); **/exit**;
  and the destructive group **Ctrl-C** and **✕ close**.
- **Prompt bar** (`#prompt-bar`): when an agent is ASKING, its menu options render as
  buttons; clicking navigates the pane's selector and **⏎ Enter** confirms.
- **Big red STOP** (`#big-stop`): a soft interrupt (= Esc), armed/pulsing only while the
  selected claude/codex pane is PROCESSING; dim otherwise.
- **Spawn buttons** in the header: **+ Claude**, **+ Codex**, and a gated **+ Local LLM**.
- **Modified code** panel (`#changes`, below the terminal): a read-only `git diff` of the
  pane's cwd.

Template vars: `poll_s`, `live_pane_lines`, `live_pane_scrollback`, `asset_v`. JS is
started with `{paneLines, paneScrollback}`.

**Endpoints (poll/call):**
- `GET /api/terminals` — pane list + states + titles (poll ~3s, `refreshTerminals`).
- `GET /api/pane/{addr}?lines=…` — the focused terminal's screen (poll ~1.6s).
- `GET /api/pane/{addr}/prompt` — the ASKING menu options (poll ~1.6s).
- `GET /api/pane/{addr}/changes` — the modified-code git diff (poll ~4s).
- `GET /api/session_log/{addr}` — transcript (Conversation/All).
- `GET /api/fs/list`, `GET /api/fs/image` — the 📷 photo picker (folder list / newest image).
- `POST /api/pane/{addr}/send` — typed line or allowlisted key (gated write).
- `POST /api/pane/{addr}/stop` — the big-stop / Esc interrupt.
- `POST /api/pane/{addr}/close` — ✕ close (kill).
- `POST /api/terminal/new` — + Claude / + Codex spawn.
- `POST /api/local_agent/new` — + Local LLM spawn (gated by `lab_indicator.js`).
- `GET /api/lab/ping`, `POST /api/local_agent/lab` — LAB pill + Local LLM gating.
- `WS /ws` — broadcast snapshot stream (`{Ready:true}` then `{type:"snapshot", units:[…]}`).
- `GET /api/health`, `POST /api/ui/restart` — header status + Restart UI.

---

## `/live_pty` — Terminal Page (xterm.js PTY grid)

**Nav label:** Terminal Page · **Template:** `templates/live_pty.html` ·
**JS:** `static/pty_grid.js` (+ `obs_header.js`, `lab_indicator.js`, and the local
`vendor/xterm.js` + `vendor/addon-fit.js`) ·
**Handler:** `live_pty_page()` in `api/pages.py` (`@pages_router.get("/live_pty")`).

**What it shows / what you can do:**
A free-canvas grid of **real xterm.js terminals**, one tile per `ptyd` PTY session, each
attached to its live PTY stream over `WS /ws/{id}` — full ANSI / alt-screen fidelity,
**no tmux**. Each `.tile` is an absolutely-positioned, draggable, natively resizable
"window" with a header showing a 1-based panel **number** (shared `PaneNum`, reaped/compacted
so it matches the Crew + Live pages), an alive/dead dot, the name + kind, the **hex pane-id
chip** (`.sid`, always shown so every terminal is identifiable), and the pair badge (`.pair`,
shown only for pair sessions). Tile header buttons include a destructive close.

**Performance:** the grid lazy-attaches — only on-screen tiles open a WS (`IntersectionObserver`),
capped at `MAX_LIVE = 6` concurrent live canvases (offscreen tiles detach), since each is a
constantly-repainting full-screen TUI. On attach, the relay caps `ptyd`'s ring **replay** to the
last 128 KB (`ws_terminal_relay` trims the first frame) instead of replaying the whole ~2 MB ring —
so swapping pages doesn't dump tens of MB of ANSI at once.

- **Spawn cluster** in the header: **+ Claude**, **+ Codex**, **+ bash**, **+ python**,
  **+ top**, and the gated **+ Local LLM** (`.spawn-local`).
- **⊞ Arrange** — reset every pane to default size, packed from the top-left in order.
- **⚙ Colors**, **Restart UI**, and the **LAB pill** as on the board.
- Header stats: `terminals`, `live`.

Template vars: `poll_s`, `asset_v`. The mono grid keeps its own page-local CSS vars;
`app.css` supplies the shared header.

**Endpoints (poll/call):**
- `GET /api/terminals` — session list / states (drives the tiles).
- `GET /api/pane/{addr}` — pane metadata when needed.
- `WS /ws/{id}` — the per-session live PTY byte stream (xterm attaches here).
- `POST /api/terminal/new` — spawn (claude/codex/bash/python/top).
- `POST /api/pane/{id}/close` — per-tile close.
- `POST /api/pane/{id}/stop` — soft interrupt.
- `POST /api/local_agent/new` + `GET /api/lab/ping` + `POST /api/local_agent/lab` —
  + Local LLM (gated).
- `GET /api/health`, `POST /api/ui/restart` — via `obs_header.js`.

---

## `/crew` — Crew Deck (character select)

**Nav label:** Crew Deck (was "Crew" until 2026-11-11) · **Template:** `templates/crew.html` ·
**JS:** `static/crew.js` (+ `obs_header.js`, `pane_num.js`, `lab_indicator.js`, `vendor/xterm.js`, `vendor/addon-fit.js`) ·
**Handler:** `crew_page()` in `api/crew.py` (`@crew_router.get("/crew")`).

**What it shows / what you can do:**
A "character-select" screen for assembling a multi-agent crew on the **Crew Deck**. The header carries a
**spawn cluster** (`+ Claude`, `+ Codex`, `+ bash`, and the LAB-gated `+ Local LLM`) — the same
`POST /api/terminal/new` backend as the Terminal Page — so you can open new agents without
leaving the page. Three sections:

1. **Build controls** (`.crew-controls`): a **Scenario preset** picker, a **Goal** field,
   an optional **Target repo** (git worktree; blank = sandbox workspace), a set of role
   **slots** you fill by clicking a robot then a slot (✕ to remove, ✎ to customize a
   per-role brief), and the big **Send Pair** button.
2. **Roster** (`.crew-roster` / `#roster`): big robot photos (~4 across), each with a
   panel **number**, kind, role badge, pane-state, and its **hex pane id**; claimed bots are
   dimmed. The number comes from the shared `PaneNum` (`pane_num.js`) and the page **reaps**
   it against the full live set each poll, so a pane shows the **identical, gap-free number**
   here, on the Terminal Page, and in the Live list.
3. **Crews** (`#crews`): live pipelines — per-crew cards. The card **header** holds the status
   badge (running/done/aborted/forming), goal, the Abort/Close action, and — pushed to the right,
   no longer overlapping the log — the **node pipeline**: one small holo bot per role with its
   `#N` panel number, whose-turn highlight, and inline verdict pills (PASS/NEEDS_FIX/FAIL/BLOCKER).
   Below it, an **activity feed** with a **Transcript | Raw toggle** (`.logmode-btn`, sticky in
   `localStorage`, default Transcript): Transcript renders the parsed `log.md` as a role-colored
   chat thread with relative times + verdict pills; Raw is the append-only dump. Then the
   **embedded live agent terminals** (xterm tiles attached to each agent's PTY) — **typeable**:
   click a tile and type, Enter is sent straight to that agent (`onData → ws.send`).

**Finished-crew cleanup:** a done/aborted crew whose agent PTYs are **still alive** stays on this
page as a dashed card with a **Close agents (N)** button (`window.__crewClose` → `POST
/api/crew/{id}/close`). Auto-close is deliberately NOT done — you can inspect the panels first.
Once the agents are closed (or gone), the card drops on the next poll; fully-cleaned crews live on
the Closed Sessions history. Whether a finished crew still has live agents is computed against
`GET /api/terminals` (whose payload is `{terminals:[…]}` — read `.terminals`, not the bare object).

The crew route handlers do no file writes and pass no privileged token; they call into the
sibling `crew` package, which drives agents only through `observatory.actions`.

Template vars: `poll_s`, `asset_v`.

**Endpoints (poll/call):**
- `GET /api/crew/presets` — scenario presets (populates the preset select).
- `GET /api/crew/roster` — the robot roster.
- `GET /api/crew/briefing-files` — `*.md` files attachable as a role's custom brief.
- `GET /api/crew` — list of crews + states (poll).
- `GET /api/crew/{id}` — one crew's detail (pipeline + log_tail).
- `GET /api/terminals` — live pane set (poll): drives number-reaping + finished-crew live-agent detection.
- `POST /api/terminal/new` — header spawn buttons (claude/codex/bash).
- `POST /api/crew` — create a crew (preset, goal, assignments, target_repo, briefings).
- `POST /api/crew/{id}/send_pair` — kick off / brief the crew.
- `POST /api/crew/{id}/abort` — abort (`window.__crewAbort`).
- `POST /api/crew/{id}/close` — close a finished crew's agent panes (`window.__crewClose`, the **Close agents** button); `POST /api/crew/{id}/nudge` — nudge.
- `WS /ws/{id}` — the embedded per-agent xterm PTY streams.

---

## `/closed` — Closed Sessions (history / archive)

**Nav label:** Closed Sessions · **Template:** `templates/closed.html` ·
**JS:** `static/app.js` (`Observatory.startClosed`) + an inline crew-history script ·
**Handler:** `closed_page()` in `api/pages.py` (`@pages_router.get("/closed")`).

**What it shows / what you can do:**
A **read-only archive**. Top section **Crew Deck — history** (`#crew-history`, behind the
**👥 Crew History** tab): a left list of
**finished** crews (status done/aborted/blocked) with a status badge, preset, role order,
and goal; selecting one shows its `log_tail` in the right `<pre>`. Below, a **closed split**
over the board's workflow units (the board is workflow-only now — the old pair-session
archive was removed pre-ARCH): a left list of closed workflow units (live ones excluded)
and a center **transcript** with the same 💬 Conversation / ≡ All filter. Header stats:
`units`, `needs-fix`, `pairs`, `workflows`, plus a WS connection pill.

> The tab strip (`#crew-history` / Pane Recordings / Closed Sessions / Train History) has
> grown since this doc's last full pass; only the two tabs described here are covered —
> the others are out of this card's scope.
>
> **The 🗄️ Closed Sessions tab is currently always empty.** `observatory/snapshot.py`'s
> `build_snapshot()` unconditionally returns `{}` (the legacy workflow-journal board was
> retired — see [architecture.md](architecture.md#4-full-endpoint-reference)), so
> `GET /api/workflows` always answers `{"units": []}` and this tab has nothing to list.

Template vars: `poll_s`, `generated_at`, `asset_v`.

**Endpoints (poll/call):**
- `GET /api/workflows` — the closed-workflow-unit list (poll; `startClosed`).
- `GET /api/workflows/{unit_id}` — the selected unit's detail + transcript.
- `GET /api/terminals` — to exclude units that still have a live pane.
- `GET /api/crew` — finished crews (inline script, ~8s poll while nothing selected).
- `GET /api/crew/{id}` — selected crew's `log_tail`.
- `WS /ws` — the connection pill / snapshot stream.

---

## `/gallery` — Gallery (hologram bot showcase)

**Nav label:** Gallery · **Template:** `templates/gallery.html` ·
**JS:** `static/app.js` (`Observatory.startGallery`) ·
**Handler:** `gallery_page()` in `api/pages.py` (`@pages_router.get("/gallery")`).

**What it shows / what you can do:**
A **static showcase** of every holographic-bot **mode** (working, waiting, idle, long-idle,
finished, exited), each playing its clip in a `.holo-deck`. Unlike the board it is **not
connected to agents** — it reads no tmux/pane data. The page is `body.holo-body`; JS is
started with `{assetV}`. Header stat: `modes`. (The `/api/gallery/*` endpoints below back
an inbox/stage/commit workflow for managing the showcase art; the read path is
`GET /api/gallery/state`.)

**Endpoints (poll/call):**
- `GET /api/gallery/state` — the gallery's mode/asset state.
- `POST /api/gallery/inbox`, `DELETE /api/gallery/inbox/{name}` — manage incoming art.
- `POST /api/gallery/stage`, `/commit`, `/commit_all`, `/discard`, `/export` — the
  staging → commit workflow for showcase assets.
- `GET /api/gallery/bindings` — live terminals and current YAML terminal bindings (polled every 4 s by the Gallery UI).
- `PUT /api/gallery/bindings` — save `target_id → pane_id` bindings to `operator_settings.yaml`; revision-checked (409 on conflict).
- `POST /api/gallery/targets` — stage a new bot target (slug ID generated from label).
- `PATCH /api/gallery/targets/{target_id}` — stage a label rename or set assignment.
- `DELETE /api/gallery/targets/{target_id}` — stage deletion (refused if target has a terminal binding).
- `POST /api/gallery/targets/commit` — commit all staged target changes (creates, renames, deletions) to the manifest.
- `POST /api/gallery/assignments/stage`, `/commit` — kept as compatibility aliases for set-assignment operations.

---

## `/talk` — HologramChat desktop activation / setup / status

**Nav label:** HologramChat (the tab opens a small pop-up, **Heads** or **Station**, and the pick
activates the desktop app via `hologramchat://heads` or `hologramchat://station`;
`static/hologramchat_tab.js`, pictures in `static/hologramchat_pick/`) · **Template:** `templates/talk_station.html` ·
**JS:** inline activation/status script + `static/holy.js` (the local baker persona editor) ·
**Handler:** `talk_page()` in `api/pages.py` (`@pages_router.get("/talk")`).

HologramChat is the desktop app (`heads/`: floating heads + the Station). This page starts or
focuses it (**Open HologramChat Station**, **Show floating heads**), sets it up (**Set up** →
`POST /api/heads/install`), restarts this checkout's code (**Restart heads** →
`POST /api/heads/restart`) and shows its live status (`GET /api/heads/status`, ~5 s). It also
hosts the **local baker persona** editor (`/api/holy/system-prompt`), which moved here from the
retired browser page. Conversation, microphone and playback belong to the desktop app alone.

The browser conversation product that used to live here (`talk.html` + `Observatory.startTalk` +
the playback/mic half of `voice.js`) was **retired on 2026-10-30**. `?mode=<anything>` (the old
`?mode=web` rollback), a stored `holo.talk_mode` and `HOLO_TALK_MODE` all render this same page —
the query adds a retirement notice; there is no redirect. A failure to gather the desktop status
answers an honest 500 naming the problem and the launch command, never a browser chat.

Template vars: `station` (`api/head_station.status()`), `retired_notice`, `asset_v`.

---

## `/lab` — LLM Lab (documented separately)

**Nav label:** LAB. The LLM Lab is a sibling app (model control plane: pick a local GGUF,
start/stop/switch its `llama-server`, edit per-model settings, and chat with streaming).
It is mounted via `include_router` and lives outside the observatory's read-only
self-check. See [`../../llm_lab/README.md`](../../llm_lab/README.md) for its routes
(`/api/lab/models`, `/status`, `/start`, `/stop`, `/switch`, `/settings`, `/chat`,
`/presets`, …). The observatory pages only touch `GET /api/lab/ping` (LAB pill) and
`POST /api/local_agent/lab` (Local-LLM spawn gating).
# Gallery

`/gallery` is the managed media-set editor. Its sticky left rail lists configured bot
targets; the scrolling library lists every reusable set. Each set always has the same
seven slots, in order: `thinking`, `working`, `waiting`, `idle`, `long_idle`, `finished`,
and `exited`. A slot displays its photo and optional video separately. The photo is the
video poster and runtime fallback.

Set-to-target drops are previews until **Save assignments**. Slot replacements are
previews until **Save set**. **Cancel pending** restores the saved manifest. The mobile
target drawer and each set's **Assign to...** control provide keyboard/touch parity.

Uploads accept decoded 480x480 PNG, MP4, or WebM within the advertised limits. Video is
converted to muted VP9 WebM before entering the private Media Inbox. Inbox, conversion,
archive, and staging paths are not mounted as static content.
