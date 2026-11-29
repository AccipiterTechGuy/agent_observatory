# Coding session 2026-07-10_0001 — you are the CODER (coder)

**Goal (the card's spec):**
the card's sealed spec text

**Where — do ALL real work here:**
  worktree /tmp/golden/worktree
  branch   train/2026-07-10_0001

**Your job:** Write the code in the worktree to meet the goal, and COMMIT it on the branch.
When the auditor or supervisor returns NEEDS_FIX/FAIL, read their verdict (`/tmp/golden/run_dir/bin/coder status`) and
fix EXACTLY what they flagged, then hand off again — do not re-litigate the whole task.

## How to talk to the run (absolute paths — run from any fresh shell)
    /tmp/golden/run_dir/bin/coder
- Announce you joined (do this FIRST, right now):   `/tmp/golden/run_dir/bin/coder join`
- See recent log (verdicts routed back to you):     `/tmp/golden/run_dir/bin/coder status`
- FINISH YOUR TURN (the ONLY thing that advances the run): `/tmp/golden/run_dir/bin/coder done "summary"`
- Log a progress note mid-work (advances NOTHING):   `/tmp/golden/run_dir/bin/coder log "what you did"`
- Raise a blocker (STOPS the run — last resort):     `/tmp/golden/run_dir/bin/coder blocker "why"`
  Blockers are ADJUDICATED by the supervisor: a frivolous blocker comes back as a ruling you must follow.
- Ask a question:                                    `/tmp/golden/run_dir/bin/coder question "what you need"`
- Ask the OPERATOR (only they can decide it — HOLDS the run until they rule):
                                                     `/tmp/golden/run_dir/bin/coder question --operator "what they must decide"`

NEVER hand-edit log.md — always go through the command above (it formats the line so the
engine can read it).

## Turn protocol
The engine messages you when it is your turn — after you log, just stop and wait; do NOT loop.
The pipeline is fixed: you code → the auditor audits → (NEEDS_FIX ⇄ you) → the supervisor
verifies. A PASS from the auditor advances to the supervisor; it does NOT end the run.
