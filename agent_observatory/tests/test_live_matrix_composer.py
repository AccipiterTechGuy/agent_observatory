"""The Modified-Enter composer predicate, pinned to the REAL screens of both worlds.

WHY THIS FILE EXISTS. ``scripts/live_matrix.py`` used to answer "did line one leave the composer?"
with a WHOLE-SCREEN substring test — ``ME_LINE_ONE in snapshot``. An audit ran the driver's own
probe with one change, ESC CR replaced by a plain ``\r`` (a keypress every one of these CLIs
unambiguously submits on), and the test answered the SAME WAY IN BOTH WORLDS: ``composer_cleared``
was False after a real submit and False after a real newline. The mechanism is that a submitted
prompt does not leave the screen — it becomes the ECHOED TRANSCRIPT a few rows above the composer,
painted with the same prompt glyph. The consequence was not a wrong number but a MISSING VERDICT:
``SUBMITS_ON_ALT_ENTER`` was unreachable, so all eight rows rested on ``responded`` alone while
the artifact claimed two agreeing signals.

WHAT IS PINNED. The predicate is now scoped to the COMPOSER ROWS (``composer_region`` and friends
in the driver). This file asserts it reads cleared=True in the submit world and cleared=False in
the newline world, asserts the OLD whole-screen test gets those same screens WRONG — so a revert
fails here rather than silently returning to a single-signal verdict — asserts an unlocatable
composer yields ``None`` and never ``False``, and asserts a failed positive control forces
UNDETERMINED whatever the other signals say.

WHERE THE SCREENS CAME FROM. ``/tmp/audit_2026-08-04_0001/poscontrol_claude_submit.json``,
``poscontrol_claude_alt.json`` and ``poscontrol_kimi_submit.json`` — written on 2026-08-04 by the
auditor's ``positive_control.py``, which drove live claude and kimi panes at production geometry
(122x43) through the driver's own probe. Those files are OUTSIDE the repo and will not exist on
another machine, so each screen's ``snapshot_tail_before`` / ``snapshot_tail_after`` string is
embedded verbatim below (they are the 500-byte tails the driver kept at the time; the driver now
keeps ~25 rows). Each literal names the CLI and the world it came from.

NOT CAPTURED, and therefore not claimed: there is no kimi ESC-CR (newline-world) capture. Kimi's
newline world is exercised below from its real BEFORE screen — the composer holding line one,
which is exactly the shape a newline leaves — and from one explicitly SYNTHETIC screen, labelled
as such where it is built.

This file is pure string math: it imports the driver as a module and calls its predicate. It never
touches ptyd, the observatory, or a pane.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_OBS = Path(__file__).resolve().parents[1]

#: ``ME_LINE_ONE`` as it stood when these screens were captured. Pinned as a literal rather than
#: read from the driver: the screens hold this exact text, and if the driver's line one changes
#: the captures do not follow it.
NEEDLE = "reply with only the token QQ4417ZZ"

# ── REAL SCREENS, embedded verbatim (see the module docstring for provenance) ───────────────────

#: claude, SUBMIT world (plain CR), the screen just before the keypress: the composer
#: holds line one.
CLAUDE_SUBMIT_BEFORE = "\n".join([
    '                           │',
    '╰────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────',
    '❯\xa0reply with only the token QQ4417ZZ',
    '──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────',
    '  ⏵⏵ auto mode on (shift+tab to cycle)',
])

#: claude, SUBMIT world, after the plain CR. The composer is EMPTY ('\u276f' alone between
#: the two rules) while the prompt survives higher up as the echoed transcript — the
#: whole screen therefore still contains line one.
CLAUDE_SUBMIT_AFTER = "\n".join([
    '──────────────────────────────────────────────────────────────────────────────────────────────────────────────╯',
    '',
    '',
    '❯ reply with only the token QQ4417ZZ',
    '',
    '● QQ4417ZZ',
    '',
    '✻ Sautéed for 2s',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────',
    '❯',
    '──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────',
    '  ⏵⏵ auto mode on (shift+tab to cycle) · ← 5 agents',
])

#: claude, NEWLINE world (ESC CR), before the keypress.
CLAUDE_ALT_BEFORE = "\n".join([
    '                           │',
    '╰────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────',
    '❯\xa0reply with only the token QQ4417ZZ',
    '──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────',
    '  ⏵⏵ auto mode on (shift+tab to cycle)',
])

#: claude, NEWLINE world, after ESC CR: the composer still holds line one and has GAINED an
#: empty second row (the inserted newline).
CLAUDE_ALT_AFTER = "\n".join([
    '─────────────────────────────╯',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '                                                                                                ctrl+g to edit in VS Code',
    '──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────',
    '❯\xa0reply with only the token QQ4417ZZ',
    '',
    '──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────',
    '  ⏵⏵ auto mode on (shift+tab to cycle)',
])

#: kimi, SUBMIT world (plain CR), before the keypress. Kimi paints a rounded BOX, prompt
#: glyph ASCII '>', no U+2500 rule anywhere — the other shape the predicate must cover.
KIMI_SUBMIT_BEFORE = "\n".join([
    '─────────────────────────────────────────╮',
    ' │ > reply with only the token QQ4417ZZ                                                                                 │',
    ' ╰──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯',
    ' yolo  K3 thinking: high  …/.train-worktrees/2026-08-04_0001/sandbox  train/2026-08-04_0001',
    '                                                                                                       context: 0% (0/1M)',
])

#: kimi, SUBMIT world, after the plain CR: the box is empty. Only a 5-row tail was kept, so
#: the transcript echo that made the driver record False is NOT in this string.
KIMI_SUBMIT_AFTER = "\n".join([
    '───────────╮',
    ' │ >                                                                                                                    │',
    ' ╰──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯',
    ' yolo  K3 thinking: high  …/.train-worktrees/2026-08-04_0001/sandbox  train/2026-08-04_0001     /init: generate AGENTS.md',
    '                                                                                                   context: 3% (20.9k/1M)',
])

#: SYNTHETIC — built here, not captured. KIMI_SUBMIT_AFTER with the echoed prompt restored
#: above the box, which is the shape the driver saw on the full 43-row screen and the only
#: thing that explains its recorded composer_cleared=False for a real kimi submit. The box
#: rows are byte-identical to the captured ones.
KIMI_SUBMIT_AFTER_WITH_ECHO = (
    " > " + NEEDLE + "\n"
    "\n"
    "   QQ4417ZZ\n"
    "\n"
    + KIMI_SUBMIT_AFTER
)


@pytest.fixture(scope="module")
def lm():
    """``scripts/live_matrix.py`` loaded as a module (it is a script, not a package member)."""
    spec = importlib.util.spec_from_file_location(
        "live_matrix_composer", _OBS / "scripts" / "live_matrix.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod           # register BEFORE exec, like the other script tests
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop(spec.name, None)


def _old_whole_screen_cleared(before: str, after: str, needle: str) -> bool:
    """The REVERTED predicate, kept here as the thing being disproved: ``needle in screen`` asked
    of the whole screen, exactly as the driver asked it before this change."""
    return (needle in before) and (needle not in after)


#: What the driver ACTUALLY recorded into each capture, with the whole-screen test, on the full
#: 43-row screen (not the 500-byte tail embedded here). Both submit worlds recorded False — which
#: is the finding: a real submit was not seen as one.
RECORDED_BY_THE_OLD_DRIVER = {
    "claude submit": False,
    "claude alt": False,
    "kimi submit": False,
}


# ── the scoped predicate reads both worlds correctly ───────────────────────────────────────────

@pytest.mark.parametrize("cli, before, after", [
    ("claude", CLAUDE_SUBMIT_BEFORE, CLAUDE_SUBMIT_AFTER),
    ("kimi", KIMI_SUBMIT_BEFORE, KIMI_SUBMIT_AFTER),
], ids=["claude", "kimi"])
def test_submit_world_reads_cleared(lm, cli, before, after):
    """A real submit (plain CR) MUST read cleared=True, or SUBMITS_ON_ALT_ENTER is unreachable."""
    assert lm.composer_holds(before, NEEDLE) is True, (
        f"{cli}: line one was typed and not yet submitted, so the composer must hold it")
    assert lm.composer_holds(after, NEEDLE) is False, (
        f"{cli}: the composer is empty after the submit — the prompt on screen is the transcript "
        f"echo, not the composer: {lm.composer_region(after)!r}")
    assert lm.composer_cleared(before, after, NEEDLE) is True


@pytest.mark.parametrize("cli, before, after, provenance", [
    ("claude", CLAUDE_ALT_BEFORE, CLAUDE_ALT_AFTER, "captured: real ESC CR on a live claude pane"),
    # No kimi ESC-CR capture exists. Its real BEFORE screen IS the newline-world shape (the
    # composer still holding line one), so the pair (before, before) asks the predicate the
    # newline question with two real screens and no invention.
    ("kimi", KIMI_SUBMIT_BEFORE, KIMI_SUBMIT_BEFORE,
     "real BEFORE screen used as the after: the composer still holds line one"),
], ids=["claude", "kimi"])
def test_newline_world_reads_not_cleared(lm, cli, before, after, provenance):
    """A newline MUST read cleared=False — and False here has to be a MEASUREMENT: the region is
    located on both screens and it still holds line one."""
    assert lm.composer_region(after) is not None, provenance
    assert lm.composer_holds(after, NEEDLE) is True
    assert lm.composer_cleared(before, after, NEEDLE) is False


def test_claude_alt_composer_grew_a_second_row(lm):
    """The inserted newline is a SECOND composer row below the anchor — which is why the region
    expands in both directions. A one-row region would miss it."""
    assert lm.composer_region(CLAUDE_ALT_AFTER) == [
        "\u276f\xa0reply with only the token QQ4417ZZ", ""]


# ── the OLD whole-screen test gets these same screens wrong ────────────────────────────────────

def test_old_whole_screen_test_is_wrong_on_the_claude_submit(lm):
    """The finding itself: after a REAL submit the line is still somewhere on screen (the echo),
    so the old test says 'not cleared' about a screen whose composer is empty."""
    assert NEEDLE in CLAUDE_SUBMIT_AFTER, "the echoed transcript keeps line one on screen"
    assert _old_whole_screen_cleared(CLAUDE_SUBMIT_BEFORE, CLAUDE_SUBMIT_AFTER, NEEDLE) is False
    assert lm.composer_cleared(CLAUDE_SUBMIT_BEFORE, CLAUDE_SUBMIT_AFTER, NEEDLE) is True


def test_old_driver_recorded_false_in_both_submit_worlds():
    """What the old predicate actually wrote into the captures, on the FULL screens: False for a
    real claude submit AND a real kimi submit. Documented as data — the computable half of the
    same fact is the test above and the kimi test below."""
    assert RECORDED_BY_THE_OLD_DRIVER["claude submit"] is False
    assert RECORDED_BY_THE_OLD_DRIVER["kimi submit"] is False
    assert RECORDED_BY_THE_OLD_DRIVER["claude alt"] is False       # zero information: same value


def test_old_whole_screen_test_is_wrong_on_a_kimi_submit_with_its_echo(lm):
    """SYNTHETIC SCREEN, and labelled: kimi's real capture kept only a 5-row tail, so the rows
    that made the driver record False for kimi (the prompt echoed into the transcript ABOVE the
    box) are not in the corpus. This screen is that real tail with the echo restored above it —
    the only shape that explains the recorded value. The composer box itself is byte-identical to
    the captured one."""
    assert NEEDLE in KIMI_SUBMIT_AFTER_WITH_ECHO
    assert _old_whole_screen_cleared(
        KIMI_SUBMIT_BEFORE, KIMI_SUBMIT_AFTER_WITH_ECHO, NEEDLE) is False
    # the region found is the captured (empty) box row itself, not the echo above it
    assert lm.composer_region(KIMI_SUBMIT_AFTER_WITH_ECHO) == [
        KIMI_SUBMIT_AFTER.split("\n")[1]]
    assert lm.composer_cleared(KIMI_SUBMIT_BEFORE, KIMI_SUBMIT_AFTER_WITH_ECHO, NEEDLE) is True


# ── unlocatable composer: None, never False ────────────────────────────────────────────────────

@pytest.mark.parametrize("screen, why", [
    ("boot log line\nanother line\nno prompt anywhere", "no prompt glyph at all"),
    ("\u276f reply with only the token QQ4417ZZ" + "\nfiller" * 20,
     "the only prompt row is far above the bottom window — that is transcript, not composer"),
    ("", "empty screen"),
    ("#include <stdio.h>\n>>> not a prompt\n$PATH is not a prompt either",
     "glyphs that are not standalone prompts"),
], ids=["no-prompt", "prompt-above-window", "empty-screen", "near-miss-glyphs"])
def test_unlocatable_composer_is_none(lm, screen, why):
    assert lm.composer_region(screen) is None, why
    assert lm.composer_holds(screen, NEEDLE) is None, why


def test_composer_cleared_never_returns_false_when_unlocatable(lm):
    """False must mean 'I looked at the composer and the line is gone'. If either screen has no
    composer the answer is None — a failed keystroke burst recorded as a measured NEWLINE is
    exactly the false evidence the card's per-CLI exception rule forbids."""
    blind = "no composer here\nnothing at all"
    for before, after in ((blind, CLAUDE_SUBMIT_AFTER), (CLAUDE_SUBMIT_BEFORE, blind),
                          (blind, blind)):
        got = lm.composer_cleared(before, after, NEEDLE)
        assert got is None
        assert got is not False


