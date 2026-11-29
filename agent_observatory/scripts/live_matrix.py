#!/usr/bin/env python3
"""live_matrix.py — drive the WHOLE eight-CLI live matrix automatically, through V2 only.

WHY THIS EXISTS. Acceptance item 8 ("live-validate all eight CLIs at production geometry") has
been the card's last mile for four runs, and every attempt at it so far has been a human opening
panels and reading them. That does not scale to 8 CLIs x 7 scenarios x 7 surfaces, it is not
re-runnable, and a result nobody can reproduce is not evidence. This is the driver, so the
matrix is a command.

WHAT IT MEASURES, per CLI, on a FRESH THROWAWAY PANE at production geometry (122x43):

  identity        the resolved binary, its --version, the spawn argv, the real cols/rows
  sendbox         one ordinary turn through POST /api/pane/{addr}/send
  repeat          the SAME text twice through the direct terminal — must stay TWO turns with
                  TWO input_seqs (invariant 2: text equality is not turn identity)
  multiline       a bracketed paste — ONE turn with the newline intact (invariant 4)
  MODIFIED ENTER  line one + Alt/Meta-Enter (ESC CR) + line two + plain Enter, compared against
                  GET /sessions/{sid}/input_log field by field. NONE of the eight has ever been
                  measured; until one is, the contract's table describes the LEDGER, not the CLIs.
  resweep         read the durable chat twice with no input between — zero new durable bytes
  parity          ptyd input_log vs chat Markdown vs the history API vs consumer_state

THE MODIFIED-ENTER VERDICT IS DECIDED FROM WHAT THE CLI DID NEXT — never from how much the screen
changed. Two methods have already been reverted here and both are worth naming, because both read
plausible:

  byte growth      "its output grew by more than a composer redraw" measured the PREVIOUS step's
                   reply still arriving and called hermes a submitter. That is screen appearance,
                   which the card forbids for this decision.
  whole-screen     "line one is no longer anywhere on screen" is FALSE IN BOTH WORLDS: after a
  composer test    real submit the composer is empty but the prompt persists as the echoed
                   transcript, so the test could never return SUBMITS at all.

What is measured now: the pane is brought to REST first (``wait_idle``), then line one — which
asks for a token back, so "did it act" has a content answer — is typed, then ESC CR alone, with
line two NEVER typed. The verdict comes from ``responded`` (the token appears more often than the
echo alone put there) cross-checked against ``composer_cleared`` scoped to the COMPOSER REGION
rather than the whole screen. Every CLI's instrument proves itself first: the same probe is run
with a plain CR, a keypress all eight unambiguously submit on, and a CLI whose positive control
does not read SUBMIT has its ESC CR row reported as UNDETERMINED — an instrument that cannot see
a known submit cannot be trusted to report its absence. Where signals disagree, or the pane never
went quiet, the verdict is UNDETERMINED and says so: an unmeasured CLI recorded as "newline"
would be exactly the false evidence the card's per-CLI exception rule forbids.

THE SEND BOX CANNOT PRODUCE A MODIFIED ENTER — `_ALLOWED_KEYS` in actions.py has no such key —
so its modified-Enter cell is N/A, never "passed".

SAFETY. V2 only (:8131/:8132, refused otherwise). One pane per CLI, spawned by this script and
closed by it, in the run's assigned worktree. ptyd is never restarted. No pane this script did
not create is touched. The only file this driver deletes is the journey's own untracked
``snake_zq.py`` in that worktree, and only when git confirms it is untracked.

THE SPAWN IS THE PRODUCTION AUTONOMOUS CREW PATH — OPERATOR CORRECTION 2026-08-11. V2 hosted
crews run like V1: direct PTY terminal processes in the ASSIGNED WORKTREE, normal HOME and
credentials, access to all task-authorized locations. The confinement lane (bubblewrap,
disposable HOME, credential plumbing, and its Secret Service bridge) is discarded and deleted
from the tree.

Which seam, precisely, because the first correction landed on the wrong one: this driver spawns
through ``observatory.actions.spawn_crew_agent`` with the run's own train worktree as ``cwd``.
That is what an autonomous crew role runs (``crew/service.py::_spawn_role``) — the
``config.CREW_RUNTIMES`` argv with each CLI's own auto-accept flag, and the
``config.CREW_RUNTIME_POLICY`` sandbox decision, which is ``False`` for all eight hosted
runtimes. ``spawn_agent_pane`` is the OTHER path: the UI's "+" button, ``config.AGENT_ARGV``,
interactive and still permission-prompting — actions.py documents the two as distinct, and a
matrix driven through the interactive one is not evidence about the crews.

    python3 scripts/live_matrix.py                     # all eight
    python3 scripts/live_matrix.py --cli kimi --cli claude
    python3 scripts/live_matrix.py --out /tmp/matrix   # JSON + the divergence report
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

_PKG_DIR = Path(__file__).resolve().parent.parent
if str(_PKG_DIR) not in sys.path:
    sys.path.insert(0, str(_PKG_DIR))

from chat_history import journey  # noqa: E402
from observatory.actions import spawn_crew_agent  # noqa: E402
from observatory import config  # noqa: E402

OBS = f"http://{config.HOST}:{config.PORT}"
PTYD = config.PTYD_BASE

#: The eight the card requires. wavefront is the OPTIONAL ninth and is deliberately absent: it
#: is a different spawn path (spawn_wavefront_pane -> llama-server) and is reported separately.
REQUIRED_CLIS = ("claude", "codex", "opencode", "qwen", "antigravity", "hermes", "grok", "kimi")

#: Boot seconds per CLI, then per-step settle. Generous on purpose: a CLI still painting its
#: banner swallows the first Enter, and that failure looks exactly like a recorder defect.
BOOT_S = {"opencode": 22, "antigravity": 22, "kimi": 18, "qwen": 18}
DEFAULT_BOOT_S = 16
SETTLE_S = 9
#: The journey's steps ask the CLI to DO something (write a file, tell a story), so they need a
#: real working window rather than a settle. Idleness ends them early; this is the ceiling.
JOURNEY_SETTLE_S = 150
#: per-CLI override. grok completed 2 of 4 journey steps TWICE at the default 150 s, and the
#: 300 s window is what REFUTED the budget hypothesis (run 2026-08-04_0001, 2026-08-09): the
#: story step idles in 18.6 s, and code_create never idles at all — grok's tool-row ticker
#: repaints every second with the work long done (see wait_idle's docstring). The wider window
#: stays as the stronger evidence and as headroom for the instrument fix that is actually
#: needed; its deadline grows below to hold four steps at the new budget.
JOURNEY_SETTLE_S_BY_CLI = {"grok": 300}

#: WALL-CLOCK CEILING PER CLI. A matrix that stalls on one CLI is a matrix nobody finishes:
#: measured live on 2026-08-04, codex sat for 15+ minutes with 6 853 bytes of ring — its TUI had
#: not reached a state that accepts input — while claude and kimi each completed in ~85 s. A
#: stall must become a BLOCKED ROW WITH EVIDENCE, which is what the card asks for, not a hang.
#:
#: RAISED FROM 240 when stage 4 gained its per-CLI POSITIVE CONTROL. The control is the same
#: probe run again with a plain CR, so it costs a second full idle→type→idle→keypress→idle cycle:
#: stage 4 roughly doubles in wall time. codex already consumed the whole 240 s ceiling on the old
#: single-probe shape, so leaving the ceiling where it was would have converted healthy rows into
#: BLOCKED and made the control look like a regression in CLIs it was only slowing down.
CLI_DEADLINE_S = 420
#: The journey's ceiling: four working steps (a ~300-word story and three file operations, each
#: allowed JOURNEY_SETTLE_S) plus an observatory restart, on top of the smoke stages.
JOURNEY_DEADLINE_S = 1200
#: four grok steps at its 300 s budget already exhaust the shared ceiling before the reseed.
JOURNEY_DEADLINE_S_BY_CLI = {"grok": 2400}

ESC_CR = "\x1b\r"          # Alt/Meta-Enter as our vendored xterm.js encodes it


def _call(url: str, body=None, method: str | None = None, timeout: float = 30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method or ("POST" if data is not None else "GET"),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode() or "{}")


def _guard_v2() -> None:
    """Refuse to drive V1. Same rule as the test tree's resolver, for the same reason."""
    # Loaded by file path, not by adding the repo root to sys.path: the repo root carries its
    # own `tests`, `scripts` and `static` directories which would shadow this package's.
    import importlib.util  # noqa: PLC0415

    spec = importlib.util.spec_from_file_location(
        "_suite_ports_for_matrix", _PKG_DIR.parent / "suite_control" / "ports.py")
    ports = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ports)
    assert_no_v1_ports = ports.assert_no_v1_ports
    assert_no_v1_ports([("observatory", OBS, "observatory.config"),
                        ("ptyd", PTYD, "observatory.config")])


def _type(sid: str, text: str) -> None:
    """A human keystroke burst at the DIRECT TERMINAL door."""
    _call(f"{PTYD}/sessions/{sid}/input", {"data": text, "source": "direct_terminal"})


def _snapshot(sid: str) -> str:
    return _call(f"{PTYD}/sessions/{sid}/snapshot?encoding=utf8&render=screen").get("bytes", "")


def _input_log(sid: str, after: int = 0) -> dict:
    return _call(f"{PTYD}/sessions/{sid}/input_log?after={after}")


#: grok's ACTIVITY ROW, and the reason its 8a row read 1 of 4 for the whole run. While a tool call
#: is open grok paints a per-second elapsed ticker — measured in the committed corpus:
#:
#:     ⠹ Thinking… 0.2s                                             4.1s ⇣14.7k [stop]
#:     ⠹ Thinking… 2.3s                                             6.3s ⇣14.7k [stop]
#:
#: so a byte-identical test can NEVER be satisfied while the row is live. Measured over the 40
#: committed grok frames: ZERO of 39 consecutive pairs are byte-identical, which is not a slow CLI
#: and not a small budget — it is a quiet test that cannot pass. Raising the budget, which this
#: card carried as the fix for several passes, could never have worked.
#:
#: THE PRECEDENT IS IN THE TREE: `runtime/loops.py:_capture_signature` masks hermes' ticking footer
#: for its watcher signature and parses the FULL capture when the sweep runs. Same shape here, and
#: masking is SIGNATURE-ONLY for the same reason — every measurement still reads the whole screen.
#:
#: THE MASK IS THE ELAPSED TOKEN, NOT THE GLYPH, and that distinction is measured rather than
#: stylistic: grok draws its BOOT BANNER in braille, so a spinner-glyph mask eats the logo — 7 of
#: the 32 rows a glyph-only rule drops are banner art. Requiring a seconds token AND (a spinner or
#: the `[stop]` affordance) drops 28 rows, all of them status, and ZERO banner rows, while
#: equating exactly the same pairs.
_TICKER_SPINNERS = "⠹⠸⠼⠴⠦⠧⠇⠏⠋⠙⣾⣽⣻⢿⡿⣟⣯⣷"
_TICKER_ELAPSED = re.compile(r"\d+(?:\.\d+)?s\b")


def _is_ticking_row(line: str) -> bool:
    """A row whose only job is to say an operation is still running."""
    if not _TICKER_ELAPSED.search(line):
        return False
    return "[stop]" in line or any(ch in line for ch in _TICKER_SPINNERS)


def quiet_signature(kind: str, screen: str) -> str:
    """What `wait_idle` compares. Verbatim for every kind but grok — no other CLI changes.

    Returning the screen itself rather than a hash keeps a failure readable: a caller printing the
    signature sees the pane, not a digest.
    """
    if (kind or "").lower() != "grok":
        return screen
    return "\n".join(l for l in screen.splitlines() if not _is_ticking_row(l))


