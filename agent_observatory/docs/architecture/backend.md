# `observatory/` backend reference

The `observatory/` package is the **read-only core** of agent_observatory: it
reads live agent terminals (via the `ptyd` PTY daemon), derives per-pane
chat/code/tool history straight from the rendered terminal screen (nine
per-CLI parser families), and exposes exactly **one** narrow write surface
(`actions.py`) for typing into terminals. `observatory/` sits alongside two
newer siblings introduced by the ARCH refactor — `api/` (route handlers) and
`runtime/` (startup self-check, lifetime singletons, background loops) — which
are scanned by the same read-only invariant `observatory/` is.

## What moved (read this before trusting anything below)

This doc replaces an older version that described a `pty_adapter.py`/`tmux.py`
module split and a "pair-audit" subsystem (`session.md`, `Reconnector`,
`model.Pane`, `actions.send_to_pane`, `snapshot._build_pair`, `/session*` +
`/api/sessions*` routes). Several waves of change since then, verified
directly against the current code:

1. **ptyd migration is complete, with no shim.** `pty_adapter.py` and
   `tmux.py` no longer exist at all (confirmed: neither file is present).
   `holo_terminal.py` is the one read-adapter — and it is **not** a straight
   rename: it has grown a multi-runtime PROCESSING/ASKING regex table, a
   CLI-status "busy token" liveness signal, a work-activity heuristic, a
   buffered-runtime (wavefront) turn-done detector, and a much richer
   `PaneState` visual-state machine (`thinking / working / finished / idle /
   long_idle / exited`), none of which existed in the old `pty_adapter.py`.
2. **The pair-audit subsystem is genuinely gone, not renamed.** A repo-wide
   grep for `pane_session`, `Reconnector`, `model.Pane`, `send_to_pane`,
   `_build_pair`, `session.md`, `SESSION_ID_RE`, and `parse_session_md` turns
   up zero live-code hits. `model.py` only has
   `UnitOfWork`/`WorkflowAgent`/`derive_status_workflow`; `snapshot.py` only
   has `_build_workflow`; `actions.py` only has the id-existence-gated
   `send_to_pane_by_id`, never a content=identity `send_to_pane`.
3. **The workflow board itself is now retired, on top of that.**
   `snapshot.build_snapshot()` (`observatory/snapshot.py`) **unconditionally
   returns `{}`** — the old `~/.claude/projects` journal-parsing board had no
   terminal equivalent, so it was switched off.
   It is still called every poll tick (`runtime/loops.py`'s
   `_build_snapshot_safe` → `snapshot_mod.build_snapshot(now=_now())`), so
   `/ws`'s `{"type":"snapshot","units":[...]}` payload and `/api/workflows`
   are always empty; the `normalize.discover_workflows`/`_build_workflow`/
   `model.WorkflowAgent` parsers remain in the tree, uncalled, for an
   operator who wants the journal board back explicitly. The live UI's real
   data source today is `/api/terminals` (holo_terminal-backed) plus the
   chat/code/tool history stores below, not the WS board.
4. **`transcript.py` no longer reads any agent's on-disk transcript.** The
   old doc described it resolving a pane to the agent's own JSONL/rollout
   file and reading a reflowed tail (`TranscriptRef`, `resolve()`,
   `read_tail()`, `edited_files()`). That's gone. The 3-way History Split
   replaced it: chat/code/tool history is now derived **entirely from the
   rendered terminal screen** by nine per-CLI parser families
   (`<kind>_transcript.py` / `opencode_screen.py` + `<kind>_code_history.py`
   + `<kind>_tool_call_history.py`), merged by `transcript_merge.py` and
   dispatched by `history_extractors.py`, archived by `runtime/loops.py` into
   the (unscanned, write-capable) `chat_history/` / `code_history/` /
   `tool_calls/` sibling stores. `transcript.py` itself shrank to
   pane→process identity (`_agent_process`, `cwd_for`, `is_startup_screen`) —
   a `/proc` reader, nothing more.
5. **The ARCH refactor (A1–A11/B1–B7) split `app.py`.** Route handlers moved
   to 17 modules under `api/`; the startup self-check moved to
   `runtime/guard.py`; the lifetime singletons (`Board`, `_pane_state`,
   `_session_store`, `templates`, `_asset_v`) moved to `runtime/state.py`; the
   background loops (poller, chat-history archiver, crew autoresume) moved to
   `runtime/loops.py`. `app.py` is now 749 lines and mostly wiring:
   imports/re-exports, `_self_check_sources()` at import time, `FastAPI()`
   construction, `include_router` calls, and a handful of routes that never
   got a home in `api/` (`/api/settings`, `/api/loop_engine*`, `/api/health`,
   `/api/asset_v`).
6. **The self-check itself changed shape, not just location.** The old doc
   described a forbidden-string-token scan for `send-keys`/`kill-pane` with
   `observatory/actions.py` as the sole exempted file. **That scan no longer
   exists.** `runtime/guard.py`'s `_scan_ast_for_mutation` checks only for
   real **filesystem** mutation: write-mode `open()`, the `os`
   remove/rename/mkdir/symlink family, any `shutil.*` call except the
   read-only `shutil.which`, and `write_text`/`write_bytes`/`rmtree`/`rmdir`
   method calls. There is no token-based tmux-primitive ban and no per-file
   exemption anymore — under ptyd, `actions.py` never emits
   `send-keys`/`kill-pane` as a literal string at all (it POSTs JSON via
   `httpx`), so there is nothing left for such a scan to catch. A grep of
   `observatory/actions.py` for `send-keys|kill-pane|send_keys|kill_pane`
   returns zero hits.
7. **`config.TMUX_POLL_S` really was renamed** to `config.HOLO_TERMINAL_POLL_S`
   (still `10.0`) — `TMUX_POLL_S` does not exist anywhere in the current
   `config.py`.

There is **no `__init__.py`** in `observatory/` — it is an implicit
(namespace) package; modules import each other with `from . import config`
etc. (confirmed: `observatory/__init__.py` does not exist.)

## Data flow at a glance

```
ptyd daemon  ──HTTP──▶ ptyd_client ──▶ holo_terminal (read: list_panes/list_panes_rich/
              (8132)        ▲              capture/pane_pid/is_prompt/parse_prompt/PaneState)
                            │                     │
       actions.py (write) ──┘                     ├─ transcript.py — pane → /proc → (pid, kind) + cwd
       send_to_pane_by_id/close_pane/              │  (NO transcript-file reads anymore)
       stop_pane/spawn_* — gated by                │
       pane-id EXISTENCE (ptyd ids are             ├─ <kind>_transcript.py / opencode_screen.py
       stable UUIDs, never reused)                 │     screen capture -> chat display lines
                                                    ├─ history_extractors.extractors_for(kind)
                                                    │     -> <kind>_code_history.extract_code_changes
                                                    │     -> <kind>_tool_call_history.extract_tool_calls
                                                    └─ transcript_merge.py — cross-capture turn
                                                          dedup/stitch (+ Hermes-only cross-sweep cache)
                                                              │
                                          runtime/loops.py sweep (_sync_code_and_tools,
                                          _archive_chat_history_once) -> chat_history/ ·
                                          code_history/ · tool_calls/  (unscanned sibling
                                          stores — THEY do the file writes, not observatory/)

snapshot.py / model.py / normalize.{discover_workflows,_build_workflow}:
   the old workflow-journal board — RETIRED, build_snapshot() always returns {}, kept dormant.
normalize.index_log_md / log_readers.py:
   STILL LIVE — reused by crew/ and conveyor_engine/ (train) for log.md turn-sensing.
changes.py = read-only git query (subprocess, allowlisted)  •  voice_status.py = installer probe (stdlib only)
pane_cache.py / screen_dewrap.py / pty_chunk.py = small read-only utilities shared across the above.
```