# ── the verdict: a failed positive control outranks every other signal ─────────────────────────

def _probe(**over):
    probe = {"all_idle": True, "composer_cleared": True, "responded_to_line_one_alone": True}
    probe.update(over)
    return probe


@pytest.mark.parametrize("signals, would_have_been", [
    (_probe(), "SUBMITS_ON_ALT_ENTER"),
    (_probe(composer_cleared=False, responded_to_line_one_alone=False), "NEWLINE"),
    (_probe(composer_cleared=False), "UNDETERMINED (disagreement)"),
    (_probe(all_idle=False), "UNDETERMINED (never idle)"),
    (_probe(composer_cleared=None), "UNDETERMINED (unlocatable)"),
], ids=["would-be-submits", "would-be-newline", "would-be-disagree", "never-idle",
        "unlocatable"])
def test_failed_control_forces_undetermined(lm, signals, would_have_been):
    """An instrument that cannot see a known submit cannot be trusted to report its absence — so
    a control failure is UNDETERMINED even where the probe's own signals agree, and NEVER
    NEWLINE."""
    got = lm._enter_verdict(signals, control_passed=False)
    assert got["verdict"] == "UNDETERMINED", would_have_been
    assert got["undetermined_reason"] == "positive_control_failed"
    assert got["verdict"] != "NEWLINE"
    assert "positive control" in got["why"].lower()


#: BOTH scoped signals certified by this CLI's own control.
_BOTH = {"composer_cleared": True, "responded": True, "ledger_committed": True}
#: The common real case: the control saw the submit (composer + ledger) but `responded` did not
#: fire, so that signal is NOT certified for this CLI and may not vote. Measured live on claude
#: and codex, 2026-08-04.
_CLEARED_ONLY = {"composer_cleared": True, "responded": False, "ledger_committed": True}
#: The mirror case: the composer could not be located, but the token count worked. Measured live
#: on opencode, 2026-08-04. Neither signal is dispensable across the fleet.
_RESPONDED_ONLY = {"composer_cleared": False, "responded": True, "ledger_committed": True}


