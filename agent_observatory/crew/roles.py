"""Role briefings + the short single-line bootstrap/turn pointers.

Two delivery surfaces (per the audit):
  * render_briefing() -> the FULL per-role instructions, written to a FILE
    (crew_runs/<id>/briefing_<token>.md). Multi-line is fine — it is read, not typed.
  * bootstrap_pointer() / turn_prompt() -> a SHORT, SINGLE-LINE string the engine TYPES
    into the pane (Ink/React TUIs swallow long/multi-line input — keep it one short line).

Each role's crew command is a self-contained wrapper at crew_runs/<id>/bin/<token> with the
crew dir / role / name BAKED IN, so an AI agent can call it by absolute path from any fresh
tool-call shell — no `source`, no persistent env required (the load-bearing robustness fix).
"""
from __future__ import annotations

import logging
import textwrap
from pathlib import Path

from common import turn_stamp
from common.role_cli import long_text_note, role_command
from observatory import config

from . import presets as presets_mod
from . import prompt_boxes
from . import research_workspace as rws
from .models import (CrewState, ROLE_TITLES, GATE_ROLES, role_token,
                     clean_research_mode, DEFAULT_RESEARCH_MODE)

log = logging.getLogger("crew.roles")

# Where the crew bin/ scripts + state dir land INSIDE the jail (§4.2). The local soldier
# never sees the host arena/crew_runs paths — only these binds exist in its namespace.
JAIL_WORKSPACE = "/workspace"
JAIL_CREW_BIN = "/workspace/.crew/bin"

ROLE_DUTIES = {
    "PL": "Break the goal into a short plan + acceptance criteria; log the plan, then hand off to the coder.",
    "RS": "Gather the context the crew needs (read the codebase / docs); answer QUESTIONs; you do NOT edit code.",
    "CO": "Write the code in the workspace to meet the goal + the plan. Apply rework when a gate returns NEEDS_FIX/FAIL.",
    "PO": "Clean up the coder's work (style, naming, dead code, small refactors) WITHOUT changing behavior; hand on.",
    "TE": "Run/extend the tests against the work in the workspace. Verdict PASS only if green AND the WHOLE goal is met.",
    "AU": "Validate the finished work against the ENTIRE goal. File ONE verdict per pass. You do NOT edit code — findings only.",
    "SU": ("You are the team LEAD. Loop: read the goal + the latest results in the log, then "
           "assign the next step with `directive <role> \"task\"` (issue several at once for "
           "parallel work). Finish with `verdict PASS \"reason\"` ONLY when the WHOLE goal "
           "and every acceptance criterion are met and verified — if any phase/criterion "
           "remains, issue the next directive instead. For a vote, read EVERY auditor's verdict and go with the majority."),
    # DO and IN are S6-only roles, and S6 integrates BEFORE it documents: the integrator wires the
    # modules and merges, then the documenter describes the product that by then actually exists —
    # and, as the LAST role, PUBLISHES its own docs (nobody re-merges after it), by explicit
    # pathspec, fast-forwarding the same target branch the integrator shipped the code to.
    "DO": ("Write/update docs (README/changelog/comments) for the INTEGRATED product, then commit "
           "them by explicit pathspec (never `git add -A`) and fast-forward the target branch so "
           "the shipped branch carries your docs; leave the tree clean."),
    "IN": "Own git: connect the modules, prove every seam, then commit the workspace branch and merge it.",
    "SY": "Synthesize every researcher's file into ONE document; you do NOT research independently.",
}

# The completeness contract, appended to EVERY gate role's briefing (TE/AU/SU). It lives in
# the always-appended machine-contract section — NOT the duty line — so an operator custom
# briefing can't override it away. Root cause it fixes: a gate role emitting a scoped/partial
# `PASS` ("this slice looks good") that the engine reads as terminal, ending the crew with the
# goal unfinished (e.g. a 5-phase goal stopped after phase 1 on a "P1 repair only" PASS).
#
# `{work}` is WHAT the gate must find complete. Normally the goal; in a PLAN crew a gate role
# runs after the planner and has never been shown the goal — its contract binds to the PLAN and
# the plan's acceptance criteria instead (see `_gate_clause`).
#
# `{headline}`/`{stakes}`/`{carve}` say what a PASS actually DOES, which is not the same in every
# preset — see `post_gate_roles`. Their defaults are the wording the clause has always carried,
# so a crew whose last role IS its last gate (every preset but S6) renders byte-identically.
_GATE_COMPLETENESS_CLAUSE = """## Verdict discipline — {headline} (read this)
{stakes} So:

- Emit `verdict PASS` **only when the ENTIRE {work} and EVERY one of its acceptance
  criteria are fully met and verified** — the whole job, not just the slice in front of you.
- If ANYTHING remains — a later phase, an unmet acceptance criterion, deferred/partial scope,
  a check you couldn't run — emit `verdict NEEDS_FIX "exactly what still remains"` instead
  (or `FAIL` if what exists is wrong). NEEDS_FIX/FAIL routes back to the coder to continue.
{carve}- A scoped PASS ("PASS covers phase 1 only", "looks good so far") is NOT allowed — that wording
  means NEEDS_FIX. When in doubt, NEEDS_FIX, never a premature PASS.
"""

#: What a gate is held to when no plan supersedes the goal — the wording the clause has always
#: carried, so a non-plan crew's briefing stays byte-identical.
_GATE_WORK_GOAL = "goal above"

# ---- engine C (S7 "Linear Pipeline") gets its OWN completeness contract -------------------------
# S6's post_gate_roles() shape ("a gate + the DELIVERABLE roles behind it") does not describe S7:
# every role behind a non-terminal gate there is ANOTHER GATE (TE -> AU -> SU), not a deliverable
# author. Reusing the generic _GATE_COMPLETENESS_CLAUSE for S7 would tell TE and AU "a PASS ENDS
# the crew" — false, since only SU's PASS is terminal — and would tell every role to emit
# NEEDS_FIX, contradicting the goal's own per-gate vocabulary (TE FAIL, AU NEEDS_FIX, SU REJECT).
# So engine C renders a DIFFERENT clause, chain-aware and vocabulary-aware per gate, while S1-S6's
# rendering (`_gate_clause`/`post_gate_roles` above) is untouched byte-for-byte.
_GATE_COMPLETENESS_CLAUSE_C = """## Verdict discipline — {headline} (read this)
{stakes} So:

- Emit `verdict PASS` **only when the ENTIRE {work} and EVERY one of its acceptance
  criteria are fully met and verified** — the whole job, not just the slice in front of you.
- If ANYTHING remains — a later phase, an unmet acceptance criterion, deferred/partial scope,
  a check you couldn't run — emit `verdict {fail_word} "exactly what still remains"` instead.
  {fail_word} routes back to the CODER, who re-enters the pipeline from the top: re-tested and
  re-audited before any gate sees the work again.
- A scoped PASS ("PASS covers phase 1 only", "looks good so far") is NOT allowed — that wording
  means {fail_word}. When in doubt, {fail_word}, never a premature PASS.
"""

