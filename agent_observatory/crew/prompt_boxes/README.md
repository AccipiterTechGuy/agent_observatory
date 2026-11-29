# CREW ENGINE prompt boxes (S1–S7, R8/R9)

The operator-editable ROLE-INSTRUCTION bodies for the /crew page's presets. Served into role
briefings by the **/crew engines** (`crew/engine_a.py`, `crew/engine_b.py`, `crew/engine_c.py`, via
`crew/roles.py`), and into the research brief of the research crews (`crew/engine_r.py`, via
`roles.research_body`).

**These are NOT the Crew Train boxes.** The train keeps its own three editable bodies in
`train/role_prompts.json` (read by `conveyor_engine/briefings.py`). Two separate features, two
separate stores — editing a file here never changes a train run, and vice versa.

Body-only: a box holds the role's *instructions* and nothing else. The engine protocol block
(the `join` line, the verdict grammar, the turn rules, the log paths) is appended by the engine
and is **never** editable here — a box edit can make an agent dumber, never make the engine blind.

## The tree

```
crew/
  prompt_boxes.py            <- the loader/writer (read(preset, role) / write(preset, role, body))
  prompt_boxes/              <- you are here: the box files, one .txt per role SLOT
    README.md
    S1/  CO.txt  AU.txt                                 Pair (coder↔auditor)          engine A
    S2/  RS-repo.txt  RS-fresh.txt  CO.txt  AU.txt      Research→Code→Audit           engine A
    S3/  PL.txt  CO.txt  TE.txt                         Plan→Code→Test                engine A
    S4/  CO.txt  TE.txt  AU.txt  SU.txt                 Code→Test→Audit→Supervise     engine A
    S5/  PL.txt  CO.txt  PO.txt  TE.txt  AU.txt         Full Pipeline                 engine A
    S6/  PL.txt  CO.txt  PO.txt  TE.txt  AU.txt         Full SDLC + Docs + Integrate  engine A
         DO.txt  IN.txt
    S7/  CO.txt  TE.txt  AU.txt  SU.txt                 Linear Pipeline               engine C
    R8/  RS-1.txt  RS-2.txt                             Research Pair                 engine R
    R9/  RS.txt  SY.txt                                 Research Swarm                engine R
```

The presets run S1-S7. S8 ("Parallel Coders") and S9 ("Audit Panel (vote)") were RETIRED — their
box dirs are deleted and their codes are burned, never reused. S7 ("Supervisor Hub", engine B) was
retired too, for a time — but code S7 was NOT burned like S8/S9: it is RECLAIMED here for a fresh,
fully linear engine (`crew/engine_c.py`) — a strict CO -> TE -> AU -> SU pipeline with loop-back to
the coder from any gate, the opposite topology of the retired SU-led hub. Its box tree above
survived the old preset's retirement untouched and is now wired for the first time — all four
slots rewritten to state the linear truth (SU is the final gate, not a lead; nobody issues
directives).

Role codes: PL planner · RS researcher · CO coder · PO polisher · TE tester · AU auditor ·
SU supervisor · DO documenter · IN integrator · SY synthesizer.

The research presets (R8/R9, engine R) render a dedicated research brief, and their boxes feed
the instruction part of it:

* **R9** (Research Swarm): `RS.txt` goes to EVERY researcher (the researcher count comes from the
  assignments, so there is one box per role kind, not per pane) and `SY.txt` to the dedicated
  synthesizer.
* **R8** (Research Pair): one box per agent. `RS-1.txt` is agent ①'s research brief; `RS-2.txt`
  is agent ②'s research brief with a `PHASE 2 — SYNTHESIS` section at its end, because agent ②
  (the last researcher) also writes the synthesis once both research files are DONE. There is no
  `SY.txt` for R8. The rest of the research brief stays engine-owned: the output folders, the
independence rule and the `STATUS.txt` row flips. A one-off brief pasted on the /crew form is
still appended to a research brief as "Operator notes", after the box.

## The rules

* **One .txt per role SLOT**, plain UTF-8, LF endings, markdown prose allowed.
* **Slots come from `crew/presets.py`**, never from this directory — the loader derives them and
  validates against them.
* A code a preset uses TWICE gets one file per pane slot, `-1`/`-2` suffixed (**never `#`**) —
  e.g. two coders would be `CO-1.txt` + `CO-2.txt`. No crew preset repeats a role today (S8/S9,
  the two that did, are retired; R8/R9 repeat the researcher but follow the research rule above), yet the loader
  derives its slots from `presets.py` — so a preset that repeats a role again just works.
* The researcher has **two** boxes — `RS-repo.txt` (the crew has a repo: map it, then fill gaps
  online) and `RS-fresh.txt` (no repo: research online). Which one a crew is served is data, not
  code: the crew's `research_mode` field (`auto` | `repo` | `fresh`).
* **Empty or missing = the built-in default** (byte-identical to no box at all). Deleting a file
  is how you revert a role to its built-in briefing.
* Oversized (> 8000 chars) reads back clamped with one warning; an unreadable or corrupt file
  reads as missing. A broken box degrades one briefing to its default — it never breaks a crew.

`prompt_boxes.py` is the only supported way in: `read()` never raises, `write()` validates the
preset/role against `presets.py` and writes atomically.

## The seeded bodies

Every box ships seeded (operator-approved, 2026-07-13). CO/AU/SU carry the Crew Train's own role
bodies verbatim; PL/RS-repo/RS-fresh/TE/PO/DO/IN carry their own locked text. S6 is the modular
preset: its `PL.txt` and `CO.txt` are the generic bodies plus the appended MODULAR BUILD section
(the planner may declare `MODULAR BUILD`; the coder then builds modules standalone and the
integrator wires them).