@pytest.mark.parametrize("signals, certified, verdict, reason", [
    (_probe(), _BOTH, "SUBMITS_ON_ALT_ENTER", None),
    (_probe(composer_cleared=False, responded_to_line_one_alone=False), _BOTH, "NEWLINE", None),
    (_probe(composer_cleared=False), _BOTH, "UNDETERMINED", "signals_disagree"),
    (_probe(all_idle=False), _BOTH, "UNDETERMINED", "pane_never_idle"),
    # Unlocatable composer, but `responded` IS certified for this CLI and reads True: the CLI
    # acted on line one with line two never typed, which is what a submit IS. Deciding on the one
    # readable certified signal is sound; refusing to decide would discard real evidence. The
    # "nothing readable" case is `cleared-only-unlocatable` below.
    (_probe(composer_cleared=None), _BOTH, "SUBMITS_ON_ALT_ENTER", None),
    # With `responded` uncertified, composer_cleared decides ALONE and the disagreement case
    # disappears — the uncertified signal is not allowed to outvote the certified one.
    (_probe(composer_cleared=False), _CLEARED_ONLY, "NEWLINE", None),
    (_probe(composer_cleared=True, responded_to_line_one_alone=False), _CLEARED_ONLY,
     "SUBMITS_ON_ALT_ENTER", None),
    (_probe(composer_cleared=None), _CLEARED_ONLY, "UNDETERMINED", "composer_not_locatable"),
    # opencode, measured live: the composer is NOT locatable but `responded` IS certified, so
    # that signal decides alone. Requiring composer_cleared would report a blind instrument for
    # a CLI whose instrument plainly is not blind.
    (_probe(composer_cleared=None, responded_to_line_one_alone=False), _RESPONDED_ONLY,
     "NEWLINE", None),
    (_probe(composer_cleared=None, responded_to_line_one_alone=True), _RESPONDED_ONLY,
     "SUBMITS_ON_ALT_ENTER", None),
    (_probe(all_idle=False), _CLEARED_ONLY, "UNDETERMINED", "pane_never_idle"),
], ids=["submits", "newline", "disagree", "never-idle", "unlocatable",
        "cleared-only-newline", "cleared-only-submits", "cleared-only-unlocatable",
        "responded-only-newline", "responded-only-submits", "cleared-only-never-idle"])
def test_verdict_with_a_passing_control(lm, signals, certified, verdict, reason):
    """With the control passed, only the signals it CERTIFIED may decide.

    `responded` is a token count over a 43-row viewport, and it failed the control on real CLIs
    for reasons unrelated to Alt-Enter: the composer echo that supplies the "before" count
    disappears on submit, so a reply that has not landed — or that scrolled the echo away — reads
    as no response. Letting an uncertified signal outvote a certified one is how both reverted
    methods produced wrong verdicts, so it is structurally prevented here rather than argued.
    """
    got = lm._enter_verdict(signals, control_passed=True, signals=certified)
    assert (got["verdict"], got["undetermined_reason"]) == (verdict, reason)


def test_an_uncertified_signal_can_never_outvote_a_certified_one(lm):
    """The property behind the table above, stated once so it cannot be parametrised away."""
    probe = _probe(composer_cleared=False, responded_to_line_one_alone=True)
    both = lm._enter_verdict(probe, control_passed=True, signals=_BOTH)
    only = lm._enter_verdict(probe, control_passed=True, signals=_CLEARED_ONLY)
    assert both["verdict"] == "UNDETERMINED" and both["undetermined_reason"] == "signals_disagree"
    assert only["verdict"] == "NEWLINE", (
        "with `responded` uncertified the verdict must follow composer_cleared alone")
    assert "positive control certified" in only["why"]


def test_control_uses_its_own_token(lm):
    """The control submits, so its prompt and answer stay on screen while the ESC CR probe runs.
    A shared token would inflate the probe's own before-count from history."""
    assert lm.CTRL_TOKEN != lm.ME_TOKEN
    assert lm.ME_TOKEN not in lm.CTRL_LINE_ONE
    assert lm.CTRL_TOKEN not in lm.ME_LINE_ONE


# --- the 8a journey table: "exercised" must mean ANY side has content ---------------------------
#
# `report()` renders the journey table, and its `exercised` test decides between real numbers and
# the words **not exercised**. Two versions of it were wrong in the same direction:
#   * reading `*_axis_exercised` alone rendered every artefact written before that field existed as
#     not-exercised, including a row with 3 tool calls and 202 code bytes;
#   * reading the FILE counts alone rendered "file empty, API serving content" as not-exercised —
#     which is the durable store having lost what the API still returns, reported in the same words
#     as a CLI that did nothing.
# Both were caught by rendering stored artefacts rather than by reading the function.

def _journey_row(cli, tool_file, tool_api, code_file, code_api, *, with_flags):
    axes = {"tool_file_records": tool_file, "tool_api_calls": tool_api,
            "code_file_bytes": code_file, "code_api_bytes": code_api}
    if with_flags:                      # an artefact written AFTER *_axis_exercised was added
        axes["tool_axis_exercised"] = bool(tool_file or tool_api)
        axes["code_axis_exercised"] = bool(code_file or code_api)
    return {"cli": cli, "status": "RAN", "axes": axes, "parity": {"clean": True},
            "journey": {"steps": [{"step": "story", "went_idle": True}],
                        "reseed": {"identical_after_restart": True},
                        "close": {"renders_after_close": True}}}


def _axis_cell(lm, rows, cli, tmp_path):
    body = lm.report(rows, tmp_path)
    line = next(l for l in body.splitlines()
                if l.startswith(f"| {cli} |") and ("·" in l or "not exercised" in l))
    return line.split("|")[3].strip()


@pytest.mark.parametrize("with_flags", [True, False], ids=["new_artefact", "old_artefact"])
def test_an_axis_the_API_still_serves_is_never_reported_as_not_exercised(lm, with_flags, tmp_path):
    """The store-lost-content case, on BOTH artefact shapes.

    `file 0 / api 5` is not a quiet row: it is the durable side having lost what the API returns.
    Rendering it as "not exercised" gives the most serious thing this axis can detect the same
    words as a CLI that made no tool call."""
    rows = [_journey_row("t", 0, 5, 0, 0, with_flags=with_flags),
            _journey_row("c", 0, 0, 0, 300, with_flags=with_flags)]
    assert _axis_cell(lm, rows, "t", tmp_path) == "0/5 · 0/0"
    assert _axis_cell(lm, rows, "c", tmp_path) == "0/0 · 0/300"


@pytest.mark.parametrize("with_flags", [True, False], ids=["new_artefact", "old_artefact"])
def test_a_CLI_that_really_did_nothing_still_reads_not_exercised(lm, with_flags, tmp_path):
    """The anti-overreach half: 0 == 0 on every side is a comparison with nothing in it, and must
    never be dressed up as agreement. antigravity and kimi are this row for real."""
    rows = [_journey_row("z", 0, 0, 0, 0, with_flags=with_flags)]
    assert _axis_cell(lm, rows, "z", tmp_path) == "**not exercised**"


def test_real_work_renders_its_counts_on_an_artefact_that_predates_the_flags(lm, tmp_path):
    """The defect that regenerating the page exposed: claude's 3/3 · 202/202 rendered as "not
    exercised" because the artefact was written before `*_axis_exercised` existed."""
    rows = [_journey_row("claude", 3, 3, 202, 202, with_flags=False)]
    assert _axis_cell(lm, rows, "claude", tmp_path) == "3/3 · 202/202"


def test_a_row_that_did_not_finish_every_step_is_named_in_the_report(lm, tmp_path):
    """grok completed 2 of 4 and its row read like a clean run because `went_idle` was recorded by
    the driver and dropped by hand on the way to the page."""
    row = _journey_row("grok", 1, 1, 229, 229, with_flags=False)
    row["journey"]["steps"] = [{"step": "story", "went_idle": True},
                               {"step": "code_create", "went_idle": False},
                               {"step": "code_modify", "went_idle": False},
                               {"step": "code_delete", "went_idle": True}]
    body = lm.report([row], tmp_path)
    # SCOPED TO THE SECTION, because `**2/4**` is printed by BOTH tables and a whole-document
    # substring search cannot tell which one carries it. Un-bolding the 8a table alone left this
    # green; only removing it from BOTH failed, and the probe that "caught" it changed both at
    # once — so its failure was the conjunction and could not be attributed to either. The message
    # said "the table itself" while the check said "somewhere on the page".
    journey = body.split("## The journey (acceptance item 8a)")[-1]
    assert journey != body, "the journey section must exist for this assertion to mean anything"
    assert "**2/4**" in journey, "an incomplete run must be visible in the 8a table itself"
    assert "did NOT complete every step" in body and "grok 2/4" in body


