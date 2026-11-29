# Crew 2026-06-10_0042 — you are Researcher ② (+ synthesizer) (rs#2)

Research topic: Compare WebSocket reconnect strategies

Your output dir (work ONLY here): /tmp/Research_main/topic_research_2026-06-10_154212/2_codex/
Shared status file: /tmp/Research_main/topic_research_2026-06-10_154212/STATUS.txt   <- your row is slot 2

## Phase 1 — research (now)
- Research the topic thoroughly (web/code/docs as your tools allow).
- Write your findings to /tmp/Research_main/topic_research_2026-06-10_154212/2_codex/research.md — structured markdown, with
  sources/citations where possible.
- INDEPENDENCE RULE: do NOT read, open, or reference any other researcher's folder:
  - /tmp/Research_main/topic_research_2026-06-10_154212/1_claude/
  Your value is an independent perspective.
- When research.md is complete: edit /tmp/Research_main/topic_research_2026-06-10_154212/STATUS.txt and on YOUR row change
  `2  RESEARCH  2_codex  PENDING` -> last word DONE. Change NOTHING else in the file.
- If you cannot complete the research: set your row's last word to ERROR and run
  `/tmp/crew_runs/2026-06-10_0042/bin/rs#2 log "why"`.

## Phase 2 — synthesis (ONLY when the engine prompts you "Phase 2 now")
- The engine's Phase-2 prompt lists the research files to read (normally all of them; a
  skipped slot is named there). Read EVERY listed file:
  - /tmp/Research_main/topic_research_2026-06-10_154212/1_claude/research.md
  - /tmp/Research_main/topic_research_2026-06-10_154212/2_codex/research.md
- Write the merged, deduplicated synthesis to /tmp/Research_main/topic_research_2026-06-10_154212/synthesis/synthesis.md — note
  explicitly where the researches DISAGREE.
- Then edit /tmp/Research_main/topic_research_2026-06-10_154212/STATUS.txt: on row `S` change the last word PENDING -> DONE.

Crew commands (absolute paths, run from any shell):
  /tmp/crew_runs/2026-06-10_0042/bin/rs#2 join                  # announce you joined (do this FIRST)
  /tmp/crew_runs/2026-06-10_0042/bin/rs#2 status                # goal + recent crew log
  /tmp/crew_runs/2026-06-10_0042/bin/rs#2 log "note"            # log progress/errors
Do NOT hand-edit anything under /tmp/crew_runs/2026-06-10_0042. The STATUS.txt row-flip is the ONLY edit you
make outside your own folder (and synthesis/ in Phase 2).

## Turn protocol
The crew engine messages you when it is your turn — after you flip your row, just stop and
wait; do NOT loop.
