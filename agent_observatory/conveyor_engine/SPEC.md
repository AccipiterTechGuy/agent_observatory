# conveyor_engine — SPEC (the engine's contract)

The Crew Train's departure engine. It DRIVES the one board store (`train_store.py` +
`train/`) — picking the next card off 🚉 ON RAILS, running it through the fixed crew
pipeline, and landing it in ✅ SHIPPED.

## ⚖ Separation contract (the law)
- `conveyor_engine/` **NEVER** imports `crew` or `crew.*`. The proven pieces of
  `crew/engine_a.py` / `engine_b.py` are **COPIED and adapted** into this package in
  later bites — never imported. After extraction the two engines live separate lives;
  a `crew/` refactor can never break the train, and vice versa.
- Enforced structurally by `tests/test_conveyor_separation.py` (an AST guard that fails
  on any import of the `crew` package or a bare `crew.*` reference under this folder).
  This test is **permanent**.
- Allowed shared surfaces (the same ones a human uses): `train_store` (the train's OWN
  store), `train/agent_config.json`, and `observatory.*` core (normalize / holo_terminal
  / config) in later bites. There is **no second store and no second truth** — every
  status change goes THROUGH `train_store`'s public API.

## Statuses the engine OWNS
The board's six columns are `designing · loadout · on_rails · in_progress · blocked ·
shipped` (owned by `train_store.VALID_STATUSES`). Humans/AI move cards only up to
🚉 ON RAILS; the engine owns everything past it:

    🚉 on_rails ──depart──▶ 🚂 in_progress ──ship──▶ ✅ shipped
                              │        ▲
                     block ▼        │ auto_return
                           ⛔ blocked ┘   (NEEDS_FIX ⇄ CO rework loop)

## The picker (`picker.py`) — `pick_next(cards) -> (card|None, skipped)`
Given the WHOLE board (every card, any status):
1. **One departure at a time, board-wide** — any card `in_progress` ⇒ `(None, [])`.
2. Candidates = `on_rails` cards in **board order** (`order` ascending), top-down.
3. **🎫 Track-skip** — skip (silently, it's just waiting) any candidate whose `track`
   (1..8) is shared by a card currently `blocked` or `in_progress`. A blocker on track 2
   freezes ONLY track 2; `track: null` cards are singletons (a blocked null-track card
   freezes nothing).
4. **Departure preconditions** (per candidate) — `sealed` true · `repo_path` non-empty ·
   its resolved path (via `train_store._resolve_repo_path`) exists as a directory. A
   candidate that FAILS is **skipped LOUDLY**: appended to `skipped` as `(slug, reason)`
   — a legacy sealed-without-repo card can never depart silently.
5. First surviving candidate wins ⇒ `(card, skipped)`; no survivor ⇒ `(None, skipped)`.

## The repo probe (`repo_probe.py`) — `classify(resolved_path) -> str`
Pure, side-effect-free classification of a departure target (no git call, no mutation):
- `git_root` — the path IS its own git toplevel (carries `.git` HERE: a dir for a normal
  clone, a FILE for a linked worktree).
- `non_git` — no `.git` HERE, **even if nested inside a parent repo**. T2b will
  `git init` THIS folder, never the parent (Holy launch rule).
- `missing` — not an existing directory.

## The transitions (`transitions.py`) — engine-owned moves
Each goes through `train_store.move_card` + `update_card` (no schema change — the
`crew_id`/`verdict`/`merge_hash` slots already exist) and GUARDS its FROM state strictly
(wrong state ⇒ `ConveyorError`, nothing written):
- `depart(slug, run_id)` — `on_rails → in_progress` (+ `crew_id=run_id`).
- `block(slug, verdict_text)` — `in_progress → blocked` (+ `verdict`).
- `auto_return(slug)` — `blocked → in_progress` (rework-loop return leg).
- `ship(slug, verdict_text, merge_hash="")` — `in_progress → shipped`.

## Conventions for the later bites (fixed 2026-07-05, T2b–T2d)
- **Departure**: engine spawns each role's AGENT from the card's sealed ⚙ LOADOUT and
  sends the SETUP SEQUENCE exactly as the preview showed (`/model` → `/effort` → brief,
  `auto` lines OMITTED), then departs with `--repo <resolved card.repo_path>`. The card
  is the single source of truth; the engine re-resolves nothing.
- **Run dirs**: `train_runs/<YYYY-MM-DD_NNNN>/` at the suite root (gitignored, mirrors
  `crew_runs/`) — `log.md` + `run.json` + `bin/<role>` verdict scripts (copied pattern
  so `observatory.normalize.index_log_md` parses as-is).
- **Worktrees**: `.train-worktrees/<run_id>` on branch `train/<run_id>` — the train's OWN
  prefixes, never `.crew-worktrees/`.
- **Store door**: `OBSERVATORY_TRAIN_DIR` (already in `train_store.py`) lets tests use tmp
  stores and lets a worktree-run engine drive the REAL board store (the T2d maiden run).
- **⛔ two kinds**: a gate NEEDS_FIX mirrors onto the card + auto-returns on the next PASS
  (run keeps going); a TERMINAL blocker (BLOCKER:, all-aboard fail, turn timeout,
  operator-wait cap) ends the run with the card STAYING ⛔.
- **⛔ HELD (2026-10-20)**: a third state — the card is ⛔ `WAITING FOR OPERATOR: <question>`
  but the run is ALIVE (driver, lane lock, panes; run.json `held`). Entered by an SU
  `blocker-hold` ruling or a `QUESTION: OPERATOR:`; left by an `OPERATOR RULING` log entry
  (⛔→🚂, the ruling verbatim to the named role) or the operator-wait cap (terminal). An ENDED
  blocked run can be RESUMED on its own worktree/branch (`trainctl resume`). See PLAN.md "HOLD +
  RESUME".
- **Merge toggle** `crew_train.supervisor_merges`: absent/OFF is the default until T5
  ships the Settings UI — v1 ships branch-ready. Merge and push stay separable in code.
- **SU briefing source**: `conveyor_engine/templates/SU_BRIEFING_TEMPLATE.md` (committed extract; `Research_main/`
  is gitignored, so crews read the docs copy).

## T2a boundary
PURE LOGIC, ZERO PANES. No pane/ptyd/subprocess/spawn code, no `train_store.py` changes,
no `app.py` routes, no UI/JS/template changes, no changes under `crew/`, no new deps. The
transport seam (DryRun + Live) and everything that touches panes arrives in T2b.

## T2b boundary (this bite) — the engine's HANDS (COPY-adapt crew/, DRY-RUN first)
The pane-touching surfaces, each COPIED from the proven `crew/` piece and adapted (never
imported — the AST guard stays green):
- `workspace.py` — `prepare(run_id, resolved_repo_path)` → a worktree at
  `.train-worktrees/<run_id>` on branch `train/<run_id>` off the target's HEAD; a `non_git`
  target is `git init`-ed IN PLACE first (never the parent — Holy launch rule); `teardown`
  keeps the branch by default and refuses to destroy a dirty tree. Train's OWN prefixes.
- `runs.py` — the run dir `train_runs/<YYYY-MM-DD_NNNN>/` at the suite root (gitignored,
  mirrors `crew_runs/`): `log.md` (crew entry shape, so `normalize.index_log_md` parses),
  `run.json` (card slug / run_id / workspace / roles / timestamps / status), and
  `bin/<role>` join/log/verdict appenders (copied dispatcher pattern).
- `panes.py` — the TRANSPORT seam. `LiveTransport` spawns via the same
  `actions.spawn_crew_agent` surface crews use, sends with the Ink-safe recipe copied from
  `crew/drive.py` (Enter is a SEPARATE keystroke — the codex quirk), reads via
  `holo_terminal.capture`, closes with a targeted ptyd `DELETE /sessions/<id>?force=1`.
  `DryRunTransport` records the exact would-be actions (spawn argv + cwd, each setup line,
  the briefing) with ZERO ptyd calls. `depart_panes(card, run, transport)` spawns each SU/CO/AU
  from the sealed loadout, runs the SETUP SEQUENCE (`auto` = OMIT that line), then a briefing
  (real content is T2c's — here a stub). Still branch-ready: no engine loop / verdict gating
  (T2c), no `train_store.py` / `app.py` / UI changes, no changes under `crew/`.

## T2c boundary (this bite) — the BRAIN (COPY-adapt engine_a, DRY-RUN first)
The turn loop + the briefings + a runnable entry point, all still branch-ready (no `app.py`
routes, no UI/JS/template, no `train_status.json` (T3), no HOLD/RESUME (T4), no Settings UI
(T5), no `crew.*` imports, no changes under `crew/`):
- `sensing.py` — `IdleTimer` + a per-run `ConveyorSensor` (its OWN `holo_terminal.PaneState`)
  + read-only log readers over the run dir's `log.md`. The AND rule: a turn ends only on
  settled-idle **plus** THAT role's own completion signal — a gate's `DECISION:` verdict, or
  the CO's anchored `DONE:` handoff (`bin/coder done "summary"`); a bare `log` line from the CO
  is a PROGRESS NOTE that advances nothing (the worker handoff gate). A frozen screen never
  advances either.
  COPY-adapt of `crew/sensing.py`.
- `briefings.py` — CO + AU full briefings (WHAT ROLE · WHAT JOB = the card's spec · WHERE =
  worktree + branch · the run's `bin/<role>` commands · AU's gate completeness clause). SU
  rendered **VERBATIM** from `conveyor_engine/templates/SU_BRIEFING_TEMPLATE.md` (briefing body + G1–G9), with the
  run-context placeholders filled (`<base>`, `<run_dir>`) + a banner naming the resolved merge
  toggle. Plus `bootstrap_pointer` / `turn_prompt` (the short typed one-liners) + `write_briefings`.
- `settings.py` — `supervisor_merges_enabled()` reads `crew_train.supervisor_merges` from the
  operator settings YAML (public API only), env door `OBSERVATORY_TRAIN_SUPERVISOR_MERGES`;
  **default OFF** (branch-ready v1). Merge + push stay SU's job (kept separable — the engine
  only RECORDS the hash SU reports).
- `loop.py` — `ConveyorLoop` (sync copy-adapt of `crew/engine_a.py`) over the fixed order
  `[CO, AU, SU]`: CO handoff → AU gate → on NEEDS_FIX/FAIL `transitions.block` (⛔ + verdict) and
  route to CO → on PASS `auto_return` (⛔→🚂) + advance to SU → SU gate → on NEEDS_FIX route to
  CO (never AU) → on PASS `ship`. TERMINAL blockers (`BLOCKER:`, all-aboard failure, turn
  timeout, operator-wait cap) leave the card STAYING ⛔ and end the run. A `BLOCKER:` gets ONE SU
  adjudication turn (T4a) with three rulings: REAL (terminal), OVERRULED (resume at CO, max one
  per run), HOLD (wait for the operator — `_hold_for_operator`, no turn timeout, operator-wait
  cap as the only backstop). `ConveyorLoop.resume(role, note, floor)` re-enters the pipeline for
  `conveyor_engine/resume.py` (an ended run continued by the operator). The operator-pause
  self-heal latches + IdleTimer/backstop semantics are kept intact. `RunContext` + `LiveDriver`;
  every dependency (driver/sensor/clock/sleep/abort) injectable for deterministic tests.
- `__main__.py` — `python -m conveyor_engine --once [--live] [--train-dir PATH]`. DRY-RUN by
  default: real picker + loud skips + workspace plan + per-role setup sequences + briefing heads
  + a `DryRunTransport` transcript, with ZERO store writes / panes / worktrees. `--live` runs the
  real departure + loop. `--train-dir` sets `OBSERVATORY_TRAIN_DIR` for the process.

## Second coder (CO2) — the coder SEAT (2026-10-24, run 2026-10-24_0005)
A loadout MAY name an OPTIONAL `CO2` (`train_store.OPTIONAL_ROLE_KEYS`); `ROLE_KEYS` stays
`(SU, CO, AU)` everywhere (role defaults, Settings, `depart_panes`, the dry run). Absent / `null` /
`{}` = unset; a set CO2 needs a real agent and is clamped like CO. `train_store.loadout_warnings`
warns (never refuses) when CO2 and AU share an agent:model.
- **Step vs seat.** `CO` stays the logical pipeline step (`ORDER`, `_notes`, `_grant_floor`, HOLD
  targets). `ConveyorLoop.coder_seat` is `CO` until a switch, `CO2` after; `_seat(role)` maps the
  step to the seat for every pane / log-token touch (spawn, join, wait-aboard, nudge, tail, busy,
  `tok`, `turn_prompt`, the fresh-spawn flag). `runs.SEAT_KEYS = ROLE_KEYS + ("CO2",)` drives
  `stop_run_panes`, `pending_close_roles`, `landing.open_panes` and `pane_info` (badge
  `Train <lane> CO2`, chart position 1 of 3). Token `coder2`, title "Coder 2", `bin/coder2` (written
  only when the run's loadout sets CO2), `briefing_coder2.md`.
- **The switch** is a log entry, `CODER SWITCH: <reason>`, from the auditor (`bin/auditor
  switch-coder` — auditor-only, reason required, refused without `bin/coder2`, once per run) or the
  operator (`trainctl switch-coder` → `POST /api/train/switch-coder/<slug>` →
  `resume.switch_coder_card`). `log_readers.scan_coder_switch` (re-exported by `sensing`) reads it
  at the top of every coder step and on `resume()`. A switch filed AFTER the verdict that routes
  the coming coder step (`_coder_trigger`) leaves that round with coder 1.
- **First detection**: audit `coder switch: CO → CO2 — <reason>`; run.json `coder_switch: {index,
  by, reason, at}` (round-tripped by `write_run_json` and `_rewrite`); coder 1 ESC-stopped through
  `stop_run_panes` with `CODER_SWITCH_MESSAGE` and dropped from the handles. Its later entries
  route nothing (`exclude_roles` on the blocker / operator-question scans), and `bin/coder`
  refuses every command but `status` once run.json records the switch. A resume re-attaches no
  coder-1 pane.
- **CO2's first turn**: lazy spawn with CO2's agent:model:effort, same worktree and branch, fresh
  session; bootstrap = the `coder2` pointer + `briefings.takeover_note` (reason + the triggering
  verdict verbatim) + any pending CO note.
- `/api/train/state` `current_role` maps CO2 to the CO step (never "furthest reached").