def test_a_row_whose_steps_were_all_REFUSED_does_not_render_as_complete(lm, tmp_path):
    """antigravity 2026-08-09, measured live this run: every journey step refused at the login
    menu — `sent: False`, the pane quiet on a modal — and BOTH tables rendered 4/4: `went_idle:
    true` read as a clean turn, the exact failure the step record's docstring says it exists to
    prevent. A refused step is not a done step. A pre-gate artefact carries no `sent` at all;
    its steps sent by construction, so only an explicit False knocks a step out."""
    row = _journey_row("antigravity", 0, 0, 0, 0, with_flags=True)
    row["journey"]["steps"] = [{"step": s, "went_idle": True, "sent": False}
                               for s in ("story", "code_create", "code_modify", "code_delete")]
    body = lm.report([row], tmp_path)
    journey = body.split("## The journey (acceptance item 8a)")[-1]
    assert journey != body, "the journey section must exist for this assertion to mean anything"
    assert "**0/4**" in journey, "four refusals must not render as a completed journey"
    assert "did NOT complete every step" in body and "antigravity 0/4" in body
    legacy = _journey_row("legacy", 0, 0, 0, 0, with_flags=False)
    legacy["journey"]["steps"] = [{"step": "story", "went_idle": True}]     # no `sent` key
    assert "1/1" in lm.report([legacy], tmp_path), (
        "a pre-gate artefact's steps all sent — the missing key must not read as refused")


def test_the_SMOKE_table_carries_the_journey_column_it_was_given(lm, tmp_path):
    """The claim made when the column was added: "the renderer emits it, so it cannot be dropped
    again". Nothing checked that, and the column is the disclosure's other half — a run made
    without --journey must still show the column, reading `-`, rather than silently losing it."""
    row = _journey_row("plain", 0, 0, 0, 0, with_flags=True)
    row.pop("journey")                      # a smoke run: no journey at all
    body = lm.report([row], tmp_path)
    header = next(l for l in body.splitlines() if l.startswith("| CLI | version |"))
    assert "journey steps completed" in header, header
    # COLUMN COUNT, not `cells[-2]`. Asserting the last-but-one cell reads "-" passes for the
    # WRONG REASON when the journey cell is dropped entirely: the re-sweep cell shifts into that
    # position and also reads "-" on a smoke row. Probed it and the suite stayed green. A row that
    # disagrees with its own header is the actual defect, so that is what is asserted.
    row_line = next(l for l in body.splitlines() if l.startswith("| plain |"))
    assert row_line.count("|") == header.count("|"), (
        f"the row has a different number of columns than the header it sits under:\n"
        f"  header {header}\n  row    {row_line}")
    cells = [c.strip() for c in row_line.split("|")]
    assert cells[-2] == "-", f"a smoke row must read '-' in that column, not vanish: {cells}"


def _failing_row(cli="bad"):
    """A journey row where EVERY column is in its failing state.

    Every other 8a fixture here builds a row where nothing went wrong, which is exactly why none of
    them can see a column that has become a constant. Four of the six data columns — reseed, close,
    seq-less, parity — could each be hardcoded to its happy value with the whole suite green, and
    those four are precisely the ones whose job is to say something went wrong.
    """
    row = _journey_row(cli, 3, 3, 202, 202, with_flags=True)
    row["parity"] = {"clean": False, "seqless_user_turns": ["one", "two"]}
    row["journey"]["reseed"] = {"identical_after_restart": False}
    row["journey"]["close"] = {"renders_after_close": False}
    return row


def _journey_cells(lm, rows, cli, tmp_path):
    body = lm.report(rows, tmp_path)
    journey = body.split("## The journey (acceptance item 8a)")[-1]
    line = next(l for l in journey.splitlines() if l.startswith(f"| {cli} |"))
    return [c.strip() for c in line.split("|")]


def test_every_failing_column_actually_renders_its_failure(lm, tmp_path):
    """The mirror of the clean fixtures, and the reason it is needed:

        parity hardcoded to CLEAN, re-rendered over the eight REAL stored rows, erases
        opencode's and qwen's **DIVERGENT** — the wrapped-prompt seq-less duplicate, the only
        finding this table currently reports — while the seq-less column still reads 1. The page
        would contradict itself and nothing would fail.

    Same shape as the `queued: rescued -> True` finding: a field whose whole purpose is to say
    "this went wrong" can be a constant that says it never does."""
    cells = _journey_cells(lm, [_failing_row()], "bad", tmp_path)
    assert cells[4] == "**no**", f"reseed must report a failed restart: {cells}"
    assert cells[5] == "**no**", f"close must report a transcript that did not render: {cells}"
    assert cells[6] == "2", f"the seq-less count must be the real count: {cells}"
    assert cells[7] == "**DIVERGENT**", f"parity must report divergence: {cells}"


def test_and_the_PASSING_states_are_not_constants_either(lm, tmp_path):
    """The other direction, which an all-failing fixture alone cannot cover.

    A column hardcoded to its FAILING value is just as blind as one hardcoded to its passing value,
    and would sail past the test above. Both fixtures are rendered in one document so neither can
    be satisfied by a constant of any kind."""
    rows = [_failing_row("bad"), _journey_row("good", 3, 3, 202, 202, with_flags=True)]
    good = _journey_cells(lm, rows, "good", tmp_path)
    assert good[4] == "yes" and good[5] == "yes", good
    assert good[6] == "0" and good[7] == "CLEAN", good
    bad = _journey_cells(lm, rows, "bad", tmp_path)
    assert bad[4:8] == ["**no**", "**no**", "2", "**DIVERGENT**"], bad


def _failing_smoke_row(cli="bad"):
    """A SMOKE row where every failure-carrying cell is in its failing state.

    The 8a table got this mirror one commit ago and the smoke table did not — both are rendered by
    the same function, from the same rows, with the same clean-fixture habit behind them, and only
    the table the finding named was fixed. Fourth time on this card that a fix landed on the table
    the finding pointed at and not the one beside it."""
    return {
        "cli": cli, "status": "RAN", "version": "9.9.9", "geometry": "122x43",
        "parity": {"clean": False},
        "resweep": {"conclusive": True, "zero_new_durable_bytes": False},
        "modified_enter": {"direct_terminal": {
            "verdict": "UNDETERMINED", "undetermined_reason": "positive_control_failed",
            "why": "positive control FAILED"}},
    }


def _smoke_cells(lm, rows, cli, tmp_path):
    body = lm.report(rows, tmp_path)
    smoke = body.split("## Per-CLI result")[0]
    line = next(l for l in smoke.splitlines() if l.startswith(f"| {cli} |"))
    return [c.strip() for c in line.split("|")]


def test_the_SMOKE_table_renders_every_failure_it_is_given(lm, tmp_path):
    """The three failure-carrying cells of the smoke table, each of which could be a constant.

    On the REAL stored artefact those constants erase opencode's DIVERGENT, hide both `**NO**` and
    `INCONCLUSIVE (pane never idle)`, and turn antigravity's `UNDETERMINED (no positive control)`
    into a bare `UNDETERMINED`. The last is the worst and the code says why three lines above it:
    "UNDETERMINED" alone reads as "the CLI was ambiguous"; that row's CLI was never measured,
    because the instrument was not shown to work on it."""
    cells = _smoke_cells(lm, [_failing_smoke_row()], "bad", tmp_path)
    assert "no positive control" in cells[4], (
        f"a control failure must stay visible in the verdict cell a reader scans: {cells}")
    assert cells[6] == "DIVERGENT", f"parity must report divergence: {cells}"
    assert cells[7] == "**NO**", f"a re-sweep that appended bytes must say so: {cells}"