#: The verdict word EACH engine-C gate uses to bounce work back — matches the pipeline diagram
#: (TESTER FAIL / AUDITOR NEEDS_FIX / SUPERVISOR REJECT) and the box text each role is served.
_ENGINE_C_FAIL_WORD = {"TE": "FAIL", "AU": "NEEDS_FIX", "SU": "REJECT"}


def _engine_c_gate_position(code: str, crew: CrewState):
    """(fail_word, next_gate_or_none) for one engine-C gate — shared by the standard and lean
    briefs so both agree on chain position. ``next_gate`` is ``None`` for the chain's LAST gate
    (the only one whose PASS is terminal); otherwise the gate code immediately after it."""
    base = code.split("#", 1)[0]
    gates = [c for c in crew.order if c.split("#", 1)[0] in GATE_ROLES]
    fail_word = _ENGINE_C_FAIL_WORD.get(base, "NEEDS_FIX")
    if code not in gates or gates[-1] == code:
        return fail_word, None
    return fail_word, gates[gates.index(code) + 1]


def _gate_clause_c(code: str, crew: CrewState, work: str) -> str:
    """The completeness contract for one engine-C (S7) gate — a CHAIN of gates, not a terminal
    gate with deliverable roles behind it. A non-terminal gate's PASS forwards to the NEXT gate
    in the chain (which can still bounce the work back), so it is told explicitly it is not the
    last check; only the chain's LAST gate (SU) keeps the terminal "PASS ends the crew" wording."""
    fail_word, nxt = _engine_c_gate_position(code, crew)
    if nxt is None:
        headline = _GATE_HEADLINE_TERMINAL
        stakes = _GATE_STAKES_TERMINAL
    else:
        nxt_title = ROLE_TITLES.get(nxt.split("#", 1)[0], nxt)
        headline = f"PASS forwards to the {nxt_title}, it does NOT end the crew"
        stakes = textwrap.fill(
            f"A `DECISION: PASS` here is NOT terminal: it forwards the work to {_role_phrase(nxt)}, "
            f"who can still send it back to the coder. You are one gate in a chain, not the last "
            f"check.", width=_WRAP)
    return _GATE_COMPLETENESS_CLAUSE_C.format(work=work, headline=headline, stakes=stakes,
                                              fail_word=fail_word)

#: The default stakes: in a crew whose LAST role is a gate, a PASS really is the end of the crew.
_GATE_HEADLINE_TERMINAL = "a PASS ENDS the crew"
_GATE_STAKES_TERMINAL = ("A `DECISION: PASS` is terminal: it tells the engine the goal is DONE "
                         "and the crew stops.")

#: What each POST-GATE role owes — the deliverables that, by construction, cannot exist yet when a
#: gate votes (their author runs after it). Fallback: the role's title. Keep these in the gate's
#: vocabulary ("what I would otherwise mark missing"), not the role's own.
#:
#: No GATE role belongs here — not even S6's terminal SU, which now runs behind the auditor. A gate
#: files a VERDICT, not a deliverable, so there is nothing for an earlier gate to mark missing or to
#: hold a PASS for; :func:`post_gate_roles` filters gates out of the answer, so an SU/TE/AU entry
#: would be dead code that quietly implies otherwise.
_POST_GATE_OWES = {
    "DO": "the docs the Documenter writes",
    "IN": "the commit/merge the Integrator performs",
    "PO": "the cleanup the Polisher does",
    "CO": "the code the Coder writes",
}


def _role_phrase(code: str) -> str:
    """'DO' -> 'the Documenter (documenter)' — how a gate's clause names a role it hands off to."""
    base = code.split("#", 1)[0]
    return f"the {ROLE_TITLES.get(base, base)} ({role_token(code)})"


def _join_phrases(phrases) -> str:
    """['a', 'b', 'c'] -> 'a, b and c'."""
    items = list(phrases)
    if len(items) <= 1:
        return items[0] if items else ""
    return f"{', '.join(items[:-1])} and {items[-1]}"


def post_gate_roles(crew: CrewState, code: str = "") -> tuple:
    """The DELIVERABLE-OWING roles that still run after a gate — the work that gate cannot see yet.

    ``code`` is the gate asking. Omit it for the crew-wide question ("what runs after the LAST
    gate", i.e. what NO gate in this crew ever sees).

    Gate roles are never in the answer: a gate votes, it does not hand in a deliverable, so it is
    nothing for an earlier gate to hold out for. That exclusion is what keeps this per-gate.

    Until S6 grew a terminal SU, "after THIS gate" and "after the LAST gate" were the same tuple in
    every preset — the last gate was also the last role, and no gate ever followed a non-gate. S6's
    order (PL -> CO -> PO -> TE -> AU -> IN -> DO -> SU) is the first to break that: the AUDITOR now
    has the integrator, the documenter AND the supervisor behind it. Asked crew-wide, the answer is
    "nothing runs after SU" — true, and a LIE to the auditor, whose PASS hands off to three more
    roles. Told that lie, AU is back in the deadlock below.

    Engine A walks ``crew.order`` and is DONE only when a full pass runs off the END of it
    (``engine_a.run``), NOT when a gate PASSes. So in S6 the auditor's PASS does not stop the crew,
    it hands the accepted work to the roles behind it.

    That distinction is not cosmetic, it is what keeps an S6 crew from deadlocking. A gate is told
    to PASS only when EVERY acceptance criterion is met; an S6 plan's criteria routinely include
    "the README documents X" and "merged to the target branch" — the deliverables of DO and IN,
    which run AFTER the gate votes. A gate holding out for them can never see them: it emits
    NEEDS_FIX, the engine routes back to the CODER, who cannot write the documenter's docs or
    perform the integrator's merge either — and the crew loops until it times out, having built
    the goal correctly. So a gate with roles behind it is told the truth (:data:`_POST_GATE_OWES`):
    those deliverables are PENDING, not missing, and are not its to hold out for.

    Empty for engine B — there ``order`` is a roster, not a pipeline (the SU directs), so "after"
    has no meaning — and for any gate that no deliverable-owing role follows (every gate of S1-S5,
    and S6's own terminal SU, which is why its PASS really does end the crew).
    """
    if crew.engine != "A":
        return ()
    order = list(crew.order)
    gates = [i for i, c in enumerate(order) if c.split("#", 1)[0] in GATE_ROLES]
    if not gates:
        return ()
    if code:
        if code not in order:
            return ()
        at = order.index(code)
        if at not in gates:                     # not a gate: nothing "runs after" it in this sense
            return ()
    else:
        at = max(gates)                         # the crew-wide question: after the LAST gate
    return tuple(c for c in order[at + 1:] if c.split("#", 1)[0] not in GATE_ROLES)


#: Width the clause is hand-wrapped to — the generated halves match it, so one preset's briefing
#: does not arrive as ragged prose beside the other's.
_WRAP = 96


