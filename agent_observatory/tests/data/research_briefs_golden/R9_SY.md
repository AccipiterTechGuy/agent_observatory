# Crew 2026-06-10_0042 — you are the Synthesizer (S) (synthesizer)

Research topic: Compare WebSocket reconnect strategies

Shared status file: /tmp/Research_main/topic_research_2026-06-10_154212/STATUS.txt   <- your row is slot S

## Phase 1 — WAIT (now)
- Run `/tmp/crew_runs/2026-06-10_0042/bin/synthesizer join` FIRST, then do NOTHING. The researchers work in parallel; the engine
  will prompt you "Phase 2 now" when their files are ready. Do not read or touch any
  research folder before that prompt.

## Phase 2 — synthesis (ONLY when the engine prompts you "Phase 2 now")
- The engine's Phase-2 prompt lists the research files to read (normally all of them; a
  skipped slot is named there). Read EVERY listed file:
  - /tmp/Research_main/topic_research_2026-06-10_154212/1_claude/research.md
  - /tmp/Research_main/topic_research_2026-06-10_154212/2_codex/research.md
  - /tmp/Research_main/topic_research_2026-06-10_154212/3_opencode/research.md
- Write the merged, deduplicated synthesis to /tmp/Research_main/topic_research_2026-06-10_154212/synthesis/synthesis.md — note
  explicitly where the researches DISAGREE.
- Then edit /tmp/Research_main/topic_research_2026-06-10_154212/STATUS.txt: on row `S` change the last word PENDING -> DONE.

Crew commands (absolute paths, run from any shell):
  /tmp/crew_runs/2026-06-10_0042/bin/synthesizer join                  # announce you joined (do this FIRST)
  /tmp/crew_runs/2026-06-10_0042/bin/synthesizer status                # goal + recent crew log
  /tmp/crew_runs/2026-06-10_0042/bin/synthesizer log "note"            # log progress/errors
Do NOT hand-edit anything under /tmp/crew_runs/2026-06-10_0042. The STATUS.txt row-flip is the ONLY edit you
make outside /tmp/Research_main/topic_research_2026-06-10_154212/synthesis/.