def test_and_the_SMOKE_tables_passing_states_are_not_constants_either(lm, tmp_path):
    """The primed direction, which the auditor explicitly did not build and told me not to take
    their three assertions as complete. A cell stuck on its FAILING value passes the test above."""
    good = {"cli": "good", "status": "RAN", "version": "1.0", "geometry": "122x43",
            "parity": {"clean": True},
            "resweep": {"conclusive": True, "zero_new_durable_bytes": True},
            "modified_enter": {"direct_terminal": {"verdict": "NEWLINE", "why": "did not act"}}}
    rows = [_failing_smoke_row("bad"), good]
    g = _smoke_cells(lm, rows, "good", tmp_path)
    assert g[4] == "NEWLINE" and g[6] == "CLEAN" and g[7] == "yes", g
    b = _smoke_cells(lm, rows, "bad", tmp_path)
    assert "no positive control" in b[4] and b[6] == "DIVERGENT" and b[7] == "**NO**", b


def test_the_INCONCLUSIVE_resweep_state_survives_too(lm, tmp_path):
    """`INCONCLUSIVE (pane never idle)` is a third state, not a shade of **NO**, and it exists only
    because the re-sweep gate's own uniform-answer defect made it necessary. A boolean rendering
    would collapse it into one of the other two."""
    row = _failing_smoke_row("incon")
    row["resweep"] = {"conclusive": False, "zero_new_durable_bytes": None}
    cells = _smoke_cells(lm, [row], "incon", tmp_path)
    assert cells[7] == "INCONCLUSIVE (pane never idle)", cells


def test_the_verdict_and_why_cells_carry_what_the_CLI_actually_did(lm, tmp_path):
    """The verdict cell holds acceptance item 8's ENTIRE answer — "no CLI submits on Alt-Enter" —
    and that is the measurement `direct_terminal#7.0/#7.1` was declared unnecessary on. Hardcode it
    to NEWLINE and a CLI that really submits renders as one that did not, with the suite green.

    Latent on today's artefact (7 of 8 rows are genuinely NEWLINE and the 8th is rewritten by the
    control-note branch below it) — which is exactly why a fixture with a SUBMIT row in it is the
    only thing that can see it. Pricing this against an all-NEWLINE artefact reads unchanged and
    says nothing.

    `why` is where antigravity's "positive control FAILED" explanation lives: the column credited
    as the partial mitigation when the verdict cell drops its control note."""
    submits = {"cli": "sub", "status": "RAN", "version": "1.0", "geometry": "122x43",
               "parity": {"clean": True},
               "resweep": {"conclusive": True, "zero_new_durable_bytes": True},
               "modified_enter": {"direct_terminal": {
                   "verdict": "SUBMITS_ON_ALT_ENTER",
                   "why": "the composer cleared and the CLI answered line one"}}}
    newline = {"cli": "nl", "status": "RAN", "version": "1.0", "geometry": "122x43",
               "parity": {"clean": True},
               "resweep": {"conclusive": True, "zero_new_durable_bytes": True},
               "modified_enter": {"direct_terminal": {
                   "verdict": "NEWLINE", "why": "line one is still in the composer"}}}
    rows = [submits, newline]
    s = _smoke_cells(lm, rows, "sub", tmp_path)
    n = _smoke_cells(lm, rows, "nl", tmp_path)
    assert s[4] == "SUBMITS_ON_ALT_ENTER", (
        f"a CLI that submits must not render as one that did not — this cell IS item 8: {s}")
    assert n[4] == "NEWLINE", n
    assert "composer cleared" in s[5], f"the why cell must carry this row's reason: {s}"
    assert "still in the composer" in n[5], n
    assert s[5] != n[5], "two rows with different reasons must not render the same why"


# --- the THIRD rendering surface, and a guard against a fourth appearing uncovered ---------------

def _per_cli_block(lm, rows, cli, tmp_path):
    body = lm.report(rows, tmp_path)
    per = body.split("## Per-CLI result")[-1]
    start = per.index(f"### {cli} —")
    rest = per[start + 1:]
    end = rest.index("\n### ") if "\n### " in rest else len(rest)
    return per[start:start + 1 + end]


def test_the_PER_CLI_block_renders_every_failure_state(lm, tmp_path):
    """`## Per-CLI result` is a third surface emitted by the same function and had NO coverage.

    S1 is the most load-bearing honesty sentence in the whole report: `positive control (plain CR
    read as SUBMIT): **NO** — this row's Alt-Enter cell is NOT a measurement` is the reason
    antigravity's UNDETERMINED is honest rather than convenient. Hardcoded to `yes`, the block
    asserts a measurement that never happened.

    S3 deletes the sub-block carrying `seq-less user turns (no identity): [...]` from opencode and
    qwen — the wrapped-prompt finding's actual EVIDENCE — while the line above still says
    DIVERGENT. The report would name a defect and drop its proof."""
    bad = {"cli": "bad", "status": "RAN", "resolved_path": "/x", "spawn_argv": ["x"],
           "geometry": "122x43", "pid": 1, "resweep_zero_new_bytes": False,
           "input_log": {"seq": 3, "first_seq": 1, "gap": 0},
           "parity": {"clean": False, "in_ledger_not_in_chat": [9],
                      "in_chat_not_in_ledger": [], "text_or_source_mismatch": [],
                      "seqless_user_turns": ["write me roughly 300 words"]},
           "modified_enter": {"direct_terminal": {
               "verdict": "UNDETERMINED", "undetermined_reason": "positive_control_failed",
               "positive_control_passed": False}}}
    good = {"cli": "good", "status": "RAN", "resolved_path": "/y", "spawn_argv": ["y"],
            "geometry": "122x43", "pid": 2, "resweep_zero_new_bytes": True,
            "input_log": {"seq": 3, "first_seq": 1, "gap": 0},
            "parity": {"clean": True},
            "modified_enter": {"direct_terminal": {
                "verdict": "NEWLINE", "positive_control_passed": True}}}
    rows = [bad, good]
    b = _per_cli_block(lm, rows, "bad", tmp_path)
    g = _per_cli_block(lm, rows, "good", tmp_path)

    assert "NOT a measurement" in b, f"S1: a failed positive control must say so:\n{b}"
    assert "positive control (plain CR read as SUBMIT): yes" in g, g
    assert "DIVERGENT" in b and "CLEAN" in g, (b, g)
    assert "seq-less user turns (no identity): ['write me roughly 300 words']" in b, (
        f"S3: a DIVERGENT row must carry its evidence, not just the word:\n{b}")
    assert "seq-less user turns" not in g, "a clean row must not grow a detail block"
    assert "zero new durable bytes: False" in b and "zero new durable bytes: True" in g, (b, g)


#: Every section `report()` emits at depth 1 or 2. Adding one WITHOUT covering it fails the test
#: below. Depth 1 is in here because the renderer really does emit one and the first version of
#: this guard could not see it — see the test's docstring.
_KNOWN_SECTIONS = {
    "# Live matrix — eight CLIs through V2",
    "## Modified Enter (acceptance item 8) — the direct terminal only",
    "## The journey (acceptance item 8a)",
    "## Per-CLI result",
}