def _gate_clause(work: str = _GATE_WORK_GOAL, after: tuple = ()) -> str:
    """The completeness contract for one gate. `after` = the roles that run once it PASSes."""
    if not after:
        return _GATE_COMPLETENESS_CLAUSE.format(work=work, headline=_GATE_HEADLINE_TERMINAL,
                                                stakes=_GATE_STAKES_TERMINAL, carve="")
    who = _join_phrases(_role_phrase(c) for c in after)
    owes = _join_phrases(_POST_GATE_OWES.get(c.split("#", 1)[0], _role_phrase(c) + "'s work")
                         for c in after)
    # NB: this must not claim the gate is the LAST check. It never could — a PASS here advances to
    # whatever comes next, and in S6 that eventually includes the TERMINAL supervisor, whose
    # NEEDS_FIX does route back to the coder. Say what a PASS does at THIS gate, and nothing more.
    stakes = textwrap.fill(
        f"A `DECISION: PASS` closes YOUR gate: it tells the engine the work in front of you is "
        f"ACCEPTED, and the crew hands it on to {who}, who finish the run.", width=_WRAP)
    carve = textwrap.fill(
        f"EXCEPT what a LATER role owes — {owes}. That work runs AFTER you, so it CANNOT exist yet: "
        f"judge it PENDING, never missing, and never hold a PASS for it. A NEEDS_FIX demanding it "
        f"routes the crew back to the coder, who cannot deliver another role's work either — and "
        f"the crew would loop until it died with the job actually done. Everything ELSE is yours "
        f"to hold out for.", width=_WRAP, initial_indent="- ", subsequent_indent="  ") + "\n"
    return _GATE_COMPLETENESS_CLAUSE.format(work=work, headline="a PASS CLOSES the build",
                                            stakes=stakes, carve=carve)


def crew_cmd(crew_dir, code: str) -> str:
    """The command that runs this role's self-contained crew launcher — ``<crew_dir>/bin/<token>``
    (``bin\\<token>.cmd`` on Windows; :func:`common.role_cli.role_command` decides)."""
    return role_command(crew_dir, role_token(code))


# ---------------------------------------------------------------- the operator-BODY seam
#: Presets whose prompt BOXES (``crew/prompt_boxes/<preset>/<slot>.txt``, edited on /crew and in
#: Settings § "Crew boxes") are SERVED into the role briefings. ONE preset per wiring card — a
#: preset absent from this tuple renders today's built-in briefing, byte-for-byte.
#:
#: S4 (card 7/12) is the first wired preset with THREE gates (TE/AU/SU) and the first to carry an
#: SU at all. Its SU is the terminal gate of a LINEAR engine-A crew — not the hub LEAD that
#: ``ROLE_DUTIES["SU"]`` describes (that duty line is written for engine B's OLD S7, where the SU
#: issued directives). So S4's SU box is the role's first accurate brief; serving it is what makes
#: the supervisor a final validator instead of a lead with nobody to lead.
#:
#: S5 (card 8/12) is ``presets.DEFAULT_PRESET`` — the preset a /crew operator gets by default — and
#: the SINGLE-PASS one: PL -> CO -> PO -> TE -> AU, every role exactly once, no role repeated. It is
#: also the first preset where the PLAN-FILE CONTRACT (card 6/12) meets a POLISHER: PO is served for
#: the first time here, and it is a NON-GATE role AFTER the planner — so it is briefed with the plan
#: and never the goal, like every other post-plan role, and gets no completeness clause because it
#: files no verdict. Two gates (TE, AU) now sit after the planner, so both bind their PASS to the
#: plan's acceptance criteria rather than to a goal they were never shown.
#:
#: S6 (card 9/12) is the LAST engine-A preset — "Full SDLC + Docs + Integrate", the longest one, and
#: the MODULAR build: PL -> CO -> PO -> TE -> AU -> IN -> DO -> SU. It serves the DOCUMENTER, the
#: INTEGRATOR and (with S4) the SUPERVISOR, and with them the one shape no earlier preset had:
#: **deliverable-owing roles that run AFTER a gate** (:func:`post_gate_roles`). The AUDITOR does not
#: end the crew when it PASSes — it hands the accepted modules to IN and DO — so its completeness
#: contract has to say so, or it deadlocks holding out for docs and a merge that only exist on the
#: far side of its own PASS. The SUPERVISOR is the TERMINAL gate: nothing owing runs behind it, so it
#: keeps the "a PASS ENDS the crew" wording and is the only verdict that finishes an S6 run. Every
#: other preset's gates have no owing role behind them either, so all of them keep today's briefing
#: byte-for-byte.
#:
#: S7 is the RECLAIMED code, on a brand new engine ("C") — the reborn "Linear Pipeline"
#: CO -> TE -> AU -> SU, the opposite topology of the retired hub. Its box dir
#: (``prompt_boxes/S7/``) survived the retirement untouched (see ``presets.py``'s module
#: docstring) and is wired here for the first time: CO/TE/AU/SU are each rewritten to state the
#: strict linear truth (SU is the FINAL gate, not a lead; AU/TE only ever pass-forward or
#: fail-back to the coder; CO is the sole producer) — no box carries hub/directive language.
#:
#: R8/R9 are the RESEARCH presets (engine R). They are served through their own seam,
#: :func:`research_body`, into the research brief (``_render_research_briefing``) rather than
#: through :func:`operator_body` — two boxes per preset, ``RS`` for every researcher and ``SY`` for
#: the synthesis (``prompt_boxes.RESEARCH_SLOTS``). Neither declares a planner, so listing them
#: here cannot switch the plan-file contract on (:func:`plan_code`).
WIRED_BOX_PRESETS = ("S1", "S2", "S3", "S4", "S5", "S6", "S7", "R8", "R9")

#: The BUILT-IN research instructions — what a research brief says when its box is empty, and
#: what the /crew editor shows as that box's placeholder. With an empty box,
#: ``_render_research_briefing`` renders the brief byte-for-byte as before the research boxes
#: existed: the ``RS`` line verbatim, the ``SY`` line with the synthesis path written into it.
RESEARCH_DEFAULTS = {
    "RS": "Research the topic thoroughly (web/code/docs as your tools allow).",
    "SY": "Write the merged, deduplicated synthesis — note explicitly where the researches "
          "DISAGREE.",
}


def research_body(slot: str, code: str, crew: CrewState, crew_dir) -> str:
    """The saved research instructions for one research-crew slot (``RS``/``SY`` for R9, the
    per-agent ``RS-1``/``RS-2`` for R8), or ``""``.

    The research twin of :func:`operator_body`: the preset's prompt BOX when the preset is wired,
    ``<cmd>`` expanded to this role's crew command, and ``""`` (= the built-in
    :data:`RESEARCH_DEFAULTS` line) for a missing, blank or unreadable box — never an exception.
    The one-off ``member.briefing`` from the /crew form is NOT folded in here: research crews keep
    appending it as "Operator notes", after the box, exactly as before.
    """
    if presets_mod.canonical(crew.preset) not in WIRED_BOX_PRESETS:
        return ""
    try:
        body = (prompt_boxes.read(crew.preset, slot) or "").strip()
    except Exception as exc:   # noqa: BLE001 — defense in depth: read() already never raises
        log.warning("prompt box %s/%s unreadable (%s) — serving the built-in research brief",
                    crew.preset, slot, exc)
        body = ""
    return body.replace("<cmd>", crew_cmd(crew_dir, code)) if body else ""