---

## `config.py` — static configuration (roots, ports, cadences, allowlists)

**Purpose:** all tunables and path roots as read-only data; **no I/O at import
time** (the one exception, `resolve_agent_bin`, touches the filesystem only
when *called*, at spawn/probe time); every path absolute, resolved from the
file's own location, never a hardcoded `/home/<user>`.

Key constant groups:

- **Data roots:** `SUITE_ROOT`, `SUITE_INSTALL_ROOT` (a train/crew worktree
  resolves to the parent installation's venvs), `AUDIT_ROOT`, `SESSIONS_DIR`.
  `SESSIONS_DIR`/`AUDIT_ROOT` are vestigial now that pair-audit is gone — no
  live code reads them (only a test sets the env var); they're kept as the
  historical default for `normalize`'s per-session parsers, callable directly
  by an operator. `PROJECTS_ROOT` (the old `~/.claude/projects` journal root)
  was **removed outright** — a comment in `config.py` explains the retired
  workflow board no longer needs it.
- **Bind:** `HOST` (loopback only), `PORT` (default **8131**).
- **ptyd backend:** `PTYD_BASE` (default `http://127.0.0.1:8132`),
  `PTYD_WS_BASE`.
- **Pane env scrubbing:** `PANE_SCRUB_ENV_PREFIXES`/`PANE_SCRUB_ENV_KEYS`,
  `is_pane_scrubbed_env_key()`, `AGENT_SPAWN_CWD`.
- **`AGENT_ARGV`** — interactive UI-spawn allowlist, now covering
  claude/codex/opencode/qwen/antigravity/hermes/grok/kimi/bash/python/top/vim
  (grown well past the old doc's claude/codex/bash/python/top/vim list).
- **Crew orchestration:** `CREW_RUNS_DIR`, `CREW_WORKTREE_SUBDIR`,
  `CREW_RETAIN_DAYS`, `CREW_BRIEFINGS_DIR`, `CREW_MAX_AGENTS`, a larger set of
  turn/loop timing knobs than before (`CREW_TURN_SETTLE_S`,
  `CREW_TURN_IDLE_TIMEOUT_S`, `CREW_TURN_TIMEOUT_S`, `CREW_PROC_BUSY_CORES`,
  `CREW_ALL_ABOARD_S`, `CREW_SU_STALL_S`, `CREW_ASKING_LIMIT_S`,
  `CREW_RENUDGE_VERDICT_TIMEOUT_S`, `CREW_OPERATOR_WAIT_TIMEOUT_S`,
  `CREW_POLL_S`), `CREW_RUNTIMES` (autonomous argv per runtime, now including
  a jailed `wavefront`/`local` runtime), `CREW_RUNTIME_PLACEHOLDERS`
  (`gemini`, `kimi`), `CREW_RUNTIME_POLICY` (per-runtime sandbox flag) and
  `CREW_AUTORESUME`/`CREW_AUTORESUME_PTYD_WAIT_S`.
- **Portable binary resolution:** `resolve_agent_bin`, `crew_runtime_argv`,
  `agent_argv` — the cross-platform argv resolver (touches disk only when
  called).
- **Pane Recorder:** `RECORDER_ENABLED`, `RECORDER_DIR`, frame/byte caps,
  `RECORDER_RETAIN_DAYS`, `RECORDER_PROBE_RETAIN_S`, `REGISTRY_MAX_BYTES` — backs the recorder sibling
  that mirrors terminal frames to disk (unscanned, outside this doc's scope).
- **Chat/Code/Tool history:** `CHAT_HISTORY_*`, `CODE_HISTORY_*`,
  `TOOL_CALLS_*`, `SCROLLBACK_EXTRACT_KINDS` (kinds whose sweep reads the
  memoized full strip, not just the visible tail — currently qwen),
  `SCREEN_TOOL_BLIND_KINDS` (kinds whose tool evidence isn't reliably visible
  — qwen, grok), `CHAT_HISTORY_ARCHIVE_*` — the 3-way-history-split
  subsystem's tuning.
- **Arena / sandbox:** `ARENA_RUNS_DIR`, `ARENA_MEM/CPU/TASKS/CGROUP` — bwrap
  + netns + cgroup jail knobs for sandboxed crew runtimes.
- **Local LLM:** `LOCAL_LLM_BASE_URL` (default `http://localhost:4000`),
  `LOCAL_LLM_AUTH_TOKEN`, `LOCAL_AGENT_VARIANTS`.
- **Wavefront:** `WAVEFRONT_ARGV`, `WAVEFRONT_CREW_ARGV`,
  `WAVEFRONT_MODEL_BASE_URL`, `WAVEFRONT_BIN_DIR` — the project's own
  local-LLM coding harness.
- **Poll cadences:** `HOLO_TERMINAL_POLL_S` (**10.0s** — the real, current
  name; `TMUX_POLL_S` no longer exists), `MTIME_POLL_S` (2.0s).
- **State tunables:** `STALE_AFTER_S`, `IDLE_MS`, `STATE_HISTORY_CAP`,
  `STATE_MAX_PANES`, `FINISHED_DISPLAY_S`, `LONG_IDLE_S`,
  `THINKING_TIMEOUT_S`, `WORK_SETTLE_S`, `PROCESSING_THINKING_GRACE_S`,
  `PANE_VIEW_LINES`, `PANE_SPAWN_ROWS/COLS` — mostly new, backing
  `holo_terminal.PaneState`'s richer visual-state machine.
- **Live page:** `LIVE_PANE_LINES`, `LIVE_PANE_SCROLLBACK`.
- **Result/label caps:** `RESULT_PAYLOAD_CAP`, `AGENT_LABEL_CAP`.
- **Session-store backstops:** `SESSION_LOG_MAX_LINES`, `SESSION_STORE_KEYS_MAX`.

**Used by:** essentially every other module imports `config`.
**Gotcha:** `STALE_AFTER_S`'s comment still literally says "pair not 'done'
with no updated_at" — a vestigial comment referencing the retired pair-audit
concept; the constant itself has no live pair-audit consumer today.

---

## `ptyd_client.py` — the ONLY module that talks to the ptyd daemon

**Purpose:** thin synchronous HTTP client over `httpx` to ptyd's loopback API
(`config.PTYD_BASE`). The single seam between the observatory and the PTY
daemon that owns the agent PTYs. **Design constraint (so the read-only
self-check passes cleanly): httpx only — no subprocess, no shell tokens, no
file writes.** Synchronous on purpose (callers are the poller via
`asyncio.to_thread` and the request handlers).

- `health() -> dict`.
- `list_sessions() -> list[dict]` — every ptyd session (`id, label, argv, cwd,
  pid, alive, agent_kind, env, cols, rows, …`); `[]` on error.
- `list_sessions_checked() -> Optional[list[dict]]` — a fail-safe variant
  distinguishing "confirmed empty" from "query failed/untrustworthy"; returns
  `None` on doubt rather than a possibly-wrong `[]`.
- `get_session(sid) -> Optional[dict]`.
- `snapshot(sid, timeout=5.0, render="raw") -> str` — `render`: `raw` (xterm
  bytes) | `screen` (pyte-rendered visible screen) | `strip` (ANSI-stripped,
  keeps history). `''` if gone.
- `input(sid, data: bytes) -> dict` — `{ok, written, dropped}`; a long write
  timeout (`_INPUT_TIMEOUT`, env `PTYD_WRITE_DEADLINE` + a 5s margin)
  deliberately outlasts ptyd's own 10s write deadline.
- `spawn(argv, cwd, env=None, label=None, cols=80, rows=24,
  transcript_path=None) -> dict` — **raises `PtydUnavailable`** on failure
  (the one helper that doesn't degrade silently, so a failed spawn surfaces
  to the operator).
- `kill(sid, force=False) -> dict`, `resize(sid, cols, rows) -> dict`.
- `class PtydUnavailable(RuntimeError)`.
- `reset()` — drops the pooled `httpx.Client` (tests / config change).

**Used by:** `holo_terminal.py` (all reads), `actions.py` (all writes:
`input`/`spawn`/`kill`/`resize`).
**Invariant:** every helper degrades to `''`/`[]`/`{"ok":False}` except
`spawn`, which raises.

---

## `actions.py` — the ONE write surface

**Purpose:** the single module `runtime/guard.py` treats no differently from
any other scanned file — because under ptyd there is nothing left to exempt:
no subprocess, no shell tokens, no file writes (the audit trail goes through
`logging`, never a file). All writes ultimately go through
`ptyd_client.input`/`spawn`/`kill`/`resize`.

Safety model:
- **Identity gate = pane-id EXISTENCE**, not content-scanning. ptyd session
  ids are stable UUIDs and never reused, so "the id still exists in
  `list_panes()`" is a sufficient identity proof — there is no more
  `pane_session`/marker-scan step. `send_to_pane_by_id` retries the existence
  check (3×250ms + a 500ms fallback) to absorb ptyd's post-spawn propagation
  lag.
- **Fixed key allowlist** (`_ALLOWED_KEYS` → `_KEY_TO_BYTES`) — same shape as
  before: `enter, escape/esc, ctrl-c, ctrl-u, up, down, left, right, tab,
  space`. An arbitrary key string is refused.
- **Fail closed:** if pane enumeration itself fails, the op refuses (never
  raises).

Public functions:
- `set_prompt_submitted_hook(hook) -> None` / `notify_prompt_submitted(pane_id,
  baseline_text="") -> None` — wires `send_to_pane_by_id`'s Enter-key
  submissions into `PaneState`'s prompt-baseline tracking (set once, from
  `runtime/state.py`).
- `_agent_env() -> dict` — full `os.environ` + `TERM=xterm-256color`.
- `send_to_pane_by_id(pane_id, *, text=None, key=None, enter=False, keys=None)
  -> dict` — the LIVE-page write path; supports an ordered `keys` sequence
  (one bad key refuses the whole sequence).
- `close_pane(pane_id) -> dict` — destructive close; existence-gated, then
  `ptyd_client.kill(pid, force=True)`.
- `stop_pane(pane_id, *, hard: bool = False) -> dict` — server-gated
  interrupt: recompute PROCESSING right now and send Esc (soft) or Ctrl-C
  (`hard=True`, destructive) only if still working — closes the client-side
  TOCTOU window.
- `spawn_agent_pane(agent="claude", split="vertical", cwd=None) -> dict` —
  interactive UI spawn from `config.AGENT_ARGV`.
- `spawn_crew_agent(runtime="claude", cwd=None, box=None, crew_id="",
  transcripts_dir=None, crew_bin_dir=None, crew_state_dir=None,
  model_sock=None, slot="", extra_args=None) -> dict` — AUTONOMOUS runtime
  from `config.CREW_RUNTIMES`; a sandboxed runtime (per
  `config.CREW_RUNTIME_POLICY`) routes through `crew.arena`'s jailed
  bwrap+netns launch.
- `spawn_local_agent(model="", cwd=None) -> dict` — claude harness +
  local-LLM env from `config.LOCAL_AGENT_VARIANTS`.
- `spawn_local_lab_agent(model_id="", cwd=None) -> dict` — like above but the
  model id is whatever the LLM Lab currently has loaded.
- `spawn_wavefront_pane(model_label="wavefront", cwd=None) -> dict` — spawns
  the project's own local-LLM coding harness (no claude/ANTHROPIC_* env at
  all).
- `spawn_shell_pane(paste_text=None) -> dict` — bare `bash -l`, optionally
  pastes text without Enter.
- `open_paste(preset) -> dict` — server-approved preset paste
  (`_PASTE_PRESETS`), defense-in-depth re-checked against `_PASTE_BLOCKED`.

**Used by:** `api/pane_actions.py` and `api/pane_live.py` (send/close/stop
routes), the crew engine (`spawn_crew_agent`).
**Confirmed:** grepping `observatory/actions.py` for
`send-keys|kill-pane|send_keys|kill_pane` returns **zero hits** — there is no
tmux-primitive literal left in this file to allowlist.

---

## `holo_terminal.py` — read-only PTY adapter + state heuristic (successor to `pty_adapter.py`/`tmux.py`)

**Purpose:** present ptyd sessions as "panes", capture their rendered text,
and derive per-pane PROCESSING/IDLE/WAITING/ASKING + a richer visual-state
machine. **Strictly read-only** (ptyd HTTP only). This is the module that
absorbed `pty_adapter.py` **and** grew substantially beyond it — the
regex/heuristic surface below is materially larger than the old doc's
description.

A ptyd session id is a stable UUID/hex, so `pane_id == addr == id` (no
address churn, unlike old tmux `%N` addresses).

Liveness/state regex tables:
- `_PROCESSING_PATTERNS` — a **per-runtime dict** keyed by
  claude/codex/opencode/qwen/antigravity/hermes/kimi/grok, with
  `_PROCESSING_RE = /esc to interrupt/i` as the default; resolved per-pane by
  `_processing_re_for(target)`.
- `_ASKING_RE` — paused-for-operator prompts.
- `_STATUS_BUSY_PATTERNS` / `status_busy_token(target, text=None)` /
  `status_busy_is_presence(token)` — a third liveness signal reading each
  CLI's own status-line "movement" token, layered on top of tail-hash +
  processing regex.
- `_WORK_ACTIVITY_PATTERNS` / `_has_work_activity` — claude's collapsed
  "Reading N files… " progress line.
- `_BUFFERED_OUTPUT_RUNTIMES` / `_BUFFERED_DONE_PATTERNS` — wavefront prints
  nothing mid-turn, so it needs a buffered-done detector instead.
- `_agent_kind_of(sess) -> str` — re-derives kind beyond ptyd's own
  claude/codex/shell inference, recognizing
  wavefront/opencode/qwen/antigravity/hermes/grok too.

Panes / capture:
- `list_panes() -> list[dict]` — `[{addr, pane_id, command}]`.
- `list_panes_rich() -> list[dict]` — adds
  `session/window_index/pane_index/window_name/active/dead/title/
  pane_width/pane_height/agent_kind/alive/cwd/created_at` for the LIVE page.
- `capture(target, *, lines=None, scrollback=None) -> str` —
  `render="screen"` (visible) by default, `"strip"` (ANSI-stripped history)
  when `scrollback` is given. **Strip-cache:** a per-session TTL memo
  (`_strip_cache`, default 2.0s, `OBS_STRIP_CACHE_TTL_S`), capped at 256
  entries; the `screen` render is deliberately never cached (sensing must
  stay fresh).
- `pane_pid(target) -> Optional[int]` — real local pid (ptyd `pty.fork()`s on
  this host).
- `pane_in_mode(target) -> bool` — **always `False`** (no copy-mode under a
  raw PTY; kept only so the write-path's "leave mode" guard is a harmless
  no-op).

Prompt parsing (pure string):
- `is_prompt(text) -> bool`.
- `parse_prompt(text) -> Optional[dict]` — `{question, options:[{n,label,
  selected,checked}], current, multi, submit}`.

State heuristic:
- `class PaneState` — `update(self, target, now, *, dead: bool = False, kind:
  str = "") -> str` returns `"PROCESSING"|"ASKING"|"IDLE"|"WAITING"`. The
  class also tracks a **visual-state machine**
  (`thinking/working/finished/idle/long_idle/exited`) with
  `visual_state`/`visual_since`/`visual_reason`/`visual_history`, tool-call-
  change detection (`_has_new_tool_call`, dispatching through
  `history_extractors.extractors_for`), and `mark_prompt_submitted` for the
  send-then-confirm UX. Self-bounding (`_evict_over_cap`,
  `config.STATE_MAX_PANES`) and `prune(live_keys)`.

**`Reconnector` class and `pane_session()`/`SESSION_ID_RE`: confirmed
absent** — not in this file, not anywhere in the repo. Identity resolution
today is purely the pane-id-existence gate in `actions.py`; there is no
content→session-id resolution step anymore.

**Used by:** `api/pane_live.py`, `api/pane_actions.py` (all live-terminal
reads), `actions.py` (`list_panes`, `capture`), `runtime/loops.py` (the
poller's `gather_panes`/`_pane_state_pass`).

---

## `transcript.py` — pane → agent process identity (NO transcript-file reads)

**Purpose:** answer two narrow, `/proc`-only questions about a pane — which
AI CLI is running under it, and what its cwd is — plus a pure screen check
for "is this pane still on its startup banner". **This module no longer reads
any agent's on-disk transcript.** The old doc's `TranscriptRef`, `resolve()`,
`resolve_for_session()`, `edited_files()`, and `read_tail()` are all gone; the
3-way History Split removed them because chat/code/tool history now comes
entirely from the rendered screen (see the transcript-parser-family section
below). What survives:

- `_agent_process(pane_pid) -> (pid, kind)` — walks `pane_pid` +
  `_descendants(pane_pid)` (one `/proc` scan) preferring an explicit `comm`
  match (`claude`, `codex`, `opencode`, `agy`→antigravity, `hermes`), with
  cmdline-based special cases for qwen (reports the generic `MainThread`
  comm) and kimi (a uv-tool python script), and a `node`→codex /
  `python3`+`WAVEFRONT_MODEL` env→wavefront fallback.
- `cwd_for(pane_pid) -> Optional[str]` — the `_proc_cwd` of the resolved agent
  pid; feeds `changes.py`.
- `is_startup_screen(capture_text) -> bool` — true while the visible tail
  (~40 lines) still shows a welcome/release-notes/ASCII-logo banner
  (`_STARTUP_RE`, tuned per-CLI: claude's "Welcome back", codex's welcome
  box, opencode's ASCII-art banner — carefully *not* opencode's persistent
  "Ask anything…" placeholder, which is shown on every screen not just
  startup — and Hermes's skills banner).
- `/proc` primitives: `_proc_comm`, `_proc_cmdline`, `_proc_ppid`,
  `_proc_start_time` (boot epoch + `starttime/CLK_TCK`), `_proc_cwd`,
  `_proc_environ`, `_descendants`.

**Used by:** `changes.py` (`cwd_for`), `transcript_merge.py`
(`_proc_start_time`, for a stable Hermes cache key), `api/pane_live.py` /
`holo_terminal.py` (kind resolution for the talk-target filter and history
dispatch).

---

## `pane_cache.py` — cheap change-gate keyed on ptyd's own activity signal

**Purpose:** avoid an expensive `capture()` + parse when nothing was written
to a pane. ptyd's session list already carries `last_activity` (moves on
every PTY write) and `ring_bytes` (pins once the 2MB ring fills) with no
capture needed — `pane_sig()` builds `(last_activity, ring_bytes)` as a cheap
signature; unchanged since the previous call means safe to skip re-parsing.
The module warns explicitly: only cache the captured tail and re-derive state
on every call for anything time-dependent (e.g. `/api/terminals`, which times
out PROCESSING→IDLE) — a full-payload cache is only correct where the result
has no time component (`/api/session_log`, hence the module-level
`SESSIONLOG` instance).

- `pane_sig(target) -> Optional[Tuple[float, int]]` — `None` on any doubt
  (caller then treats it as a cache miss).
- `class SigCache` — `__init__(cap=4096)`, `get(key)`, `put(key, value)`,
  `prune(live_keys)`, `clear()`, `__len__()`.
- `SESSIONLOG = SigCache(cap=4096)` — the module-level instance backing
  `/api/session_log`.

**Used by:** `api/pane_live.py` (`/api/session_log` handler).
**Read-only:** yes — wraps `ptyd_client.list_sessions()` (a read query); the
cache itself is in-process RAM.

---

## `log_readers.py` — the canonical `log.md` readers (shared by crew AND train)

**Purpose:** a single, canonical set of `log.md` readers used by **both** the
crew engine and the train (`conveyor_engine`) to sense a turn: a new entry, a
gate verdict, a supervisor directive/adjudication, a real `BLOCKER:` line, or
a role joining. It previously existed twice (crew's own `sensing.py` and a
self-labelled "COPY" inside `conveyor_engine/sensing.py` that had already
drifted); both now re-export from here so the public names stay unchanged and
drift is structurally impossible. Because it lives inside `observatory/`, the
startup self-check AST-scans it on every boot; the module's own docstring
calls purity "AN ENFORCED INVARIANT" — every `open()` here is mode `'r'`.

- `newest_entry_index(log_path) -> int`
- `newest_verdict_after(log_path, verdict_roles, pointer) -> Optional[dict]`
- `newest_entry_after(log_path, pointer, *, roles=None) -> Optional[dict]`
- `is_done_entry(text) -> bool` — leading-token `DONE:`.
- `newest_done_after(log_path, pointer, *, roles=None) -> Optional[dict]`
- `join_status(log_path, tokens) -> dict`
- `parse_directives(log_path, after, *, by_role=None) -> list` — `DIRECTIVE:
  @<role> <task>`.
- `is_blocker_entry(text) -> bool` — leading-token `BLOCKER:`.
- `scan_blocker_entry(log_path, pointer) -> Optional[dict]` /
  `scan_blocker(log_path, pointer) -> Optional[str]`
- `parse_adjudication(text) -> Optional[str]` — `REAL`/`OVERRULED`.
- `scan_adjudication(log_path, pointer, *, role="supervisor") -> Optional[dict]`
- `log_tail(log_path, n=25) -> list` — raw last-N lines for the crew API
  status panel.

Built entirely on `normalize.index_log_md`/`normalize._verdict_kind`.

**Used by:** `crew/sensing.py` and `conveyor_engine/sensing.py` (both
re-export the same set of names as a facade). Not in the pre-refactor doc at
all — new since the crew/train engines were built.

---

## `screen_dewrap.py` — rejoin pyte-wrapped screen lines

**Purpose:** a screen-parsed reply line that's longer than the terminal's
fixed width gets hard-wrapped by pyte's rendering; for screen-based history
kinds (hermes/antigravity/qwen/grok/kimi) this split leaks into the
Conversation view as broken text and can defeat turn-dedup. Extracted out of
`hermes_transcript.py` into a generic module once other parsers needed the
same fix, so every CLI-specific parser supplies its own `is_barrier`
predicate for structural chrome (borders, gutters, role markers, spinners)
that must never be merged into prose.

- `WRAP_MIN_WIDTH = 100` — below this width, no real wrap is assumed.
- `dewrap(lines: List[str], is_barrier: Callable[[str], bool]) -> List[str]`
  — merges wrapped rows (no space on mid-word char-wrap, one space
  otherwise), resetting on chrome/blank lines.

**Used by:** `grok_transcript.py`, `hermes_transcript.py`,
`kimi_transcript.py`, `antigravity_transcript.py`, `qwen_transcript.py`.

---

## `pty_chunk.py` — flatten + chunk a write payload for Ink TUIs

**Purpose:** the single "flatten to one line, split into bounded pieces"
helper for typing into interactive Ink-based agent panes
(claude/codex/opencode). Encodes two learned constraints: a multi-line write
never submits on an Ink TUI (the embedded newline is consumed by the editor,
not sent), and an oversized single PTY write trips Ink's "Pasted Content"
grouping. Extracted as the neutral home for a recipe `crew.inject.chunk` and
`conveyor_engine.panes._chunk` had each duplicated byte-for-byte. Deliberately
has no default budget — callers pin their own (crew and train each use 400).

- `chunk_line(text, budget: int) -> list` — collapses to one line
  (`" ".join(str(text).split())`), splits into `<=budget`-char pieces; `[]`
  for empty/whitespace-only input.

**Used by:** `crew/inject.py`.

---

## `normalize.py` — pure parsers for `log.md` / workflow journals (pair-session parsing removed)

**Purpose:** turn the skills' on-disk `log.md`/journal artifacts into plain
dicts. **PURE & read-only:** every file handle is mode `'r'`; every parser
degrades to empty-but-well-shaped output (never raises). **`parse_session_md`
is confirmed gone** — the pair-audit `session.md` frontmatter parser no
longer exists in this file or anywhere in the repo. What remains:

- `index_log_md(path, *, verdict_roles=frozenset({"auditor"})) -> dict` —
  `{count, entries, verdicts, newest_coder_ts, newest_auditor_ts,
  latest_verdict}`. Only `^[`-anchored timestamped lines are considered (D4).
  `_verdict_kind` extracts the first of `DECISION:/QUESTION:/BLOCKER:/
  ESCALATE:`, leading-token only.
- `discover_workflows(projects_root) -> list[Path]` — every `wf_*` dir under
  `<root>/<uuid>/subagents/workflows/`.
- `index_journal(wf_dir) -> dict` — `{"started": set, "result": set, "wf_id":
  str}`.
- `tail_agent_jsonl(path) -> dict` — `{agentId, label, msgs, last_ts}`;
  `label` is best-effort from the first user message, capped by
  `config.AGENT_LABEL_CAP`.

**Used by:** `snapshot._build_workflow` (dormant, see below); `train_history.py`
and `log_readers.py` reuse `index_log_md`/`_verdict_kind` — this is the
**live** consumer path now (turn-sensing for crew/train), not the (retired)
workflow board.

---

## `model.py` — data model (workflow-only; `Pane`/`Verdict` confirmed removed)

**Purpose:** the `UnitOfWork` card + pure status-column derivation. No I/O.
Confirmed by full read — there is **no** `Pane`, `Verdict`, or
`derive_status_pair` anywhere in the file; it covers `kind="workflow"` only.

Columns: `RUNNING, AWAITING_AUDIT, NEEDS_FIX, DONE, STALE`.
`VERDICT_KINDS = ("PASS","NEEDS_FIX","FAIL","BLOCKER","QUESTION","ESCALATE")`.

- `@dataclass WorkflowAgent(agentId, label, status, msgs, last_ts)`.
- `@dataclass UnitOfWork(id, kind, goal, status_col, created_at=None,
  updated_at=None, agents=[], agents_running=0, agents_done=0)` with
  `to_dict()`.
- `parse_iso(ts) -> Optional[datetime]` — ISO-8601 (offset or trailing `Z`) →
  aware datetime; `None` on garbage.
- `derive_status_workflow(*, started_ids: set, result_ids: set) -> str` —
  RUNNING while any started agent lacks a result; else DONE (empty journal →
  DONE).

**Used by:** `snapshot._build_workflow` (the only remaining caller; itself
dormant — see `snapshot.py` below).

---

## `snapshot.py` — retired board assembly (kept dormant)

**Purpose (historical):** used to be the one function the poller called each
tick to assemble the board. Current reality, confirmed by reading the whole
file:

- `build_snapshot(*, now=None) -> dict` — **unconditionally `return {}`**.
  Per the module's own docstring: the legacy workflow board (parsing Claude
  Code's on-disk `~/.claude/projects` journals) has no terminal equivalent,
  so it was retired; today's live view is entirely terminal/pane-mirror +
  screen-derived chat/code/tool history. Still called every poll tick
  (`runtime/loops.py`), so the `/ws` board socket is now permanently empty
  (`{"type":"snapshot","units":[]}`).
- `_build_workflow(wf_dir, *, now)` — still present, builds one `UnitOfWork`
  from a `wf_*` journal dir via `normalize.index_journal` +
  `normalize.tail_agent_jsonl` + `model.derive_status_workflow`; simply
  **not called** by `build_snapshot` anymore. Kept for an operator who wants
  to opt the journal board back in by calling it directly.
- `diff(old, new) -> list` — unchanged shape: `upsert` for every new/changed
  unit (compared by `to_dict()`), `remove` for every vanished id. Given
  `build_snapshot()` always returns `{}`, in practice `diff` only ever
  produces `remove` deltas against whatever legacy board state a long-lived
  process still holds from before this retirement landed.
- **`_build_pair` does not exist.** No pair-session logic remains in this
  file at all.

**Used by:** `runtime/loops.py`'s poller (`_build_snapshot_safe`), which
degrades to `None`/keeps the previous board on any exception (there won't be
one, since it's a constant `{}` return).

---

## `session_store.py` — in-RAM rolling transcript (shell-pane fallback feed)

**Purpose:** RAM-only rolling log for panes with no resolvable agent-kind
history (plain shells) — a secondary History feed alongside the 9-kind
screen-history stores. **RAM-only** because the self-check forbids the
package writing any file; rebuilt from live captures after a restart.

- `_delta(prev, cur) -> list` — the genuinely new lines of a frame via
  longest-suffix/prefix overlap (identical frame → `[]`).
- `class SessionStore` — `ingest_capture(key, captured_text, now) -> int`,
  `tail(key, n=None)`, `text(key)`, `prune(live_keys)`; bounded per-key deque
  (`config.SESSION_LOG_MAX_LINES`) and total distinct keys
  (`config.SESSION_STORE_KEYS_MAX`, `_evict_over_cap`).

**Used by:** `runtime/state.py` (`_session_store = session_store_mod.SessionStore()`,
a lifetime singleton) → `api/pane_live.py` (the History fallback feed).
`recorder/store.py` imports only `_delta`, explicitly not the class.

---

## `changes.py` — read-only git working-tree changes for a pane's cwd

**Purpose:** "what code did this agent modify" — runs only **git QUERY**
subcommands (`rev-parse`/`status`/`diff`/`log`) in the agent's cwd. The one
place in the package that shells out (allowlisted: query-only, no mutation).

- `_git(cwd, args) -> str` — `git -C cwd <args>` (6s timeout); stdout on
  success, `''` otherwise.
- `for_cwd(cwd, edits=None) -> dict` — `{ok, repo, cwd, head,
  files:[{status,path,edits}], diff, scoped, edited_total}`. `edits` used to
  come from `transcript.edited_files()`; since that function was removed by
  the History Split, `api/pane_live.py` now always calls this unscoped
  (`edits=[]`), so `scoped` is effectively always `False` today.
- `for_pane(pane_pid, edits=None) -> dict` — `for_cwd(transcript.cwd_for(
  pane_pid), edits=edits)`.

**Used by:** `api/pane_live.py` (the per-pane "changes" endpoint). Depends on
`transcript.cwd_for`.

---

## `voice_status.py` — read-only probe of the external voice-in tools

**Purpose:** powers `GET /api/voice/status` (now in `api/voice.py`) so
HoloChat can show a hidden installer badge when a voice-in tool is missing.
**Strictly read-only:** no subprocess, no `shutil.which` (hand-rolled PATH
walk instead), no write-mode `open` — stdlib reads only.

- `_which(binary) -> bool` — `$PATH` walk + `os.path.isfile` +
  `os.access(X_OK)`.
- `_http_ok(url, timeout=0.4) -> bool` — sub-second reachability via
  `urllib.request.urlopen` (any response counts, even 4xx/5xx).
- `_detect_os() -> Tuple[str, str]` — `platform.system()` then
  `/etc/os-release` ID/ID_LIKE → package manager.
- `voice_status() -> dict` (async) — `{ready, missing, os, pkg_mgr,
  tools:[{key,label,present,optional,needs_sudo,install?}]}`; probes
  ffmpeg/VTT/STT concurrently via `asyncio.to_thread`. Never raises.

**Used by:** `api/voice.py`'s `/api/voice/status` handler; install presets
pair with `actions.open_paste`.

---

## The nine per-CLI transcript-parser families + the two dispatch layers

Nine parser families cover claude / codex / antigravity / grok / hermes /
kimi / opencode / qwen / wavefront, each converting a raw terminal capture
into (a) chat display lines, (b) edited-file/code-change records, (c)
tool-call records. Eight of the nine follow a `<kind>_transcript.py` +
`<kind>_code_history.py` + `<kind>_tool_call_history.py` triad; **opencode is
the exception** — its screen parser is `opencode_screen.py` (no
`opencode_transcript.py`), because opencode's grammar is zone-based (a `┃`
left gutter for user input, an unmarked indent zone for assistant prose)
rather than the `❯ user` / `● assistant` marker-line grammar the other eight
share.

**Canonical marker-based example — claude** (the biggest, most representative
family):
- `claude_transcript.py`: `parse(lines: List[str], include_tools: bool =
  True) -> List[str]` — converts `❯`/`●`-marked capture lines to chat lines,
  stripping spinner/status-bar/collapsed-tool-summary chrome via structural
  regexes; `code_screen_flags(lines) -> List[bool]` flags headerless
  line-numbered code rows and is deliberately **shared** with
  `claude_code_history.py` so the two modules' idea of "this is a code
  screen" can't drift.
- `claude_code_history.py`: `extract_code_changes(lines) -> list` —
  `{tool, file_path, diff}` per file-mutating tool call
  (Write/Edit/MultiEdit/Create/Update/NotebookEdit), matched from the `●
  Tool(path)` header + its `⎿`-prefixed preview body (a preview only, never
  full file content — the JSONL that used to hold that is no longer read).
- `claude_tool_call_history.py`: `extract_tool_calls(lines) -> list` —
  `{tool, target, status}` for every visible tool call, including collapsed
  summaries like `● Reading 1 file… (ctrl+o to expand)` (guessed tool via a
  verb→tool map).

**Structurally different example — opencode** (zone-based, full-screen TUI):
- `opencode_screen.py`: `parse(lines, include_tools: bool = False) ->
  List[str]` — `_USER_GUTTER_RE` for the `┃` user zone, `_ASST_INDENT_RE` for
  the ≥4-space assistant prose zone; strips a large chrome taxonomy (thought
  chips, build-chip spinners, ASCII-art logo, a right-hand status sidebar via
  `_strip_right_sidebar`). `include_tools` is accepted only for parity and
  ignored — opencode's chat is prose-only.
- `opencode_code_history.py`: `extract_code_changes(lines) -> list` — strips
  the gutter (`_strip_gutter`), matches `# Wrote/Created/Edit/Updated <file>`
  or `← Edit <file>` headers, collects gutter-continuation lines as the diff.
- `opencode_tool_call_history.py`: `extract_tool_calls(lines) -> list` — same
  header matching, plus `$ <command>` (Bash) whose `status` is the next
  non-empty gutter line.

**The other seven kinds**, each a `<kind>_transcript.py` +
`<kind>_code_history.py` + `<kind>_tool_call_history.py` triad exposing
`parse()`/`extract_code_changes()`/`extract_tool_calls()`:

| kind | source grammar | notable quirk |
|---|---|---|
| codex | `❯`/`●` markers (same family as claude) | Historically JSONL/rollout-driven; now terminal-screen-only like every other kind. |
| antigravity | full-screen TUI | Turn only emitted once the idle `? for shortcuts` footer returns (`has_ready_prompt`) — completion-gated, unlike claude/codex's per-marker flush. |
| grok | full-screen TUI, `◆` glyph grammar | Uses `screen_dewrap`; `transcript_merge._grok_clean_convo` re-runs its `_is_chrome` at serve time to retroactively clean already-stored turns. |
| hermes | reply painted inside a `╭─ … ─╮` box, tool activity in a `┊` gutter | The **only** kind with a dedicated cross-sweep cache in `transcript_merge.py` (memory + recorder-store mirror + pollution guard + salvage path) because the box repaints unpredictably. |
| kimi | `✦`/`✨` user marker, `•` bullets | Launched `--auto` (kimi's Never Ask mode — `--yolo` is only Ask When Needed and stalled unattended panes on its dangerous-command menu). Current kimi rejects `--no-thinking`, so DIM chain-of-thought text streams above the BRIGHT reply and the parser keeps it out of the capture. |
| qwen | full-screen TUI | Completion-gated like antigravity (`Type your message` prompt); in `config.SCROLLBACK_EXTRACT_KINDS` because its tool-completion line repaints off-screen instantly, so its sweep reads the memoized full strip, not just the visible tail. |
| wavefront | `◆ model › text` / `▸ tool` / `✓ done` grammar | No durable transcript source even historically (no JSONL/DB); the parser treats a weak local model's fake ` ```tool ``` ` fence echo as chrome to discard. |

**`history_extractors.py`** — the "Phase D" dispatch table: a plain dict,
`_REGISTRY`, mapping each of the 9 kind names to its `(tool_call_extractor,
code_change_extractor)` function pair. `extractors_for(kind: str)` does a
case-insensitive lookup, returning `None` for an unsupported/empty kind so
callers no-op safely. Pure imports only — also AST-scanned by the
self-check.

**`transcript_merge.py`** — not a per-kind parser; it answers "how does a
sequence of screen captures become a stable, deduplicated conversation" once
a kind-specific parser has already produced marker-line output. Moved
verbatim out of `app.py`; `app.py` re-exports every name for backward
compatibility.
- `_transcript_turns(lines) -> List[List[str]]` — splits on the `❯ user` /
  `● assistant` marker regex.
- `_turn_compatible(prev_turn, new_turn) -> bool` and `_compact_turns(turns)
  -> List[List[str]]` (bounded scan-back of 32) — collapse
  repainted/duplicate turns within one capture.
- `_merge_transcript_lines(prev_lines, new_lines) -> List[str]` — the main
  entry point, called every sweep.
- `_remember_hermes_transcript(...)` / `_cached_hermes_transcript(...)` and
  `_hermes_recorder_salvage(lines)` — Hermes's dedicated cross-sweep cache.
- `_grok_clean_convo` / `_antigravity_clean_convo` — kind-specific chrome
  cleanup called explicitly by `api/pane_live.py`, not branched internally.
- Depends on `transcript.py` for exactly one thing:
  `transcript_mod._proc_start_time(pid)`, to build a stable pid+start-time
  key for the Hermes cache. Otherwise fully independent of `transcript.py`
  and of `history_extractors.py` — three separate layers with a single
  one-way reach-through, not a call chain.

**Used by:** `api/pane_live.py` (the Conversation/History view builder —
imports the turn-merge helpers plus the Hermes cache functions and the
kind-specific cleaners); `runtime/loops.py` (`_sync_code_and_tools`, the
per-sweep call to `history_extractors.extractors_for(kind)` that feeds the
`code_history`/`tool_calls` sibling stores); `holo_terminal.PaneState`
internally, via `_extract_tool_calls`/`_has_extractor`, to detect "did a new
tool call just appear" for the visual-state machine (deliberately excluding
qwen/grok, per `config.SCREEN_TOOL_BLIND_KINDS`, since their tool evidence
isn't reliably on-screen). `app.py` re-exports `transcript_merge`'s names for
legacy call sites; no usage found in `crew/`.

---

## `runtime/guard.py` — the read-only self-check (moved out of `app.py`)

**Purpose:** prove the service is a passive observer, at import time and
again at lifespan startup. Moved verbatim out of `app.py` so the scanned set
could grow to cover `api/` and `runtime/` (introduced by the route split)
without widening the scan to writing siblings.

`_runtime_sources(pkg_root) -> List[Path]`:
```python
files: List[Path] = []
app_py = pkg_root / "app.py"
if app_py.exists():
    files.append(app_py)
for sub in ("observatory", "api", "runtime"):
    d = pkg_root / sub
    if d.is_dir():
        files.extend(p for p in d.rglob("*.py") if "__pycache__" not in p.parts)
return sorted(files)
```
Scans `app.py` + `observatory/**` + `api/**` + `runtime/**`. **`common/` is
not in the `("observatory", "api", "runtime")` tuple**, so it is excluded by
omission — there is no explicit deny-list entry, just the fact that `common`
never appears in the walked set. `tests/`, `.venv/`, `__pycache__/` are
excluded too (the test harness legitimately writes temp fixtures via
`tmp_path`).

`_scan_ast_for_mutation(path, text) -> List[str]` — AST-walks every
`ast.Call` and flags:
- (a) `open()`/`x.open()` with a literal mode containing any of `w a x W A X
  +` (`_WRITE_MODE_FLAGS`).
- (b) `os.remove/rename/unlink/rmdir/replace/mkdir/makedirs/symlink`
  (`_FORBIDDEN_CALL_ATTRS`), and any `shutil.*` call **except**
  `shutil.which` (`_READONLY_SHUTIL_ATTRS = {"which"}` — a deliberate, pinned
  exception: `which` is a pure PATH query, and banning it had pushed code
  into hand-rolled, non-`PATHEXT`-aware PATH walks, e.g.
  `voice_status._which`).
- (c) any call whose method name is `write_text`, `write_bytes`, `rmtree`, or
  `rmdir` (`_FORBIDDEN_METHOD_NAMES`), matched on attribute name regardless
  of receiver type (generic names like `replace`/`rename` are deliberately
  excluded — `str.replace`/`datetime.replace` are legitimate; real
  filesystem renames are caught by rule (b)).

**No token-based `send-keys`/`kill-pane` scan exists in this file, and no
per-file exemption for `observatory/actions.py` exists either** — confirmed
by a full read of `runtime/guard.py`. This is a real behavior change versus
the old doc, not just a relocation: under ptyd, `actions.py` never emits a
tmux-primitive string literal (it POSTs JSON via `httpx`), so there is
nothing left for such a scan to catch or need to exempt. The self-check today
is purely a filesystem-mutation guard.

`_self_check_sources(pkg_root) -> None` — opens every path from
`_runtime_sources` mode `'r'`, scans it, and raises `RuntimeError` (refusing
to start) if any offence is found. Invoked at `app.py` import time and again
inside `_lifespan`.

**Used by:** `app.py` (imports `_self_check_sources`/`_runtime_sources` etc.
and calls `_self_check_sources(_PKG_ROOT)` at module top-level, so `import
app` fails loudly on an unsafe build).

---

## `runtime/state.py` — process-lifetime singletons (moved out of `app.py`)

**Purpose:** the objects that must persist across polls — moved verbatim out
of `app.py`, itself inside the scanned read-only set.

- `_PKG_ROOT`, `_tasks: List[asyncio.Task] = []` (background task handles for
  lifespan shutdown), `_TEMPLATES_DIR`/`_STATIC_DIR`/`_HEAD_ANIMATOR_DIR`,
  `templates = Jinja2Templates(...)`.
- `_pane_state = holo_terminal.PaneState()` — wired to
  `actions.set_prompt_submitted_hook(_pane_state.mark_prompt_submitted)`
  right beside it.
- `_session_store = session_store_mod.SessionStore()`.
- `_now() -> datetime` / `_iso_now() -> str`.
- `_asset_v() -> str` — cache-bust token = newest mtime across
  `static/*.js|*.css`, the shell-lab avatar HTML/JS, `static/holo` and
  `static/train_art` media; degrades to `"0"`.
- `class Board` — `__init__` (units dict, `generated_at`,
  `clients: set[WebSocket]`, an `asyncio.Lock`), `snapshot_payload(self) ->
  dict`, `async broadcast(self, message) -> None` (drops dead sockets).
- `_board = Board()`.

**Used by:** `api/ws.py` (`_board`, `_iso_now`), `runtime/loops.py` (all of
the above), every `api/*.py` handler that needs the live singletons.

---

## `runtime/loops.py` — background loops (moved out of `app.py`)

**Purpose:** the poller, the chat-history archiver, and crew-boot
auto-resume. `_lifespan` itself stays in `app.py` (task-append ordering
matters across 5 tasks) and `_screen_parser_for` also stays in `app.py`
(imported call-time to avoid a circular import) — everything else that used
to be inline moved here verbatim.

- `_sync_code_and_tools(addr, kind, cap, pane) -> None` — per-sweep:
  `history_extractors.extractors_for(kind)` → `code_history`/`tool_calls`
  store sync.
- `_archive_chat_history_once() -> None` and `async
  _chat_history_archiver_loop() -> None` — archives live chat into the
  `chat_history/` sibling store on `config.CHAT_HISTORY_ARCHIVE_INTERVAL_S`
  (default 8.0s, floored at 2.0s).
- `_build_snapshot_safe() -> Optional[dict]` — calls
  `snapshot_mod.build_snapshot(now=_now())` (i.e. always `{}` today);
  degrades to keeping the previous board on exception.
- `_history_pass() -> None`, `_pane_state_pass() -> None`,
  `gather_panes() -> list[PaneSnapshot]`.
- `async _poll_once() -> None` — runs `_build_snapshot_safe` off the event
  loop via `asyncio.to_thread` (blocking file + ptyd I/O), diffs,
  broadcasts.
- `async _poller_loop() -> None` — every `config.HOLO_TERMINAL_POLL_S`
  (**10.0s**, confirmed the current name — `TMUX_POLL_S` no longer exists in
  `config.py`).
- `async _crew_autoresume() -> None` — `config.CREW_AUTORESUME` /
  `CREW_AUTORESUME_PTYD_WAIT_S`.
- `_archive_watch: dict = {}` — per-pane-addr change-tag cache backing the
  archiver.

Imports the lifetime singletons directly: `from runtime.state import _board,
_iso_now, _now, _pane_state, _session_store`.

**Used by:** `app.py`'s `_lifespan` (task registration).

---

## `common/atomic.py` — atomic file-write primitive (a SIBLING, not scanned)

**Purpose:** `common/` is a top-level sibling package — like `crew/` or
`gallery_store/`, not under `observatory/`, `api/`, or `runtime/` — that
holds the one shared atomic-write helper other write-capable siblings reuse.
`_runtime_sources` (above) walks only `("observatory", "api", "runtime")`, so
`common/` is **never scanned** by the read-only self-check.

- `_fsync_parent(path) -> None` — best-effort directory fsync.
- `atomic_write_text(path, text: str) -> None` — `tempfile.mkstemp` in the
  target dir → write + `flush()` + `os.fsync(fh.fileno())` →
  **`os.replace(tmp, path)`** → `_fsync_parent`; cleans up the tempfile via
  `os.unlink` on any exception.
- `atomic_write_json(path, data, *, ensure_ascii=False, indent=2,
  sort_keys=True, trailing_newline=False) -> None`.

This is a genuinely mutating module (real `os.replace`, real tempfile
writes) — exactly why it's deliberately kept out of the scan
(`common/__init__.py` says so explicitly).

**Confirmed safe by import-site audit.** Every real import of `common.atomic`
in the repo:

| Site | Package |
|---|---|
| `conveyor_engine/runs.py` `from common.atomic import atomic_write_json` | `conveyor_engine/` — sibling, unscanned |
| `chat_history/ids.py` `from common.atomic import atomic_write_json` | `chat_history/` — sibling, unscanned |
| `chat_history/store.py` `from common.atomic import atomic_write_json` | `chat_history/` — sibling, unscanned |

No hit anywhere inside `observatory/**`, `api/**`, `runtime/**`, or `app.py`.
`common/atomic.py` is reached exclusively from other unscanned sibling
packages' write paths (`conveyor_engine/` = train, `chat_history/` = the
3-way-history-split's chat store) — the same pattern `gallery_store/` and
`crew/` already use for their own writes. The scan boundary holds.

---

## `app.py` — what's left after the ARCH refactor

749 lines. Still inline: the `sys.path` bootstrap, the `from observatory
import ...` / `from api.* import ...` re-export imports (kept so old
`app.<name>` call sites still resolve), the self-check import +
`_self_check_sources(_PKG_ROOT)` call at module top level, `app =
FastAPI(...)`, the re-import of `runtime.state`/`runtime.loops` symbols, the
`/static` mount, all `include_router(...)` calls (17 `api/*.py` route
modules) plus a try/except-wrapped optional LLM Lab router mount, the
`_no_stale_static` middleware, and a handful of routes that never migrated to
`api/`: `/api/asset_v`, `/api/settings` (GET/POST), `/api/loop_engine*`,
`/api/health`.

Moved out: every other route handler → 17 modules under `api/`; the
self-check → `runtime/guard.py`; the lifetime singletons → `runtime/state.py`;
the background loops → `runtime/loops.py`; the ~436-line transcript-merge
block → `observatory/transcript_merge.py`.

`api/__init__.py` and `runtime/__init__.py` are both empty — plain
namespace-grouping packages, same pattern as `observatory/`.

---

## `__init__.py`

**Does not exist** in `observatory/`. `observatory/` is an implicit
namespace package; there is no package-init module to document.
(`api/__init__.py` and `runtime/__init__.py` exist but are empty — see
above.)
