"""briefings.py — the three role briefings the conveyor delivers on departure.

Two delivery surfaces, exactly like the crew (``crew/roles.py``):

* :func:`render_co_briefing` / :func:`render_au_briefing` / :func:`render_su_briefing` — the
  FULL per-role markdown, written to ``train_runs/<run_id>/briefing_<token>.md`` (read, not
  typed — multi-line is fine).
* :func:`bootstrap_pointer` / :func:`turn_prompt` — the SHORT single-line strings the engine
  TYPES into the pane (Ink/React TUIs swallow long/multi-line input, so the pane only ever
  gets one short line pointing at the file + the run commands).

The CO/AU briefings are ADAPTED from the crew shapes (WHAT ROLE · WHAT JOB = the card's spec ·
WHERE = worktree + branch · the run's ``bin/<role>`` commands · AU's gate completeness clause).
The **SU briefing is rendered VERBATIM** from ``conveyor_engine/templates/SU_BRIEFING_TEMPLATE.md`` — the committed
extract of the R2 supervisor-role research — with only the run-context placeholders filled
(``<base>``, ``<run_dir>``) and a one-line banner naming the resolved merge-toggle state. The
conveyor SU is a TERMINAL VERIFIER + integrator, NOT the Engine-B team-lead SU; we never copy
that briefing.

EDITABLE ROLE-INSTRUCTION BODIES: each briefing's instruction prose (CO/AU "Your job:"
paragraph, SU's §5 body above its protocol tail) is operator-editable via
``train/role_prompts.json`` (see :func:`effective_role_bodies`); blank/missing falls back to
the built-in default so a fresh install renders byte-identical to before. The PROTOCOL parts
the engine parses — join line, verdict commands, ``PASS|NEEDS_FIX|FAIL`` vocabulary — are
always engine-rendered and can never be edited away.

⚖ SEPARATION CONTRACT: no ``crew`` import — the role→token map + the completeness-clause shape
are the train's own (in ``runs``); the SU body is read from the docs copy, not any crew module.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Mapping

import train_store
from common import turn_stamp
from common.role_cli import long_text_hint, long_text_note, role_command

from . import runs, settings
from .runs import ROLE_TOKEN

#: The committed SU contract — runtime prompt data, so it lives inside this package.
_SU_TEMPLATE = Path(__file__).resolve().parent / "templates" / "SU_BRIEFING_TEMPLATE.md"
#: A role command written into the SU template as ``<run_dir>/bin/<token>``.
_ROLE_CMD_RE = re.compile(r"<run_dir>/bin/([a-z0-9]+)")
#: Section headers whose FIRST following fenced block we extract (rendered verbatim).
_SU_BODY_HEADER = "The briefing body (§5"
_SU_MECHANICS_HEADER = "Run mechanics (§5.2"
_SU_GATES_HEADER = "Machine-checkable gate list (§5.1"
_SU_ADJUDICATION_HEADER = "Blocker adjudication (T4a"


# ------------------------------------------------------- editable ROLE-INSTRUCTION bodies
# A briefing = [editable ROLE-INSTRUCTION body] + [engine-owned PROTOCOL block]. The bodies
# below are the BUILT-IN defaults (byte-for-byte today's wording); the operator can override
# them via ``train/role_prompts.json`` (Settings § Crew Train — role prompts, or the /train
# panel). Everything else — the Goal, the WHERE block, the ``bin/<role>`` command table, the
# verdict-discipline clause and the turn-protocol footer — stays engine-rendered ALWAYS, so a
# bad edit can make an agent dumber, never make the engine blind.
#: CO's "Your job:" paragraph. ``<cmd>`` expands to the run's ``bin/co`` path at render time.
DEFAULT_CO_BODY = """**Your job:** Write the code in the worktree to meet the goal, and COMMIT it on the branch.
When the auditor or supervisor returns NEEDS_FIX/FAIL, read their verdict (`<cmd> status`) and
fix EXACTLY what they flagged, then hand off again — do not re-litigate the whole task."""

#: AU's "Your job:" paragraph. ``<cmd>`` expands to the run's ``bin/au`` path at render time.
DEFAULT_AU_BODY = """**Your job:** Validate the finished work against the ENTIRE goal. You do NOT edit code —
findings only. RE-RUN the goal's checks in the worktree and judge the EVIDENCE, not the coder's
claims. File ONE verdict per pass."""

#: The SU §5 body's engine-owned tail starts here: the completeness contract + verdict block
#: + machine-parsed token/run-command lines are PROTOCOL, appended verbatim whatever is saved.
_SU_PROTOCOL_TAIL_HEADER = "## Completeness contract"


def _split_su_body(block: str) -> tuple:
    """Split the §5 fenced block into (editable instruction prose, engine-owned protocol tail).

    The tail — from :data:`_SU_PROTOCOL_TAIL_HEADER` to the block's end — carries the
    completeness contract, the verdict block and the machine-parsed ``DECISION:``/run-command
    lines; it is appended verbatim regardless of any saved SU body. A template without the
    header degrades to (whole block, "") so a render never loses text.
    """
    lines = block.splitlines()
    for i, ln in enumerate(lines):
        if ln.startswith(_SU_PROTOCOL_TAIL_HEADER):
            return "\n".join(lines[:i]).rstrip(), "\n".join(lines[i:])
    return block, ""


def _su_template_parts() -> dict:
    """The SU template's pieces: default editable body, git run mechanics, protocol tail, gates,
    adjudication. The body is TOOL-AGNOSTIC (the operator-editable validator job); ``mechanics``
    carries the git checks the ENGINE appends because it created this run's git worktree."""
    md = _SU_TEMPLATE.read_text(encoding="utf-8")
    body, tail = _split_su_body(_extract_fenced_after(md, _SU_BODY_HEADER))
    return {
        "body": body,
        "mechanics": _extract_fenced_after(md, _SU_MECHANICS_HEADER),
        "tail": tail,
        "gates": _extract_fenced_after(md, _SU_GATES_HEADER),
        "adjudication": _extract_fenced_after(md, _SU_ADJUDICATION_HEADER),
    }