def box_slot(code: str, crew: CrewState) -> str:
    """Which prompt-box SLOT serves this role — where the RESEARCHER's two-box rule lives.

    Every role but the researcher is served the box named after it (``CO`` -> ``CO.txt``; an
    engine-B duplicate ``CO#1`` -> ``CO-1.txt``, folded by ``prompt_boxes``). The researcher has
    TWO boxes, and which one a crew gets is DATA, not code — the crew's ``research_mode`` field:

    * ``repo``  -> ``RS-repo``  — explicit: map the crew's repo, then fill the gaps online.
    * ``fresh`` -> ``RS-fresh`` — explicit: no repo, research online.
    * ``auto``  -> ``RS-repo`` when the crew HAS a repo (a worktree workspace, so ``repo_root`` is
      set), else ``RS-fresh`` (a sandbox/plain-dir crew has nothing to map). ``auto`` is also what
      a missing or junk ``research_mode`` folds to (``models.clean_research_mode``), so a crew.md
      written before the field existed still picks a flavour rather than losing its box.

    The chosen box is the ONLY one consulted: an empty/missing ``RS-fresh`` serves the built-in
    researcher briefing — it never silently falls back to the ``RS-repo`` text the operator wrote
    for the other situation. A preset whose RS has no flavoured slots falls through to ``code``.
    """
    if code.split("#", 1)[0] != "RS":
        return code
    mode = clean_research_mode(getattr(crew, "research_mode", "")) or DEFAULT_RESEARCH_MODE
    if mode not in prompt_boxes.RS_FLAVOURS:                       # "auto" — decide from the crew
        mode = "repo" if (crew.repo_root or "").strip() else "fresh"
    slot = f"RS-{mode}"
    return slot if slot in prompt_boxes.slots(crew.preset) else code


def operator_body(code: str, crew: CrewState, crew_dir) -> str:
    """The operator's ROLE-INSTRUCTION body for one role — the INJECTION SEAM. Read this once.

    A briefing = **[operator BODY] + [engine-owned PROTOCOL block]**, the train's serving pattern
    (``conveyor_engine/briefings.py``). This function returns the BODY half only; every later
    S-wiring card reuses it by adding its preset to :data:`WIRED_BOX_PRESETS`. Sources, in order:

    1. ``member.briefing`` — the per-role brief the operator pasted/picked for THIS crew on the
       /crew form. A one-off beats a saved default, so it wins.
    2. the preset's prompt BOX (``prompt_boxes.read``), when the preset is wired. This is the
       operator's saved default for that role SLOT — :func:`box_slot` picks the slot, which is
       where the researcher's ``RS-repo`` / ``RS-fresh`` choice (the crew's ``research_mode``)
       is made.
    3. ``""`` — no body: the caller renders the built-in ``ROLE_DUTIES`` duty line, so an empty or
       missing box means today's briefing, byte-identical.

    ``<cmd>`` in a body expands to this role's crew command (same placeholder the train's boxes
    use). What a body can NEVER do is displace the PROTOCOL half — the roster, the command table,
    the verdict grammar, the gate completeness clause, the turn protocol are appended by the
    renderer AFTER this text: an operator edit can make an agent dumber, never make the engine
    blind. A box that is missing/blank/unreadable, or oversized (clamped at
    ``prompt_boxes.MAX_BOX_CHARS``), degrades to a WARNING and this role's default — never an
    exception, because a bad box must not be able to break a crew.

    NOT served into the LEAN brief (the jailed `local` soldier, ``_render_lean_briefing``): that
    brief deliberately drops the heavy prose a small model drowns in — as it already does for
    ``member.briefing`` today.
    """
    member = crew.members.get(code)
    body = ((getattr(member, "briefing", "") or "").strip()) if member else ""
    if not body and crew.preset in WIRED_BOX_PRESETS:
        try:
            body = (prompt_boxes.read(crew.preset, box_slot(code, crew)) or "").strip()
        except Exception as exc:   # noqa: BLE001 — defense in depth: read() already never raises
            log.warning("prompt box %s/%s unreadable (%s) — serving the built-in briefing",
                        crew.preset, code, exc)
            body = ""
    return body.replace("<cmd>", crew_cmd(crew_dir, code)) if body else ""


# ---------------------------------------------------------------- the PLAN-FILE contract
#: The planner's deliverable. It lives in the CREW dir (beside the briefing files), NEVER in the
#: workspace — so a plan can never enter the repo's diff or its merge. A jailed role reaches the
#: same file through the crew-state bind (``arena.bwrap_argv``: crew_dir -> /workspace/.crew/state).
PLAN_FILE = "PLAN.md"
JAIL_CREW_STATE = f"{JAIL_WORKSPACE}/.crew/state"


def plan_path(crew_dir, *, jail: bool = False) -> str:
    """Where THIS crew's plan lives: the host path, or the in-jail one a lean soldier sees."""
    return f"{JAIL_CREW_STATE}/{PLAN_FILE}" if jail else f"{crew_dir}/{PLAN_FILE}"


def plan_code(crew: CrewState) -> str:
    """The PLANNER's role code when this crew runs the plan-file contract — else ``""``.

    The contract (operator decision 2026-07-13): the planner writes the full plan to
    :func:`plan_path`; the engine will not advance past its turn until that file exists non-empty;
    and from its handoff on THE PLAN IS THE GOAL — every later role is briefed with the plan and
    is never shown the original goal text.

    It is ON for a preset that (a) DECLARES a planner in ``presets.py`` and (b) is WIRED
    (:data:`WIRED_BOX_PRESETS` — i.e. its build-order card has run: S3 was the first, S5 the second,
    S6 the third and last of engine A's three planner presets). A preset with no planner is
    untouched, goal fed exactly as today — wiring its boxes does NOT turn the contract on: S4 is
    wired and planner-less, so every S4 role is briefed with the goal and no PLAN.md is ever named,
    exactly as before card 7.

    The preset's DECLARED order is what decides — not this crew's runtime order — so the contract
    is a property of the preset the operator picked, exactly as the directive words it. (It also
    keeps a hand-built crew that carries a PL under a planner-less preset on the un-planned path,
    rather than silently holding its pipeline for a plan its briefings never asked for.)
    """
    p = presets_mod.get(crew.preset)
    if p is None or p.code not in WIRED_BOX_PRESETS or "PL" not in p.order:
        return ""
    for code in crew.order:
        if code.split("#", 1)[0] == "PL":
            return code
    return ""


