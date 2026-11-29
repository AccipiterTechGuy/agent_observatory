# Crew Deck — `crew/` package reference

High-detail reference for the multi-agent orchestration package in `agent_observatory`.
All behaviour below is read from the source as of this writing; nothing is invented.

Source root: `agent_observatory/crew/` · CLI launcher: `agent_observatory/bin/crewctl`
· HTTP surface: `/api/crew*` in `api/crew.py` (mounted onto `app` by `app.py`; see the
"what moved in the ARCH refactor" note in [architecture.md](architecture.md)) · on-disk
state: `config.CREW_RUNS_DIR` (default `<suite>/crew_runs/`).

---

## 1. Concept

A **crew** is a small set of *fixed-role* AI (or shell) agents — coder, auditor,
supervisor, tester, planner, polisher, researcher, documenter, integrator — that work a
single **goal** together inside one **shared workspace** (a per-crew git worktree by
default), coordinated by the observatory server. Each agent runs in its own ptyd
pane; the server is the orchestrator that decides whose turn it is, types prompts into
panes, and reads results back out of a shared append-only log.

Agents and the server communicate through **files under the crew dir**, never directly:

- The server **types into** a pane and **reads the pane screen** (idle detection) plus the
  crew **`log.md`**.
- An agent **writes to `log.md`** only via a generated per-role wrapper script
  (`crew_runs/<id>/bin/<token>`) — it never hand-edits files. Each wrapper bakes in the
  crew dir, role code, role token, and the agent's name, so it works from *any* fresh
  tool-call shell with no persistent environment (the load-bearing robustness property for
  AI agents whose shell env does not survive between tool calls).

### The P0 import-guard invariant (safety model)

`crew/` is deliberately a **sibling** of the read-only `observatory/` package, *not* under
it. The startup self-check (`runtime/guard.py`) scans only `app.py` + `observatory/**` +
`api/**` + `runtime/**` (widened from `app.py` + `observatory/**` by the ARCH refactor's
A1 card, when the route split introduced `api/`/`runtime/`); `crew/` is unscanned, which
is what legitimately lets it **write** coordination artifacts and run `git`. To keep the
"zero new privileged surface" invariant intact, two disciplines hold:

1. **crew drives agents ONLY through `observatory.actions`** — the single allowlisted write
   surface (`send_to_pane_by_id`, `spawn_crew_agent`/`spawn_agent_pane`, `close_pane`). It
   must **NEVER import `ptyd_client`** (or `observatory.ptyd_client`) for writes. Read-only
   reads go through `observatory.holo_terminal` (`capture`, `list_panes*`, `pane_pid`,
   `PaneState`) and `observatory.normalize` — never ptyd.
2. **Every file write goes through `crew/manifest.py`** and stays under
   `config.CREW_RUNS_DIR` (path-contained; a `..`/absolute escape raises).

Discipline (1) is **enforced by a test**, not just convention:
`tests/test_crew_p0.py::test_crew_import_guard` AST-walks every `crew/**/*.py` and fails if
any `import`/`from … import` targets a module ending in `ptyd_client`. This makes the
invariant machine-checked rather than voluntary.

The package init (`__init__.py`) exposes exactly one symbol, `get_registry()`, a lazy
singleton so `from crew import get_registry` stays cheap and side-effect-free.

---

## 2. The engines (A, B, C)

All engines share one substrate (sensing, drive, manifest, models, roles) and the same
injectable dependencies (`sensor`, `driver`, `clock`, `sleep`, `is_ai`, `on_event`) so the
state machine runs deterministically in tests without real panes. **Only the turn-decider
differs.**

### Engine A — `engine_a.py` (headless deterministic "Crew Pipeline")

A linear state machine over a **fixed ordered role list** (`state.order`). No "phase"
concept — just an index `i` walking the order.

- For role `order[i]`: send its turn-prompt, then wait until the pane settles to **IDLE**
  *AND* a new `log.md` entry from that role appears (the AND prevents a frozen screen from
  advancing a turn).
- **Gate roles** (AU/TE/SU) must emit a `DECISION:` verdict. If the role finished
  (idle+entry) but emitted no verdict, the engine **nudges once** with the exact verdict
  command; still no verdict → `needs_operator` (crew blocks).
- Verdict routing:
  - `PASS` → advance `i += 1`.
  - `NEEDS_FIX` / `FAIL` → route **back to the coder** (`_coder_index()`; falls through to
    `i+1` only if there is no CO role).