def default_role_bodies() -> dict:
    """The BUILT-IN instruction bodies ``{co, au, su}`` (su read fresh from the docs template)."""
    return {"co": DEFAULT_CO_BODY, "au": DEFAULT_AU_BODY, "su": _su_template_parts()["body"]}


def effective_role_bodies() -> dict:
    """The bodies the next render uses: the saved non-blank text, else the built-in default.

    Read fresh every call (``write_briefings()`` runs at departure, so the latest saved text
    rides the next departure automatically). A missing/corrupt store reads as all-defaults.
    """
    defaults = default_role_bodies()
    try:
        saved = train_store.read_role_prompts()
    except Exception:  # noqa: BLE001 — a broken store must never stop a departure
        saved = {}
    out = {}
    for key, default in defaults.items():
        v = saved.get(key)
        out[key] = v if isinstance(v, str) and v.strip() else default
    return out


def _spec_text(card: Mapping) -> str:
    """The card's goal text — its sealed spec, falling back to the title."""
    spec = (card.get("spec") or "").strip()
    return spec if spec else (card.get("title") or card.get("slug") or "the card").strip()


def _where_block(ctx) -> str:
    branch = f"\n  branch   {ctx.branch}" if getattr(ctx, "branch", "") else ""
    return f"  worktree {ctx.workspace}{branch}"


# ---------------------------------------------------------------------- CODER briefing
def _lane_line(ctx) -> str:
    """🛤 The lane line a lane-2/3 briefing carries (lane 1 keeps today's text byte-for-byte):
    which lane this run rides and what its panes are called on the Terminal grid."""
    lane = getattr(ctx, "lane", 1) or 1
    if lane == 1:
        return ""
    return (f"🛤 This run rides LANE {lane} of the Crew Train — its panes are Train {lane} SU · "
            f"Train {lane} CO · Train {lane} AU. Other lanes may run trains beside it; they are "
            f"not yours to touch.\n\n")


def _fmt_seat(entry) -> str:
    """``claude:opus`` — a loadout seat's agent:model for prose (model ``auto`` names the agent
    and says it runs its default model)."""
    entry = entry if isinstance(entry, Mapping) else {}
    agent = str(entry.get("agent") or "?")
    model = str(entry.get("model") or "")
    return f"{agent}:{model}" if model and model != "auto" else f"{agent} (its default model)"


def second_coder(card: Mapping):
    """The card's OPTIONAL second coder (loadout ``CO2``), or ``None`` when it sets none."""
    entry = (card.get("loadout") or {}).get("CO2")
    return entry if isinstance(entry, Mapping) and entry.get("agent") else None