def wait_idle(sid: str, *, stable_reads: int = 3, poll_s: float = 1.5,
              timeout_s: float = 90, kind: str = "", margin_polls: int = 0) -> dict:
    """Block until the pane is QUIET: the rendered screen byte-identical across N reads.

    Built once and used twice, because two different measurements were wrong without it:

    * the Modified Enter probe called a CLI a SUBMITTER because the screen grew — while the
      growth was the PREVIOUS step's reply still arriving, and hermes paints a ticking status
      bar that moves the byte count on its own;
    * the unchanged-re-sweep check read the durable chat twice while the pane was still
      streaming, so its False meant "the transcript changed", not "an unchanged sweep appended".

    Screen stability rather than `last_activity` alone: a CLI that is thinking bumps activity
    without painting, and one that paints a spinner bumps neither usefully. Returns what it
    observed so a caller can record WHY it proceeded.

    QUIET IS NOT READY, and antigravity's 8a row is the demonstration. Measured live 2026-08-09
    through V2 ptyd, `agy --dangerously-skip-permissions`, four steps per run, every screen kept.

    AND THE INVERSE LIMIT IS GROK'S, measured the same day (run 2026-08-04_0001, artifacts in
    /tmp/journey_8a_grok_300): a pane that NEVER goes byte-identical cannot be stepped either.
    grok paints a per-second elapsed-time ticker on an open tool row —

        ◆ Run Write `/tmp/…/snake_zq.py` 7.8s          10s ⇣13.2k [stop]
        ◆ Run Write `/tmp/…/snake_zq.py` 13s           15s ⇣13.2k [stop]

    — so this function's identical-across-N-reads test never holds while a tool row is open, and
    the row stays open for minutes AFTER the work is done (the file's marker was on screen within
    ~10 s; the row ticked past 42 s in the probe and the full 300 s step window in the journey).
    That refutes the card's "grok needs a step budget above 150 s" hypothesis by measurement: the
    story step — no tool row — idles in 18.6 s. The 8a grok leg therefore needs a ticker-tolerant
    quiet test (hermes' footer clock is the in-tree precedent for a persistent animation), which
    is an instrument change with its own control requirements, not a budget change.

    UNSANDBOXED, in a plain fresh cwd, the pane settles in 12 s onto a MODAL —

        Do you trust the contents of this project?
        > Yes, I trust this folder / No, exit        (↑/↓ Navigate · enter Confirm)

    — which is perfectly stable, so this function reports idle. The step types its prompt and THE
    SCREEN DOES NOT CHANGE (measured), because a dialog takes no text; the Enter that follows
    answers THE DIALOG and the prompt is gone. That is a real defect and it costs step ONE.

    IT COSTS ONLY STEP ONE, AND AN EARLIER VERSION OF THIS NOTE SAID OTHERWISE. It claimed "every
    step after it repeats the shape", which is refuted by the run that produced it: steps 2, 3 and
    4 face the real input line, their text ECHOES, Enter submits, and the marker comes back in a
    reply. The claim was also self-contradictory — typed text echoes at an input line, so "an
    unchanged screen" could never have described steps 2-4. Retracted here rather than quietly
    dropped, because attributing later steps to step one's cause is the same merge this row already
    made once when antigravity and kimi were filed as one symptom.

    HISTORICAL, FROM THE CONFINEMENT ERA (the lane was discarded by operator correction
    2026-08-11 and the journey now spawns DIRECT, like V1). Back then the journey did not run
    unsandboxed, which is why the modal was not the row's cause: the era's spawn wrapped every
    argv in a bubblewrap with HOME redirected at the workspace, and run that way antigravity
    never reached a trust dialog at all:

        Welcome to the Antigravity CLI. You are currently not signed in.
        Select login method:  > 1. Google OAuth   2. Use a Google Cloud project

    Every step then typed into a LOGIN flow: step 2's text landed in "paste the authorization code
    below", and step 3 read
        Got an error: token exchange failed: oauth2: "invalid_grant" "Malformed auth code."
    That is the 12-screen OAuth flow the pass-157 census recorded and could not explain, and it
    accounts for the whole row rather than one step of it. Under the direct spawn the pane sees
    the operator's real HOME and this flow does not appear; the cause chain below is the one
    that era measured, kept because the modal half above it is spawn-independent.

    WHAT THE CAUSE WAS NOT, each eliminated by a controlled run rather than by argument: not the
    binary (`agy -p` answers), not the flag (`--dangerously-skip-permissions -p` also answers),
    not the keyring or session bus (unsetting DBUS_SESSION_BUS_ADDRESS, GNOME_KEYRING_CONTROL,
    SSH_AUTH_SOCK and XAUTHORITY leaves it working). It was the HOME REDIRECT: the CLI's own
    state lives under `~/.gemini`, and a workspace HOME did not have it. (The era's later fixes
    — seeding the state, then bridging the keyring — made the row pass; the operator then
    discarded the whole lane in favour of running like V1, which needs none of them.)

    kimi's silence in the same row is a DIFFERENT cause and is closed: `kimi -p` returns
    `auth.login_required: OAuth provider "managed:kimi-code" requires login`. An operator action.

    FOR THIS FUNCTION SPECIFICALLY: a readiness gate has to decide from CONTENT that the pane is
    at an INPUT LINE — not merely that it stopped moving. That closes the modal case and would
    have made the login screen a loud failure instead of an idle floor, which is the
    collector's own recorded lesson one level up: returning True for "we sent Enter" rather than
    "the dialog is gone".
    """
    deadline = time.monotonic() + timeout_s
    seen, stable = None, 0
    polls = 0
    # A TIMEOUT AFTER A MASK LOOKS EXACTLY LIKE THE TIMEOUT BEFORE IT, and that is the risk this
    # records. grok's corpus margin is ZERO — under the mask the longest run of identical
    # signatures reaches exactly the `stable_reads` threshold and no further — so a live cadence
    # settling slightly less than the corpus times out with the cause ALREADY FIXED. Without these
    # two numbers the row reads as the old failure and the next reader re-opens a closed defect.
    #   best_run  how close it came. 0 means never repeated once; threshold-1 means it almost held.
    #   masked    rows the per-kind mask actually removed. 0 means the mask did NOTHING here, so
    #             whatever kept this pane moving was not the ticker.
    best_run, masked = 0, 0
    while time.monotonic() < deadline:
        raw = _snapshot(sid)
        shot = quiet_signature(kind, raw)
        # COUNT THE PREDICATE, not a line-count delta. The delta over-reports by one whenever the
        # LAST row is masked after an empty row: filtering it leaves a trailing empty element, so
        # `"\n".join(...)` ends with a newline and `.splitlines()` drops that final element — the
        # delta then counts the filtered row PLUS a phantom. Measured on the committed corpus:
        # frames 36 and 37, both ending `⠸ …s` after a blank line, gave 2 where the predicate
        # gives 1, which is the whole 28-vs-30 gap two roles recorded and neither could place.
        # This field's only job is to say whether the mask fired and by how much; a diagnostic
        # whose number is not the number it names is worse than no number.
        masked += sum(1 for line in raw.splitlines() if _is_ticking_row(line))
        polls += 1
        if shot == seen:
            stable += 1
            best_run = max(best_run, stable)
            if stable >= stable_reads - 1:
                out = {"idle": True, "polls": polls, "waited_s": round(
                    timeout_s - (deadline - time.monotonic()), 1)}
                # THE MARGIN, RECORDED RATHER THAN IMPLIED. The card's grok risk is a mask that
                # clears stable_reads with ZERO slack: the corpus reached exactly the threshold
                # and no further, and this function RETURNS at the threshold, so the artefact
                # could never say how much room was left. With margin_polls > 0 the caller buys
                # up to K extra reads AFTER the threshold holds; the identical run is then
                # followed as far as it goes (capped), and `margin_observed` is how far past the
                # threshold it extended — 0 means zero slack, the corpus's exact failure mode.
                if margin_polls > 0:
                    extra = 0
                    while extra < margin_polls and time.monotonic() < deadline:
                        time.sleep(poll_s)
                        nxt = quiet_signature(kind, _snapshot(sid))
                        polls += 1
                        if nxt != shot:
                            out["margin_broken_by"] = "screen changed"
                            break
                        extra += 1
                        stable += 1
                    out["margin_observed"] = stable - (stable_reads - 1)
                    out["margin_polls_cap"] = margin_polls
                return out
        else:
            seen, stable = shot, 0
        time.sleep(poll_s)
    return {"idle": False, "polls": polls, "waited_s": timeout_s,
            "best_run": best_run, "needed": max(1, stable_reads - 1), "masked_rows": masked,
            "note": ("pane never went quiet; any measurement below is taken on a MOVING screen. "
                     f"Longest identical run {best_run} of {max(1, stable_reads - 1)} needed; "
                     + (f"the {kind} mask removed {masked} row(s), so the ticker was NOT what kept "
                        f"it moving" if masked else
                        "no rows were masked, so a repainting status row is not the cause here"))}


#: The keystroke `wait_ready` types to find out whether anything is listening, and the erase that
#: takes it back. PRINTABLE, NON-DIGIT, NON-ENTER on purpose: menus answer to arrows, digits and
#: Enter, so letters are the one press that a selection dialog ignores and an input line echoes.
#: Measured on antigravity's trust modal — a whole sentence typed into it changed the screen by
#: nothing at all — and on its input line, where the first character shows immediately.
#:
#: AND IT IS A RARE TOKEN, not one letter, because both halves of this gate COUNT OCCURRENCES on a
#: MOVING screen. With ``"x"`` the erase check asked "are there no more x's than before?" of a pane
#: that is also printing prose: one ordinary ``x`` arriving in the CLI's own output between the two
#: reads reads as "the probe would not come back", and the step is refused on a healthy pane.
#: Measured live 2026-08-11 (run 2026-08-10_0002): qwen's delete step alone, in an otherwise clean
#: leg — 3/4 — with the pane demonstrably at its input line. ``qzx`` costs the same one keystroke
#: burst, is ignored by a menu the same way, and does not occur in English or in these CLIs' chrome.
_READY_PROBE = "qzx"
_READY_ERASE = "\x7f" * len(_READY_PROBE)


def wait_ready(sid: str, *, timeout_s: float = 90, settle_s: float = 1.5,
               kind: str = "", snapshot=None, typer=None, idler=None) -> dict:
    """Block until the pane is not merely QUIET but actually ACCEPTING TEXT.

    ``wait_idle`` answers "has the screen stopped moving". That is the right question for reading a
    reply and the wrong one for deciding a prompt can be sent, and antigravity's 8a row is the
    demonstration: its trust modal is perfectly stable, so idle returns True, the step types its
    prompt into a dialog that takes no text, and the Enter that follows answers THE DIALOG. The
    prompt is gone and the row records an idle floor with an unchanged screen rather than an error.
    A stability check cannot see that, because a modal is stable — so this asks a different
    question, and asks it the only way that does not depend on knowing eight CLIs' chrome.

    THE TEST IS BEHAVIOURAL, NOT A PATTERN LIST. Type one character and look: an input line echoes
    it, a dialog swallows it. That is CLI-agnostic by construction, where a table of "known dialog
    shapes" would be a denylist going stale the first time a vendor reworded a prompt — the failure
    mode this card has paid for repeatedly. The probe is erased before returning, so the pane is
    left exactly as it was found.

    HONEST LIMIT, and it is the reason this does NOT close antigravity's row on its own: an echo
    proves the pane takes TEXT, not that the text reaches the AGENT. Sandboxed, antigravity comes
    up on a Google login and its authorization-code field echoes perfectly — measured. That is an
    authentication failure and it belongs to the credential work; what this gate does is stop a
    swallowed prompt from being recorded as a clean send, and it would have turned that login
    screen into a loud failure at step one instead of four steps of silence.

    ``snapshot``/``typer``/``idler`` are injectable so the decision can be exercised without a live
    pane; they default to this module's own.
    """
    snapshot = snapshot or (lambda: _snapshot(sid))
    typer = typer or (lambda text: _type(sid, text))
    idler = idler or (lambda: wait_idle(sid, timeout_s=timeout_s, kind=kind))

    idle = idler()
    was_idle = bool(idle.get("idle"))
    before = snapshot()
    typer(_READY_PROBE)
    time.sleep(settle_s)
    after = snapshot()

    # THE PROBE MUST BE VISIBLE, not merely "the screen changed". `after != before` is true of any
    # pane with something moving on it — a spinner, an arriving reply, and concretely hermes, whose
    # footer clock ticks every second (runtime/loops.py:291 records exactly that, and it is why
    # hermes alone is excluded from the sweep's activity gate). That pane would have read ACCEPTED
    # while swallowing the keystroke, which is the failure this whole function exists to catch,
    # arriving through its own measurement.
    echoed = after.count(_READY_PROBE) > before.count(_READY_PROBE)
    # AND A MOVING PANE CANNOT BE JUDGED AT ALL. `idle` was captured and reported but never gated
    # anything, so a `wait_idle` that TIMED OUT still had its probe trusted. On a screen that is
    # still repainting, a count delta is as likely to be the repaint as the keystroke.
    accepted = echoed and was_idle

    erased = False
    if accepted:                       # take the probe back before anyone sends a real prompt
        typer(_READY_ERASE)
        time.sleep(settle_s)
        # MEASURED, NOT ASSUMED. Returning `erased` as a copy of `accepted` reports the INTENT —
        # it prints True just as happily if the backspace did nothing — which is the shape
        # `2406d83` fixed for the Phase 6 door state and is worse here, because a stray probe
        # character prepended to the operator's first real prompt is a FABRICATED character in a
        # durable turn.
        erased = snapshot().count(_READY_PROBE) <= before.count(_READY_PROBE)

    # A pane that took the probe and would not give it back is NOT safe to send to: the next
    # prompt begins with a character the operator never typed. Refusing is the visible, recoverable
    # failure; sending is the silent corruption, and this card ranks fabrication second only to
    # deletion.
    ready = accepted and erased
    if not was_idle:
        why = ("the pane never went quiet, so nothing it did after the keystroke can be "
               "attributed to the keystroke")
    elif not echoed:
        why = ("the pane is QUIET but the probe never appeared — it is showing a dialog or a "
               "menu, not an input line, and a prompt sent now would be lost with its Enter "
               "answering whatever is on screen")
    elif not erased:
        why = ("the probe echoed but did NOT come back off the screen, so the next prompt would "
               "start with a character the operator never typed")
    else:
        why = "the probe echoed and was taken back, so an input line is reading and is now clean"
    return {"ready": ready, "accepted": accepted, "idle": was_idle, "probe": _READY_PROBE,
            "echoed": echoed, "erased": erased, "why": why}