- **Worker roles** (CO/PO/RS/DO/IN) hand off ONLY on an entry ANCHORED at `DONE:` — the
  **worker handoff gate** (`log_readers.is_done_entry`, emitted by `bin/<role> done "summary"`),
  the worker mirror of a gate's `DECISION:`. Anything else they log is a **progress note** that
  advances nothing. Held exactly like the plan gate: nudge once naming the command, then alert +
  operator-pause under the finite backstop, auto-resuming the instant the handoff lands.
  *Why:* the engines used to advance on ANY new entry, so a coder's mid-work "…Now implementing."
  spawned the auditor against a clean tree (live, crew 2026-07-17_0002). Prose that merely
  MENTIONS `DONE:` mid-line never counts — same anchoring rule as `BLOCKER:`.
- **PL (the planner) is exempt** from the token: its turn is already gated on a real deliverable,
  the PLAN FILE, which is a stronger signal than a self-declared token. (Engine R's researchers
  are exempt for the same reason — they hand off by flipping their `STATUS.txt` row.)
- A **`BLOCKER:`** from *any* role after the turn grant → crew `BLOCKED`, audited as
  `"BLOCKER from <role>: ..."` — a stage's own judgment that the run is at a dead end.
- An **engine-internal fault** (pane gone, spawn/open failure) is NOT that judgment: it is a
  distinct `"engine_fault"` outcome, audited as `"engine fault for <role>: ..."`, never phrased
  as a BLOCKER from anyone, so nothing reading the log downstream mistakes the engine's own
  plumbing failing for a stage rejecting the work (both still leave the crew `BLOCKED` — the
  split is in the log text, not the crew's status enum).
- **DONE** when `i` advances past the last role — only reachable after the terminal gate
  PASSes.
- Turn timeout (`CREW_TURN_TIMEOUT_S`) → `BLOCKED`. An agent parked on a permission prompt
  (`ASKING`) beyond `CREW_ASKING_LIMIT_S` → `needs_operator`.

Used by presets **S1–S6** (`engine="A"`, unique role codes).

### Engine C — `engine_c.py` (S7's reborn "Linear Pipeline")

A pure identity subclass of `EngineA` — no method is overridden. S7's order
(`CO → TE → AU → SU`) already runs the exact algorithm above: any gate `NEEDS_FIX`/`FAIL`/
`REJECT` routes back to the coder, a reworked hand-off re-enters the pipeline **forward**
through every gate again, and the terminal SUPERVISOR is the only verdict that can ship.
`EngineC` exists as its own module/class purely for a stable dispatch identity
(`engine="C"`) and so S7's future evolution never entangles with S1–S6's `EngineA` — not
because the algorithm differs. Peer-addressing (`msg`/`directive`) is refused outright for an
engine-C crew (the generated dispatcher derives the engine straight from crew.md's own
frontmatter — never a caller-supplied flag, so it cannot be forged by invoking the dispatcher
directly): S7 is
the one preset whose acceptance rule is "no pane ever messages another pane; the engine is the
sole message bus."

Used by preset **S7** only (`engine="C"`, unique role codes, reclaimed from the retired hub).

### Engine B — `engine_b.py` (supervisor-led relay, "Agent Team")

A **Supervisor (SU) robot is the team lead**; the Python layer is a *relay*, not the
decider. Loop:

1. Nudge SU: "you are the lead — issue a directive, or finish with `verdict PASS`".
2. Wait for SU to either: log `DECISION: PASS` → **DONE**; log a `BLOCKER:` → blocked;
   or emit one or more `DIRECTIVE: @<role> <task>` lines.
3. **Relay** each directive to the named teammate: drop the task into that role's inbox,
   send it as a turn-prompt, and wait for that teammate's result (a verdict or a fresh log
   entry). `_relay` runs directives **concurrently** (`asyncio.gather`) — several directives
   issued in ONE SU turn are carried at the same time.
4. Carry results back; the next SU turn prompts SU to read them. SU loops until PASS or
   BLOCKER. If a teammate reports a BLOCKER, the crew fails. If SU goes idle with no
   directive and no decision, it's nudged once, then `stall` → blocked.