def render_co_briefing(card: Mapping, ctx, role: str = "CO") -> str:
    """The coder's full briefing (adapted from the crew CO shape; CO is NOT a gate).

    ``role`` is the coder SEAT: ``CO`` (today's briefing, byte for byte) or ``CO2``, the second
    coder that takes the run over after a coder switch — same briefing, its own ``bin/coder2``
    and a heading that says which coder it is. The takeover itself (the switch reason and the
    verdict that triggered it) rides CO2's bootstrap (:func:`takeover_note`)."""
    tok = ROLE_TOKEN[role]
    cmd = role_command(ctx.run_dir, tok)
    body = effective_role_bodies()["co"].replace("<cmd>", cmd).strip()
    who = "CODER" if role == "CO" else "CODER 2 — the second coder"
    takeover = "" if role == "CO" else (
        "**You are the SECOND coder.** The auditor (or the operator) switched this run to you "
        "because coder 1 could not finish it. The branch already holds coder 1's work: read "
        f"`{cmd} status`, the log and the branch — keep what works, fix what is broken, finish "
        "what is missing; no redesign. Coder 1's scratch notes, if any, are in "
        f"`{ctx.run_dir}/coder_notes.md` (shared — keep using it). Coder 1 is stopped; every "
        "verdict from now on comes to you.\n\n")
    return f"""# Coding session {ctx.run_id} — you are the {who} ({tok})

{_lane_line(ctx)}{takeover}**Goal (the card's spec):**
{_spec_text(card)}

**Where — do ALL real work here:**
{_where_block(ctx)}

{body}

## How to talk to the run (absolute paths — run from any fresh shell)
    {cmd}
- Announce you joined (do this FIRST, right now):   `{cmd} join`
- See recent log (verdicts routed back to you):     `{cmd} status`
- FINISH YOUR TURN (the ONLY thing that advances the run): `{cmd} done "summary"`
- Log a progress note mid-work (advances NOTHING):   `{cmd} log "what you did"`
- Raise a blocker (STOPS the run — last resort):     `{cmd} blocker "why"`
  Blockers are ADJUDICATED by the supervisor: a frivolous blocker comes back as a ruling you must follow.
- Ask a question:                                    `{cmd} question "what you need"`
- Ask the OPERATOR (only they can decide it — HOLDS the run until they rule):
                                                     `{cmd} question --operator "what they must decide"`

NEVER hand-edit log.md — always go through the command above (it formats the line so the
engine can read it).

## Turn protocol
The engine messages you when it is your turn — after you log, just stop and wait; do NOT loop.
The pipeline is fixed: you code → the auditor audits → (NEEDS_FIX ⇄ you) → the supervisor
verifies. A PASS from the auditor advances to the supervisor; it does NOT end the run.
{long_text_note(cmd)}"""


# -------------------------------------------------------------------- AUDITOR briefing
def _au_completeness_clause() -> str:
    """The gate completeness clause for the AUDITOR — adapted from the crew clause.

    Same discipline the crew enforces (no scoped/partial PASS), but the routing wording matches
    the conveyor: an AU PASS ADVANCES to the supervisor (it is NOT terminal); NEEDS_FIX/FAIL
    routes BACK TO THE CODER.
    """
    return """## Verdict discipline — a PASS advances to the SUPERVISOR (read this)
File EXACTLY ONE machine-readable verdict per turn: `DECISION: PASS | NEEDS_FIX | FAIL`.

- Emit `verdict PASS` **only when the ENTIRE goal above and EVERY one of its acceptance
  criteria are fully met and verified** — the whole job, not just the slice in front of you.
  On PASS the run advances to the SUPERVISOR (the terminal verifier); it does NOT ship yet.
- If ANYTHING remains — a later phase, an unmet acceptance criterion, deferred/partial scope,
  a check you couldn't run — emit `verdict NEEDS_FIX "exactly what still remains"` (or `FAIL`
  if what exists is wrong). NEEDS_FIX/FAIL routes BACK TO THE CODER to continue.
- A scoped PASS ("PASS covers phase 1 only", "looks good so far") is NOT allowed — that wording
  means NEEDS_FIX. When in doubt, NEEDS_FIX, never a premature PASS."""