# ── PERMISSION MENUS ────────────────────────────────────────────────────────────────────────────
#
# WHY THIS EXISTS. The 8a file steps ask the CLI to create/modify/delete a real file, and any CLI
# spawned in its INTERACTIVE permission mode answers with a per-file approval menu. Measured live
# 2026-08-10 on claude 2.1.226, sandboxed, at production geometry:
#
#     Do you want to create snake_zq.py?
#      ❯ 1. Yes
#        2. Yes, allow all edits during this session (shift+tab)
#        3. No
#     Esc to cancel · Tab to amend
#
# `AGENT_ARGV` leaves claude/codex/opencode/hermes bare ON PURPOSE ("the UI keeps prompting for
# permission"), so this menu is the shipped product, not a misconfiguration. A menu is byte-stable,
# so `wait_idle` settles on it and the step reads "done" while the tool call sits UNAPPROVED — and
# the NEXT step's `wait_ready` then refuses, correctly, because a menu swallows its probe. The
# 2026-08-04 artefact shows what the blind driver did instead: every prompt after the first typed
# into the open menu, its trailing Enter answering the PREVIOUS menu's default row, the durable
# chat's replies lagging one turn behind their prompts all the way down.
#
# The split this file already runs for the boot trust menu applies verbatim: `wait_ready` REFUSES
# (that is what it is for), and the driver ANSWERS — by row, the way `_confirm_trust` does it,
# because a bare Enter on a decline-selected row is a refusal-shaped answer to a different
# question. Answering is what the operator this driver replaces would do; the approved write then
# executes in the leg's assigned worktree with the pane's normal (operator) authority.
_PERM_ASK = re.compile(r"do you want to\b", re.I)
#: Numbered option row, same shape as the trust menu's: " ❯ 1. Yes" / "   3. No".
_PERM_ROW = re.compile(r"^\s*([>❯›]\s*)?(\d+)[.)]\s+(\S.*)$")
_PERM_AFFIRM = re.compile(r"^(yes|allow|accept|approve|proceed)\b", re.I)
_PERM_DECLINE = re.compile(r"^(no|deny|reject|cancel|don'?t|do not)\b", re.I)
#: The footer a LIVE approval menu carries. A reply that merely QUOTES a menu has no footer, and
#: requiring it is what keeps a settled transcript from being answered as a menu.
_PERM_FOOTER = ("esc to cancel", "tab to amend")

#: grok's approval menu is a DIFFERENT shape, measured live 2026-08-11 (grok 0.2.103, in the
#: confinement era's sandbox, 122x43). The operator's own grok posture is
#: permission_mode="always-approve" (observatory/config.py's AGENT_ARGV comment) via
#: ~/.grok/config.toml — which the confined workspace deliberately did NOT copy, so the menu
#: the operator never sees appeared there. Under the DIRECT spawn (operator correction
#: 2026-08-11) the pane reads the operator's real config and the menu should not appear at
#: all; the answering code below stays as the measured fallback for a host whose posture
#: differs, which is exactly what a fallback is for:
#:
#:     ◆ Run Write `/tmp/…/snake_zq.py` 5.5s              7.7s ⇣13.1k [stop]
#:     ┃  Allow Edit to /tmp/…/snake_zq.py?
#:     ┃  1 (●) Yes, and don't ask again for anything (always-approve mode)
#:     ┃  2 (○) Yes, allow all edits during this session
#:     ┃  3 (○) Yes
#:     ┃  4 (○) No, reject (type to add feedback)
#:     1/4:select  │  Ctrl+o:always-approve  │  Ctrl+c:cancel
#:
#: The selection was FIRST answered with the digit `1` — and measured wrong: a printable answer
#: can leak past the menu into the composer, and the next prompt submitted as
#: `1in snake_zq.py, …` (live, run 2026-08-11 — a fabricated prefix on an operator turn, exactly
#: the failure class this driver exists to prevent). The menu's own dedicated chord does not
#: print: `Ctrl+o` (always-approve, per the footer) clears the menu, flips the status bar to
#: `always-approve` — the operator's recorded production posture for this CLI
#: (observatory/config.py's AGENT_ARGV comment: permission_mode="always-approve" in
#: ~/.grok/config.toml, which the direct spawn now reads like V1) — and leaves the
#: composer EMPTY (verified live: the next prompt submits unprefixed). A control chord cannot
#: leak a printable character by construction.
_GROK_PERM_ASK = re.compile(r"\ballow\s+\w+\s+to\s+\S[^?]*\?", re.I)
_GROK_PERM_ROW = re.compile(r"^\s*┃?\s*(\d)\s*\(([●○◯o])\)\s*(\S.*)$")
_GROK_PERM_FOOTER = (":select", "ctrl+c:cancel")
_GROK_ANSWER = "\x0f"  # Ctrl+o — the menu's own always-approve chord; unprintable by design


def _grok_permission_menu(screen: str):
    """grok's approval menu. Returns the answer chord ``_GROK_ANSWER`` or ``None``.

    The answer is Ctrl+o (always-approve), deliberately: it is the menu's own chord for the
    operator's recorded production posture, one answer covers the whole disposable session, and
    a control chord cannot leak a printable prefix into the composer the way the digit `1` did.
    Three independent requirements, same discipline as the numbered-menu parser: the ask line,
    at least one `N (●/○) text` option row, and the live footer — a settled transcript quoting
    the menu has no footer.
    """
    low = screen.lower()
    if not _GROK_PERM_ASK.search(screen) or not any(f in low for f in _GROK_PERM_FOOTER):
        return None
    if not any(_GROK_PERM_ROW.match(line) for line in screen.splitlines()):
        return None
    return _GROK_ANSWER


def _permission_menu(screen: str):
    """Parse a per-file approval menu. Returns a menu descriptor or ``None``.

    Shapes, each measured live: ``("numbered", rows, cursor_at, affirm_at)`` — claude's cursor
    menu; ``("grok_digit", choice)`` — grok's digit select. Three independent requirements, each
    measured against the failure it refuses: the ask line (a reply can quote a menu without BEING
    one), an option row carrying the selection (a menu with nothing selected cannot be answered
    by row), and the live-menu footer (a settled transcript keeps the first two forever). The
    affirmative is chosen by row/meaning, never by position.
    """
    grok = _grok_permission_menu(screen)
    if grok is not None:
        return ("grok_digit", grok)
    low = screen.lower()
    if not _PERM_ASK.search(screen) or not any(f in low for f in _PERM_FOOTER):
        return None
    rows, cursor_at, affirm_at = [], None, None
    for line in screen.splitlines():
        m = _PERM_ROW.match(line)
        if not m:
            continue
        text = m.group(3).lower()
        if not (_PERM_AFFIRM.match(text) or _PERM_DECLINE.match(text)):
            continue
        rows.append(text)
        if m.group(1):
            cursor_at = len(rows) - 1
        if affirm_at is None and _PERM_AFFIRM.match(text) and not _PERM_DECLINE.match(text):
            affirm_at = len(rows) - 1
    if not rows or cursor_at is None or affirm_at is None:
        return None
    return ("numbered", rows, cursor_at, affirm_at)


def _answer_permission_menu(sid: str, menu) -> bool:
    """Answer an approval menu. Never fires blind: with no affirmative identified, or a cursor
    that cannot be walked onto it, refuse and return False — the step records the refusal rather
    than a fabricated approval."""
    if menu[0] == "grok_digit":
        _type(sid, menu[1])
        time.sleep(0.7)
        return True
    _, rows, cursor_at, affirm_at = menu
    if cursor_at != affirm_at:
        # Arrow keys as raw pty bytes. Walk the SHORT way only — a menu this far from the
        # measured shape is refused rather than navigated on faith.
        if abs(affirm_at - cursor_at) > 2:
            return False
        key = "\x1b[B" if affirm_at > cursor_at else "\x1b[A"
        for _ in range(abs(affirm_at - cursor_at)):
            _type(sid, key)
            time.sleep(0.4)
    _type(sid, "\r")
    time.sleep(0.7)
    return True


def _wait_step_done(sid: str, kind: str, settle_s: float) -> dict:
    """``wait_idle`` for a journey step, answering approval menus as they surface.

    A menu is byte-stable, so a plain `wait_idle` returns "idle" with the tool call still
    unapproved; the loop re-checks the settled screen and answers until the pane is idle with
    NO menu up, or the budget runs out. `menus_answered` is recorded per step: an approval the
    driver granted is part of what the row claims, and belongs in the evidence, not implied.
    """
    deadline = time.monotonic() + settle_s
    menus, declined = 0, False
    while True:
        # margin_polls: keep reading past the threshold so the record says how much slack the
        # identical run had — the grok corpus cleared with ZERO, and a live run must say its
        # number rather than "it passed". Bounded: 4 extra reads at the live 1.5 s cadence.
        idle = wait_idle(sid, timeout_s=max(5.0, deadline - time.monotonic()), kind=kind,
                         margin_polls=4)
        menu = _permission_menu(_snapshot(sid))
        if menu is None or time.monotonic() >= deadline:
            idle["menus_answered"] = menus
            idle["menu_declined"] = declined
            return idle
        if not _answer_permission_menu(sid, menu):
            declined = True
            idle["menus_answered"] = menus
            idle["menu_declined"] = declined
            return idle
        menus += 1


#: THE ASSIGNED WORKTREE — where a crew role actually runs, and therefore where these legs run.
#:
#: Not a temp directory. A crew's plan hands ``spawn_crew_agent`` the crew's own worktree
#: (``CREW_RUNTIME_POLICY[...]["cwd"] == "worktree"``), and a driver that substitutes a fresh
#: ``/tmp/journey-ws-*`` measures a CLI booted in an empty folder — no repo, no CLAUDE.md, no
#: project state, none of the context a real role sees. This run's worktree is DERIVED, never
#: typed: the driver is inside it (``agent_observatory/scripts/live_matrix.py``), so its own
#: location is the answer, and ``--cwd`` overrides for an out-of-worktree run.
ASSIGNED_WORKTREE = _PKG_DIR.parent

def _leg_artifact_path(cwd) -> Path:
    """The one file the journey's code steps create, modify and delete, in the assigned
    worktree — ``_CODE_FILE``, so the hygiene below and the step prompts cannot drift apart."""
    return Path(cwd) / _CODE_FILE


def _worktree_status(cwd) -> list:
    """``git status --porcelain`` for the assigned worktree, as a list of lines.

    The escape gate died with the confinement lane it graded (a direct process writes where its
    credentials allow — that is what "run like V1" means). This is not that gate and does not
    fail anything: it is the RECORD of what a direct leg did to the tree it was pointed at, so
    a row that leaves the worktree different says so in its own JSON instead of leaving the
    next reader to diff by hand. Empty list when git cannot answer.
    """
    try:
        out = subprocess.run(["git", "-C", str(cwd), "status", "--porcelain"],
                             capture_output=True, text=True, timeout=60)
        return [ln for ln in out.stdout.splitlines() if ln.strip()] if out.returncode == 0 else []
    except Exception:                                                   # noqa: BLE001
        return []


def _clear_leg_artifact(cwd) -> bool:
    """Remove a leftover ``snake_zq.py`` from a previous leg — and nothing else, ever.

    The legs share one worktree now, so the create step must find the file ABSENT or it is
    measuring "modify" while calling it "create". Guarded three ways: the exact journey
    filename, directly inside the assigned worktree, and UNTRACKED by git — so a path that git
    knows about is never removed by this driver, whatever else is going on in the tree.
    """
    path = _leg_artifact_path(cwd)
    try:
        if not path.is_file() or path.parent != Path(cwd) or path.name != _CODE_FILE:
            return False
        tracked = subprocess.run(["git", "-C", str(cwd), "ls-files", "--error-unmatch",
                                  path.name], capture_output=True, text=True, timeout=60)
        if tracked.returncode == 0:
            return False                       # tracked — not ours to delete
        path.unlink()
        return True
    except Exception:                                                   # noqa: BLE001
        return False


def _binary_identity(cli: str) -> dict:
    """The resolved binary and its version — recorded, because a matrix row without them says
    nothing about WHICH build was measured.

    The AUTONOMOUS argv (``config.CREW_RUNTIMES``), because that is what the crew seam execs:
    the interactive ``AGENT_ARGV`` entry is a different command line (no ``--yolo``, no
    ``--dangerously-skip-permissions``) and recording it would misname the thing measured.
    """
    argv = config.CREW_RUNTIMES.get(cli) or [cli]
    name = argv[0]
    path = shutil.which(name) or (name if Path(name).exists() else None)
    version = None
    if path:
        for flag in ("--version", "-v"):
            try:
                out = subprocess.run([path, flag], capture_output=True, text=True, timeout=25)
                if out.returncode == 0 and out.stdout.strip():
                    version = out.stdout.strip().splitlines()[0][:80]
                    break
            except Exception:                                           # noqa: BLE001
                continue
    return {"spawn_argv": argv, "binary": name, "resolved_path": path, "version": version}