def test_no_rendering_surface_appears_without_a_failure_state_guard(lm, tmp_path):
    """THE GENERAL FORM, after four instances of the same defect.

    The 8a table, the smoke table and the per-CLI block are three surfaces emitted by ONE function
    from ONE row, and each was fixed only when a finding named it. The diagnosis every time was the
    fixture habit; the fix every time went to the site. This is the fixture habit made structural:
    a FOURTH surface cannot appear without someone deciding how its failure states are proven.

    IT ONLY SAW `## ` IN ITS FIRST VERSION, which is the same instrument error I had written up two
    passes earlier — a post-splice damage check of `grep -n "^## "` over a file whose deleted
    heading was `^# `, which I called "structurally incapable of seeing" what it was checking for.
    The lesson was correct and did not reach the code written to embody it. This renderer emits
    `# Live matrix …` and `### {cli} — {status}`, so both blind depths were already in use.

    Depths 1-2 are a dumb string set. Depth 3 is pinned to its GENERATOR instead, because per-CLI
    headings vary per row: every `### ` must be derivable from the input rows. Everything else is
    caught by CONSTRUCTION — headings are collected at any depth and whatever no rule claims is a
    failure — so the guard does not need widening again. That third clause exists because the first
    two versions each enumerated the depths they had just been shown and stopped, and a
    depth-limited filter is exactly the guard-you-must-remember-to-update this test opposes."""
    import re
    rows = [_failing_smoke_row("bad"), _failing_row("j")]
    body = lm.report(rows, tmp_path)
    # COLLECT EVERY HEADING AT ANY DEPTH FIRST, then classify — so a depth nobody has thought of
    # lands in `deeper` below instead of matching no filter and being silently unexamined. The two
    # previous versions of this guard each enumerated the depths they had just been shown (`## `,
    # then 1-3) and stopped there, which is the shape the guard exists to prevent.
    headings = {l.rstrip() for l in body.splitlines() if re.match(r"#+ ", l)}
    emitted = {h for h in headings if re.match(r"#{1,2} ", h)}
    new = emitted - _KNOWN_SECTIONS
    assert not new, (
        f"report() grew a section with no failure-state coverage: {sorted(new)}. Add a test that "
        f"renders a failing row beside a good one and asserts this section's cells, then add the "
        f"heading to _KNOWN_SECTIONS. Four surfaces have now had this defect.")
    assert _KNOWN_SECTIONS - emitted == set(), (
        f"a covered section stopped being emitted: {sorted(_KNOWN_SECTIONS - emitted)}")

    # DEPTH 3, closed by its GENERATOR rather than by a list. Per-CLI headings are
    # `### {cli} — {status}` and vary per row, so a flat set cannot pin them — but they have
    # exactly ONE generator, so every `### ` line must be derivable from the rows that went in.
    # A new `### ` surface is not, and fails. This is not modelling the sections; it is refusing
    # to accept a heading nothing in the input could have produced.
    expected = {f"### {r['cli']} — {r.get('status')}" for r in rows}
    depth3 = {h for h in headings if h.startswith("### ")}
    assert depth3 == expected, (
        f"a `### ` heading appeared that no input row generates: {sorted(depth3 - expected)} "
        f"(missing: {sorted(expected - depth3)}). Cover it, then extend this assertion.")

    # ANY OTHER DEPTH AT ALL. Nothing is enumerated here on purpose: whatever the three rules above
    # did not claim is unexamined by construction, and that is the only statement that stays true
    # when someone adds a `#### ` sub-block under a per-CLI entry — which is the LIKELIEST next
    # surface, since those entries are already `### `.
    deeper = headings - emitted - depth3
    assert not deeper, (
        f"a heading at a depth no rule above examines: {sorted(deeper)}. Decide how its failure "
        f"states are proven and extend one of the rules — do not widen the filter and stop again.")


# --- wait_ready: QUIET is not READY ------------------------------------------------------------
#
# Verbatim from V2 ptyd captures taken 2026-08-09, one antigravity pane per screen. The modal is
# what `wait_idle` called idle for the whole 8a row; the input line is what step 2 onward saw.
_MODAL = (
    "Accessing workspace:\n/tmp\n"
    "Do you trust the contents of this project?\n"
    "Antigravity CLI requires permission to read, edit, and execute files here.\n"
    "> Yes, I trust this folder\n  No, exit\n"
    "  ↑/↓ Navigate · enter Confirm\n")
_INPUT_LINE = (
    "      ▄▀▀▄        Antigravity CLI 1.1.11\n"
    "──────────────────────────────────────────\n>\n"
    "──────────────────────────────────────────\n? for shortcuts\n")


def _ready_harness(lm, screens, idle=True):
    """Drive `wait_ready` off a scripted screen sequence. Returns (result, keystrokes).

    THREE snapshots are taken in the accepted path — before, after the probe, after the erase —
    so the sequence has to model the probe APPEARING and then GOING AWAY. The first version of
    this harness returned two screens and could not express either, which is precisely why the
    two defects it was written to cover slipped through it.
    """
    typed = []
    seq = list(screens)
    return (lm.wait_ready("sid", settle_s=0,
                          snapshot=lambda: seq.pop(0) if len(seq) > 1 else seq[0],
                          typer=typed.append,
                          idler=lambda: {"idle": idle}),
            typed)


def test_wait_ready_refuses_a_pane_that_is_QUIET_but_swallowing_keystrokes(lm):
    """The antigravity 8a row, as a decision rather than a post-mortem.

    The modal is byte-stable, so `wait_idle` returns True and the step proceeds — that is what
    happened, four steps running, and the prompt was lost each time with its Enter answering the
    dialog. A stability check cannot see this because a modal IS stable.
    """
    result, typed = _ready_harness(lm, [_MODAL, _MODAL])
    assert result["ready"] is False, "a dialog that swallowed the probe was called ready"
    assert result["idle"] is True, "the premise: idle says yes, which is exactly the problem"
    assert result["echoed"] is False
    assert "dialog or a menu" in result["why"]
    assert typed == [lm._READY_PROBE], (
        f"the probe must not be erased when it never landed, and nothing else may be sent: {typed}")


def test_wait_ready_accepts_an_input_line_and_MEASURES_that_it_took_the_probe_back(lm):
    """Ready is not enough — the pane has to be left as it was found, and that has to be OBSERVED.

    Asserting the keystrokes SENT would be the intent one layer out: the erase reports True just
    as happily if the backspace did nothing. So the third screen shows the probe gone and the
    result is read from that.
    """
    result, typed = _ready_harness(lm, [_INPUT_LINE, _INPUT_LINE + lm._READY_PROBE,
                                        _INPUT_LINE])
    assert result["ready"] is True and result["erased"] is True
    assert typed == [lm._READY_PROBE, lm._READY_ERASE]


def test_a_pane_whose_screen_MOVES_on_its_own_is_not_mistaken_for_an_echo(lm):
    """FINDING: `after != before` is "the screen changed", not "my probe arrived".

    hermes paints a footer clock that ticks every second — `runtime/loops.py:291` records it, and
    it is why hermes alone is excluded from the sweep's activity gate. Its screen differs between
    any two snapshots whether or not the keystroke landed, so a change-only test would have called
    a swallowed keystroke ACCEPTED on one of the eight. The probe has to be VISIBLE.
    """
    ticking_before = _MODAL + "\n  waiting… 18:47:01"
    ticking_after = _MODAL + "\n  waiting… 18:47:02"      # moved, and the probe is nowhere in it
    result, _typed = _ready_harness(lm, [ticking_before, ticking_after])
    assert result["ready"] is False, (
        "a pane that merely MOVED was read as accepting input — the check is on `!=` again "
        "rather than on the probe being present")
    assert result["echoed"] is False


def test_a_probe_that_will_not_come_off_the_screen_REFUSES_rather_than_sends(lm):
    """FINDING: `erased` was a copy of `accepted` — the intent, not the result.

    A stray probe character prepended to the operator's first real prompt is a FABRICATED
    character in a durable turn, which this card ranks second only to deletion. So a pane that
    took the probe and would not give it back is refused: visible and recoverable, rather than a
    silent corruption of the next send.
    """
    result, typed = _ready_harness(
        lm, [_INPUT_LINE, _INPUT_LINE + lm._READY_PROBE,
             _INPUT_LINE + lm._READY_PROBE])                    # erase did nothing
    assert result["echoed"] is True, "premise: the probe did arrive"
    assert result["erased"] is False, "the erase was reported without being measured"
    assert result["ready"] is False, (
        "a pane still carrying the probe was called ready — the next prompt would begin with a "
        "character the operator never typed")
    assert typed == [lm._READY_PROBE, lm._READY_ERASE]


def test_a_pane_that_never_went_QUIET_is_not_judged_at_all(lm):
    """`idle` was captured and reported and gated nothing, so a timed-out `wait_idle` still had
    its probe trusted. On a repainting screen a count delta is as likely to be the repaint."""
    result, _typed = _ready_harness(lm, [_INPUT_LINE, _INPUT_LINE + lm._READY_PROBE],
                                   idle=False)
    assert result["ready"] is False and result["accepted"] is False
    assert "never went quiet" in result["why"]