def _au_switch_clause(card: Mapping, cmd: str) -> str:
    """The auditor's SECOND-CODER paragraph — rendered ONLY when the card's loadout sets a CO2
    (``""`` otherwise, so a run without one has no trace of it)."""
    co2 = second_coder(card)
    if co2 is None:
        return ""
    return f"""## Switching to coder 2 (this run has a second coder: {_fmt_seat(co2)})
If the coder has failed repeatedly on the same problem, or is not making progress, switch to
coder 2 BEFORE filing NEEDS_FIX: `{cmd} switch-coder "<reason>"`, then file your NEEDS_FIX as
usual — that NEEDS_FIX then goes to coder 2 ({_fmt_seat(co2)}), which takes over the branch
and finishes the job; coder 1 is stopped. Once only: a run switches coder at most once (a
second switch is refused). A NEEDS_FIX filed BEFORE the switch still goes to coder 1."""


def render_au_briefing(card: Mapping, ctx) -> str:
    """The auditor's full briefing (adapted from the crew AU shape + gate completeness clause).

    With a second coder on the card (loadout ``CO2``) it also carries the ``switch-coder``
    command and the paragraph saying when to use it; without one, neither appears."""
    tok = ROLE_TOKEN["AU"]
    cmd = role_command(ctx.run_dir, tok)
    body = effective_role_bodies()["au"].replace("<cmd>", cmd).strip()
    switch_line = (f"- Switch the run to coder 2 (BEFORE a NEEDS_FIX — once only): "
                   f"`{cmd} switch-coder \"reason\"`\n" if second_coder(card) else "")
    switch_clause = _au_switch_clause(card, cmd)
    switch_clause = f"\n\n{switch_clause}" if switch_clause else ""
    return f"""# Coding session {ctx.run_id} — you are the AUDITOR ({tok})

{_lane_line(ctx)}**Goal (the card's spec):**
{_spec_text(card)}

**Where:**
{_where_block(ctx)}

{body}

## How to talk to the run (absolute paths — run from any fresh shell)
    {cmd}
- Announce you joined (do this FIRST):               `{cmd} join`
- See recent log:                                    `{cmd} status`
- Log findings:                                      `{cmd} log "what you found"`
- File your verdict (REQUIRED each turn):            `{cmd} verdict PASS|NEEDS_FIX|FAIL "reason"`
- Raise a blocker (STOPS the run — last resort):     `{cmd} blocker "why"`
{switch_line}- Ask the OPERATOR (only they can decide it — HOLDS the run until they rule):
                                                     `{cmd} question --operator "what they must decide"`

NEVER hand-edit log.md — always go through the command above.

{_au_completeness_clause()}{switch_clause}

## Turn protocol
The engine messages you when it is your turn — after you file your verdict, stop and wait;
do NOT loop.
{long_text_note(cmd)}"""


# ----------------------------------------------------------------- SUPERVISOR briefing
def _extract_fenced_after(md: str, header_substr: str) -> str:
    """Return the first fenced (```` ``` ````) code block AFTER the line containing ``header_substr``.

    The SU template keeps its verbatim briefing body and its G1–G9 gate list each inside a
    fenced block under a ``##`` header; we lift the block content unchanged so the SU contract
    the research produced is delivered byte-for-byte (minus the run-context placeholder fills).
    """
    lines = md.splitlines()
    start = next((i for i, ln in enumerate(lines) if header_substr in ln), None)
    if start is None:
        return ""
    j = start + 1
    while j < len(lines) and not lines[j].lstrip().startswith("```"):
        j += 1
    if j >= len(lines):
        return ""
    body = []
    j += 1
    while j < len(lines) and not lines[j].lstrip().startswith("```"):
        body.append(lines[j])
        j += 1
    return "\n".join(body)


def _su_base_ref(ctx) -> str:
    """What SU diffs against (``git diff <base>...HEAD``): the run's base ref, else the branch."""
    base = (getattr(ctx, "base", "") or "").strip()
    if base:
        return base
    branch = (getattr(ctx, "branch", "") or "").strip()
    return branch or "HEAD"


def landing_branch(repo_root: str) -> str:
    """The branch a PASS lands on: the branch the card's repo has CHECKED OUT (runs are cut
    from its HEAD, ``workspace.prepare(base_ref="HEAD")``, and the SU merges in that checkout).

    Was a literal ``master`` in the action lines and ``main`` in the summary line (2026-10-06:
    the Example_bot repo has no ``master`` and its checkout sat on an operator branch). A
    detached HEAD falls back to the repo's default branch; no repo root keeps ``master``.
    """
    if not repo_root:
        return "master"
    import subprocess
    try:
        r = subprocess.run(["git", "-C", str(repo_root), "symbolic-ref", "--short", "-q", "HEAD"],
                           capture_output=True, text=True, timeout=10, encoding="utf-8")
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    from .branch_janitor import default_branch
    return default_branch(str(repo_root))