def is_after_plan(code: str, crew: CrewState) -> bool:
    """Does this role come AFTER the planner (so the PLAN, not the goal, is its work order)?"""
    pl = plan_code(crew)
    if not pl or code == pl or code not in crew.order:
        return False
    return crew.order.index(code) > crew.order.index(pl)


def plan_ready(crew_dir) -> bool:
    """True once the plan file exists and is non-empty — the engine's advance condition."""
    try:
        return bool(Path(plan_path(crew_dir)).read_text(encoding="utf-8").strip())
    except (OSError, UnicodeDecodeError):
        return False


def _plan_writer_block(crew_dir, *, jail: bool = False) -> str:
    """Appended to the PLANNER's briefing: names the plan file and states the engine's gate.
    Engine-owned — it lands AFTER the operator body, which cannot displace it."""
    p = plan_path(crew_dir, jail=jail)
    return f"""## Your PLAN FILE — the crew's work order (the engine gates on it)
Write your FULL plan to this exact path:
    {p}
- The crew CANNOT advance past your turn until that file exists and is NOT empty: no plan means
  your turn is not complete — the engine holds the pipeline and the next role is never spawned.
- Your LOG entry is a one-line pointer to it (`plan ready -> {p}`), not the plan itself.
- The plan lives beside the crew's files, OUTSIDE the workspace — never commit it, never write it
  into the repo.
- From your handoff on, THE PLAN IS THE GOAL: every role after you is briefed with your plan and
  is NOT shown the original goal text. So the plan's GOAL section must restate every requirement
  of the goal IN FULL — a requirement you leave out disappears from the whole run.
"""


def _plan_work_order(crew_dir, *, jail: bool = False) -> str:
    """The goal section for a role AFTER the planner: the plan REPLACES the goal (contract §3)."""
    p = plan_path(crew_dir, jail=jail)
    return f"""**Your work order — the PLAN (read it FIRST; it IS your goal):**
  {p}

The planner has already turned the operator's brief into that plan: it restates the goal in full
and carries the file map, the steps and the ACCEPTANCE CRITERIA this crew is judged on. From the
planner's handoff on THE PLAN IS THE GOAL — so the plan is the ONLY statement of the work you are
given (the crew's original goal text is deliberately not shown to you, here or in `status`), and
its acceptance criteria are the ones this crew is held to."""


def _roster_table(crew: CrewState) -> str:
    lines = []
    for code in crew.order:
        m = crew.members.get(code)
        if not m:
            continue
        title = ROLE_TITLES.get(code.split('#', 1)[0], code)
        nm = m.name or "(unassigned)"
        lines.append(f"  - {title} ({role_token(code)}): {nm}  [pane {m.pane_id}]")
    return "\n".join(lines)


def render_briefing(code: str, crew: CrewState, crew_dir, runtime: str = "") -> str:
    """The briefing markdown for one role (written to a file the agent reads).

    Branches on the per-role runtime's policy (§4.1 / §D):
      * `briefing: "lean"` (the `local` runtime) → a compact, `/workspace`-addressed brief
        that DROPS the heavy smart-model protocol (roster table, long prose) — small models
        drown in the full brief. Crew commands are addressed to their IN-JAIL bind path.
      * anything else (claude/codex, or a runtime absent from the policy) → today's exact
        standard briefing, UNCHANGED (fail-OPEN to the unchanged path; HA-S-B/HA-S-D pin it
        byte-identical through this refactor).
    """
    pr = presets_mod.get(crew.preset)
    if pr is not None and getattr(pr, "topology", "") == "research":
        # Research crews (R1/R2): deliverable = research markdown in the minted session dir
        # (crew.workspace), completion via STATUS.txt row-flips — a dedicated brief, not the
        # code-crew protocol. Non-research presets are untouched (fail-open to standard).
        return _render_research_briefing(code, crew, crew_dir)
    lean = config.CREW_RUNTIME_POLICY.get(runtime, {}).get("briefing") == "lean"
    if lean:
        return _render_lean_briefing(code, crew)
    return _render_standard_briefing(code, crew, crew_dir)


def _render_lean_briefing(code: str, crew: CrewState) -> str:
    """The compact brief for a jailed local soldier (§D). Addressed to `/workspace`; the crew
    commands resolve via the in-jail bind (`/workspace/.crew/bin/<role>`, §4.2). No host path,
    no roster table, no smart-model protocol prose — just goal, where to work, the 3-4 commands
    the role actually needs, and one turn instruction. Operator bodies (`operator_body`) are NOT
    served here: this brief exists to stay small, and a small model drowns in a long one.

    The PLAN-FILE contract IS served here, in its shortest form — a jailed planner must be able to
    satisfy the same engine gate (it writes the plan through the crew-state bind), and a jailed role
    after the planner is owed the same work order. Its paths are the in-jail ones (`jail=True`)."""
    base = code.split("#", 1)[0]
    title = ROLE_TITLES.get(base, code)
    tok = role_token(code)
    cmd = f"{JAIL_CREW_BIN}/{tok}"
    duty = ROLE_DUTIES.get(base, "Do your part toward the goal.")
    plan = plan_path("", jail=True)
    is_planner = plan_code(crew) == code
    after_plan = is_after_plan(code, crew)
    # The minimal command set every role needs; gate roles also get `verdict`.
    cmd_lines = [
        f"  {cmd} join                 # announce you joined (do this FIRST)",
        f"  {cmd} status               # see the goal + recent log",
        f'  {cmd} log "what you did"    # a PROGRESS NOTE — advances nothing',
    ]
    if base not in GATE_ROLES:
        # THE WORKER HANDOFF. A worker's turn completes only on this line (an anchored `DONE:`),
        # the worker mirror of a gate's `verdict` — a bare `log` note advances nothing.
        cmd_lines.append(
            f'  {cmd} done "summary"       # FINISH YOUR TURN — the only thing that advances')
    if base in GATE_ROLES:
        if crew.engine == "C":
            own = _ENGINE_C_FAIL_WORD.get(base, "NEEDS_FIX")
            words = "PASS|" + "|".join([own] + [w for w in ("NEEDS_FIX", "FAIL", "REJECT") if w != own])
        else:
            words = "PASS|NEEDS_FIX|FAIL"
        cmd_lines.append(
            f'  {cmd} verdict {words} "reason"   # PASS only when the WHOLE goal is met')
    cmds = "\n".join(cmd_lines)
    # The gate's stakes, in one line. Same truth the standard brief's clause carries (`_gate_clause`):
    # when roles run BEHIND the last gate (S6's DO/IN) a PASS hands off instead of ending the crew,
    # and what those roles owe is PENDING — a jailed gate holding out for it deadlocks the crew just
    # as a smart one would.
    after_gate = post_gate_roles(crew, code)
    if base not in GATE_ROLES:
        gate_note = ""
    elif crew.engine == "C":
        # S7's gates are a CHAIN (TE -> AU -> SU), not "a gate + deliverable roles behind it" —
        # post_gate_roles() (S6's shape) does not describe this, so it is never consulted here.
        fail_word, nxt = _engine_c_gate_position(code, crew)
        if nxt is None:
            gate_note = (
                f"\nYou are a GATE: emit `verdict PASS` ONLY when the ENTIRE goal is met and "
                f"verified; otherwise `verdict {fail_word} \"what remains\"`. A PASS ENDS the "
                f"crew.\n"
            )
        else:
            gate_note = (
                f"\nYou are a GATE: emit `verdict PASS` ONLY when the work is complete and "
                f"verified; otherwise `verdict {fail_word} \"what remains\"`. Your PASS does NOT "
                f"end the crew — it forwards to {_role_phrase(nxt)}, who can still send it back "
                f"to the coder.\n"
            )
    elif after_gate:
        who = _join_phrases(_role_phrase(c) for c in after_gate)
        owes = _join_phrases(_POST_GATE_OWES.get(c.split("#", 1)[0], _role_phrase(c) + "'s work")
                             for c in after_gate)
        gate_note = (
            "\nYou are a GATE: emit `verdict PASS` ONLY when the work is complete and verified; "
            "otherwise `verdict NEEDS_FIX \"what remains\"`. Your PASS does NOT end the crew — it "
            f"hands the accepted work to {who}. What they owe ({owes}) runs AFTER you, so it cannot "
            "exist yet: judge it PENDING, never missing, and never hold a PASS for it.\n"
        )
    else:
        gate_note = (
            "\nYou are a GATE: emit `verdict PASS` ONLY when the ENTIRE goal is met and verified; "
            "otherwise `verdict NEEDS_FIX \"what remains\"`. A PASS ENDS the crew.\n"
        )
    # From the planner's handoff on, the PLAN is the goal — a later role is never shown the goal.
    goal_line = (f"Your work order — the PLAN (read it FIRST, it IS your goal): {plan}"
                 if after_plan else f"Goal: {crew.goal}")
    plan_note = (
        f"\nWrite your FULL plan to {plan} — the crew CANNOT advance until that file exists and is "
        f"not empty. Then log a one-line pointer to it. Every role after you works from your plan "
        f"and never sees the goal text above, so restate the goal IN FULL inside the plan.\n"
        if is_planner else ""
    )
    # ...which makes the plan file the one legal write under .crew (only the planner makes it).
    no_edit = ("Do NOT hand-edit any files under .crew (your plan file above is the ONE exception) "
               "— always use the commands above." if is_planner else
               "Do NOT hand-edit any files under .crew — always use the commands above.")
    return f"""# Crew {crew.crew_id} — you are the {title} ({tok})

{goal_line}

Work in {JAIL_WORKSPACE} (that is your project dir — do ALL real work there).

Your job: {duty}
{plan_note}{gate_note}
Talk to the crew with these commands (absolute paths — run from any shell):
{cmds}

Each turn: run `{cmd} status`, do your part in {JAIL_WORKSPACE}, then `{cmd} log "..."`.
{no_edit}
"""


_CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"


def _slot_glyph(slot: str) -> str:
    """'1' -> '①' … (the badge the crew UI shows); 'S' stays 'S'."""
    if slot == "S":
        return "S"
    try:
        n = int(slot)
    except ValueError:
        return slot
    return _CIRCLED[n - 1] if 1 <= n <= len(_CIRCLED) else f"#{n}"


def _research_members(crew: CrewState) -> list:
    """[(code, slot, folder)] for the RS roles in order — folder from the member's STABLE
    runtime (set at create; create() validates it against RESEARCH_RUNTIMES)."""
    out = []
    for c in crew.order:
        if c.split("#", 1)[0] == "RS":
            rt = (getattr(crew.members.get(c), "runtime", "") or "agent")
            out.append((c, rws.slot_of(c), rws.folder_of(c, rt)))
    return out


def _research_synth_code(crew: CrewState) -> str:
    """Who performs the synthesis (row S): the dedicated SY if present (R2/R9), else the LAST
    researcher — in the R8 pair, agent ② doubles. Mirrored by ``EngineR._synth_code`` and the
    /crew page's ``synthSlot``."""
    for c in crew.order:
        if c.split("#", 1)[0] == "SY":
            return c
    rs = [c for c in crew.order if c.split("#", 1)[0] == "RS"]
    return rs[-1] if rs else ""


def _research_rs_slot(code: str, crew: CrewState) -> str:
    """The prompt-box slot that serves researcher ``code``: the shared ``RS`` box when the preset
    has a dedicated synthesizer (R9), else the agent's OWN box — ``RS#2`` -> ``RS-2`` (R8)."""
    if "RS" in prompt_boxes.slots(presets_mod.canonical(crew.preset) or crew.preset):
        return "RS"
    return code.replace("#", "-")