# ── THE COMPOSER REGION ────────────────────────────────────────────────────────────────────────
#
# WHY THIS EXISTS AT ALL. "Is line one still in the composer?" used to be asked of the WHOLE
# SCREEN — `ME_LINE_ONE in snapshot`. Measured on 2026-08-04 against a real claude submit (plain
# CR, a keypress claude unambiguously submits on), that test answered TRUE AFTER THE SUBMIT: the
# composer was empty, but the submitted prompt persists a few rows down as the ECHOED TRANSCRIPT,
# painted with the same `❯` glyph. So `composer_cleared` was False in the submit world AND in the
# newline world, carried zero information, and made SUBMITS_ON_ALT_ENTER literally unreachable —
# every row had to fall out of `responded` alone while the artifact claimed two agreeing signals.
#
# The fix is to ask the question of the COMPOSER ROW ONLY. There is no cross-CLI API for "where
# is the composer", so it is located from the rendered screen with one predicate that covers the
# two shapes the eight CLIs actually paint (both measured from live 122x43 captures):
#
#   claude   a bare full-width rule of U+2500 above and below a `❯ …` row, with the auto-mode
#            hint BELOW the lower rule — so "below the last separator" finds the hint, not the
#            composer. The composer sits BETWEEN the last two rules.
#   kimi     a rounded box: `╭───╮` / `│ > … │` / `╰───╯`, prompt glyph ASCII `>`, right-padded
#            with spaces to the box width, and NO U+2500 rule anywhere on the screen.
#
# One rule covers both: ANCHOR on the last prompt-bearing row near the bottom, then EXPAND
# OUTWARD until a horizontal frame member (claude's rule, kimi's box border) stops the walk.
_BOTTOM_WINDOW = 14           #: rows from the bottom that may hold a composer; above that it is
                              #: transcript, and a transcript `❯` is exactly what fooled the
                              #: whole-screen test.
_HORIZ = set("─━┄┅┈┉╌╍═╴╶╸╺")  #: box-drawing chars that RUN HORIZONTALLY
_VERT = set("│┃┆┇┊┋║▕▏")        #: box-drawing chars that run vertically — a boxed composer's sides
#: Prompt glyphs seen across the eight (claude `❯`, kimi/qwen `>`, shells `$`/`#`, plus the
#: variants other TUIs use). A row counts only if the glyph stands ALONE or is followed by a
#: space: `>>> ` and `#include` are not composers.
_PROMPTS = ("❯", ">", "›", "»", "❱", "⟩", "$", "#", "▸")


def _is_box_char(ch: str) -> bool:
    return 0x2500 <= ord(ch) <= 0x257F


def _is_frame_row(row: str) -> bool:
    """A horizontal frame member: claude's bare rule AND kimi's box border, one test.

    Every non-space character must be box-drawing (so a status line containing a `─` is not a
    frame), and the majority must be HORIZONTAL runs (so a row that is only `│ … │` sides is
    not — that is composer content, and stopping the walk there would clip a wrapped composer).
    The 8-char floor keeps a stray `──` inside prose from ending the region.
    """
    s = row.strip()
    if len(s) < 8 or not all(_is_box_char(c) for c in s):
        return False
    return sum(c in _HORIZ for c in s) / len(s) >= 0.6


def _debox(row: str) -> str:
    """Peel the `│ … │` a boxed composer paints, so containment sees the TEXT the operator typed.

    Looped rather than a single strip: kimi paints one pair, but nested/doubled bars exist and a
    leftover bar would survive into the squashed comparison as content.
    """
    s = row.strip()
    while s and (s[0] in _VERT or s[-1] in _VERT):
        s = s.lstrip("".join(_VERT)).rstrip("".join(_VERT)).strip()
    return s


def _is_prompt_row(row: str) -> bool:
    """Does this row carry a composer prompt? NBSP folded to space first — claude paints
    `❯\\xa0reply…` (U+00A0) in the composer and `❯ reply…` (U+0020) in the transcript echo, and
    building on that difference would be a claude-private discriminator, not a rule."""
    s = _debox(row).replace("\xa0", " ")
    return any(s == p or s.startswith(p + " ") for p in _PROMPTS)


def composer_region(screen: str) -> list | None:
    """The rows of the composer, or None if it cannot be located.

    LAST prompt row wins, not the first: after a real submit claude's screen holds the echoed
    prompt ABOVE the (now empty) composer, both with a `❯`. Taking the first would read the
    transcript and re-invent the bug this predicate exists to kill.

    Expansion runs in BOTH directions because the composer is not always one row: claude's
    alt-Enter world leaves `['❯\\xa0reply…', '']` — the inserted newline is a second row BELOW the
    anchor — and a hard-wrapped line puts rows ABOVE it.

    None, never `[]`: "I could not find the composer" and "the composer is empty" are different
    facts, and collapsing them is how a failed keystroke burst got recorded as a measured NEWLINE.
    """
    rows = screen.split("\n")
    floor = max(0, len(rows) - _BOTTOM_WINDOW)
    cand = [i for i, r in enumerate(rows) if i >= floor and _is_prompt_row(r)]
    if not cand:
        return None
    idx = cand[-1]
    lo = hi = idx
    while lo - 1 >= 0 and not _is_frame_row(rows[lo - 1]):
        lo -= 1
    while hi + 1 < len(rows) and not _is_frame_row(rows[hi + 1]):
        hi += 1
    return rows[lo:hi + 1]


def _squash(s: str) -> str:
    """Normalise, then delete ALL whitespace. A composer hard-wraps at the pane width and pads to
    the box edge, so the typed text is not byte-identical to what was sent; the letters are."""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s.replace("\xa0", " ")))


def composer_holds(screen: str, needle: str):
    """True/False if the composer holds `needle`; None if the composer could not be located."""
    region = composer_region(screen)
    if region is None:
        return None
    return _squash(needle) in _squash("".join(_debox(r) for r in region))


def composer_cleared(before: str, after: str, needle: str):
    """Did `needle` LEAVE the composer between the two screens? None when unlocatable.

    Returning None rather than False keeps an unlocatable composer out of the verdict entirely:
    "I could not see the composer" must never be spent as "the line is still in it".

    What False means, exactly: the composer was located on BOTH screens and the after-screen still
    holds the line — with one case that looks the same from here, a keystroke burst that never
    landed, so line one was never in the composer to begin with. That case is not silently folded
    in: `_enter_probe` records `line_one_reached_composer` beside this, and a False with it False
    is a probe that never happened, not a newline.
    """
    held_before, held_after = composer_holds(before, needle), composer_holds(after, needle)
    if held_before is None or held_after is None:
        return None
    return held_before and not held_after


def _screen_tail(screen: str, rows: int = 25) -> str:
    """The last `rows` rendered rows. The artifact used to keep `snap[-500:]`, which for kimi was
    five rows — the composer survived by luck, and a verdict nobody can re-derive offline is not
    evidence."""
    return "\n".join(screen.split("\n")[-rows:])


#: Line one asks for a token back, so "did the CLI act on line one ALONE" has a CONTENT answer
#: — the token appearing MORE often than the echo put it there — instead of a byte count.
#: THE SUBMITTED TEXTS COME FROM `chat_history/journey.py`, NOT FROM HERE. Card item 8a requires
#: one canonical machine-readable protocol behind the live collector, the corpus replay and the
#: simulator; a harness that restates its steps is a second protocol wearing the first one's name.
#: This driver runs `journey.SMOKE_SUBSET` — deliberately the fast tier, and explicitly NOT
#: sufficient for LIVE TEST STATUS: COMPLETE.
_ME_STEP = journey.step("meta_enter")
ME_LINE_ONE, ME_LINE_TWO = _ME_STEP.text.split("\n", 1)
ME_TOKEN = ME_LINE_ONE.rsplit(" ", 1)[-1]
PASTE_TEXT = journey.step("multiline").text

#: The POSITIVE CONTROL's own token and line — deliberately NOT `ME_TOKEN`/`ME_LINE_ONE`. The
#: control submits, so its prompt and its answer stay on screen while the ESC CR probe runs; if
#: they shared a token, the probe's `token_occurrences.before` would be inflated by history and
#: the composer would appear to hold line one before it was ever typed. Different token, and the
#: two probes cannot contaminate each other's counts.
CTRL_TOKEN = "PC7781XX"
CTRL_LINE_ONE = f"reply with only the token {CTRL_TOKEN}"


def _enter_probe(sid: str, *, keypress: str, line_one: str, token: str,
                 kind: str = "") -> dict:
    """ONE probe: idle → type `line_one` → idle → snapshot → `keypress` → idle → snapshot.

    RAW SIGNALS ONLY — this renders no verdict. That separation is the point: the identical probe
    has to run twice on the same pane, once with a keypress the CLI certainly submits on (the
    positive control) and once with the keypress under test, and a probe that decided anything
    would decide it differently for the two callers. `_enter_verdict` reads what this returns.

    Line two is never typed here. Everything the verdict rests on must be attributable to
    `line_one` plus `keypress` alone.
    """
    pre_idle = wait_idle(sid, kind=kind)
    before_seq = _input_log(sid)["seq"]
    _type(sid, line_one)
    typed_idle = wait_idle(sid, timeout_s=30, kind=kind)
    snap_before = _snapshot(sid)
    _type(sid, keypress)
    after_idle = wait_idle(sid, timeout_s=45, kind=kind)
    snap_after = _snapshot(sid)

    committed = _input_log(sid, after=before_seq)["events"]
    return {
        "keypress": keypress,
        "line_one": line_one,
        "token": token,
        "before_seq": before_seq,
        "idle_before_probe": pre_idle,
        "idle_after_typing_line_one": typed_idle,
        "idle_after_keypress": after_idle,
        "all_idle": bool(pre_idle["idle"] and typed_idle["idle"] and after_idle["idle"]),
        # SCOPED to the composer region — the whole-screen version of this question answered the
        # same way in both worlds, because a submitted prompt stays on screen as the echo.
        "composer_cleared": composer_cleared(snap_before, snap_after, line_one),
        # Recorded so "the keystroke burst never landed" is VISIBLE rather than arriving as a
        # composer_cleared=False that reads like a newline.
        "line_one_reached_composer": composer_holds(snap_before, line_one),
        "composer_region_before": composer_region(snap_before),
        "composer_region_after": composer_region(snap_after),
        "responded_to_line_one_alone": snap_after.count(token) > snap_before.count(token),
        "token_occurrences": {"before": snap_before.count(token),
                              "after": snap_after.count(token)},
        "events_committed_before_line_two": len(committed),
        "committed_text": committed[-1].get("text") if committed else None,
        "screen_tail_before": _screen_tail(snap_before),
        "screen_tail_after": _screen_tail(snap_after),
    }


def _enter_verdict(probe: dict, *, control_passed: bool, signals: dict | None = None) -> dict:
    """Turn one probe's raw signals into a verdict. Pure — no I/O, so it is testable offline.

    The order of the guards is the argument. The positive control comes FIRST and outranks every
    other signal: if this instrument could not see a plain CR — which all eight CLIs submit on —
    then `responded=False` after ESC CR is not evidence of a newline, it is evidence of a blind
    instrument, and the row must never read NEWLINE on it.
    """
    signals = signals or {}
    if not control_passed:
        return {
            "verdict": "UNDETERMINED",
            "undetermined_reason": "positive_control_failed",
            "why": "positive control FAILED: a plain CR — which this CLI unambiguously submits "
                   "on — was not read as a submit by this instrument, so nothing it reports "
                   "about ESC CR is evidence. An instrument that cannot see a known submit "
                   "cannot be trusted to report its absence. The ESC CR probe is RECORDED, not "
                   "interpreted.",
        }
    if not probe["all_idle"]:
        return {"verdict": "UNDETERMINED", "undetermined_reason": "pane_never_idle",
                "why": "the pane never went quiet, so no signal here can be trusted"}
    cleared, responded = probe["composer_cleared"], probe["responded_to_line_one_alone"]
    # A VERDICT MAY ONLY REST ON A SIGNAL THIS CLI'S CONTROL CERTIFIED, and only where the probe
    # could actually read it. Letting an unproven signal vote — or outvote a proven one — is how
    # both reverted methods produced wrong verdicts, so it is structurally prevented rather than
    # argued: the two signals are collected, uncertified and unreadable ones are dropped, and
    # what remains decides. Neither signal is dispensable across the fleet (see `_modified_enter`).
    votes = {}
    if signals.get("composer_cleared") and cleared is not None:
        votes["composer_cleared"] = bool(cleared)
    if signals.get("responded"):
        votes["responded"] = bool(responded)
    if not votes:
        why = ("no signal this CLI's control certified could be read on the probe screens"
               if signals.get("composer_cleared") or signals.get("responded")
               else "this CLI's control certified no discriminating signal")
        reason = ("composer_not_locatable"
                  if signals.get("composer_cleared") and cleared is None
                  else "no_certified_signal")
        return {"verdict": "UNDETERMINED", "undetermined_reason": reason,
                "why": why + " — recorded, not guessed"}
    if len(set(votes.values())) > 1:
        return {"verdict": "UNDETERMINED", "undetermined_reason": "signals_disagree",
                "why": f"certified signals disagree: {votes} — recorded rather than guessed"}
    submitted = next(iter(votes.values()))
    basis = " and ".join(sorted(votes)) if len(votes) > 1 else f"{next(iter(votes))} alone"
    if submitted:
        return {"verdict": "SUBMITS_ON_ALT_ENTER", "undetermined_reason": None,
                "why": f"line one left the COMPOSER with line two never typed — on {basis}, "
                       f"the signal(s) this CLI's positive control certified"}
    return {"verdict": "NEWLINE", "undetermined_reason": None,
            "why": f"line one is still in the composer and the CLI did not act on it — on "
                   f"{basis}, the signal(s) this CLI's positive control certified"}