def render_su_briefing(card: Mapping, ctx, *, merge_enabled: bool, push_enabled: bool = False) -> str:
    """The supervisor's full briefing — VERBATIM SU_BRIEFING_TEMPLATE.md body + G1–G9.

    Fills only the run-context placeholders (``<base>`` → the run's base ref, ``<run_dir>`` →
    the run dir). The editable body is TOOL-AGNOSTIC (the validator job); the engine appends
    the git RUN MECHANICS (it created this run's git worktree, so it knows git applies), then
    the LANDING block — ONLY the live arm, generated from the Landing settings, so the
    briefing never carries instructions for a landing mode that is switched off. ``push_enabled``
    is meaningless (and ignored in the wording) when ``merge_enabled`` is False.
    """
    parts = _su_template_parts()
    body = effective_role_bodies()["su"]
    gates = parts["gates"]
    adjudication = parts["adjudication"]
    base = _su_base_ref(ctx)
    # The template's commands (`<run_dir>/bin/supervisor …`) name the OS's role command first
    # (role_command: the identity on Linux/macOS, `bin\\supervisor.cmd` on Windows).
    fill = lambda s: _ROLE_CMD_RE.sub(lambda m: role_command(ctx.run_dir, m.group(1)),
                                      s).replace("<base>", base).replace("<run_dir>", str(ctx.run_dir))
    banner = (
        f"# Coding session {ctx.run_id} — you are the SUPERVISOR ({ROLE_TOKEN['SU']}), "
        f"the terminal verifier + integrator.\n"
        f"# Run context: base={base} · run_dir={ctx.run_dir} · worktree={ctx.workspace}\n"
        f"# TIMING: do NOT file your final verdict until the engine PROMPTS your turn — a\n"
        f"# verdict filed before the auditor's PASS predates its trigger, CANNOT count, and\n"
        f"# you will be asked to redo it. (Adjudicating a BLOCKER when prompted is separate.)\n"
        f"# The card's goal (verify the WHOLE of it):\n#   {_spec_text(card)}\n"
    )
    lane_line = _lane_line(ctx)
    if lane_line:
        banner = f"{banner}# {lane_line.strip()}\n"
    # editable body → git run mechanics (engine-owned) → LANDING (live arm only) → the
    # ALWAYS-appended protocol tail (completeness contract, verdict block, machine-parsed
    # token/run-command lines) — whatever the operator saved, the engine parts ride along so
    # a bad edit can never blind the verdict parsing or strip the landing instructions.
    rendered_body = fill(body).strip()
    mechanics = parts["mechanics"]
    if mechanics:
        rendered_body = f"{rendered_body}\n\n{fill(mechanics).strip()}"
    # The RESTART GUARD is for a card whose repo IS the observatory's (its landing restarts the
    # process every lane's engine lives in). Any other repo's SU never touches the observatory
    # (2026-10-02: a worm-game SU queued an observatory restart from the generic guard text).
    # An unknown repo keeps the guard — the old wording, and bin/supervisor still checks.
    repo_root = str(getattr(ctx, "repo_root", "") or "")
    from . import landing as _landing
    obs_repo = (not repo_root) or _landing.is_observatory_repo(repo_root)
    rendered_body = (f"{rendered_body}\n\n"
                     f"{landing_block(merge_enabled, push_enabled, run_dir=str(ctx.run_dir), restarts_observatory=obs_repo, branch=landing_branch(repo_root))}")
    tail = parts["tail"]
    if tail:
        rendered_body = f"{rendered_body}\n\n{fill(tail).strip()}"
    return (f"{banner}\n{rendered_body}\n\n"
            f"## Machine-checkable gate list (G1–G9)\n{fill(gates).strip()}\n\n"
            f"## Blocker adjudication (the overrule lever)\n{fill(adjudication).strip()}\n"
            f"{long_text_note(role_command(ctx.run_dir, ROLE_TOKEN['SU']))}")