def _render_research_briefing(code: str, crew: CrewState, crew_dir) -> str:
    """The research-crew brief (R1/R2 — see harness_research/research_engines/ §9).

    Three variants from ONE renderer: researcher, researcher+synthesizer (R8 agent ②, the last researcher), and
    the dedicated synthesizer (R2 SY: join, then WAIT for the engine's Phase-2 prompt).
    Long-form instructions live HERE (a file the agent reads); the engine only ever types
    one-line turn notes into the pane.
    """
    tok = role_token(code)
    cmd = crew_cmd(crew_dir, code)
    session = crew.workspace
    status = f"{session}/{config.RESEARCH_STATUS_FILE}"
    members = _research_members(crew)
    synth = (_research_synth_code(crew) == code)
    is_sy = code.split("#", 1)[0] == "SY"
    all_files = "\n".join(f"  - {session}/{f}/research.md" for _c, _s, f in members)

    member = crew.members.get(code)
    custom = ((getattr(member, "briefing", "") or "").strip()) if member else ""
    custom_block = (f"\n## Operator notes (follow these too)\n\n{custom}\n" if custom else "")

    # The preset's saved research instructions (prompt boxes RS / SY, see research_body). An
    # EMPTY box keeps the built-in line below byte-for-byte; a saved one becomes the role's brief.
    # Either way the engine-owned half — where to write, the independence rule, the STATUS.txt
    # row flips — is rendered by this function AFTER the box (as the crew presets' protocol block
    # follows their body), so no box can remove it or have the last word over it.
    rs_body = "" if is_sy else research_body(_research_rs_slot(code, crew), code, crew, crew_dir)
    # Only a dedicated synthesizer preset (R9) has an SY box. In R8 the synthesizer is the last
    # researcher, whose OWN box carries the synthesis section at its end (prompt_boxes.slots).
    per_agent = (not is_sy) and _research_rs_slot(code, crew) != "RS"
    sy_body = research_body("SY", code, crew, crew_dir) if ((synth or is_sy) and not per_agent) else ""
    if per_agent and synth and rs_body:
        sy_brief = ""
        sy_write = (f"- Write the synthesis to {session}/synthesis/synthesis.md, following the\n"
                    f"  PHASE 2 — SYNTHESIS section of your research brief above.")
    elif sy_body:
        sy_brief = ("\n### Your synthesis brief (operator-provided — follow it)\n\n"
                    f"{sy_body}\n\n")
        sy_write = (f"- Write the synthesis to {session}/synthesis/synthesis.md, following your\n"
                    f"  synthesis brief above.")
    else:
        sy_brief = ""
        sy_write = (f"- Write the merged, deduplicated synthesis to {session}/synthesis/synthesis.md"
                    f" — note\n  explicitly where the researches DISAGREE.")

    phase2 = f"""## Phase 2 — synthesis (ONLY when the engine prompts you "Phase 2 now")
- The engine's Phase-2 prompt lists the research files to read (normally all of them; a
  skipped slot is named there). Read EVERY listed file:
{all_files}
{sy_brief}{sy_write}
- Then edit {status}: on row `S` change the last word PENDING -> DONE.
"""

    if is_sy:
        return f"""# Crew {crew.crew_id} — you are the Synthesizer (S) ({tok})

Research topic: {crew.goal}

Shared status file: {status}   <- your row is slot S

## Phase 1 — WAIT (now)
- Run `{cmd} join` FIRST, then do NOTHING. The researchers work in parallel; the engine
  will prompt you "Phase 2 now" when their files are ready. Do not read or touch any
  research folder before that prompt.

{phase2}{custom_block}
Crew commands (absolute paths, run from any shell):
  {cmd} join                  # announce you joined (do this FIRST)
  {cmd} status                # goal + recent crew log
  {cmd} log "note"            # log progress/errors
Do NOT hand-edit anything under {crew_dir}. The STATUS.txt row-flip is the ONLY edit you
make outside {session}/synthesis/.
"""

    slot, folder = rws.slot_of(code), ""
    others = []
    for c2, s2, f2 in members:
        if c2 == code:
            folder = f2
        else:
            others.append(f"{session}/{f2}/")
    glyph = _slot_glyph(slot)
    title = f"Researcher {glyph} (+ synthesizer)" if synth else f"Researcher {glyph}"
    others_line = ("\n".join(f"  - {o}" for o in others)) or "  - (none)"

    if rs_body:
        rs_brief = f"## Your research brief (operator-provided — follow it)\n\n{rs_body}\n\n"
        rs_line = "- Research the topic following your research brief above."
    else:
        rs_brief = ""
        rs_line = f"- {RESEARCH_DEFAULTS['RS']}"

    return f"""# Crew {crew.crew_id} — you are {title} ({tok})

Research topic: {crew.goal}

Your output dir (work ONLY here): {session}/{folder}/
Shared status file: {status}   <- your row is slot {slot}

{rs_brief}## Phase 1 — research (now)
{rs_line}
- Write your findings to {session}/{folder}/research.md — structured markdown, with
  sources/citations where possible.
- INDEPENDENCE RULE: do NOT read, open, or reference any other researcher's folder:
{others_line}
  Your value is an independent perspective.
- When research.md is complete: edit {status} and on YOUR row change
  `{slot}  RESEARCH  {folder}  PENDING` -> last word DONE. Change NOTHING else in the file.
- If you cannot complete the research: set your row's last word to ERROR and run
  `{cmd} log "why"`.

{phase2 if synth else ""}{custom_block}
Crew commands (absolute paths, run from any shell):
  {cmd} join                  # announce you joined (do this FIRST)
  {cmd} status                # goal + recent crew log
  {cmd} log "note"            # log progress/errors
Do NOT hand-edit anything under {crew_dir}. The STATUS.txt row-flip is the ONLY edit you
make outside your own folder{" (and synthesis/ in Phase 2)" if synth else ""}.

## Turn protocol
The crew engine messages you when it is your turn — after you flip your row, just stop and
wait; do NOT loop.
"""


def _render_standard_briefing(code: str, crew: CrewState, crew_dir) -> str:
    """The full standard briefing markdown for one role (claude/codex).

    Assembly = **[goal | the PLAN when one supersedes it] + [operator BODY] + [engine-owned
    PROTOCOL block]**. With no operator body and no planner in the preset this is still today's
    exact briefing, byte for byte (pinned by HA-S-B/HA-S-D and the wiring tests)."""
    base = code.split("#", 1)[0]
    title = ROLE_TITLES.get(base, code)
    tok = role_token(code)
    cmd = crew_cmd(crew_dir, code)
    duty = ROLE_DUTIES.get(base, "Do your part toward the goal.")
    if crew.engine == "A":
        engine_note = ("The crew engine will message you when it is your turn — after you log, "
                       "just stop and wait; do NOT loop.")
    elif crew.engine == "C":
        engine_note = ("The crew engine will message you when it is your turn — after you log, "
                       "just stop and wait; do NOT loop. All routing — forward on a PASS, and any "
                       "rework loop-back — is engine policy; you never contact another role directly.")
    else:
        engine_note = ("The supervisor (lead) will message you with each task; do the task, "
                       "log your result, then wait.")
    # PEER-ADDRESSING is a HUB-ONLY capability (engine B, and research's engine R which subclasses
    # it): only there does anything ever read a `msg`/`directive` line back off the log or the
    # inbox (engine_b.py's directive relay). Engine C is a strict linear pipeline — "all signals
    # through the engine, no pane ever messages another pane" — so an S7 crew is served NEITHER the
    # roster-as-contacts framing NOR the msg/directive commands; the generated wrapper refuses both
    # too (manifest.py's dispatcher gates on the engine read straight off crew.md, never a
    # caller-supplied flag). Engine A's text is UNCHANGED
    # (pinned byte-for-byte by HA-S-B/HA-S-D and the box-wiring tests).
    if crew.engine == "C":
        peer_block = ("**Pipeline roster (fixed order — you never contact them; the engine "
                      "routes everything):**\n" + _roster_table(crew))
        peer_cmd_lines = ""
    else:
        peer_block = "**Crew roster (you may message any of them):**\n" + _roster_table(crew)
        peer_cmd_lines = (
            f'- Message a peer by role token:                      `{cmd} msg auditor "your message"`\n'
            f'- (supervisor only) assign a task to a teammate:     `{cmd} directive coder "do X"`\n'
        )
    # The operator BODY (this crew's custom brief, else the preset's prompt box — see
    # `operator_body`). When present it REPLACES the default one-line duty; the machine-contract
    # clauses below (join/verdict/peer/workspace/turn) are ALWAYS appended so the engine works.
    custom = operator_body(code, crew, crew_dir)
    job_block = (
        f"**Your detailed brief (operator-provided — follow it):**\n\n{custom}"
        if custom else f"**Your job:** {duty}"
    )
    # THE PLAN-FILE CONTRACT (`plan_code`). In a plan crew the planner is trusted: from its handoff
    # on the PLAN is the goal, so a role AFTER it is given the plan as its work order and the
    # original goal text is NOT fed to it. Roles before the planner — and every crew without one —
    # keep today's goal line, byte for byte.
    after_plan = is_after_plan(code, crew)
    goal_block = _plan_work_order(crew_dir) if after_plan else f"**Goal:** {crew.goal}"
    # Gate roles (TE/AU/SU) ALWAYS get the completeness contract appended, even when the
    # operator supplied a custom brief — a scoped PASS must never silently end the crew. After the
    # planner, the "whole job" a gate holds out for IS the plan and the plan's acceptance criteria.
    # And when roles run BEHIND *this* gate (S6's IN/DO — `post_gate_roles`), the contract also
    # says what a PASS really does there: it hands off rather than ends, and the work those roles
    # owe is PENDING, not missing — a gate that holds out for it deadlocks the crew. Asked per-GATE,
    # not per-crew: in S6 the auditor hands off but the terminal supervisor really does end the crew.
    work = (f"PLAN above (your work order at {plan_path(crew_dir)})"
            if after_plan else _GATE_WORK_GOAL)
    if base not in GATE_ROLES:
        gate_block = ""
        verdict_words = "PASS|NEEDS_FIX|FAIL"
    elif crew.engine == "C":
        gate_block = "\n" + _gate_clause_c(code, crew, work)
        # Each engine-C gate has its OWN word (TE FAIL / AU NEEDS_FIX / SU REJECT — the pipeline
        # diagram), but the CLI accepts any of the four (normalize._DECISION_KINDS) — show this
        # gate's own word first so it isn't buried behind two it doesn't use.
        own = _ENGINE_C_FAIL_WORD.get(base, "NEEDS_FIX")
        verdict_words = "PASS|" + "|".join(
            [own] + [w for w in ("NEEDS_FIX", "FAIL", "REJECT") if w != own])
    else:
        gate_block = "\n" + _gate_clause(work, post_gate_roles(crew, code))
        verdict_words = "PASS|NEEDS_FIX|FAIL"
    # The planner's own half of the contract: the file to write, and that the pipeline waits on it.
    plan_block = ("\n" + _plan_writer_block(crew_dir)) if plan_code(crew) == code else ""
    return f"""# Crew {crew.crew_id} — you are the {title} ({tok})

{goal_block}

**Workspace (do ALL real work here, use this absolute path):**
  {crew.workspace}

{job_block}
{plan_block}{gate_block}
{peer_block}

## How to talk to the crew (use this exact command — absolute path, works from any shell)
Your crew command is:
    {cmd}
- Announce you joined (do this FIRST, right now):    `{cmd} join`
- See crew state / recent log:                       `{cmd} status`
- Log a progress note mid-work (advances NOTHING):   `{cmd} log "what you did"`
- FINISH YOUR TURN (worker roles):                   `{cmd} done "summary"`
- File a verdict (gate roles only):                  `{cmd} verdict {verdict_words} "reason"`
- Raise a blocker (stops the crew):                  `{cmd} blocker "why"`
- Ask a question:                                    `{cmd} question "what you need"`
{peer_cmd_lines}
NEVER hand-edit log.md or crew.md — always go through the command above (it formats the
line so the engine can read it). Keep each turn focused. YOUR TURN IS NOT OVER until you
file your handoff — a worker with `done`, a gate role with `verdict`. Nothing else advances
the crew, and a mid-work `log` note never will.

## Turn protocol
{engine_note}
When it is your turn you will get a one-line prompt. Read recent log with `{cmd} status`,
do your part in the workspace, then log a note (and a verdict if you are a gate role).
{long_text_note(cmd)}"""