def test_the_ready_probe_is_a_key_a_MENU_ignores_and_a_TOKEN_prose_does_not_contain(lm):
    """Two properties, both load-bearing.

    A digit or Enter would SELECT something in the dialogs this gate exists to detect —
    antigravity's is a numbered login menu — so the probe would act instead of observing.

    And it must be a token ordinary output does not contain, because BOTH halves of the gate
    count occurrences on a moving screen: with a single ``x`` the erase check asked "are there no
    more x's than before?" of a pane also printing prose, and one incidental ``x`` refused a
    healthy pane (measured live 2026-08-11: qwen's delete step, in an otherwise clean leg).
    """
    assert lm._READY_PROBE.isprintable() and not lm._READY_PROBE.isdigit()
    assert lm._READY_PROBE not in ("\r", "\n", " ")
    assert lm._READY_PROBE.isalpha() and len(lm._READY_PROBE) >= 3
    assert lm._READY_ERASE == "\x7f" * len(lm._READY_PROBE), (
        "the erase must take back EVERY character the probe typed")
    # It may not appear in the CLI chrome/prose this gate reads around.
    for sample in (_MODAL, _INPUT_LINE, "Wrote 2 lines to snake_zq.py",
                   "the lighthouse keeper collected rainwater in six oak barrels"):
        assert lm._READY_PROBE not in sample, sample


def test_wait_ready_is_not_just_wait_idle_wearing_a_new_name(lm):
    """The two must DISAGREE on the screen that caused the defect, or nothing was added."""
    modal, _ = _ready_harness(lm, [_MODAL, _MODAL])
    live, _ = _ready_harness(lm, [_INPUT_LINE, _INPUT_LINE + lm._READY_PROBE,
                                  _INPUT_LINE])
    assert modal["idle"] == live["idle"] is True, "premise: idle cannot separate these"
    assert modal["ready"] != live["ready"], (
        "wait_ready gives the same answer for a modal and an input line, so it is wait_idle "
        "under another name")


# --- the wiring: a gate nothing calls is a gate that does not run -------------------------------

def _driver_source():
    return (_OBS / "scripts" / "live_matrix.py").read_text(encoding="utf-8")


def _func_code(name: str, src: str) -> str:
    """The CODE of a (possibly nested) function — comments and docstrings stripped.

    Asserting on a call SITE rather than only on the callee's own tests is this repo's own answer
    to "a call site was covered only by its own function's tests", which is how item 3 shipped a
    fix covering one of three senders. Prose is stripped so a mention in a comment cannot satisfy
    the assertion — the ninth name-bound check on this card was exactly that.
    """
    import ast as _ast
    tree = _ast.parse(src)
    for node in _ast.walk(tree):
        if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef)) and node.name == name:
            body = list(node.body)
            if (body and isinstance(body[0], _ast.Expr)
                    and isinstance(getattr(body[0], "value", None), _ast.Constant)
                    and isinstance(body[0].value.value, str)):
                body = body[1:]                      # drop the docstring
            return "\n".join(_ast.unparse(stmt) for stmt in body)
    raise AssertionError(f"no function named {name!r} in the driver")


def test_the_journey_step_ASKS_wait_ready_before_it_types(lm):
    """`wait_ready` existed with ZERO production callers — its only caller was its own test.

    A gate nothing calls is a gate that does not run, and `_step` still called `wait_idle`, the
    function whose own docstring says quiet is not ready. So the defect that produced 8a's idle
    floor was live in the code path that produces 8a.

    ORDER IS THE ASSERTION, not presence: asking after typing would be a log line, not a gate.
    """
    code = _func_code("_step", _driver_source())
    assert "wait_ready" in code, "_step does not consult the readiness gate at all"
    assert code.index("wait_ready") < code.index("_type("), (
        "_step types BEFORE it asks whether anything is listening — the prompt is already gone "
        "by the time the gate answers")
    assert "'sent': False" in code or '"sent": False' in code, (
        "a refused step must record that it did not send; `went_idle: true` alone reads as a "
        "clean turn, which is exactly how the antigravity row was misread for four steps")


def test_the_journey_ANSWERS_the_boot_trust_menu_like_its_three_siblings(lm):
    """`wait_ready` REFUSES; it does not ANSWER. 8a needs both.

    `conveyor_engine.panes._confirm_trust` names this defect in its own docstring with run ids
    from a month before this run — antigravity 2026-07-07_0004/5, codex 2026-07-11_0002 whose
    NUMBERED menu ate the bootstrap's digits and quit. `cli_shape_rig`, `validate_ingress_live`
    and `validate_pane_streams` all call it; the conveyor's transport calls it from its own
    `wait_ready`. This driver was the only pane-driver in the tree that did not, and it is the one
    that runs 8a.

    It also handles a hazard the echo probe cannot see: the affirmative is row 1 in the first menu
    and row 2 in a second INVERTED one, so a bare Enter can land on the decline row and QUIT.
    """
    code = _func_code("_run_cli", _driver_source()) if "_run_cli" in _driver_source() else \
        _driver_source()
    assert "_confirm_trust(sid)" in code, (
        "the journey never answers the boot trust menu — the gate will now REFUSE every step "
        "instead of the CLI getting past a dialog that is legitimately in the way")
    assert "trust_confirmed" in code, "the answer is not recorded in the row"


# --- grok's tool-row ticker: a quiet test that could never pass ---------------------------------
#
# Verbatim consecutive rows from the committed grok corpus (tests/fixtures/cli_corpus). While a
# tool call is open grok repaints an elapsed counter every second, so a byte-identical test can
# never be satisfied — measured: ZERO of 39 consecutive corpus pairs are byte-identical.
_TICK_A = "   ⠹ Thinking… 0.2s                                        4.1s ⇣14.7k [stop]"
_TICK_B = "   ⠹ Thinking… 2.3s                                        6.3s ⇣14.7k [stop]"
_BANNER = " 8;2;20;20;20m⠀⣠⣾⠿⠛⠛⠛⠛⢀⡴⠁⠀"       # grok's boot logo, drawn in BRAILLE


def test_groks_elapsed_ticker_is_masked_so_a_quiet_pane_can_actually_read_quiet(lm):
    """The measured cause of grok's 1-of-4 on 8a, and it was never a budget.

    This card carried "grok needs a bigger budget" for several passes. Raising it could not have
    worked: the quiet test compares bytes, and the ticker changes them every second, so the pane
    is never quiet no matter how long anyone waits. `runtime/loops.py:_capture_signature` already
    does exactly this for hermes' footer clock — mask for the SIGNATURE, parse the full capture.
    """
    a, b = "body\n" + _TICK_A, "body\n" + _TICK_B
    assert a != b, "premise: the raw frames differ, which is why wait_idle never settles"
    assert lm.quiet_signature("grok", a) == lm.quiet_signature("grok", b), (
        "two frames differing ONLY in the elapsed ticker still read as different — grok can never "
        "go quiet and its journey steps time out at any budget")


def test_the_mask_is_grok_ONLY_and_every_other_cli_is_byte_for_byte(lm):
    """A per-kind branch, like hermes'. If this widened, another CLI's quiet test would start
    ignoring rows it must not — the cost of a mask is paid by whoever it is applied to."""
    a, b = "body\n" + _TICK_A, "body\n" + _TICK_B
    for kind in ("claude", "codex", "kimi", "qwen", "hermes", "opencode", "antigravity", ""):
        assert lm.quiet_signature(kind, a) == a, f"{kind}'s signature is no longer verbatim"
        assert lm.quiet_signature(kind, a) != lm.quiet_signature(kind, b), (
            f"{kind} inherited grok's mask")


def test_the_mask_does_not_eat_groks_BRAILLE_BOOT_BANNER(lm):
    """MEASURED, and it is why the rule is the elapsed token rather than the spinner glyph.

    grok draws its logo in braille, the same character block as its spinner: a glyph-only mask
    drops 32 rows of which SEVEN are banner art. Requiring a seconds token AND (a spinner or the
    `[stop]` affordance) drops 28, all status, and none of the logo — same settling effect, no
    content eaten. An over-broad mask makes a pane look quiet while it is still painting.
    """
    assert lm.quiet_signature("grok", _BANNER) == _BANNER, "the boot banner was masked away"
    assert _TICK_A not in lm.quiet_signature("grok", _TICK_A), "the ticker survived the mask"