def landing_block(merge_enabled: bool, push_enabled: bool, *, run_dir: str = "<run_dir>",
                  restarts_observatory: bool = True, branch: str = "master") -> str:
    """The SU's LANDING instructions — ONLY the live arm, from the operator's Landing settings.

    Landing is stated ONCE, engine-generated: the editable body never mentions merge/push (a
    box edit can't contradict the Settings toggles), and a switched-off arm's instructions are
    simply absent. The header reuses :func:`settings.merge_summary_line` (substring-stable
    ``merge toggle = …`` wording callers/tests key on).

    Two steps here exist for the DEPARTURE GATE (:mod:`conveyor_engine.landing`), and they are
    appended to EVERY arm because both are about the rails, not about git:

    * the RESTART GUARD — ``bin/supervisor landing-check`` before any deploy-restart. The
      conveyor engine of every lane lives INSIDE the observatory process, so restarting it while
      another run is departing/running kills THAT run's engine. On HOLD the SU QUEUES the restart
      (``bin/supervisor queue-restart``) instead of skipping it, and the engine performs it once
      no lane is departing or running (:mod:`conveyor_engine.restart_queue`, R1). ONLY for a
      card whose repo IS the observatory's (``restarts_observatory``); every other card's SU is
      told instead never to restart the observatory, and ``queue-restart`` refuses it.
    * RELEASE THE RAILS — ``bin/supervisor landed`` as the LAST step. The gate holds the next
      train until this run's landing is done, so signing off is what lets the next card depart
      after an ACTUAL landing (~2-3 min) instead of the PANE AUTOCLOSE ceiling (default 15 min,
      the fallback for a landing that never signs off). It also releases this run's panes to the
      autoclose sweep.
    """
    su_cmd = role_command(run_dir, ROLE_TOKEN["SU"])
    head = (f"## LANDING (this run — generated from the operator's Landing settings)\n"
            f"# {settings.merge_summary_line(merge_enabled, push_enabled, branch)}")
    if not merge_enabled:
        arm = (
            "- Ship BRANCH-READY: do NOT merge or push; leave the human a paste-ready landing\n"
            "  summary (`merge_hash` stays empty). Live state: READ-ONLY probe only — nothing\n"
            "  was published, so nothing is deployed yet."
        )
    elif not push_enabled:
        arm = (
            f"- After ALL your checks are green: `git merge --no-ff` the run branch into {branch}\n"
            "  LOCALLY; do NOT push — the human publishes. Put the merge hash ON THE DECISION\n"
            "  LINE: `DECISION: PASS — merged <hash> — <one line>`. If the merge conflicts:\n"
            "  `git merge --abort`, verdict NEEDS_FIX with the conflict — NEVER force anything.\n"
            "  Live state: READ-ONLY probe only (nothing was pushed). Your PASS is IRREVERSIBLE."
        )
    else:
        guard = (
            f"- RESTART GUARD — run `{su_cmd} landing-check` BEFORE the\n"
            "  deploy-restart. The conveyor engine of EVERY lane runs INSIDE the observatory you\n"
            "  are about to restart: if it prints HOLD (a run on another lane is departing/\n"
            "  running), DO NOT restart — QUEUE it: `" + su_cmd + " queue-restart`.\n"
            "  The engine performs the restart by itself the moment no lane is departing or\n"
            "  running, and logs it in this run's log; say so loudly in your log/verdict. Only\n"
            "  SAFE means restart now.\n"
        ) if restarts_observatory else (
            "- THE OBSERVATORY IS NOT YOURS TO RESTART — this card's repo is not the observatory's,\n"
            "  and the Crew Train (every lane's engine) runs inside the observatory. Never restart\n"
            "  it, never run `landing-check` / `queue-restart` (queue-restart refuses this run).\n"
        )
        arm = (
            f"- After ALL your checks are green: `git merge --no-ff` the run branch into {branch}\n"
            f"  AND `git push origin {branch}`. If the push fails (conflict/protection): `git merge\n"
            "  --abort` (or, if already merged, keep the local merge and do NOT push), verdict\n"
            "  NEEDS_FIX — NEVER force-push. Your PASS is IRREVERSIBLE.\n"
            "- FILE YOUR PASS BEFORE ANY RESTART — put the pushed hash ON THE DECISION LINE:\n"
            "  `DECISION: PASS — pushed <hash> — <one line>`. Filing the verdict is what SHIPS\n"
            "  the run, and the conveyor engine that records it runs INSIDE the observatory. If\n"
            "  you restart obs before your PASS is recorded, the engine dies mid-ship — the run\n"
            "  ORPHANS and the ship is LOST (this is exactly how run 2026-07-23_0001 was lost).\n"
            "  File the PASS, confirm the run reads shipped, and ONLY THEN restart.\n"
            + guard +
            "- ONLY THEN DEPLOY-VERIFY: restart the ONE canonical live service (the project's\n"
            "  restart path) and smoke-probe the live endpoint — a fix that needs a restart is\n"
            "  NOT done until restarted + probed. Your ship is already durable, so a restart now\n"
            "  loses nothing."
        )
    rails = (
        f"- RELEASE THE RAILS (LAST step, every run): once your landing checklist is complete —\n"
        f"  merge/push done, deploy-verified if this arm asked for it — run\n"
        f"  `{su_cmd} landed`. The next queued card is HELD on the rails while\n"
        f"  this run is landing (a train must never depart into a landing, or your deploy-restart\n"
        f"  kills its engine). Signing off tells the engine there is nothing left to protect, so\n"
        f"  this run's panes — yours included — CLOSE on the next sweep instead of at the PANE\n"
        f"  AUTOCLOSE ceiling, and the next train departs as soon as they are closed. Never sign\n"
        f"  off before the checklist is done: it is what ends this run's panes."
    )
    return f"{head}\n{arm}\n{rails}"