def _modified_enter(sid: str, result: dict, check_deadline=None, kind: str = "") -> None:
    """Does THIS CLI submit on Alt-Enter (ESC CR), or insert a newline? Two probes, in order.

    METHOD.

      1. POSITIVE CONTROL, same pane, immediately before the real probe: the identical probe run
         with a plain ``\\r`` and its OWN token, a keypress every one of these CLIs unambiguously
         submits on. It passes only when all three of its signals agree that a submit happened —
         the composer cleared, the CLI answered, and ptyd committed at least one ledger event
         before line two was ever typed. This is what makes the row's own instrument auditable:
         each CLI proves it CAN see a submit before it is allowed to report the absence of one.
      2. THE PROBE: line one — which asks for a token back, so "did it act" has a content answer
         — then ESC CR alone, line two never typed.

    Both probes are gated on ``wait_idle`` at every step, and both decide from CONTENT:

      composer_cleared   line one left the COMPOSER ROWS (located per-screen, not the whole
                         screen) -> the CLI CONSUMED it
      responded          the token appears more often than the echo alone put there -> the CLI
                         ACTED on line one, with line two never typed

    ``_enter_verdict`` combines them, and every path that is not a clean agreement between two
    signals on a controlled instrument is UNDETERMINED with a machine-readable
    ``undetermined_reason``. A false verdict is expensive in BOTH directions: a false SUBMITS
    orders the ``direct_terminal#7.0/#7.1`` sub-identity for a CLI that does not need it, and a
    false NEWLINE skips it for one that does.

    The control's own artifact block is kept whole, so "was this row's instrument working" is
    re-answerable from the JSON alone, and so is a control failure's cause.
    """
    control = _enter_probe(sid, keypress="\r", line_one=CTRL_LINE_ONE, token=CTRL_TOKEN,
                           kind=kind)
    # WHAT A POSITIVE CONTROL IS FOR: proving the INSTRUMENT can see a submit on THIS CLI. It is
    # not a test of the model, and the first version conflated the two — it required
    # `responded_to_line_one_alone`, i.e. that the model had finished answering by the time the
    # pane went quiet. Measured live on 2026-08-04, claude and codex both failed the control on
    # exactly that term while reporting `composer_cleared=True` and one committed ledger event:
    #
    #     claude  cleared=True  events=1  responded=False   region ['❯ reply…PC7781XX'] -> ['❯']
    #     codex   cleared=True  events=1  responded=False
    #
    # The submit plainly happened and the instrument plainly saw it. `responded` failed because
    # it is a token count over a 43-row VIEWPORT: the composer echo that supplied the "before"
    # count disappears on submit, so a reply that has not landed yet — or that scrolled the echo
    # away — reads as no response. That is model latency and screen geometry, not blindness.
    #
    # So the control now certifies the two signals that answer "did this instrument see the
    # submit": the composer cleared, and ptyd committed the event. `responded` is still measured
    # and recorded per signal, because the PROBE's verdict may only rest on signals this control
    # actually certified — see `_enter_verdict`.
    signals = {
        "composer_cleared": control["composer_cleared"] is True,
        "responded": bool(control["responded_to_line_one_alone"]),
        "ledger_committed": control["events_committed_before_line_two"] >= 1,
    }
    # THE CONTROL PASSES when the submit demonstrably happened (ptyd committed the event) AND at
    # least ONE discriminating signal saw it. Which one differs per CLI, and neither is dispensable
    # across the fleet — measured live, 2026-08-04, all with exactly one committed event:
    #
    #     claude    cleared=True   responded=False    composer scoping works, token count does not
    #     codex     cleared=True   responded=False    same
    #     opencode  cleared=None   responded=True     composer NOT locatable, token count works
    #     antigravity/grok/kimi    both               both signals usable
    #
    # Requiring BOTH would report "blind instrument" for three CLIs whose instrument plainly is
    # not blind; requiring NEITHER would let an unproven signal decide. So the control records
    # which signals it certified, and `_enter_verdict` may use only those.
    control_passed = signals["ledger_committed"] and (signals["composer_cleared"]
                                                      or signals["responded"])
    if check_deadline is not None:
        check_deadline("modified_enter_control")

    probe = _enter_probe(sid, keypress=ESC_CR, line_one=ME_LINE_ONE, token=ME_TOKEN, kind=kind)
    decision = _enter_verdict(probe, control_passed=control_passed, signals=signals)

    # Finish the turn so the pane is left in a sane state for the checks that follow.
    _type(sid, ME_LINE_TWO)
    time.sleep(0.8)
    _type(sid, "\r")
    wait_idle(sid, timeout_s=60, kind=kind)
    events_after = _input_log(sid, after=probe["before_seq"])["events"]

    result["modified_enter"] = {
        "sendbox": "N/A — _ALLOWED_KEYS in actions.py carries no modified Enter, so the send "
                   "box cannot produce one. Not tested, not passed.",
        "direct_terminal": {
            "verdict": decision["verdict"],
            "why": decision["why"],
            "undetermined_reason": decision["undetermined_reason"],
            "positive_control_passed": control_passed,
            "positive_control": {
                "keypress": "\r",
                "line_one": CTRL_LINE_ONE,
                "expected": "SUBMIT",
                "observed": "SUBMIT" if control_passed else "NOT A SUBMIT",
                "passed": control_passed,
                "signals_certified": signals,
                "composer_cleared": control["composer_cleared"],
                "line_one_reached_composer": control["line_one_reached_composer"],
                "responded_to_line_one_alone": control["responded_to_line_one_alone"],
                "token_occurrences": control["token_occurrences"],
                "events_committed_before_line_two":
                    control["events_committed_before_line_two"],
                "committed_text": control["committed_text"],
                "idle_before_probe": control["idle_before_probe"],
                "idle_after_typing_line_one": control["idle_after_typing_line_one"],
                "idle_after_keypress": control["idle_after_keypress"],
                "composer_region_before": control["composer_region_before"],
                "composer_region_after": control["composer_region_after"],
                "screen_tail_before": control["screen_tail_before"],
                "screen_tail_after": control["screen_tail_after"],
            },
            "idle_before_probe": probe["idle_before_probe"],
            "idle_after_typing_line_one": probe["idle_after_typing_line_one"],
            "idle_after_alt_enter": probe["idle_after_keypress"],
            "composer_cleared": probe["composer_cleared"],
            "line_one_reached_composer": probe["line_one_reached_composer"],
            "composer_region_before": probe["composer_region_before"],
            "composer_region_after": probe["composer_region_after"],
            "responded_to_line_one_alone": probe["responded_to_line_one_alone"],
            "token_occurrences": probe["token_occurrences"],
            "events_committed_before_line_two": probe["events_committed_before_line_two"],
            "events_after_full_turn": [
                {"seq": e["seq"], "source": e["source"], "text": e.get("text"),
                 "submitted_at": e.get("at"), "modified_enters": e.get("modified_enters"),
                 "mixed": e.get("mixed")} for e in events_after],
            "snapshot_tail_before": probe["screen_tail_before"],
            "snapshot_tail_after": probe["screen_tail_after"],
        },
    }


#: THE JOURNEY IS OPT-IN. Stages 1-4 are the smoke matrix; --journey adds acceptance item 8a's
#: complete journey on top. Separate because 8a costs several minutes per CLI and the smoke matrix
#: is the thing worth re-running after every change.
JOURNEY = False

#: ``--cwd``: the worktree the legs are spawned in. Empty = this run's own assigned worktree
#: (``ASSIGNED_WORKTREE``), which is what a crew role gets and therefore the default.
CWD_OVERRIDE = ""

#: ``--extra-arg cli=FLAG`` / ``--extra-arg-reason cli=WHY``: PANE-LOCAL flags appended after the
#: runtime's allowlisted argv by the crew seam's own ``extra_args`` parameter. Empty by default —
#: a bare production spawn is the thing being measured — and every entry is recorded IN THE ROW
#: with its reason, because a leg that needed a flag proved something slightly different from one
#: that did not, and the artefact has to say which.
EXTRA_ARGS: dict = {}
EXTRA_ARGS_REASON: dict = {}

#: A journey step: the prompt, and how long to let the CLI work on it. The story is deliberately
#: long-running — the card asks for a LONG STREAMED reply, and a one-line answer would exercise the
#: same code path as stage 1 while looking like more.
_STORY_PROMPT = ("write me roughly 300 words of continuous prose about a lighthouse keeper who "
                 "collects rainwater. plain paragraphs, no lists, no code")
_CODE_FILE = "snake_zq.py"


def _journey(cli: str, sid: str, result: dict, check_deadline) -> None:
    """Item 8a's scenarios: the long story, a create/modify/delete on one file, reload/reseed, and
    close/reopen. Each records what it observed, never what it hoped.

    WHY THE FILE STEPS MATTER MOST: the tool and code axes are the only part of the clean split
    (contract item 3) that no live run has ever exercised. Everything the card says about
    tool_calls/ and code_history/ has been inference from recorded corpora until now.
    """
    j: dict = {"steps": []}
    result["journey"] = j
    settle_s = JOURNEY_SETTLE_S_BY_CLI.get(cli, JOURNEY_SETTLE_S)

    def _step(name: str, prompt: str, settle: float) -> dict:
        # REFUSE BEFORE TYPING. `wait_idle` alone is what produced antigravity's 8a row: its trust
        # modal is byte-stable, so idle said yes, the prompt went into a dialog that takes no text,
        # and the Enter answered the DIALOG. Four steps, prompt lost each time, recorded as an idle
        # floor rather than an error. A step that cannot send says so HERE, with its reason, rather
        # than leaving `went_idle: true` to be read as a clean turn.
        ready = wait_ready(sid, timeout_s=settle, kind=cli)
        if not ready["ready"]:
            rec = {"step": name, "prompt": prompt, "went_idle": ready["idle"], "sent": False,
                   "not_ready": ready["why"]}
            j["steps"].append(rec)
            check_deadline(f"journey:{name}")
            return rec
        _type(sid, prompt)
        time.sleep(0.7)
        _type(sid, "\r")
        idle = _wait_step_done(sid, cli, settle)
        rec = {"step": name, "prompt": prompt, "went_idle": idle["idle"], "sent": True,
               "waited_s": idle.get("waited_s")}
        if idle.get("menus_answered"):
            rec["menus_answered"] = idle["menus_answered"]
        if idle.get("menu_declined"):
            rec["menu_declined"] = True
        if "margin_observed" in idle:
            # The live-cadence margin, per step: how far past the stable_reads threshold the
            # (masked) signature stayed identical, in polls at the 1.5 s cadence. 0 would be
            # the corpus's zero-margin failure mode; the cap means "at least this much".
            rec["idle_margin_polls"] = idle["margin_observed"]
            rec["idle_margin_s"] = round(idle["margin_observed"] * 1.5, 1)
            if idle.get("margin_broken_by"):
                rec["idle_margin_broken_by"] = idle["margin_broken_by"]
        j["steps"].append(rec)
        check_deadline(f"journey:{name}")
        return rec

    # 5. THE LONG STREAMED STORY
    _step("story", _STORY_PROMPT, settle_s)

    # 6. CREATE -> MODIFY -> DELETE, one file, in the leg's assigned worktree
    _step("code_create", f"create a file called {_CODE_FILE} containing a single python function "
                         f"named tick that returns the string ZQ_CREATE_4417", settle_s)
    _step("code_modify", f"in {_CODE_FILE}, change tick to return ZQ_MODIFY_4417 instead",
          settle_s)
    _step("code_delete", f"delete the file {_CODE_FILE}", settle_s)

    # 7. RELOAD / RESEED — restart the OBSERVATORY only. ptyd is never touched and the pane stays
    # alive, which is the whole point: the store must rebuild its per-chat state from DISK and
    # still agree with the ledger. Restarting ptyd instead would kill the pane and measure nothing.
    # The chat id is not known to the caller yet at this point in the run, so resolve it the same
    # way the parity stage does — the reseed comparison is worthless without the chat itself in it.
    chat_id = None
    try:
        listing = _call(f"{OBS}/api/chat_history", timeout=45)
        rows = listing.get("chats") or listing.get("items") or []
        mine = [c for c in rows if sid in json.dumps(c)] or rows
        chat_id = mine[0].get("chat_id") if mine else None
    except Exception:                                                   # noqa: BLE001
        pass
    # QUIESCE FIRST, BOTH SIDES — the same lesson the re-sweep gate taught, arriving a third time.
    # A restart takes ~30 s and the pane stays ALIVE through it, so a before/after comparison taken
    # without settling measures "did anything change in half a minute" and answers False every
    # time, which says nothing about reseed. Reload/reseed is only a question once the system has
    # stopped having new things to say.
    j["reseed"] = {"restarted": None, "chat_id": chat_id}
    j["reseed"]["pane_idle_first"] = wait_idle(sid, timeout_s=120, kind=cli)["idle"]
    before, settled = None, False
    settle_deadline = time.monotonic() + 120
    while time.monotonic() < settle_deadline:
        cur = _surfaces(sid, chat_id)
        if cur == before:
            settled = True
            break
        before = cur
        time.sleep(11)
    j["reseed"]["settled_before_restart"] = settled
    try:
        subprocess.run([sys.executable, str(_PKG_DIR.parent / "suitectl.py"), "restart",
                        "observatory"], capture_output=True, text=True, timeout=180, check=True)
        for _ in range(40):
            try:
                _call(f"{OBS}/api/health", timeout=5)
                break
            except Exception:                                           # noqa: BLE001
                time.sleep(2)
        j["reseed"]["restarted"] = True
    except Exception as exc:                                            # noqa: BLE001
        j["reseed"]["restarted"] = False
        j["reseed"]["error"] = str(exc)
    if j["reseed"]["restarted"]:
        after, resettled = None, False
        redeadline = time.monotonic() + 120
        while time.monotonic() < redeadline:
            cur = _surfaces(sid, chat_id)
            if cur == after:
                resettled = True
                break
            after = cur
            time.sleep(11)
        j["reseed"]["settled_after_restart"] = resettled
        conclusive = bool(settled and resettled and j["reseed"]["pane_idle_first"])
        j["reseed"]["conclusive"] = conclusive
        j["reseed"]["identical_after_restart"] = (before == after) if conclusive else None
        if before != after:
            j["reseed"]["differing_surfaces"] = sorted(
                k for k in set(before) | set(after)
                if json.dumps(before.get(k), sort_keys=True, default=str)
                != json.dumps(after.get(k), sort_keys=True, default=str))
        j["reseed"]["before_counts"] = _surface_counts(before)
        j["reseed"]["after_counts"] = _surface_counts(after)
    check_deadline("journey:reseed")

    # 8 IS NOT HERE ON PURPOSE — see `_journey_close`. Closing the pane at this point left the
    # parity read, the input_log read and the whole re-sweep measuring a DEAD pane: the first run
    # of this came back `resweep: False` and `closed_session_turns: 0`, and both were my ordering,
    # not the product. Close is the last thing that happens to a pane, so it runs last.