The engine reads exactly ONE verdict: the **supervisor's**. A worker's result comes back as an
opaque string — it is never parsed as a vote and never tallied. (That, plus the absence of any
per-coder branch isolation, is why the two presets that promised otherwise — S8 "Parallel Coders"
and S9 "Audit Panel (vote)" — were RETIRED rather than repaired. See §`presets.py`.)

Requires an SU role (no SU → immediate `BLOCKED`). **No preset uses this engine any more** —
S7 ("Supervisor Hub"), the only preset that ever did, was RETIRED (see §`presets.py`) and its
CODE was later reclaimed for `EngineC`'s linear pipeline above — S7 never runs `EngineB` again.
`EngineB` is not deleted: research engines R8/R9 subclass it (`engine_r.py`), so it survives as
their substrate.

`CrewRunner.run` (in `service.py`) picks the engine from `state.engine`: `"R"` → `EngineR`,
`"C"` → `EngineC`, else `EngineA`. The create path REFUSES an `engine="B"` override outright (no
preset validates a hub-shaped order any more, so forcing it would only misroute onto `EngineA`
silently).

---

## 3. Verdict tokens, gates & the completeness contract

The log entry shape (emitted by the role dispatcher `common/role_cli.py`, parsed by `normalize._ENTRY_RE`):

```
[<iso-ts>] <name> (<role-token>): <text>
```

| Token in `<text>`        | Meaning                                  | Emitted by                | Engine effect |
|--------------------------|------------------------------------------|---------------------------|---------------|
| `DECISION: PASS — …`     | goal DONE (terminal)                     | gate role (`verdict PASS`) | A/C: advance / DONE at end · B: SU PASS → DONE |
| `DECISION: NEEDS_FIX — …`| work incomplete, continue                | gate role                 | route back to coder |
| `DECISION: FAIL — …`     | work is wrong                            | gate role                 | route back to coder |
| `DECISION: REJECT — …`   | supervisor rejects the work (S7/`EngineC`)| supervisor (`verdict REJECT`) | route back to coder |
| `DONE: …`                | WORKER handoff — its turn is complete    | worker role (`done`)      | the ONLY thing that advances a worker's turn (A/C) |
| `BLOCKER: …`             | stop the crew, operator needed           | any role (`blocker`)      | crew → BLOCKED |
| `QUESTION: …`            | agent needs info                         | any role (`question`)     | logged (no auto-stop) |
| `DIRECTIVE: @<role> …`   | SU assigns a task                        | supervisor (`directive`)  | Engine B relay only — **refused** on engine C |
| `@<role> …` + inbox file | peer message                             | any role (`msg`)          | inbox drop + log line — **refused** on engine C |
| `joined, ready.`         | all-aboard handshake                     | every role (`join`)       | satisfies `_wait_aboard` |

`msg`/`directive` are refused outright (exit 2, nothing written) on an engine-C crew: the
generated `bin/<role>` wrapper bakes `--engine <state.engine>` and the shared dispatcher gates
on it — S7 is a strict pipeline where the ENGINE is the sole message bus, so no pane may
address another, not even inertly.

**`GATE_ROLES = ("AU", "TE", "SU")`** (`models.py`). AU is the universal gate; TE gates
when terminal (S3); SU signs off (S4, S7/`EngineC`, and all Engine B). `CrewState.verdict_roles()`
computes the lowercased token set passed to the verdict parser — every gate role present in
the order, plus `"auditor"` always (AU gates even if implicit).

Verdict parsing: `sensing.newest_verdict_after()` applies `normalize._verdict_kind()` only
to entries whose role is in `verdict_roles`, returning the **highest-index** match after a
pointer (so the newest verdict wins). Pointers are entry **positions** in the ordered
entries list, not byte offsets.

### The completeness contract (`roles.py` → `_GATE_COMPLETENESS_CLAUSE`)

Appended to **every** gate role's briefing (TE/AU/SU), in the always-appended
machine-contract section so an operator custom brief can't override it away. Root cause it
fixes: a gate role emitting a *scoped/partial* PASS ("this slice looks good") that the
engine reads as terminal, ending a multi-phase crew with the goal unfinished. Rules it
states: emit `PASS` **only when the ENTIRE goal and EVERY acceptance criterion are met and
verified**; anything remaining → `NEEDS_FIX` (or `FAIL` if wrong); a scoped PASS is not
allowed; when in doubt, `NEEDS_FIX`.

---

## 4. Per-file reference

### `__init__.py`
Package docstring documents the sibling/import-guard safety model. Exports only
`get_registry()` (lazy import of `service.get_registry`).