# --------------------------------------------------------------- short typed one-liners
def bootstrap_pointer(role_code: str, ctx) -> str:
    """The SHORT single-line brief typed into the pane when its role is spawned.

    Kicks the all-aboard handshake: the agent joins, then reads its full briefing file. Mirrors
    ``crew.roles.bootstrap_pointer`` (AI form). Under LAZY SPAWN a role's pane is born exactly
    when its turn is due, so the bootstrap CARRIES the first turn — the loop sends no separate
    first turn prompt (which used to land mid-work once the agent started from the briefing;
    the 120s delivery re-nudge stays armed as the safety net for a stalled fresh agent)."""
    tok = ROLE_TOKEN[role_code]
    finish = ("file your verdict" if role_code in ("AU", "SU") else "log your result")
    cmd = role_command(ctx.run_dir, tok)
    return (
        f"You have joined coding session {ctx.run_id} as the {tok}. FIRST run "
        f"`{cmd} join` in your shell, then read "
        f"{ctx.run_dir}/briefing_{tok}.md and follow it. Work only in {ctx.workspace}. "
        f"This wake IS your turn — begin now and {finish} via `{cmd}` "
        f"when done; no separate first turn prompt is coming."
    )


def adjudication_prompt(ctx, blocker_text: str) -> str:
    """The SHORT single-line SU adjudication prompt (T4a): the blocker + exactly three commands.

    Typed into the SU pane when any role files a real ``BLOCKER:``. The blocker text is
    whitespace-flattened (log entries are one line already; be robust) so the prompt stays a
    single line an Ink/React TUI won't swallow. One line per outcome: REAL = the run cannot
    succeed · OVERRULED = the blocker is false, continue · HOLD = it is real, but an operator
    ruling can clear it (the run waits for the operator instead of ending)."""
    cmd = role_command(ctx.run_dir, ROLE_TOKEN["SU"])
    bl = " ".join((blocker_text or "").split())
    return (
        f"ADJUDICATE a blocker on coding session {ctx.run_id} — you are the judge; the run is ⛔ "
        f"until you rule. The blocker: {bl} · Reply with EXACTLY ONE command (nothing else "
        f"parses): `{cmd} blocker-real \"<why>\"` if the run cannot succeed — it truly needs "
        f"human privilege or a decision outside the card's spec that no ruling will give (the "
        f"run ENDS blocked), OR `{cmd} blocker-overruled \"<ruling>\"` if the blocker is false — "
        f"the card's spec already answers it (the run RESUMES from the coder, who gets your "
        f"ruling verbatim), OR `{cmd} blocker-hold [--to CO|SU] \"<what the operator must "
        f"decide>\"` if it is real but an OPERATOR RULING can clear it (the run WAITS for the "
        f"operator, panes alive; the ruling goes verbatim to the coder, or to you with --to SU). "
        f"Silence or anything else ends the run blocked.{long_text_hint()}"
    )