def _journey_close(sid: str, result: dict) -> None:
    """Item 8a's close/reopen leg — run AFTER every live surface has been read.

    "Reopen" is the READ side: once the pane is gone its transcript must still render from the
    durable store, which is the only way a closed session is ever looked at. Closing before the
    other surfaces were read measured a dead pane and produced two false negatives.
    """
    j = result.setdefault("journey", {})
    j["close"] = {}
    try:
        _call(f"{PTYD}/sessions/{sid}", method="DELETE", timeout=30)
        j["close"]["closed"] = True
    except Exception as exc:                                            # noqa: BLE001
        j["close"]["closed"] = False
        j["close"]["error"] = str(exc)
        return
    result["closed_by_journey"] = True
    time.sleep(5)
    # THE CLOSED-SESSION SURFACE RETURNS A MANIFEST, NOT TURNS — `{ok, session_id, chat_ids,
    # kinds:{chat,code,tool}, kind_files, sendbox, topic}`. Reading it for `turns` reported None and
    # looked like the surface was empty; it was my key guess. What it actually answers is better
    # for 8a than a turn count: after the pane is gone, does the session still know it has all
    # THREE axes? That is contract item 3's clean split seen from the closed side.
    try:
        man = _call(f"{OBS}/api/closed/session_history/{sid}", timeout=45)
        j["close"]["manifest_ok"] = bool(man.get("ok"))
        j["close"]["chat_ids"] = man.get("chat_ids")
        j["close"]["kinds"] = man.get("kinds")
        j["close"]["kind_files"] = man.get("kind_files")
        j["close"]["chat_id_matches"] = result.get("chat_id") in (man.get("chat_ids") or [])
    except Exception as exc:                                            # noqa: BLE001
        j["close"]["manifest_error"] = str(exc)
    try:
        body = _call(f"{OBS}/api/chat_history/{result.get('chat_id')}", timeout=45)
        turns = body.get("turns_detail")
        n = len(turns) if isinstance(turns, list) else body.get("turns")
        j["close"]["chat_after_close_turns"] = n
    except Exception as exc:                                            # noqa: BLE001
        j["close"]["chat_after_close_error"] = str(exc)
    j["close"]["renders_after_close"] = bool(j["close"].get("chat_after_close_turns"))


#: Fields every one of these envelopes carries that change on EVERY read. Excluded by name, because
#: a reseed check that compares whole API responses can never return True and therefore says
#: nothing: two reads 3 s apart with NO restart at all already differ on `generated_at`. Same shape
#: as the re-sweep gate that compared whole JSON — a check that cannot pass is as useless as one
#: that cannot fail.
_VOLATILE = ("generated_at", "now")


def _durable(body):
    """`body` with the per-read fields stripped, recursively."""
    if isinstance(body, dict):
        return {k: _durable(v) for k, v in body.items() if k not in _VOLATILE}
    if isinstance(body, list):
        return [_durable(v) for v in body]
    return body


def _surfaces(sid: str, chat_id: str | None = None) -> dict:
    """The DURABLE content of every machine-readable surface for one pane. Never raises.

    This is what reload/reseed is a question about: after the observatory rebuilds its per-chat
    state from disk, does it still say the same thing? Timestamps of the reply are not that.
    """
    urls = [("tool_calls", f"{OBS}/api/pane/{sid}/tool_calls"),
            ("code_history", f"{OBS}/api/pane/{sid}/code_history"),
            ("consumer_state", f"{OBS}/api/chat_history/consumer_state")]
    if chat_id:
        urls.append(("chat", f"{OBS}/api/chat_history/{chat_id}"))
    out: dict = {}
    for key, url in urls:
        try:
            out[key] = _durable(_call(url, timeout=45))
        except Exception as exc:                                        # noqa: BLE001
            out[key] = {"error": str(exc)}
    return out


def _surface_counts(surfaces: dict) -> dict:
    tc = surfaces.get("tool_calls") or {}
    ch = surfaces.get("code_history") or {}
    return {"tool_calls": len(tc.get("calls") or []),
            "code_history_bytes": len(ch.get("markdown") or "")}


