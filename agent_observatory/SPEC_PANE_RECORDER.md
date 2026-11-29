# Spec: Pane Recorder — observatory-owned per-pane transcripts + crew boot auto-resume

> **Note:** written for an earlier port layout. Where this page names `80xx` ports, today's are
> observatory **:8131**, ptyd **:8132**, standalone web **:8121** / ptyd **:8122**, VTT **:8177**,
> STT sidecar **:8178**.

**Status:** Spec — implementation ready (rev 4, post audit pass 3)
**Date:** 2026-06-12 (rev 4 — F-A: SU-idle gate is a BOUNDED POLL (a one-shot `is_done_with_turn` always reports WAITING on first sight — fresh PaneState seeds last_change_ts=now, 6s settle unmet); F-B: absent_count is RAM-ONLY, never in meta.json; F-C: parsed recorder output keeps source="pty" — the honest provenance badge outweighs kind labels; F-E: the log-reading instruction lives in the SU's standing briefing (roles.py:33-34), not the first=True nudge ("decide the first step", engine_b.py:103-104); F-F: SU located by base-code scan like engine_b.py:43. rev 3 — engines NOT resumable → reconstruct-always; auto-drive engine B only. rev 2 — no-keystroke resume; source=pty; dead-pane interception.)
**Owner:** agent_observatory/recorder/  (NEW sibling package) + minimal call-site wiring in app.py + ONE additive method in crew/service.py
**Sibling of (FROZEN):** observatory/ (read-only library), gallery_store/, llm_lab/, voice/, crew/engines (engine_a/b/r.py UNTOUCHED). crew/service.py frozen EXCEPT the single additive `resume()` method (§7b).

---

## 1. Goal

Today the live/History chat view depends on the AGENT'S OWN transcript files
(claude projects JSONL, codex rollouts, opencode sqlite). 2026-06-12 proved that
dependency fragile: claude 2.1.175 silently stopped flushing conversation records
when spawned with claude-nesting env markers — panes had NO readable transcript at
all. The fix (operator-designed): **the observatory records every pane itself.**
The obs already polls rendered captures of every pane. Record capture DELTAS per
pane to disk, remember what was started in which pane, seal the recording into
history when the pane closes. Agent-written files become optional enrichment,
never a dependency.

Honest scope note: for alt-screen TUIs that repaint wholesale (claude/codex), the
recording is a best-effort screen scrape — the FLOOR that guarantees the view is
never empty and history survives close; the agent JSONL, when it exists, remains
the higher-quality source (R7). For scrolling output (shells, logs, opencode) the
recording is near-lossless.

Second feature, same restart: **crew boot auto-resume.** The crew engine loops live
in the obs process; an obs restart kills them (2026-06-12: two live crews orphaned).
HONEST CONSTRAINT (audit pass 2): the engines are NOT resumable — restarting
`runner.run()` RE-DRIVES the pipeline (EngineA hardcodes i=0 and nudges role[0],
engine_a.py:79/164; EngineB sets first=True and re-prompts the SUPERVISOR to
"decide the FIRST step", engine_b.py:90/103; EngineR re-nudges every researcher
before its row-wait, engine_r.py:86/91; `nudge` IS `brief` — ctrl-u + typed text +
Enter, crew/drive.py:112-114/66/71/97; no engine reads `current_turn`). Therefore:

- `resume(crew_id)` ALWAYS reconstructs the runner (registry/abort/close/UI work
  again after a restart) and NEVER sends keystrokes itself.
- The engine task is auto-started ONLY for **engine B** crews, and only when the
  SUPERVISOR pane is observed idle by a BOUNDED POLL (§7b). Engine B's restart cost
  is exactly ONE prompt to the SU ("decide the first step", engine_b.py:103-104);
  mid-flight sanity comes from the SU's STANDING BRIEFING ("read the goal + the
  latest results in the log, then assign the next step", roles.py:33-34) — this
  exact recovery ran live twice on 2026-06-12 and both crews completed.
- Engine A and R crews are reconstructed WITHOUT starting the engine, with a log
  line telling the operator to `send_pair` manually when they judge it safe
  (single-pass pipelines re-execute completed roles; not safely auto-resumable).

## 2. Order of Operations

1. obs poller (`_poll_once` → `_history_pass`, app.py:449-479) already captures every
   pane every cycle → the loop COLLECTS `{pane_id: capture}` and, after the loop, makes
   ONE `recorder.sync(panes, captures, now)` call wrapped in try/except (audit F6/F7).
2. `/api/session_log/{addr}` (app.py:897-986) keeps its preference order (agent JSONL
   first) → ADD recorder fallbacks before any blank/"pending" return, and INTERCEPT
   the would-be-empty `"capture"` return for dead panes (audit F3).
3. obs startup (`_lifespan`, app.py:260) → ADD one auto-resume task per §7c.
   Recorder sync and auto-resume are independent and order-free; the only coupling
   is N3's two-sync seal debounce (§7a), which protects ANY momentarily-unlisted
   pane regardless of resume timing.

## 3. Source of Truth (live-verified pass 1 + pass 2)

| # | Claim | Where to verify |
|---|-------|------------------|
| S1 | Read-only self-check scans ONLY `app.py` + `observatory/**/*.py` (`_runtime_sources`, app.py:198-212); `_scan_ast_for_mutation` (app.py:125+) bans write-mode `open()`, os remove/rename/replace/mkdir family, shutil, Path write mutators, forbidden tokens. Siblings exempt (config.py:73-75); proof: crew/manifest.py uses `open(...,"w")` :75, `open(...,"a")` :154, `os.replace` :106. | app.py:125-243; config.py:73-75 |
| S2 | session_store is RAM-only (docstring :8-10); `_delta(prev,cur)` :25-42 (longest-suffix/prefix overlap; identical frame → O(n) early hit; NO-overlap frame → full descending k-scan, O(k²) worst case — see §8 honesty note). | read file; `_delta('a\nb','b\nc')` → `['c']` |
| S3 | `_history_pass` app.py:449-479: list_panes_rich (:458), capture per pane (:469), RAM ingest only when resolve None (:470-472), per-pane try/except (:473), prune (:476-477); `_poll_once` wraps the pass (:487-490). | app.py:449-490 |
| S4 | `capture(..., scrollback=N)` returns the ENTIRE strip-rendered ring (holo_terminal.py:232; :227 "advisory"; `lines` only slicer :251-259); 2MB ring (ptyd session.py:29) → 57k-78k lines live-measured. | holo_terminal.py:221-260 |
| S5 | ptyd `GET /sessions` rows: id,label,argv,cwd,pid,alive,created_at,last_activity,agent_kind,transcript_path,env (+cols,rows,exit_code,ring_bytes,subscribers) — session.py:370-389; transcript_path is a spawner hint (:76,91; daemon.py:148), never written by ptyd. | curl :8032/sessions; session.py:370-389 |
| S6 | `/api/session_log/{addr}` chain (app.py:897-986): resolved JSONL → if EMPTY, screen pty-parse ("pty", :936-938) → "startup" raw (:940); unresolved AGENT pane → screen pty-parse (:966-968) → `[], "pending"` (:969); non-agent → screen/RAM "capture" (:970-972). DEAD panes: a pid-None/unlisted dead id falls to `[], "capture"` (:972); a dead-but-still-listed agent pane lands at `[], "pending"` (:969); a dead pane with a sticky resolved ref lands in the resolved-but-empty branch (:930-940). §7d's three insertions cover ALL three landings (audit N6). | app.py:897-986 |
| S7 | `pty_transcript.parse(cap_lines, include_tools=…)` turns RENDERED terminal lines into `❯ user`/`● assistant` blocks (pty_transcript.py:67-209); used at app.py:936/:966. Recorded deltas are exactly such lines. | pty_transcript.py |
| S8 | Frontend: `isTranscriptSource` (app.js:646-648) accepts `claude\|codex\|pty\|wavefront\|opencode`; `roleInfo` (:651-662) labels by source ("pty"→generic); unknown sources render plain via `renderPlainScreen` (:806/816); refreshEl badges "pty · N lines" (:821) — the honest screen-scrape provenance signal. Therefore (F-C): parsed recorder output uses source="pty" ALWAYS (provenance honesty > label precision); raw fallback "recorded-raw" (plain render). app.js NOT touched. Nothing in app.js keyed on source dereferences a JSONL path (pass-3 full enumeration: 646/648, 651-659, 799, 802, 812, 815, 821-824). | app.js:640-825 |
| S9 | Crew: `list_crews()` manifest.py:61; `read_crew_md` :109 → CrewState(.status, .members[role].pane_id, .engine). send_pair service.py:552; reconstruct block :553-573 (rebuild runner from crew.md, is_ai map, WorkspacePlan, claim panes — cleanly separable, no dependency on briefing); keystroke briefing `_onboard_and_brief` :580-589 (drive.py ctrl-u :66, type :71, Enter :97); task start :603-606 (`runner.task is None or task.done()` guard + create_task(runner.run()) + _release_panes callback). ENGINES RE-DRIVE on run(): engine_a.py:70/79/164, engine_b.py:74/90/103, engine_r.py:60/86/91; early-return guards catch only BLOCKED/DONE/ABORTED, never "running"; join lines persist in log.md so all-aboard re-passes instantly. Live-proven 2026-06-12: send_pair on two mid-flight ENGINE-B crews → SU absorbed the duplicate kickoff, both completed. | service.py:540-610; drive.py:39-120; engine_{a,b,r}.py |
| S10 | Worktree convention `<repo>/.crew-worktrees/<crew_id>` (config.py:80) → crew_id inferable from pane cwd — EXCEPT local-runtime jailed soldiers (cwd = arena $BOX, config.py:144-150) → crew_id=None (acceptable). | config.py:80,144-150 |
| S11 | Disk discipline: ptyd 296GB incident 2026-06-11 → all writes capped, append-only, retention enforced; suite .gitignore precedent crew_runs/ :34, Research_main/ :36. | suite .gitignore |
| S12 | Pytest mirror of the scan: tests/test_ha_s_b.py:91-95 calls `app._self_check_sources(app._PKG_ROOT)` — same scope; sibling `recorder/` cannot trip it. Baseline 355 collected = 348 passed + 7 skipped. | test_ha_s_b.py:91-95 |
| S13 | Idle/processing sensing exists and is engine-independent: `holo_terminal._PROCESSING_RE` / per-runtime patterns (incl. hermes "Ctrl+C cancel") drive the STOP gate and crew turn-sensing (crew/sensing.py / drive's turn helpers). The SU-idle gate (§7c) reuses the EXISTING helper the crew package already uses for turn-sensing — implementer cites the exact function at build time; no new sensing logic. | observatory/holo_terminal.py (PROCESSING patterns); crew/sensing.py |

## 4. What's Touched / Untouched

| Area | Touched? | Detail |
|------|----------|--------|
| NEW `recorder/` package | ✚ created | ALL filesystem writes live here (exempt sibling, like crew/) |
| app.py `_history_pass` | ✎ minimal | collect `{pane_id: cap}` in the loop + ONE guarded `_recorder.sync(...)` after it |
| app.py `/api/session_log` | ✎ minimal | recorder fallbacks (two agent branches) + empty-"capture" interception |
| app.py `_lifespan` | ✎ minimal | auto-resume task (calls crew.service.resume) |
| crew/service.py | ✚ ONE additive method (+2 pure-extraction helpers) | `resume(crew_id)` per §7b. send_pair refactored ONLY by extracting `_reconstruct_runner` / `_ensure_task` — behavior byte-identical (R14); engines untouched |
| crew/engine_a.py, engine_b.py, engine_r.py | ✗ FROZEN | NOT resumable; explicitly out of scope (N1 remedy is scoping, not engine surgery) |
| observatory/config.py | ✚ knobs only | RECORDER_* + CREW_AUTORESUME constants |
| static/app.js | ✗ untouched | parsed sources reuse existing kind strings / "pty"; raw renders plain (S8) |
| templates/closed.html (+ additive endpoints) | ✎ additive | "Pane recordings" list; `/recordings/{sid}` server-rendered page |
| observatory/session_store.py | ✗ frozen | recorder imports `_delta` |
| observatory/transcript.py | ✗ frozen | JSONL preferred when non-empty (R7) |
| ptyd (pty_terminal/) | ✗ frozen | no changes, no restart |
| .gitignore (suite root) | ✚ one line | `pane_logs/` before any file exists (R12) |
| git commits | ✗ none | user gates commits (R13) |

## 5. Layout

```
agent_observatory/
  recorder/
    __init__.py        # public API re-exports
    store.py           # ALL fs logic: ingest/seal/retention/registry/read
  SPEC_PANE_RECORDER.md
  tests/
    test_recorder.py       # store unit + scenario tests (tmp dirs)
    test_recorder_api.py   # session_log fallbacks + dead-pane serve + recordings endpoints
    test_boot_resume.py    # resume() scenarios (fakes, tmp crew_runs)
<suite root>/pane_logs/    # runtime data dir (gitignored), created lazily
    registry.jsonl         # append-only event rows (single rotation at cap)
    open/<sid>.log|.meta.json
    closed/<sid>.log|.meta.json
    hermes/<addr>.<session>.<conv|all>.json   # Hermes transcript persistence (§7f)
```

## 6. State Files

- `registry.jsonl` — append-only audit trail:
  `{"ev":"seen"|"sealed"|"purged"|"restarted","sid":…,"ts":…,"label":…,"kind":…,"cwd":…,"crew_id":…,"started_at":…}`.
  Rotated once at REGISTRY_MAX_BYTES (8MB) to `registry.jsonl.1` (overwrite prior
  `.1`) — bounded ≤ ~16MB forever. Meta files are the truth; registry is the trail.
- `<sid>.meta.json` — atomic writes (tempfile + os.replace) on every update;
  fields: sid, label, kind, cwd, crew_id, started_at, first_seen, truncated,
  closed_at?. NOTE: `absent_count` (N3 debounce) is RAM-ONLY — it lives in the
  in-memory open_index, is NEVER written to meta.json, and resets to 0 on warm
  re-registration (F-B: a pre-crash count must not seal a pane that came back).
- `<sid>.log` — plain UTF-8 rendered lines, append-only, hard-capped.
- Nothing under `pane_logs/` in git (R12).

## 7. Algorithm

### 7a. recorder.sync(panes, captures, now) — once per history pass

```
ingest phase (per pane, individually guarded):
  sid = pane.pane_id; cap = captures.get(sid) or ""
  cap_tail = last RECORDER_FRAME_TAIL_LINES lines (4000)    # frame-size bound (S4)
  if sid not in open_index:
      if open/<sid>.log EXISTS:                              # warm restart
          register from existing meta; prev_frame[sid] = cap_tail   # NO backfill
          append marker "--- recorder restarted (obs process) ---"
      else:                                                  # cold registration
          meta = {sid, label, kind: pane.agent_kind or label, cwd,
                  crew_id: infer_from_cwd(cwd),               # None for arena panes
                  started_at: pane.created_at, first_seen: now}
          atomic meta write; registry "seen" row
          prev_frame[sid] = ""
  delta = session_store._delta(prev_frame[sid], cap_tail)
  if first frame: delta = delta[-RECORDER_FIRST_FRAME_MAX_LINES:]
  if delta and not meta.truncated:
      if log_size + bytes(delta) > RECORDER_PANE_MAX_BYTES:
          append ONE truncation-marker line; meta.truncated = True
      else: append delta lines (mode "a")
  prev_frame[sid] = cap_tail; meta.absent_count = 0

seal phase (guarded as a whole; N3 debounce):
  for sid in open_index - live_ids:
      meta.absent_count += 1
      if meta.absent_count >= 2: seal(sid, now)   # two consecutive absent syncs —
          # protects against momentary /sessions blips and the resume race; a pane
          # that truly died seals one pass (~poll interval) later. boot_reconcile
          # IS this same path (no special first-pass sweep needed).

retention phase (guarded; time-gated ≤1 run/hour):
  delete closed/ older than RECORDER_RETAIN_DAYS
  delete closed/ PROBE recordings older than RECORDER_PROBE_RETAIN_S   # Closed Sessions P4
  collect PROBE chats via chat_history.store.delete_chat (same cadence)
  oldest-first delete beyond RECORDER_DIR_MAX_BYTES
  rotate registry.jsonl at REGISTRY_MAX_BYTES; registry "purged" rows
```

- **PROBE flag** (Closed Sessions P4): `recorder/probe.py` is a pure fingerprint over a
  closed pane's `(kind, label, cwd)` — pytest transport probes, the crew/train engines' test
  shells, the prober's `MARK_*` panes, and sandbox/tmp spawn probes. `seal()` stamps it into
  the closed meta; a meta sealed before it existed is never rewritten — `list_recordings()`
  derives the flag on read. It is a SAFETY BOUNDARY: additive changes only, and any widening
  needs its own card (when in doubt, a pane is NOT a probe). The probe passes sit between the
  age purge and the size pass so probes free budget rather than starve it, and they emit ONE
  summary line per sweep. The chat GC only ever COMPOSES `chat_history.store.delete_chat`
  (which owns the tool/code siblings) — this module never unlinks a chat file itself.

- `seal(sid)`: os.replace log+meta → closed/ (+closed_at); name collision → `-2` suffix.
- Readers (`tail_lines`, `has`, `list_recordings`): check open/ then closed/; on
  FileNotFoundError mid-read retry the other dir once, then degrade empty.
- `recorder.sync` NEVER raises (phases guarded); app.py call site also try/except'd.

### 7b. crew/service.py `resume(crew_id)` — additive (N1 remedy: scoped auto-drive)

```
async def resume(self, crew_id) -> dict:
    runner = self._reconstruct_runner(crew_id)      # extracted from send_pair :553-573
    if runner is None: return {"ok": False, "error": "no such crew"}
    st = runner.state
    if st.engine != "B":
        manifest.append_log(cid, "crew-engine", "system",
            f"engine {st.engine} reconstructed after restart — NOT auto-driven "
            f"(single-pass pipelines re-execute; run send_pair manually when safe)")
        return {"ok": True, "resumed": False, "reconstructed": True}
    su_code = next((c for c in st.order if c.split("#",1)[0] == "SU"), None)   # F-F:
        # base-code scan, same as engine_b.py:43 — tolerates disambiguated "SU#1"
    if su_code is None: reconstruct-only return (logged)
    su_pane = st.members[su_code].pane_id
    # F-A: SU-idle gate is a BOUNDED POLL, never a one-shot. A fresh PaneState seeds
    # last_change_ts=now on first sight (holo_terminal.py:456-457) so a single
    # is_done_with_turn call ALWAYS returns (False, "WAITING") — it can only report
    # done after observing the pane hold IDLE for CREW_TURN_SETTLE_S (6s). Poll:
    sensor = sensing.CrewSensor()
    deadline = now + CREW_TURN_SETTLE_S + 2 * CREW_POLL_S      # existing config knobs
    loop: done, state = sensor.is_done_with_turn(su_pane, time.time())
          if state in ("PROCESSING", "ASKING"): break          # genuinely busy
          if done: break                                       # held idle 6s
          await asyncio.sleep(CREW_POLL_S) until deadline
    if not done:
        manifest.append_log(... "SU busy/unsettled — engine NOT auto-started; send_pair when idle")
        return {"ok": True, "resumed": False, "reconstructed": True}
    self._ensure_task(runner)                       # extracted from send_pair :603-606
    manifest.append_log(cid, "crew-engine", "system",
        "engine auto-resumed after restart (engine B; SU gets the standard "
        "first-step prompt and continues per its standing briefing — no other "
        "pane is touched)")
    return {"ok": True, "resumed": True}
```

- NO keystrokes from resume() itself. The ONLY downstream keystroke is engine B's
  normal first=True SU prompt (S9) — the live-proven pattern. The bounded-poll
  idle gate (~6-12s per engine-B crew, sequential in the lifespan task — fine for
  the realistic 1-3 concurrent crews) ensures it never lands mid-turn.
- `_reconstruct_runner` / `_ensure_task` are PURE EXTRACTIONS; send_pair behavior
  byte-identical (R14; its tests unchanged).
- Engines A/R: reconstruct-only (registry/abort/close/UI restored; operator decides).

### 7c. app.py auto-resume task (in `_lifespan`)

```
if not config.CREW_AUTORESUME: return
wait for ptyd reachable (poll GET /sessions ≤15s; timeout → one warning, abort task)
live = {s.id for s in ptyd sessions}
for cid in manifest.list_crews():            # each iteration fully try/except'd
    st = manifest.read_crew_md(cid)
    if st is None or st.status != "running": continue
    if not any(m.pane_id in live for m in st.members.values()):
        log "crew %s status=running but no live panes — left untouched"; continue
    res = await get_registry().resume(cid)
    log per res (resumed / reconstructed-only)
```

R10: at boot the registry is empty → reconstruct always runs; later manual
send_pair stays safe via the `task.done()` guard (S9 :603).

### 7d. /api/session_log integration (S6/S8; F2/F3/N4/N6)

Helper: `_recorder_serve(addr, include_tools)` → pty-parse of
`recorder.tail_lines(addr)`: if parse non-empty → (lines, **"pty"**); elif raw tail
non-empty → (raw lines, **"recorded-raw"**); else None.
F-C decision (audit pass 3): parsed recorder output keeps source="pty" — the UI's
`"pty · N lines"` badge (app.js:821) is the HONEST provenance signal that this is a
screen-scrape, not the agent's real log (§1/R7). Relabeling with the agent kind
would make a best-effort scrape visually identical to a JSONL transcript. Accepted
cosmetic cost: recorded codex/opencode bubbles get the generic label (roleInfo's
else-branch) — provenance honesty wins over label precision.

1. Resolved-but-EMPTY JSONL branch (:930-940): screen pty-parse → **NEW**
   `_recorder_serve` → existing "startup" raw return.
2. Unresolved AGENT branch (:957-969): screen pty-parse → **NEW** `_recorder_serve`
   → `[], "pending"` only when recorder has nothing.
3. Empty non-agent/dead fallback (:970-972): if RAM tail EMPTY and
   `recorder.has(addr)` → **NEW** `_recorder_serve` → else today's return. (With
   S6's three dead-pane landings, insertions 1+2+3 jointly cover dead ids.)
4. Live non-agent panes with RAM content: unchanged.

### 7e. Recordings browsing (additive, minimal)

- `GET /api/recordings` → meta rows, newest first, open/closed flagged.
- `GET /recordings/{sid}` → server-rendered minimal HTML (pty-parsed transcript if
  parseable else raw; template only, no new JS). No route collisions (pass-2 check).
- `templates/closed.html`: additive "Pane recordings" section linking rows.

### 7f. Hermes transcript persistence (the "memory fix")

WHY: Hermes (Nous · MiniMax) has no durable JSONL transcript like claude/codex. The dashboard
builds its conversation by parsing the VISIBLE terminal screen each poll and ACCUMULATING turns
(`app.py _merge_transcript_lines`/`_compact_turns` — overlap-merge that collapses repaint partials,
incl. a SUFFIX overlap for a reply whose top has scrolled off). That accumulation is RAM-only, so
an obs restart wiped it and an idle Hermes pane went blank. The transcript IS the agent's "memory"
here, so it must survive a restart — but `app.py` is barred from filesystem mutation by the startup
self-check (§11), so it persists THROUGH the store (the sanctioned writer).

API (recorder/store.py):
- `save_hermes_transcript(addr, include_tools, lines, ts, session)` — atomic write of
  `{lines, ts, session}` to `pane_logs/hermes/<addr>.<session>.<conv|all>.json`. No-op when
  `RECORDER_ENABLED=0`. After writing, GCs any OTHER-session files for the same `<addr>+tab`.
- `load_hermes_transcript(addr, include_tools, session)` — read THIS pane-session's file or None.

SESSION token (`app.py _hermes_session_token(pid)`) = `f"{pid}:{int(_proc_start_time(pid))}"`:
- stable across an OBS restart — the agent process survives (ptyd owns it, not the web app), so a
  pane that was alive before+after keeps its token → its file is restored (no data lost);
- UNIQUE per NEW terminal — a fresh pane is a new process → new token → no matching file → clean
  slate (never inherits a dead pane's transcript);
- KEYED IN THE FILENAME (not just inside the JSON) — so when ptyd RECYCLES a dead pane's address
  for a new pane, the two sessions write DIFFERENT files: there is no shared file to clobber, and a
  recycled address can never even transiently serve the dead session's transcript. The on-save GC
  drops the dead session's leftover file. (The earlier address-only keying had a clobber window
  that briefly showed a dead auditor pane's history in a chat pane — fixed by per-session files.)

Detection note: this whole path depends on `transcript._agent_process` recognizing the `hermes`
process comm → `agent_kind == "hermes"`; without it the pane fell to the generic `pty` path
(banner leaked, no persistence). The 6h TTL (`_HERMES_TRANSCRIPT_CACHE_TTL_S`) bounds staleness on
load. The store only persists/serves the bytes — the parse + accumulation + banner/noise filtering
all live in the per-CLI transcript readers (`observatory/*_transcript.py`) + `app.py`.

## 8. Bootstrap Constants (observatory/config.py knobs)

| Knob | Default | Why |
|------|---------|-----|
| RECORDER_ENABLED | True (`OBSERVATORY_RECORDER_ENABLED`) | kill-switch; off → no-ops, endpoint exactly as today |
| RECORDER_DIR | `SUITE_ROOT/pane_logs` | sibling of crew_runs |
| RECORDER_FRAME_TAIL_LINES | 4000 | bounds frame SIZE per pass. HONESTY (N5): `_delta` on a no-overlap 4000-line frame still runs a full descending k-scan (O(k²) slicing worst case ≈ tens of ms/pane/pass in a to_thread pass) — accepted; implementer MAY add a cheap `prev==cur` short-circuit before calling `_delta`, nothing more |
| RECORDER_FIRST_FRAME_MAX_LINES | 10_000 | cold-registration backfill cap |
| RECORDER_PANE_MAX_BYTES | 64 MB | hard cap + truncation marker |
| RECORDER_RETAIN_DAYS | 14 | closed-history retention |
| RECORDER_PROBE_RETAIN_S | 86400 (`OBSERVATORY_RECORDER_PROBE_RETAIN_S`) | PROBE retention: a closed recording the `recorder/probe.py` fingerprint flags as a test artefact is deleted this long after it closed (and its shell chat collected with it). Probes REGROW continuously — a pytest/ptyd run mints a fresh batch — so they are junk within hours, while a real pane keeps the full RECORDER_RETAIN_DAYS |
| RECORDER_DIR_MAX_BYTES | 2 GB | CLOSED-store reclamation budget. HONESTY (blind-audit P2): size-purge reclaims closed recordings only — live panes are never deleted, so the true ceiling is N_live × RECORDER_PANE_MAX_BYTES on top of this (self-limiting: each pane caps at 64MB and becomes reclaimable on death) |
| REGISTRY_MAX_BYTES | 8 MB | registry rotation cap |
| CREW_AUTORESUME | True (`OBSERVATORY_CREW_AUTORESUME`) | feature 2 switch |

## 9. CLI

None (library; in-process retention; no cron; nothing mutates outside its
gitignored data dir).

## 10. Edge Cases

| Case | Behavior |
|------|----------|
| First sight of 78k-line ring | tail-sliced to 4000; cold backfill ≤10k lines |
| Alt-screen wholesale repaint | full (sliced) frame recorded per change; 64MB cap backstop; §1 honesty note |
| Warm restart, open log exists | no backfill; prev_frame seeded; one marker line |
| Momentary /sessions blip / resume race | absent_count<2 → NOT sealed (N3) |
| Pane id collision in closed/ | `-2` suffix, never overwrite |
| 64MB cap hit | marker line, truncated flag, ingest stops; seal/serve fine |
| obs down while pane dies | sealed via the same absent_count path on the first syncs after boot |
| Reader races in-flight seal | retry other dir on ENOENT, then empty |
| RECORDER_ENABLED=0 | no dirs, no serving; endpoint = today |
| local-runtime jailed pane | crew_id=None; still recorded |
| crew.md unreadable | auto-resume skips, one log line |
| resume() raises | caught per-crew; startup proceeds |
| running crew, all panes dead | skipped, logged, untouched |
| running ENGINE A/R crew at boot | reconstructed only; log tells operator to send_pair manually (N1) |
| running ENGINE B crew, SU busy or unsettled within the poll window | reconstructed; engine NOT started; logged (N1/F-A) |
| running ENGINE B crew, SU holds idle ≥ CREW_TURN_SETTLE_S within the bounded poll | engine started; SU gets the standard first-step prompt, continues per standing briefing (live-proven) |

## 11. Safety / Invariants (MUSTs)

- **R1** All fs writes in `recorder/` (+ crew/'s pre-existing writer surface for
  resume's append_log). app.py + observatory/ gain ZERO write-AST; S12 mirror green.
- **R2** Poller never dies from recording: sync never raises AND call site guarded.
- **R3** Recorder read-only toward panes; never sends keys; never touches
  agent-owned files.
- **R4** Every append bounded (frame tail 4000 / backfill 10k / delta ≤ frame).
- **R5** No unbounded growth: 64MB/pane, 2GB dir, 14d retention (1d for flagged probes),
  8MB registry rotation.
- **R6** Meta atomic; logs append-only; only retention deletes (closed items only) — and the
  probe chat GC deletes a chat only through `chat_history`'s own `delete_chat` door.
- **R7** Agent JSONL preferred when non-empty; recorder is the floor.
- **R8** Existing 348-green suite stays green; new tests in tmp dirs.
- **R9** resume() itself sends ZERO keystrokes; auto-drive ONLY engine B with SU
  idle; engines A/R never auto-driven; crew.md never mutated by resume; only
  status=="running" + ≥1 live pane crews considered.
- **R10** Auto-resume once per boot; per-crew isolation; manual send_pair stays
  safe via task.done() guard.
- **R11** Stdlib only.
- **R12** `pane_logs/` gitignored before first write.
- **R13** No commits; existing uncommitted work preserved.
- **R14** send_pair byte-identical after pure extraction (existing tests unchanged
  and green); engine files untouched.

## 12. Adjacent Tooling

- session_store RAM fallback: KEEP (recorder imports `_delta` only).
- transcript.py resolver: KEEP preferred (R7).
- ptyd transcript_path hint: unused, not repurposed.
- /closed board: untouched; recordings section additive.

## 13. Build Workflow

Spec (this) → spec-audit passes until implementation-ready → ONE Opus implementer
subagent (implementer_brief.md; tmp dirs for all runtime artifacts; repo tree only
for shipped source; NO commits; NO service restarts) → main-agent validation (full
suite, MUST-by-MUST file:line mapping, live smoke only after operator-approved
restart) → blind Opus auditor (spec + repo only) → fix loop → report and STOP.

## 14. Testing Plan

- `tests/test_recorder.py` (~16): delta-append/repaint-dedup; cold registration meta
  (+crew_id inference, arena None); warm-restart no-backfill + marker; frame-tail
  slice; first-frame cap; 64MB cap + marker; absent_count debounce (1 blip ≠ seal,
  2 → seal); reader retry across in-flight seal; retention age + size; registry
  rows + rotation; atomic meta on injected failure; disabled-knob no-op.
- `tests/test_recorder_api.py` (~9): resolved-but-empty → recorder serve (source
  "pty" always, F-C); unresolved → recorder before "pending"; dead-pane interception
  (agent + shell + listed-dead); raw fallback "recorded-raw"; live non-agent RAM
  path unchanged; /api/recordings; /recordings/{sid}.
- `tests/test_boot_resume.py` (~9): engine B + SU idle (mock `service.sensing` /
  `CrewSensor.is_done_with_turn` to report done — F-A/F-D; the real poll needs 6s
  of held idle) → exactly one task started, ZERO drive.brief/prepare_pane/nudge
  calls from resume itself (monkeypatch `service.drive.*` spies — service.py:24
  imports drive as a module); engine B + SU busy/unsettled → reconstructed-only;
  engine A and R → reconstructed-only + log; status done/aborted skipped;
  running-no-live-panes skipped; resume exception isolated; knob off → zero calls;
  ptyd unreachable → warn, no crash; send_pair regression (existing tests
  untouched, R14).
- Full suite target: 348 existing + ~34 new, 0 regressions.

## 15. Open Questions

- Q1 (RESOLVED — operator): record ourselves; agent files enrichment only.
- Q2 (RESOLVED): writes in new sibling `recorder/`.
- Q3 (RESOLVED rev 3 — N1): engines not resumable → reconstruct-always; auto-drive
  engine B only, SU-idle-gated; A/R operator-driven.
- Q4 (RESOLVED rev 4 — F-C): parsed recorder source = "pty" ALWAYS (honest
  provenance badge); raw = "recorded-raw"; app.js untouched; cosmetic generic
  label for recorded codex/opencode accepted.
- Q5 (OPEN, default): recordings UI = list + server-rendered page; richer later.
- Q6 (RESOLVED): record all kinds incl. codex/opencode; their stores stay preferred.