### `models.py` — pure data + (de)serialization (no I/O)
- **Role codes** `ROLE_CODES = (PL, RS, CO, PO, TE, AU, SU, DO, IN)` with `ROLE_TITLES`
  (Planner/Researcher/Coder/Polisher/Tester/Auditor/Supervisor/Documenter/Integrator) and
  `ROLE_TOKEN` (lowercased log tokens). **One canonical token end-to-end**: manifest key →
  `ROLE_TOKEN` → briefing → `verdict_roles` → the log line.
- `GATE_ROLES = (AU, TE, SU)`.
- Crew status constants: `FORMING, ALL_ABOARD, RUNNING, BLOCKED, DONE, ABORTED`.
- `role_token(code)` — lowercased token; a disambiguated duplicate `CO#1` stays `co#1`, a
  plain `CO` becomes `coder`.
- **`CrewMember`** dataclass: `role`, `pane_id` (ptyd session id), `name`, `joined`,
  `joined_at`, `last_turn_ts`, `briefing` (operator custom md — runtime-only, written to a
  file, NOT persisted in crew.md). `to_dict`/`from_dict` round-trip.
- **`Directive`** dataclass: Engine B mailbox item (`to_role`, `text`, `issued_at`,
  `from_role="SU"`).
- **`CrewState`** dataclass — the persisted state: `crew_id`, `engine` (A|B), `preset`,
  `goal`, `order` (ordered role codes / hub members), `members` (code→`CrewMember`),
  `status`, `workspace`, `branch`, `repo_root`, `current_turn`, `pointers`, timestamps,
  `all_aboard_deadline`. `to_frontmatter`/`from_frontmatter` (crew.md YAML), `to_dict` (the
  `/api/crew` JSON, same shape), and `verdict_roles()`.