def run_cli(cli: str, out_dir: Path) -> dict:
    result: dict = {"cli": cli, "started_at": datetime.now().isoformat(timespec="seconds")}
    result.update(_binary_identity(cli))
    if not result["resolved_path"]:
        result["status"] = "BLOCKED"
        result["blocked_reason"] = (
            f"binary {result['binary']!r} (spawn argv {result['spawn_argv']}) does not resolve "
            f"on PATH and is not an existing file")
        return result
    # THE PRODUCTION AUTONOMOUS CREW SPAWN — operator correction 2026-08-11, corrected again
    # after the first attempt landed on the neighbouring seam. A hosted V2 crew role is
    # `crew/service.py::_spawn_role -> actions.spawn_crew_agent(runtime, cwd=<the crew's
    # worktree>)`, which execs `config.CREW_RUNTIMES[runtime]` — the AUTONOMOUS argv, each
    # CLI's own auto-accept flag — under `config.CREW_RUNTIME_POLICY`, whose sandbox decision
    # is False for all eight hosted runtimes, with the generous `_agent_env()` and HOME
    # inherited (PROVEN required — codex exits under a minimal env), production geometry, and
    # the bare runtime name as the label. `spawn_agent_pane` is the UI "+" button's INTERACTIVE
    # path (`config.AGENT_ARGV`, still permission-prompting); actions.py documents the two as
    # distinct, so a matrix driven through it would not be evidence about crews at all.
    #
    # The label stays the bare runtime name: `store._runtime_of` falls back to
    # basename(command or label), so the pane must be indistinguishable from an ordinary crew
    # pane to everything downstream — which is the point of driving the real product.
    #
    # AND THE CWD IS THIS RUN'S OWN TRAIN WORKTREE, not a /tmp scratch: "runs in the assigned
    # worktree" is half of what the correction says, and a CLI booted in an empty folder has no
    # repo, no project instructions and no state — a different measurement wearing the same name.
    workdir = Path(CWD_OVERRIDE) if CWD_OVERRIDE else ASSIGNED_WORKTREE
    policy = config.CREW_RUNTIME_POLICY.get(cli, {})
    # PANE-LOCAL FLAGS, through the crew seam's own `extra_args` — never a config edit. The seam
    # exists for exactly this (its docstring: "a pane that must run under a config the OPERATOR's
    # own config deliberately turns off, without touching that config"; the conveyor's codex
    # pre-flight is the precedent). A leg that needs one is a DEVIATION from the bare production
    # argv, so it is named in the row, with its reason, rather than quietly appended.
    extra = list(EXTRA_ARGS.get(cli) or ())
    result["spawn"] = {
        "path": ("observatory.actions.spawn_crew_agent (the production autonomous crew seam "
                 "-> ptyd /sessions)"),
        "argv": result["spawn_argv"], "resolved_argv": config.crew_runtime_argv(cli) + extra,
        "extra_args": extra, "extra_args_reason": EXTRA_ARGS_REASON.get(cli) or None,
        "cwd": str(workdir), "cwd_is_assigned_worktree": Path(workdir) == ASSIGNED_WORKTREE,
        "label": cli,
        "sandbox": bool(policy.get("sandbox", False)),
        "policy": dict(policy) or "absent from CREW_RUNTIME_POLICY — fail-open sandbox:False",
        "home": "inherited — the operator's normal HOME, like V1",
        "credentials": "the operator's normal credential locations, like V1",
        "confinement": "NONE — direct PTY process, by operator direction 2026-08-11",
    }
    if result["spawn"]["sandbox"]:
        # Only the local wavefront soldier is jailed, and it is not one of the eight. If that
        # ever changes, the leg must not quietly measure a jailed pane and call it direct.
        result["status"] = "BLOCKED"
        result["blocked_reason"] = (
            f"CREW_RUNTIME_POLICY[{cli!r}] is sandbox:True — the card requires the direct "
            f"path for all eight hosted runtimes")
        return result
    result["worktree_before"] = _worktree_status(workdir)
    result["leg_artifact_cleared"] = _clear_leg_artifact(workdir)
    spawn = spawn_crew_agent(runtime=cli, cwd=str(workdir), extra_args=extra or None)
    if not spawn.get("ok"):
        result["status"] = "BLOCKED"
        result["blocked_reason"] = f"spawn refused: {spawn!r}"
        return result
    sid = spawn.get("pane_id") or spawn.get("output")
    if not sid:
        result["status"] = "BLOCKED"
        result["blocked_reason"] = f"spawn returned {spawn!r}"
        return result
    result["pane_id"] = sid
    # The journey adds four working steps and a service restart on top of the smoke stages,
    # so it gets its own ceiling. Reusing the smoke ceiling would convert healthy journey
    # rows into BLOCKED at the story, which is the failure mode the ceiling exists to avoid.
    budget_s = (JOURNEY_DEADLINE_S_BY_CLI.get(cli, JOURNEY_DEADLINE_S)
                if JOURNEY else CLI_DEADLINE_S)
    deadline = time.monotonic() + budget_s

    def _check_deadline(stage: str) -> None:
        if time.monotonic() > deadline:
            # Name the budget that actually applied — the journey's ceiling is not the smoke
            # ceiling, and a timeout that quotes the wrong number reads as the wrong defect.
            raise TimeoutError(f"exceeded {budget_s}s at stage {stage!r}")

    try:
        time.sleep(BOOT_S.get(cli, DEFAULT_BOOT_S))
        _check_deadline("boot")
        _call(f"{PTYD}/sessions/{sid}/resize", {"cols": 122, "rows": 43})
        time.sleep(1.5)
        sess = next(s for s in _call(f"{PTYD}/sessions")["sessions"] if s["id"] == sid)
        result["geometry"] = f'{sess["cols"]}x{sess["rows"]}'
        result["pid"] = sess["pid"]
        result["alive_after_boot"] = sess["alive"]

        # kimi-code's "Migrate from kimi-cli" dialog, when it appears, is a boot MODAL that must
        # be dismissed BEFORE the trust-menu confirm below: the two stack, and a trust confirm
        # aimed at the menu behind the modal types into the modal. Under the direct spawn the
        # pane sees the operator's REAL home, so the dialog only appears when the operator's own
        # state would show it — this stays as the measured fallback: `esc` is the dialog's
        # own "Ask me later" deferral (NOT "Migrate now", which runs a migration in the pane's
        # cwd, and not "Never ask again", which writes state).
        if cli == "kimi" and "Migrate from kimi-cli" in _snapshot(sid):
            _type(sid, "\x1b")
            time.sleep(2)
            result["kimi_migration_dialog_dismissed"] = True
        _check_deadline("kimi_migration_dialog")

        # ANSWER THE BOOT TRUST MENU, for EVERY runtime, before anything is typed at this pane.
        #
        # THIS DRIVER WAS THE ONLY PANE-DRIVER IN THE TREE WITHOUT IT. `cli_shape_rig.py:600`,
        # `validate_ingress_live.py:213` and `validate_pane_streams.py:1332` all call it, and the
        # conveyor's own transport calls it from ITS `wait_ready` at `panes.py:811`. The function's
        # docstring names this exact defect with run ids from a month before this run opened —
        # "CLIs boot into a trust-this-folder menu that reads as IDLE ... else the setup/brief get
        # typed into the menu (antigravity: runs 2026-07-07_0004/5; codex: run 2026-07-11_0002 —
        # its NUMBERED menu ate the bootstrap's digits and QUIT)" — which is item 8a's antigravity
        # row, diagnosed here across three passes and already solved over there.
        #
        # IT ANSWERS; `wait_ready` BELOW ONLY REFUSES. Two different jobs, and 8a needs both: this
        # clears a menu that is legitimately in the way, while the gate in `_step` catches anything
        # still swallowing keystrokes afterwards. And it selects the affirmative BY ROW because a
        # bare Enter can land on the DECLINE row and quit the CLI — claude asks twice, with the
        # second menu INVERTED, which is a hazard `wait_ready` knows nothing about.
        try:
            from conveyor_engine import panes as _panes
            result["trust_confirmed"] = bool(_panes._confirm_trust(sid))
        except Exception as exc:                                        # noqa: BLE001
            result["trust_confirmed"] = f"raised: {exc!r}"
        _check_deadline("trust_confirm")

        # 1. SEND BOX — one ordinary turn
        _call(f"{OBS}/api/pane/{sid}/send",
              {"pane_id": sid, "text": f"say SBOX_{cli}_4417", "enter": True}, timeout=45)
        time.sleep(SETTLE_S)
        _check_deadline("sendbox")
        # 2. DIRECT TERMINAL — the SAME text twice: two turns, two seqs
        for _ in range(2):
            _type(sid, f"say REPEAT_{cli}_4417")
            time.sleep(0.7)
            _type(sid, "\r")
            time.sleep(SETTLE_S)
            _check_deadline("repeat")
        # 3. MULTILINE via bracketed paste — one turn, newline intact
        _type(sid, "\x1b[200~" + PASTE_TEXT + "\x1b[201~")
        time.sleep(0.8)
        _type(sid, "\r")
        time.sleep(SETTLE_S)
        _check_deadline("multiline")
        # 4. MODIFIED ENTER — positive control first, then the ESC CR probe. The deadline check
        # is handed IN so the control gets its own named checkpoint: a CLI that burns the ceiling
        # inside stage 4 must be BLOCKED at the step that burned it, not blamed on the next one.
        _modified_enter(sid, result, _check_deadline, kind=cli)
        _check_deadline("modified_enter")

        # 5-8. THE JOURNEY (acceptance item 8a). Opt-in, because stages 1-4 are the SMOKE matrix
        # and the card is explicit that the smoke matrix cannot satisfy COMPLETE: no tool call, no
        # code change, no reload/reseed, no close/reopen. These are those, on the direct
        # production spawn the driver now shares with the crews (operator correction 2026-08-11).
        if JOURNEY:
            _journey(cli, sid, result, _check_deadline)

        log = _input_log(sid)
        result["input_log"] = {
            "seq": log["seq"], "first_seq": log["first_seq"], "gap": log["gap"],
            "session_started_at": log.get("session_started_at"),
            "events": [{"seq": e["seq"], "source": e["source"], "text": e.get("text"),
                        "submitted_at": e.get("at"),
                        "modified_enters": e.get("modified_enters"), "mixed": e.get("mixed")}
                       for e in log["events"]],
        }
        result["consumer_state"] = _call(f"{OBS}/api/chat_history/consumer_state")

        # 5. PARITY + RESWEEP: the durable chat, read twice with no input between
        listing = _call(f"{OBS}/api/chat_history")
        rows = listing.get("chats") or listing.get("items") or []
        mine = [c for c in rows if sid in json.dumps(c)] or rows
        chat_id = mine[0].get("chat_id") if mine else None
        result["chat_id"] = chat_id
        if chat_id:
            # GATED ON IDLENESS. Reading the durable chat twice while the pane is still
            # streaming answers "did the transcript change", not the card's property ("an
            # unchanged sweep produces zero new durable bytes") — which is why this came back
            # False for every CLI and proved nothing either way.
            resweep_idle = wait_idle(sid, timeout_s=120, kind=cli)
            # AND THEN WAIT FOR THE SWEEP, WHICH IS A DIFFERENT QUIESCENCE. Gating on screen
            # stability alone measured the wrong thing and produced a false NO: the archive loop
            # runs on its own timer (`/api/health` reports poll_s, 10.0 s here) and the comparison
            # window was SETTLE_S = 9 s — SHORTER than one period. So a screen that stopped
            # changing seconds ago can still have unswept content, the next tick lands between the
            # two reads, and the check reports "an unchanged sweep appended bytes" when what it
            # saw was the sweep catching up with input it had already been given. kimi came back
            # NO on exactly that; with the pane gone, two reads of the same chat are identical.
            #
            # The card's property is about the DURABLE side, so the durable side is what has to be
            # quiet before the clock starts, and the window has to exceed one full period or the
            # answer is decided by where in the cycle the read landed.
            sweep_period = float((_call(f"{OBS}/api/health", timeout=10) or {}).get("poll_s") or 10)
            window = max(SETTLE_S, sweep_period * 1.5)
            settled, prev = False, None
            settle_deadline = time.monotonic() + 120
            while time.monotonic() < settle_deadline:
                cur = json.dumps(_call(f"{OBS}/api/chat_history/{chat_id}"))
                if cur == prev:
                    settled = True
                    break
                prev = cur
                time.sleep(sweep_period + 1)
            first = _call(f"{OBS}/api/chat_history/{chat_id}")
            time.sleep(window)
            second = _call(f"{OBS}/api/chat_history/{chat_id}")
            identical = json.dumps(first) == json.dumps(second)
            conclusive = bool(resweep_idle["idle"] and settled)
            result["resweep"] = {
                "pane_idle_first": resweep_idle["idle"],
                "sweep_settled_first": settled,
                "sweep_period_s": sweep_period,
                "window_s": window,
                "zero_new_durable_bytes": identical if conclusive else None,
                "conclusive": conclusive,
                "note": None if conclusive else
                        ("pane never went quiet — INCONCLUSIVE, not a failure"
                         if not resweep_idle["idle"] else
                         "the durable chat never stopped changing — INCONCLUSIVE, not a failure"),
            }
            result["resweep_zero_new_bytes"] = result["resweep"]["zero_new_durable_bytes"]
            result["axes"] = _axes(sid, chat_id)
            turns = second.get("turns_detail") or []
            result["chat_turns"] = [
                {"role": t.get("role"), "source": t.get("source"),
                 "input_seq": t.get("input_seq"), "text": (t.get("text") or "")[:90]}
                for t in turns]
            result["parity"] = _parity(result)
        if JOURNEY:
            _journey_close(sid, result)
        result["status"] = "RAN"
    except TimeoutError as exc:
        # BLOCKED, with the evidence that says WHY — never a silent skip.
        result["status"] = "BLOCKED"
        result["blocked_reason"] = str(exc)
        try:
            snap = _snapshot(sid)
            result["blocked_evidence"] = {
                "ring_bytes": len(snap), "screen_tail": snap[-600:],
                "input_log": _input_log(sid)}
        except Exception as inner:                                      # noqa: BLE001
            result["blocked_evidence"] = {"snapshot_failed": repr(inner)}
    except Exception as exc:                                            # noqa: BLE001
        result["status"] = "ERROR"
        result["error"] = repr(exc)
    finally:
        try:
            _call(f"{OBS}/api/pane/{sid}/close", {"pane_id": sid}, timeout=30)
            result["pane_closed"] = True
        except Exception as exc:                                        # noqa: BLE001
            result["pane_closed"] = False
            result["close_error"] = repr(exc)
        # THE ESCAPE GATE IS GONE WITH THE LANE IT GRADED. A direct process writes where its
        # credentials allow — that is what "run like V1" means (operator correction
        # 2026-08-11) — so there is nothing to fingerprint and no FAIL to record. What the row
        # keeps is the honest RECORD of the tree it ran in: the worktree's git status before and
        # after, plus whether the journey's own file was left behind (the delete step's real
        # result, and the next leg's starting condition).
        result["worktree_after"] = _worktree_status(workdir)
        result["worktree_status_changed"] = (
            result.get("worktree_after") != result.get("worktree_before"))
        result["leg_artifact_left_behind"] = _leg_artifact_path(workdir).exists()
        result["leg_artifact_removed_after"] = _clear_leg_artifact(workdir)
    return result


def _axes(sid: str, chat_id: str) -> dict:
    """The tool and code axes, read from BOTH the store file and the API that serves it.

    Compared to each other rather than to an expected count. What a CLI does when asked to write a
    file is the CLI's business; what the product must get right is that one chat_id's tool_calls
    JSONL and its API agree, and likewise the code Markdown. Never raises: a missing file is zero,
    which is a legitimate answer for a CLI that used no tools.
    """
    out: dict = {}
    tool_path = Path(config.TOOL_CALLS_DIR) / f"{chat_id}.jsonl"
    code_path = Path(config.CODE_HISTORY_DIR) / f"{chat_id}.md"
    try:
        out["tool_file_records"] = sum(
            1 for ln in tool_path.read_text(encoding="utf-8").splitlines() if ln.strip()
        ) if tool_path.exists() else 0
    except Exception as exc:                                            # noqa: BLE001
        out["tool_file_error"] = str(exc)
        out["tool_file_records"] = None
    try:
        out["code_file_bytes"] = len(code_path.read_text(encoding="utf-8")) if code_path.exists() else 0
    except Exception as exc:                                            # noqa: BLE001
        out["code_file_error"] = str(exc)
        out["code_file_bytes"] = None
    try:
        out["tool_api_calls"] = len((_call(f"{OBS}/api/pane/{sid}/tool_calls", timeout=45)
                                     or {}).get("calls") or [])
    except Exception as exc:                                            # noqa: BLE001
        out["tool_api_error"] = str(exc)
        out["tool_api_calls"] = None
    try:
        out["code_api_bytes"] = len((_call(f"{OBS}/api/pane/{sid}/code_history", timeout=45)
                                     or {}).get("markdown") or "")
    except Exception as exc:                                            # noqa: BLE001
        out["code_api_error"] = str(exc)
        out["code_api_bytes"] = None
    # AGREEMENT AND EXERCISE ARE DIFFERENT ANSWERS, and reporting them as one overstated this row.
    # A CLI that made no tool call gives 0 == 0, which is a comparison with nothing in it — true,
    # and no evidence at all that the axis works. The headline "the axes agree on all eight" was
    # built on two of those. `*_exercised` is the honest denominator; `*_agrees` stays None when
    # there was nothing to compare, so a vacuous pass can never be counted as a live exercise.
    def _cmp(a, b):
        if a is None or b is None:
            return None, False
        return (a == b) if (a or b) else None, bool(a or b)

    out["tool_axis_agrees"], out["tool_axis_exercised"] = _cmp(
        out.get("tool_file_records"), out.get("tool_api_calls"))
    out["code_axis_agrees"], out["code_axis_exercised"] = _cmp(
        out.get("code_file_bytes"), out.get("code_api_bytes"))
    return out


def _parity(result: dict) -> dict:
    """ptyd's ledger against the durable chat, per submitted marker, plus the other axes.

    SURFACE COVERAGE, STATED EXACTLY — the card asks for seven and this is which:

      1 ptyd input_log ................. compared, per seq
      2 chat Markdown (history API) .... compared, per seq
      3 consumer_state ................. recorded
      4 tool JSONL + tool API .......... compared to each other (journey only)
      5 code Markdown + code API ....... compared to each other (journey only)
      6 closed-session rendering ....... exercised after the pane is closed (journey only)
      7 the four Live Sessions PANELS .. NOT claimed. They are browser-rendered; this driver can
                                         reach the APIs behind them and does, which is not the
                                         same thing and is not reported as if it were.

    4 and 5 are compared FILE-against-API rather than to an expected count: what a given CLI
    chooses to do for "create a file" is that CLI's business, and asserting a number would be
    asserting a model's behaviour. What must hold is that the store and the API agree about it.
    """
    ledger = {e["seq"]: e for e in result.get("input_log", {}).get("events", [])}
    chat = {t["input_seq"]: t for t in result.get("chat_turns", [])
            if t["role"] == "user" and t.get("input_seq")}
    missing = sorted(set(ledger) - set(chat))
    extra = sorted(set(chat) - set(ledger))
    mismatched = [
        {"seq": seq, "ledger": ledger[seq]["text"], "chat": chat[seq]["text"],
         "ledger_source": ledger[seq]["source"], "chat_source": chat[seq]["source"]}
        for seq in sorted(set(ledger) & set(chat))
        if " ".join((ledger[seq]["text"] or "").split())[:80]
        != " ".join((chat[seq]["text"] or "").split())[:80]
        or ledger[seq]["source"] != chat[seq]["source"]
    ]
    seqless = [t for t in result.get("chat_turns", [])
               if t["role"] == "user" and not t.get("input_seq")]
    out = {
        "ledger_events": len(ledger), "chat_user_turns_with_seq": len(chat),
        "in_ledger_not_in_chat": missing, "in_chat_not_in_ledger": extra,
        "text_or_source_mismatch": mismatched,
        "seqless_user_turns": [t["text"] for t in seqless],
        "surfaces_compared": ["input_log", "chat_markdown", "consumer_state"],
    }
    axes = result.get("axes") or {}
    if axes:
        # THE TOOL AND CODE AXES, file against API. Disagreement here is the clean split (contract
        # item 3) failing on the only path no live run has ever taken.
        out["tool_file_records"] = axes.get("tool_file_records")
        out["tool_api_calls"] = axes.get("tool_api_calls")
        out["code_file_bytes"] = axes.get("code_file_bytes")
        out["code_api_bytes"] = axes.get("code_api_bytes")
        out["tool_axis_agrees"] = axes.get("tool_axis_agrees")
        out["code_axis_agrees"] = axes.get("code_axis_agrees")
        out["tool_axis_exercised"] = axes.get("tool_axis_exercised")
        out["code_axis_exercised"] = axes.get("code_axis_exercised")
        out["surfaces_compared"] += ["tool_jsonl_vs_api", "code_md_vs_api"]
        if result.get("journey", {}).get("close", {}).get("renders_after_close") is not None:
            out["surfaces_compared"].append("closed_session_render")
    # `is not False` rather than truthiness: an axis nobody exercised is None, and None must not
    # count as a failure OR as a pass — it is simply not part of this verdict.
    out["clean"] = (not missing and not extra and not mismatched and not seqless
                    and axes.get("tool_axis_agrees") is not False
                    and axes.get("code_axis_agrees") is not False)
    return out