def test_a_real_content_row_still_moves_the_signature(lm):
    """The property the mask must not cost: a pane that is genuinely painting is NOT quiet.

    Masking removes rows, so anything that remains still has to differ — asserted rather than
    assumed, because a mask that swallowed a content row would report an idle pane mid-reply and
    every measurement taken after it would be taken on a moving screen.
    """
    one = "the reply so far\n" + _TICK_A
    two = "the reply so far, extended\n" + _TICK_B
    assert lm.quiet_signature("grok", one) != lm.quiet_signature("grok", two), (
        "a growing reply read as quiet because the mask went too far")


# --- a timeout AFTER the mask must not read like the timeout BEFORE it -------------------------

def _idle_harness(lm, screens, kind="grok", stable_reads=3):
    """Drive `wait_idle` off a scripted screen sequence, no pane, no sleeping.

    ``screens`` may be a LIST or a callable ``n -> frame``. The callable form matters: a list
    that runs out has to return something, and returning its last frame forever makes the pane
    settle — which is the harness inventing the outcome. The first version of this did exactly
    that and reported idle=True for a pane built never to settle.
    """
    calls = {"n": 0}
    make = screens if callable(screens) else (lambda n: screens[min(n, len(screens) - 1)])

    def snap(_sid):
        calls["n"] += 1
        return make(calls["n"] - 1)

    real_snap, real_sleep = lm._snapshot, lm.time.sleep
    lm._snapshot, lm.time.sleep = snap, lambda _s: None
    try:
        return lm.wait_idle("sid", stable_reads=stable_reads, poll_s=0, timeout_s=0.05, kind=kind)
    finally:
        lm._snapshot, lm.time.sleep = real_snap, real_sleep


def test_a_grok_timeout_says_the_MASK_RAN_so_it_is_not_mistaken_for_the_old_failure(lm):
    """THE ZERO-MARGIN RISK, made legible.

    grok's corpus margin is exactly zero: under the mask the longest run of identical signatures
    reaches the `stable_reads` threshold and no further. So a live cadence settling slightly less
    than the corpus times out WITH THE CAUSE ALREADY FIXED — and a bare "pane never went quiet"
    is byte-for-byte the pre-fix message. The next reader re-opens a closed defect.

    The row now carries what separates them: how close it came, and whether the mask removed
    anything at all.
    """
    got = _idle_harness(lm, lambda n: "body %d\n   ⠹ Thinking… %d.0s [stop]" % (n, n))
    assert got["idle"] is False, "premise: an ever-changing body never settles"
    assert got["masked_rows"] > 0, "the mask removed nothing, so the note would be misleading"
    assert "was NOT what kept it moving" in got["note"]
    assert "Longest identical run" in got["note"]


def test_a_timeout_with_NOTHING_masked_says_so_instead(lm):
    """The other half, and the one that keeps the first honest: if no row was masked then a
    repainting status row is not the cause, and saying "the ticker was not it" would be a claim
    about a mask that never ran."""
    got = _idle_harness(lm, lambda n: "frame %d" % n, kind="claude")
    assert got["idle"] is False and got["masked_rows"] == 0
    assert "no rows were masked" in got["note"]


def test_the_timeout_reports_how_CLOSE_it_came(lm):
    """0 and threshold-1 are different diagnoses. A pane that never repeated once is moving
    constantly; one that held for the threshold minus a poll is a cadence problem, which is
    precisely the failure the zero margin predicts."""
    never = _idle_harness(lm, lambda n: "frame %d" % n, kind="claude")
    assert never["best_run"] == 0, "a constantly-moving pane reported a non-zero run"
    # Two identical frames then movement: it holds for exactly one repeat and no more.
    close = _idle_harness(lm, lambda n: "same" if n < 2 else "x %d" % n, kind="claude")
    assert close["best_run"] >= 1, "a pane that repeated once reported no run at all"
    assert close["needed"] >= 1


def test_masked_rows_counts_the_PREDICATE_not_a_line_count_delta(lm):
    """The shape that made 28 and 30 both look defensible, and it is a `splitlines` artifact.

    `len(raw.splitlines()) - len(signature.splitlines())` over-reports by ONE whenever the LAST
    row is masked after an empty row: filtering it leaves a trailing empty element, `"\\n".join`
    ends with a newline, and `.splitlines()` drops that final element — so the delta counts the
    filtered row PLUS a phantom. Frames 36 and 37 of the committed corpus are exactly that shape
    (`⠸ …s` after a blank line), and they are the entire 28-vs-30 gap that two roles recorded and
    neither could place.

    This field's only job is to say whether the mask fired and by how much. A diagnostic whose
    number is not the number it names is worse than no number — and it is operator-facing on a
    timeout, where it will be read against the rule at the top of this file.
    """
    frame = "body\n\n   ⠸ 33s [stop]"                 # ticker LAST, empty row before it
    rows, sig = frame.splitlines(), lm.quiet_signature("grok", frame)
    predicate = sum(1 for l in rows if lm._is_ticking_row(l))
    delta = len(rows) - len(sig.splitlines())
    assert predicate == 1, "premise: exactly one row matches the ticker predicate"
    assert delta == 2, "premise: the delta method over-counts on this shape — that is the artifact"

    got = _idle_harness(lm, lambda n: "body %d\n\n   ⠸ %ds [stop]" % (n, n))
    assert got["idle"] is False
    assert got["masked_rows"] == got["polls"], (
        f"masked_rows {got['masked_rows']} over {got['polls']} polls — one ticker row per frame "
        f"means one per poll, so anything else is the phantom the delta method counts")


# --- the margin is RECORDED, not implied (run 2026-08-10_0002, grok's zero-margin corpus risk) ---

def _idle_harness_margin(lm, screens, margin_polls, kind="grok", stable_reads=3):
    """Same scripted-screen drive as `_idle_harness`, with margin_polls passed through."""
    calls = {"n": 0}
    make = screens if callable(screens) else (lambda n: screens[min(n, len(screens) - 1)])

    def snap(_sid):
        calls["n"] += 1
        return make(calls["n"] - 1)

    real_snap, real_sleep = lm._snapshot, lm.time.sleep
    lm._snapshot, lm.time.sleep = snap, lambda _s: None
    try:
        return lm.wait_idle("sid", stable_reads=stable_reads, poll_s=0, timeout_s=5,
                            kind=kind, margin_polls=margin_polls)
    finally:
        lm._snapshot, lm.time.sleep = real_snap, real_sleep


def test_margin_is_recorded_as_a_number_when_the_run_extends_past_the_threshold(lm):
    """The card's grok requirement: a margin against the live cadence, stated as a number.
    A pane quiet for the threshold and STAYING quiet must report the full observed slack,
    capped by the caller's budget — not a bare 'it passed'."""
    got = _idle_harness_margin(lm, lambda n: "same body", margin_polls=4)
    assert got["idle"] is True
    assert got["margin_observed"] == 4, "the run held for every extra poll the budget bought"
    assert got["margin_polls_cap"] == 4
    assert "margin_broken_by" not in got


def test_margin_zero_is_the_corpus_failure_mode_made_visible(lm):
    """Zero margin — the signature changes on the very first read past the threshold — is the
    committed-corpus behaviour. Recorded as 0, it reads as the risk it is, not as a pass."""
    got = _idle_harness_margin(
        lm, lambda n: "same body" if n < 3 else "body moved %d" % n, margin_polls=4)
    assert got["idle"] is True, "the threshold still cleared; the margin says how far it held"
    assert got["margin_observed"] == 0
    assert got["margin_broken_by"] == "screen changed"


def test_margin_defaults_off_so_the_instruments_contract_is_unchanged(lm):
    got = _idle_harness_margin(lm, lambda n: "same body", margin_polls=0)
    assert got["idle"] is True
    assert "margin_observed" not in got, "a caller that bought no extra reads gets the old shape"