### `roles.py` — briefings + short typed pointers
Two delivery surfaces:
- **`render_briefing(code, crew, crew_dir)`** → the FULL per-role markdown, written to
  `briefing_<token>.md` (read, not typed — multi-line is fine). Contains goal, workspace
  path, the duty (or the operator custom brief if present), the gate completeness clause for
  gate roles, the roster, the exact crew-command cheatsheet, and the turn protocol. The
  engine note differs per engine (A: "wait for your turn, don't loop"; B: "the supervisor
  will message you").
- **`bootstrap_pointer(...)`** / **`turn_prompt(...)`** → SHORT, SINGLE-LINE strings the
  engine TYPES into the pane (Ink/React TUIs swallow long/multi-line input). `is_ai`
  branches: AI panes get prose ("run `…/bin/<tok> join`, then read the briefing file");
  shell panes get a literal command line.
- `ROLE_DUTIES` — the one-line duty per role. `crew_cmd(crew_dir, code)` → absolute wrapper
  path. `_roster_table` / `_GATE_COMPLETENESS_CLAUSE` (see §3).

### `presets.py` — scenarios S1–S7
Frozen `Preset(code, label, engine, order, min_agents, topology, rework_target="CO")`.
`get(code)` (case-insensitive), `is_engine_a(code)`, `DEFAULT_PRESET = "S5"`.

| Code | Label                          | Engine | Order                          | Min | Topology  |
|------|--------------------------------|--------|--------------------------------|-----|-----------|
| S1   | Pair (coder↔auditor)           | A      | CO → AU                        | 2   | linear    |
| S2   | Research→Code→Audit            | A      | RS → CO → AU                   | 3   | linear    |
| S3   | Plan→Code→Test                 | A      | PL → CO → TE                   | 3   | linear    |
| S4   | Code→Test→Audit→Supervise      | A      | CO → TE → AU → SU              | 4   | linear    |
| S5   | Full Pipeline *(default)*      | A      | PL → CO → PO → TE → AU         | 5   | linear    |
| S6   | Full SDLC + Docs + Integrate   | A      | PL → CO → PO → TE → AU → DO → IN| 7  | linear    |
| S7   | Linear Pipeline                | C      | CO → TE → AU → SU              | 4   | linear    |

**The presets run S1–S7.** S8 ("Parallel Coders", `SU CO CO TE`) and S9 ("Audit Panel (vote)",
`SU AU AU AU`) were RETIRED — deleted as PRESETS entries, not renamed, and their codes are
burned (nothing is renumbered into them): S8 put two coders in ONE workspace with no branch
isolation and no lock (last writer silently wins), and S9's vote was never counted — engine B
reads only the SUPERVISOR's verdict, so `topology="voting"` was a label the engine never
branched on. S7 ("Supervisor Hub", `SU CO TE AU`, engine B) was retired too, but its code was
NOT burned: it is RECLAIMED here for `EngineC`'s linear pipeline (§2) — the opposite topology of
the hub it replaces. Its box tree (`prompt_boxes/S7/`) survived the retirement untouched and is
now REWIRED, unlike S8/S9's, which are gone outright. `EngineB` itself is not deleted either
way: research engines R8/R9 subclass it, so it lives on purely as their substrate. Crew runs
recorded under S8/S9 (or an OLD S7 crew from before the reclaim, engine B) still open on /crew:
an unknown/retired preset code — or a historical engine that no longer matches what its preset
code means today — degrades (no preset chrome, or the current preset's boxes for a resumed
history), it never raises.

No preset on engine A repeats a role code today. The RESEARCH presets still do — R8 is
`(RS, RS)` and R9 `(RS, RS, SY)` — so duplicates are keyed `RS#1`/`RS#2` (and `CO#1`/`CO#2` for any
future repeat) at create time by `service._disambiguate_order`.

### `manifest.py` — the ONLY crew file writer
Owns every write under `CREW_RUNS_DIR/<crew_id>/`. Path safety: `crew_dir()` and `_safe()`
resolve and `.relative_to()`-assert containment (a `..`/absolute escape raises — the
compensating guard for crew/ being outside the AST self-check). `_CREW_ID_RE` whitelists ids.
- `with_lock(crew_id)` — per-crew advisory lock on `.crew.lock` (`observatory.platform.make_file_lock`:
  `flock` on POSIX, `msvcrt.locking` on Windows), guarding crew.md RMW + log append.
- **crew.md round-trip**: `write_crew_md` (atomic tmp + `os.replace`, YAML frontmatter),
  `read_crew_md`, `_frontmatter`.
- **log.md**: `append_log` (one engine/system audit line, locked), `_log_header`.
- `put_inbox(crew_id, to_role, from_role, text)` — drops a peer/directive message file.
- **Emitted helper scripts**: `write_crew_cli` freezes the ONE shared, stdlib-only role
  dispatcher (`common/role_cli.py`, also the train's) plus the platform package it locks with into
  `bin/lib/`, then writes `bin/crew` + per-role `bin/<token>` launchers — `#!/bin/sh` scripts
  that exec the observatory's own Python on that copy with the context baked in as
  `--dir/--code/--role/--name[/--work-order]` flags, so they work from any env (plus
  `bin/<token>.cmd` twins on Windows). Subcommands `join|log|done|verdict|blocker|question|msg|
  take|directive|status` (`done "summary"` is the WORKER handoff — the worker mirror of a gate's
  `verdict`); appends take `.crew.lock` and emit the exact entry shape. A jailed `lean` soldier's
  launcher runs the copy through the `/workspace/.crew/bin` bind, trying the observatory's base
  interpreter and then the distro's `/usr/bin/python3` (the jail binds only `/usr` and `/bin`).
  **Accepted deviation from byte parity (operator ruling, 2026-10-27), inside the jail only:**
  the retired bash dispatcher read crew.md's front matter with `awk`, which resolves through
  `/etc/alternatives` — not bound in the jail — so in-jail `status --work-order` printed no crew
  state and engine-C `msg`/`directive` were not refused. The Python dispatcher needs no `awk` and
  behaves as designed there; `/etc/alternatives` stays unbound. `tests/test_role_cli_parity.py`
  (`test_crew_lean_variant_inside_a_real_jail`) asserts exactly this difference and byte parity
  for everything else. The retired bash dispatcher is kept only as a parity fixture
  (`tests/fixtures/bash_role_dispatchers/`). `write_crew_env` emits `crew_env.sh` for shell
  panes (`source`-able: cd workspace, prepend `bin/` to PATH).
- **`init_crew(state)`** — idempotent full bootstrap under the lock: inbox dirs, log header,
  crew.md, helper scripts, env, and per-role `briefing_<token>.md` files.

### `drive.py` — the ONLY way crew types into / spawns / closes a pane
Wraps `observatory.actions`; reads re-snapshot via `observatory.holo_terminal.capture` (read-only,
**not** ptyd). Reproduces the Ink/React submit recipe the gated surface lacks (the
load-bearing sleeps live here, since `actions` has no delay param):
- **`brief(pane_id, text)`** — flatten to one line → chunk → `ctrl-u` clear → settle → type
  chunks (no Enter) → settle → verify the typed tail **landed** on screen (retry up to 3× —
  a TUI render race can eat keystrokes) → Enter → for long input (>180 chars) a conditional
  **2nd Enter** if the tail is still in the input box. A per-pane `asyncio.Lock` makes one
  logical message atomic vs another crew or the `/live_pty` send box.
- **`nudge`** — same recipe, used for turn-prompts.
- **`prepare_pane`** — clears an AI agent's STARTUP gates before briefing: waits for claude
  to render, answers the Bypass-Permissions consent and trust-this-folder menus, then
  *actively* confirms input is accepted by typing a sentinel and verifying it echoes (the
  only reliable "ready" signal). Best-effort, never raises; shell panes skip it.
- `spawn(runtime, cwd)` → `actions.spawn_crew_agent` (the **autonomous** auto-accept argv,
  not the interactive UI spawn — a crew runs unattended). `close` → `actions.close_pane`.
  `interrupt` (Escape), `cd_into_workspace`, `pane_exists` (read-only fail-fast).

### `sensing.py` — read-only turn/verdict/join detection
- **`CrewSensor`** — owns its OWN `holo_terminal.PaneState` instance (not the board singleton, to
  avoid racing the unlocked board dict). `pane_state()` → PROCESSING/ASKING/IDLE/WAITING.
  `is_done_with_turn()` → `(done, state)`; done iff IDLE held continuously ≥ `settle_s`
  (`CREW_TURN_SETTLE_S`); PROCESSING/ASKING ⇒ not done.
- log.md reads (no PaneState): `newest_entry_index` (pointer baseline at grant),
  `newest_verdict_after` (highest-index gate verdict after a pointer),
  `newest_entry_after` (implicit handoff by a non-gate role),
  `parse_directives` (Engine B `DIRECTIVE: @role task` lines, optionally by author),
  `join_status` (token → joined bool), `log_tail` (last n raw lines for the API panel).

### `models`/`engine_a`/`engine_b` — see §2.

### `inject.py` — payload classification + chunking
`is_ai_pane(agent_kind, argv)` — True for claude/codex panes (codex runs as `node`), False
for shell. `chunk(text, budget=400)` — collapse newlines → single line, split into
≤budget-char pieces so no single PTY write triggers Ink "Pasted Content" grouping.

### `workspace.py` — the shared work dir
`WorkspacePlan(path, branch, is_worktree, repo_root, base_ref, note)`. Runs `git` via
subprocess (legal here — unscanned sibling); never raises out of prepare/teardown.
- **`prepare(crew_id, target_repo, mode="worktree", base_ref="HEAD")`** — if the target is a
  git repo, makes a **worktree** at `<repo>/<CREW_WORKTREE_SUBDIR>/<crew_id>` on branch
  `crew/<crew_id>` (suffixed with a timestamp if the branch already exists), gitignores the
  subdir. Plain-dir fallback at `crew_runs/<id>/workspace` when the target isn't a repo or
  worktree-add fails (degrades with a `note`). Target defaults to `config.AGENT_SPAWN_CWD`.
- `teardown(crew_id, plan, keep_branch=True)` — `git worktree remove --force` + `prune`;
  keeps the branch by default (for the human / Integrator). Idempotent; plain dirs retained
  for `gc_old`. `gc_old(retain_days)` sweeps stale plain workspaces. `status(plan)` reports
  exists/dirty.

### `service.py` — `CrewRegistry` + `CrewRunner`
The only module `api/crew.py` route handlers import. Drives agents only through `crew.drive`.
- **`CrewRunner`** — holds `state`, `is_ai`, `ws_plan`, the asyncio `task`, and the engine;
  `run()` builds EngineA/B from `state.engine` and runs it, converting a crash to `BLOCKED`
  (CancelledError re-raised cleanly so shutdown emits no final keystroke).
- **`CrewRegistry`** — `crews` (id→runner), `claimed_panes` (test-and-set under a
  `threading.Lock` so two creates can't double-claim a pane), `_roster_sensor`.
  - `roster()` — live assignable robots (one per ptyd session), **excluding the operator's
    own controlling terminal** (a pane whose process is an ancestor of this server — found
    via `_ancestor_pids()` over `/proc`; remembered in `.operator_panes`). Each entry carries
    pane_id, command, agent_kind, is_ai, claimed, live pane state.
  - Custom briefings: `_resolve_briefing` (modes `paste`/`file`/`default`),
    `_read_briefing_file` (path-contained read from `CREW_BRIEFINGS_DIR`), `briefing_files`.
  - **`create(...)`** — the crew builder. Two pane-sourcing modes:
    **assignments** (web UI: `{ROLE: pane_id}` claim already-open panes) vs **spawn/runtime**
    (CLI/skill: spawn a fresh autonomous agent per role into the workspace). Validates the
    preset, disambiguates duplicate codes, enforces 2 ≤ agents ≤ `CREW_MAX_AGENTS`, validates
    every runtime *before* spawning (rejects unknown/placeholder runtimes). Workspace is
    prepared FIRST (spawned agents start inside it). Atomically reserves panes. On any failure
    it **releases the reservation and kills freshly spawned panes** (leak nothing). Returns
    `{ok, crew_id, state, workspace, branch, worktree, ws_note, spawned}`.
  - **`send_pair(crew_id)`** — onboard + brief every pane concurrently, then start the engine
    task. Per pane: `prepare_pane` (AI only) → `bootstrap_pointer` → `brief`. Reconstructs a
    runner from crew.md after a server restart (re-derives `is_ai` from the live roster,
    rebuilds the workspace plan). Registers a done-callback that **releases panes** when the
    runner finishes (DONE/BLOCKED/ABORTED don't kill panes).
  - Reads: `get_state`, `list_states`. Other: `nudge`. `_release_panes`.
  - **`abort(crew_id)`** — set ABORTED, cancel the task, release panes, teardown the
    worktree (keep branch).
  - **`close_panes(crew_id)`** — kill a FINISHED crew's agent panes (refuses while running —
    abort first); returns `{ok, closed, failed}`.
  - `shutdown()` — cancel + await all runner tasks on app shutdown.
- Module singleton `get_registry()`.

### `cli.py` — see §6.

---

## 5. Lifecycle

```
create ─► workspace.prepare ─► spawn-per-role (or claim panes) ─► reserve panes ─►
manifest.init_crew ─► [Send-Pair] prepare_pane + brief each pane ─► engine task starts ─►
  all-aboard handshake (every role logs `join`) ─► run loop ─►
    Engine A: walk order, gate on verdicts, NEEDS_FIX/FAIL → coder
    Engine B: SU directs → relay to teammates → SU signs off
─► DONE | BLOCKED | ABORTED ─► panes released ─► (optional) close_panes / abort teardown
```

1. **create** (`POST /api/crew`) — pick a preset, resolve goal + pane source, build
   `CrewState` (status `FORMING`), set `all_aboard_deadline = now + CREW_ALL_ABOARD_S`.
2. **workspace prepare** — per-crew worktree on `crew/<crew_id>` (or plain dir).
3. **spawn-per-role** (CLI/skill) or **claim** already-open panes (web UI); panes
   atomically reserved in `claimed_panes`.
4. **`init_crew`** — write crew.md, log.md header, `bin/crew` + `bin/<token>` wrappers,
   `crew_env.sh`, and per-role `briefing_<token>.md`.
5. **Send-Pair** (`POST /api/crew/<id>/send_pair`) — for each pane: clear startup gates
   (AI) then type the bootstrap pointer (brief). Then create the engine asyncio task.
6. **all-aboard** — the engine waits until every role posts a `join` line, or blocks at the
   deadline (`missing: …`).
7. **run** — Engine A or B (see §2). State persists to crew.md on every transition; the
   loop re-reads crew.md each iteration so an abort takes effect promptly.
8. **DONE / BLOCKED / ABORTED** — terminal. Panes are released (reusable) but **not killed**
   on DONE/BLOCKED (the work is on the branch; the operator may still read the panes).
9. **close** (`POST /api/crew/<id>/close`) — kill the finished crew's panes (cleanup);
   **abort** (`POST /api/crew/<id>/abort`) — cancel a running crew and tear down the
   worktree (branch kept).

### Key config knobs (`observatory/config.py`)
| Constant | Default | Meaning |
|----------|---------|---------|
| `CREW_RUNS_DIR` | `<suite>/crew_runs` | on-disk crew artifacts root |
| `CREW_WORKTREE_SUBDIR` | `.crew-worktrees` | per-crew worktree location in the target repo |
| `CREW_BRIEFINGS_DIR` | (env) | custom briefing `.md` library |
| `CREW_MAX_AGENTS` | 8 | hard cap on crew size |
| `CREW_TURN_SETTLE_S` | 6.0 | IDLE hold before a turn counts done |
| `CREW_TURN_TIMEOUT_S` | 900.0 | hard ceiling per turn |
| `CREW_ALL_ABOARD_S` | 86400.0 | join deadline for every agent; `/settings` can persist an override in `agent_observatory/config/operator_settings.yaml` |
| `CREW_SU_STALL_S` | 120.0 | Engine B SU idle-with-no-directive nudge window |
| `CREW_ASKING_LIMIT_S` | 90.0 | stuck-on-prompt → needs-operator |
| `CREW_POLL_S` | 3.0 | sensing cadence |
| `CREW_RETAIN_DAYS` | 7 | plain-workspace gc retention |
| `CREW_RUNTIMES` | claude, codex, opencode, qwen, antigravity, kimi, local, hermes, grok | spawn argv per runtime |
| `CREW_RUNTIME_PLACEHOLDERS` | empty | runtimes that fail-clean on spawn |
| `CREW_RUNTIME_POLICY` | `local` jailed in the arena; every other runtime in its worktree | sandbox, cwd and briefing per runtime |

Real runtime argvs are autonomous: `claude --dangerously-skip-permissions`,
`codex --dangerously-bypass-approvals-and-sandbox`.

**The `local` runtime is Linux only.** It runs inside the `Local_AI_Testing_Arena/` jail
(bubblewrap and a network namespace, plus a `systemd-run --user` scope when `ARENA_CGROUP` is
on; built by `crew/arena.py`), and macOS and native Windows have none of them. There its
spawn fails; it never falls back to running unjailed. The hosted runtimes are not jailed and
work on every platform.

---

## 6. `crewctl` CLI

`bin/crewctl` is a thin bash wrapper that resolves the package dir from its own location,
prefers the package-local `.venv/bin/python` (has httpx), and `exec`s `python -m crew.cli`.
`crew/cli.py` is a **thin HTTP client** over the running observatory (default
`http://127.0.0.1:${OBSERVATORY_PORT:-8131}`; overridable via `OBSERVATORY_HOST`/`PORT` or
`CREWCTL_BASE`). It owns no crew state — every call goes through the same `/api/crew` surface
the web page uses, so any crew started here shows up live on `/crew`. Exits non-zero with a
clear message if the server is down or a runtime is a placeholder.

| Subcommand | Calls | Does |
|------------|-------|------|
| `presets` | `GET /api/crew/presets` | list S1–S7 + R8/R9 (code, engine, role chain, label; `*` = default) |
| `runtimes` | reads `config.CREW_RUNTIMES` locally | list runtimes + ready/placeholder status + argv |
| `start --preset Sx [--goal/--goal-file] [--runtime] [--role-runtime] [--repo] [--engine] [--briefing ROLE=FILE.md]…` | `POST /api/crew` then `POST /api/crew/<id>/send_pair` | spawn agents + create + send-pair; prints crew id, workspace, branch, briefed/blocked, and the `/crew` watch URL |
| `status [crew_id]` | `GET /api/crew` + `GET /api/crew/<id>` | one crew's status + goal/order/workspace + aboard/waiting + per-role session ids + log tail. No id → newest active crew |
| `list` | `GET /api/crew` | all crews (active + recent), newest first |
| `abort <crew_id>` | `POST /api/crew/<id>/abort` | abort a running crew (cancel loop + tear down worktree, keep branch) |
| `close <crew_id>` | `POST /api/crew/<id>/close` | close a finished crew's agent sessions (refused while running) |

Goal precedence in `start`: `--goal` > `--goal-file` > `crew_goal.md` in cwd (empty/missing
→ clear error). `--role-runtime CO=claude,AU=codex` maps to the `spawn` payload;
`--briefing CO=plan.md` (repeatable) maps to per-role `{mode:"file"}` briefings resolved from
`CREW_BRIEFINGS_DIR`.

(There is no separate top-level `presets`/`runtimes` *server* endpoint beyond
`/api/crew/presets`; `runtimes` is computed client-side from config so the CLI and server can
never disagree.)