def _is_lean_member(crew: CrewState, code: str) -> bool:
    """True when this role's runtime is briefed `lean` (the jailed `local` soldier, §D).
    Reads the STABLE per-role runtime off the member (set once at create, §4.1)."""
    member = crew.members.get(code)
    runtime = (getattr(member, "runtime", "") or "") if member else ""
    return config.CREW_RUNTIME_POLICY.get(runtime, {}).get("briefing") == "lean"


#: The bootstrap CARRIES the first turn. A lazily-spawned agent's pane opens because its turn has
#: come, so the wake-up pointer IS the turn prompt — the engine then sends no separate one. Without
#: this sentence the agent joins, reads its briefing, and waits for a prompt that (correctly) never
#: comes; with the separate prompt still sent, one turn produced two prompts, which is how three of
#: them ended up stacked in one composer box (crew 2026-07-11_0002).
_TURN_CARRY = ("This wake IS your turn — begin now and log your result when done; "
               "no separate first turn prompt is coming.")


def bootstrap_pointer(code: str, crew: CrewState, crew_dir, *, is_ai: bool,
                      carries_turn: bool = True) -> str:
    """The SHORT single-line bootstrap typed into the pane when the role's pane opens.

    Kicks the all-aboard handshake: the agent joins, reads its briefing file — and, because its
    pane was spawned FOR this turn, starts working immediately.

    `carries_turn=False` for a role whose work cannot be known from the briefing alone: an engine-B
    teammate is spawned because the SUPERVISOR has a task for it, and that task arrives in the
    directive that follows. Telling it to begin now would have it start on nothing.
    """
    tok = role_token(code)
    carry = f" {_TURN_CARRY}" if carries_turn else ""
    # A jailed local soldier sees ONLY /workspace — never the host crew_dir/workspace paths.
    # Its crew command + briefing live at the in-jail bind paths (§4.2); it must not `cd` to a
    # host path that does not exist in its namespace.
    if _is_lean_member(crew, code):
        jail_cmd = f"{JAIL_CREW_BIN}/{tok}"
        jail_brief = f"{JAIL_WORKSPACE}/.crew/state/briefing_{tok}.md"
        if is_ai:
            return (
                f"You have joined coding session {crew.crew_id} as the {tok}. FIRST run `{jail_cmd} join`, "
                f"then read {jail_brief} and follow it. Work only in {JAIL_WORKSPACE}.{carry}"
            )
        return f'{jail_cmd} join && cat {jail_brief}'
    cmd = crew_cmd(crew_dir, code)
    brief = f"{crew_dir}/briefing_{tok}.md"
    if is_ai:
        return (
            f"You have joined coding session {crew.crew_id} as the {tok}. FIRST run `{cmd} join` "
            f"in your shell, then read {brief} and follow it. Work only in {crew.workspace}.{carry}"
        )
    # shell pane: a literal command line it can run directly (land in the workspace first)
    return f'cd "{crew.workspace}" 2>/dev/null; {cmd} join && cat {brief}'


def turn_prompt(code: str, crew: CrewState, crew_dir, *, is_ai: bool, note: str = "") -> str:
    """The SHORT single-line prompt sent each turn (after the first)."""
    tok = role_token(code)
    cmd = crew_cmd(crew_dir, code)
    extra = f" {note}" if note else ""
    if is_ai:
        # the suite's TURN STAMP first (common.turn_stamp), then the Crew Deck's own wording
        return turn_stamp.stamped(
            "crew", crew.crew_id, tok,
            f"Run `{cmd} status` to see new log entries, do your part in {crew.workspace}, then "
            f"log your result with `{cmd}`.{extra}")
    # A SHELL pane (a non-AI member) runs this line as a command: a stamp in front of it would
    # be run as a command too ("Your: command not found"), so it carries none.
    return f"{cmd} status{extra}"