def _merge(out_dir: Path, row: dict) -> list:
    """Read the artifact, replace this CLI's row, write it back.

    Both files used to be OVERWRITTEN per invocation, so `--cli x` then `--cli y` left a
    one-row matrix and the run before it was gone. A phase whose deliverable is "the full
    matrix, automated" cannot have an artifact that loses rows.
    """
    path = out_dir / "live_matrix.json"
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(existing, list):
            existing = []
    except Exception:                                                   # noqa: BLE001
        existing = []
    merged = [r for r in existing if r.get("cli") != row.get("cli")] + [row]
    merged.sort(key=lambda r: list(REQUIRED_CLIS).index(r["cli"])
                if r.get("cli") in REQUIRED_CLIS else 99)
    path.write_text(json.dumps(merged, indent=2), encoding="utf-8")
    return merged


def _journey_steps_done(steps: list) -> int:
    """Count a journey step as done only when it was SENT and went idle.

    A step the readiness gate refused records `went_idle` from the refusal itself — a modal
    dialog is perfectly stable, so quiet says nothing about the turn — and antigravity's
    2026-08-09 row rendered "4/4" with all four steps refused at its login menu: the exact
    "went_idle: true read as a clean turn" the step record's own docstring says it exists to
    prevent. `sent` is absent on artefacts written before the gate existed, when every step
    sent by construction, so only an explicit `sent: False` knocks a step out.

    A step that ended on an approval menu the driver REFUSED (`menu_declined`) went idle on
    the menu, not on the work — same hollowness, one gate later.
    """
    return sum(1 for st in steps
               if st.get("went_idle") and st.get("sent", True) and not st.get("menu_declined"))


def report(results: list, out_dir: Path) -> str:
    lines = [
        "# Live matrix — eight CLIs through V2",
        "",
        f"Generated {datetime.now().isoformat(timespec='seconds')} by "
        "`scripts/live_matrix.py`. Every row is a fresh throwaway pane at 122x43, driven",
        "through this checkout's own suite and closed by the driver.",
        "",
        "## Modified Enter (acceptance item 8) — the direct terminal only",
        "",
        "The send box **cannot** produce a modified Enter (`_ALLOWED_KEYS` in `actions.py` has no",
        "such key), so its cell is **N/A** — not tested, and never 'passed'.",
        "",
        "| CLI | version | geometry | Alt-Enter | why | parity | re-sweep zero new bytes "
        "| journey steps completed |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        me = (r.get("modified_enter") or {}).get("direct_terminal") or {}
        rs = r.get("resweep") or {}
        # THE JOURNEY'S STEP COMPLETION BELONGS IN THE TABLE. `went_idle` was recorded per step
        # from the first version and dropped between the driver and the report, so grok's row —
        # two of four steps timed out at 150 s — read exactly like a clean run. If a run bounds its
        # own coverage the report says so; that rule is already on this card and this is it.
        steps = (r.get("journey") or {}).get("steps") or []
        resweep = ("INCONCLUSIVE (pane never idle)" if rs.get("conclusive") is False
                   else {True: "yes", False: "**NO**", None: "-"}.get(
                       rs.get("zero_new_durable_bytes"), "-"))
        parity = ("CLEAN" if (r.get("parity") or {}).get("clean")
                  else ("DIVERGENT" if r.get("parity") else "-"))
        # A control failure must be VISIBLE in the summary table. "UNDETERMINED" alone reads as
        # "the CLI was ambiguous"; this row's CLI was never measured, because the instrument was
        # not shown to work on it.
        verdict = me.get("verdict", r.get("status", "-"))
        if me.get("undetermined_reason") == "positive_control_failed":
            verdict = "UNDETERMINED (no positive control)"
        done = _journey_steps_done(steps)
        journey_cell = (f"**{done}/{len(steps)}**" if steps and done < len(steps)
                        else (f"{done}/{len(steps)}" if steps else "-"))
        lines.append(
            f"| {r['cli']} | {(r.get('version') or '-')[:30]} | {r.get('geometry', '-')} "
            f"| {verdict} | {(me.get('why') or '-')[:60]} "
            f"| {parity} | {resweep} | {journey_cell} |")
    # ── THE 8a JOURNEY TABLE, GENERATED. It was hand-transcribed from the JSON into the
    # deliverable, which is the same mechanism that lost `went_idle` in the first place: the
    # driver records it, a human copies a subset, the subset is what anyone reads. A column the
    # renderer protects is worth nothing if the table on the page is not the one it renders.
    if any((r.get("journey") or {}).get("steps") for r in results):
        lines += ["", "## The journey (acceptance item 8a)", "",
                  "`tool f/api · code f/api` is **not exercised** when a CLI made no tool call and "
                  "wrote no code: 0 == 0 is a comparison with nothing in it, never a pass.",
                  "",
                  "| CLI | journey steps | tool f/api · code f/api | reseed identical "
                  "| renders after close | seq-less | parity |",
                  "|---|---|---|---|---|---|---|"]
        for r in results:
            j = r.get("journey") or {}
            st = j.get("steps") or []
            if not st:
                continue
            a = r.get("axes") or {}
            p_ = r.get("parity") or {}
            done = _journey_steps_done(st)
            steps = f"{done}/{len(st)}" if done == len(st) else f"**{done}/{len(st)}**"
            # DERIVE FROM THE COUNTS, don't trust the flag to be there. `*_axis_exercised` was
            # added after these artifacts were written, so reading it alone rendered every stored
            # row as "not exercised" — including claude's 3/3 · 202/202. A renderer that reports
            # LESS than the data says is still a renderer that lies; the counts are the source of
            # truth and the flag is a convenience.
            # ALL FOUR COUNTS, not the file side alone. The first version of this fallback read
            # only `*_file_*`, so on an OLD artefact — the exact case the fallback exists for —
            # "the file is empty and the API is serving 5 tool calls" rendered as **not
            # exercised**: the same words as "this CLI did nothing", for the single most serious
            # thing this axis can detect, the durable store having lost what the API still
            # returns. Half-applying "the counts are the source of truth" is how a renderer keeps
            # lying quietly.
            exercised = any((a.get("tool_axis_exercised"), a.get("code_axis_exercised"),
                             a.get("tool_file_records"), a.get("code_file_bytes"),
                             a.get("tool_api_calls"), a.get("code_api_bytes")))
            axis = (f"{a.get('tool_file_records')}/{a.get('tool_api_calls')} · "
                    f"{a.get('code_file_bytes')}/{a.get('code_api_bytes')}"
                    if exercised else "**not exercised**")
            reseed = j.get("reseed") or {}
            close = j.get("close") or {}
            lines.append(
                f"| {r['cli']} | {steps} | {axis} "
                f"| {'yes' if reseed.get('identical_after_restart') else '**no**'} "
                f"| {'yes' if close.get('renders_after_close') else '**no**'} "
                f"| {len(p_.get('seqless_user_turns') or [])} "
                f"| {'CLEAN' if p_.get('clean') else '**DIVERGENT**'} |")
        slow = [f"{r['cli']} {_journey_steps_done(r['journey']['steps'])}"
                f"/{len(r['journey']['steps'])}"
                for r in results
                if (r.get("journey") or {}).get("steps")
                and _journey_steps_done(r["journey"]["steps"]) < len(r["journey"]["steps"])]
        if slow:
            lines += ["", f"Rows that did NOT complete every step: {', '.join(slow)} — their "
                      "reseed, close and parity were measured immediately after a pane that had "
                      "not settled or had steps refused, which is where 'both sides quiesced' is "
                      "least certain.", ""]
    lines += ["", "## Per-CLI result", ""]
    for r in results:
        lines.append(f"### {r['cli']} — {r.get('status')}")
        if r.get("status") == "BLOCKED":
            lines += ["", f"**BLOCKED:** {r.get('blocked_reason')}", ""]
            continue
        parity = r.get("parity") or {}
        me = (r.get("modified_enter") or {}).get("direct_terminal") or {}
        control = {True: "yes", False: "**NO** — this row's Alt-Enter cell is NOT a measurement",
                   None: "-"}.get(me.get("positive_control_passed"), "-")
        lines += [
            "",
            f"- binary: `{r.get('resolved_path')}`  argv `{r.get('spawn_argv')}`",
            f"- geometry {r.get('geometry')}, pid {r.get('pid')}",
            f"- positive control (plain CR read as SUBMIT): {control}",
            f"- Alt-Enter: {me.get('verdict', '-')}"
            + (f" ({me['undetermined_reason']})" if me.get("undetermined_reason") else ""),
            f"- input_log: seq={r.get('input_log', {}).get('seq')} "
            f"first_seq={r.get('input_log', {}).get('first_seq')} "
            f"gap={r.get('input_log', {}).get('gap')}",
            f"- unchanged re-read produced zero new durable bytes: "
            f"{r.get('resweep_zero_new_bytes')}",
            f"- parity (input_log vs chat/history API): "
            f"{'CLEAN' if parity.get('clean') else 'DIVERGENT'}",
        ]
        if not parity.get("clean"):
            lines += [
                f"    - in ledger, not in chat: {parity.get('in_ledger_not_in_chat')}",
                f"    - in chat, not in ledger: {parity.get('in_chat_not_in_ledger')}",
                f"    - text/source mismatch: {parity.get('text_or_source_mismatch')}",
                f"    - seq-less user turns (no identity): {parity.get('seqless_user_turns')}",
            ]
        lines.append("")
    body = "\n".join(lines) + "\n"
    (out_dir / "live_matrix_report.md").write_text(body, encoding="utf-8")
    return body


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cli", action="append", choices=sorted(REQUIRED_CLIS))
    ap.add_argument("--out", default="/tmp/live_matrix")
    ap.add_argument("--journey", action="store_true",
                    help="acceptance item 8a: add the story, the create/modify/delete, "
                         "reload/reseed and close, and compare the tool + code axes")
    ap.add_argument("--extra-arg", action="append", default=[], metavar="CLI=FLAG",
                    help="a PANE-LOCAL flag for one CLI, appended by the crew seam's extra_args "
                         "(repeatable; recorded in the row as a deviation)")
    ap.add_argument("--extra-arg-reason", action="append", default=[], metavar="CLI=WHY",
                    help="why that CLI needed a pane-local flag — recorded beside it")
    ap.add_argument("--cwd", default="",
                    help="the worktree each leg is spawned in (default: this run's own "
                         "assigned train worktree — what a crew role gets)")
    args = ap.parse_args(argv)
    global JOURNEY, CWD_OVERRIDE
    JOURNEY = bool(args.journey)
    for spec in args.extra_arg:
        cli, _, flag = str(spec).partition("=")
        if cli not in REQUIRED_CLIS or not flag:
            print(f"FATAL: --extra-arg {spec!r} is not <cli>=<flag>", file=sys.stderr)
            return 2
        EXTRA_ARGS.setdefault(cli, []).extend(flag.split())
    for spec in args.extra_arg_reason:
        cli, _, why = str(spec).partition("=")
        EXTRA_ARGS_REASON[cli] = why
    CWD_OVERRIDE = str(args.cwd or "")
    if CWD_OVERRIDE and not Path(CWD_OVERRIDE).is_dir():
        print(f"FATAL: --cwd {CWD_OVERRIDE!r} is not a directory", file=sys.stderr)
        return 2
    _guard_v2()
    try:
        _call(f"{OBS}/api/health", timeout=5)
        _call(f"{PTYD}/health", timeout=5)
    except Exception as exc:                                            # noqa: BLE001
        print(f"FATAL: this checkout's suite is not up at {OBS} / {PTYD} ({exc})", file=sys.stderr)
        return 2
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list = []
    for cli in (args.cli or list(REQUIRED_CLIS)):
        print(f"[{datetime.now():%H:%M:%S}] {cli} …", flush=True)
        row = run_cli(cli, out_dir)
        results = _merge(out_dir, row)
        print(f"[{datetime.now():%H:%M:%S}] {cli}: {row.get('status')} "
              f"me={(row.get('modified_enter') or {}).get('direct_terminal', {}).get('verdict')} "
              f"parity={'CLEAN' if (row.get('parity') or {}).get('clean') else 'DIVERGENT'} "
              f"resweep={(row.get('resweep') or {}).get('zero_new_durable_bytes')}",
              flush=True)
        report(results, out_dir)
    print(report(results, out_dir))
    blocked = [r["cli"] for r in results if r.get("status") == "BLOCKED"]
    if blocked:
        print(f"BLOCKED (with evidence, never silently skipped): {blocked}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