def takeover_note(reason: str, verdict: str, ctx) -> str:
    """What the SECOND coder's bootstrap carries on top of its briefing pointer: it takes over
    from coder 1, why, and the verdict that triggered it — VERBATIM. Coder 1's conversation is
    NOT passed on; the log, the branch and the shared ``coder_notes.md`` are the hand-over."""
    cmd = role_command(ctx.run_dir, ROLE_TOKEN["CO2"])
    v = " ".join((verdict or "").split()) or "(none recorded — read the log)"
    r = " ".join((reason or "").split()) or "(no reason given)"
    return (f"You take over from coder 1, which could not finish. Why the run switched: {r} · "
            f"The verdict that triggered it, verbatim: {v} · Read `{cmd} status`, the log and the "
            f"branch: keep what works, fix what is broken, finish what is missing; no redesign.")


def turn_body(role_code: str, ctx) -> str:
    """The turn message's own wording AFTER the suite's stamp (no note) — what the engine types
    for a plain turn, and what :func:`common.turn_stamp.recognise` checks a box against when the
    engine's memory of what it typed is gone."""
    cmd = role_command(ctx.run_dir, ROLE_TOKEN[role_code])
    return (f"Run `{cmd} status` to see new log entries, do your part in {ctx.workspace}, then "
            f"log your result with `{cmd}`.")


def turn_prompt(role_code: str, ctx, note: str = "") -> str:
    """The SHORT single-line prompt the engine types each turn (after the first). It starts with
    the suite's TURN STAMP (``Your turn on coding session <run id> (<role>).`` —
    :mod:`common.turn_stamp`); the wording after it is the train's own."""
    extra = f" {note}" if note else ""
    return turn_stamp.stamped("train", ctx.run_id, ROLE_TOKEN[role_code],
                              turn_body(role_code, ctx) + extra)


def ruling_prompt(role_code: str, ctx, note: str) -> str:
    """An OPERATOR RULING sent to a role ON ITS OWN, stamped like a turn (card send-gate-finish-
    the-train-s-own-send, audit rework #9): the role already has its turn message — the train's
    own Enter put it in while the ruling was being filed — so the turn's wording is NOT repeated;
    the role follows the ruling and logs its result."""
    cmd = role_command(ctx.run_dir, ROLE_TOKEN[role_code])
    return turn_stamp.stamped("train", ctx.run_id, ROLE_TOKEN[role_code],
                              f"{note} Then log your result with `{cmd}`.")


# ------------------------------------------------------------------ file materialization
def render_for(role_code: str, card: Mapping, ctx, *, merge_enabled: bool = False,
                push_enabled: bool = False) -> str:
    """The full briefing markdown for one role (dispatch by role code)."""
    if role_code == "CO":
        return render_co_briefing(card, ctx)
    if role_code == "CO2":
        return render_co_briefing(card, ctx, role="CO2")
    if role_code == "AU":
        return render_au_briefing(card, ctx)
    if role_code == "SU":
        return render_su_briefing(card, ctx, merge_enabled=merge_enabled, push_enabled=push_enabled)
    raise ValueError(f"unknown role code: {role_code!r}")


def write_briefings(card: Mapping, ctx, *, merge_enabled: bool = False,
                     push_enabled: bool = False) -> dict:
    """Write all three ``briefing_<token>.md`` files into the run dir; return ``{role: Path}``.

    A card with a second coder (loadout ``CO2``) also gets ``briefing_coder2.md`` — the file
    CO2's lazy-spawn bootstrap points at if the run ever switches coder."""
    run_d = runs.run_dir(ctx.run_id)
    run_d.mkdir(parents=True, exist_ok=True)
    out: dict = {}
    for role_code in ("SU", "CO", "AU", *(("CO2",) if second_coder(card) else ())):
        tok = ROLE_TOKEN[role_code]
        p = run_d / f"briefing_{tok}.md"
        p.write_text(render_for(role_code, card, ctx, merge_enabled=merge_enabled,
                                 push_enabled=push_enabled),
                     encoding="utf-8")
        out[role_code] = p
    return out


def briefing_pointer_fn(ctx):
    """A ``briefing_for(role, card, run)`` callable for :func:`conveyor_engine.panes.depart_panes`.

    ``depart_panes`` passes ROLE KEYS (SU/CO/AU) and calls this to get the text SENT to the
    pane; we return the short bootstrap pointer (the full briefing already sits in the run dir).
    """
    return lambda role, _card, _run: bootstrap_pointer(role, ctx)
