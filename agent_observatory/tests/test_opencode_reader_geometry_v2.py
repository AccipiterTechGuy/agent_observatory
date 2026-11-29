"""The V2 READERS see an opencode pane — the verifier, the status detector, the echo check.

WHY THIS MODULE EXISTS SEPARATELY FROM ``test_opencode_delivery_geometry``. That one is the V1
card's regression set, ported by behavioural name: it covers the CREW/TRAIN delivery path
(``crew/drive.py``, ``conveyor_engine/panes.py``) and the launch-scoped spawn env, which V2 shares
with V1 line for line. This one covers the surfaces V1 DOES NOT HAVE — the send API's submit
verifier (``observatory/actions._verify_submit``) and the visual-state machine
(``observatory/holo_terminal.PaneState``) — where the identical geometry seam produces its own,
differently-shaped failures.

THE MEASUREMENT THIS PINS (operator, live V2 pair, 2026-08-18 ~10:40). A fresh opencode pane
ACCEPTED a send-box ``hi``: a new session was born in opencode.db at that second carrying
``user: hi`` + ``assistant: Hi!``. ``POST /api/pane/<addr>/send`` answered
``submitted:false, session_echo:false``. Every recent "failed" opencode send re-checked the same
way — the 08-18 08:21 probe and both blocked run-0008 probes on 08-17 — had user+assistant rows in
the store. Delivery was never broken on V2; the readers were blind, because
``config.PANE_VIEW_LINES`` is 30 and opencode centres its composer in a 300-row grid.

Three symptoms, one root, one fix surface (``observatory/pane_composer``):

  * ``submitted:false`` on sends opencode answered — the composer is not in the 30 rows read, so
    ``_split_screen`` finds no border pair, composer evidence is ``None`` forever, and the verdict
    falls through to "no positive session acceptance";
  * the robot stuck on "idle" through a whole streamed reply — the tail hash is computed over 30
    blank rows that never change while the reply streams 150 rows higher;
  * an empty conversation store on the screen lane — same blindness, same rows.

Every test below fails on the pre-fix reader, and the non-opencode half of each claim is pinned
beside it: a bottom-anchored runtime must keep reading EXACTLY the rows it read before.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from observatory import actions, config, holo_terminal, pane_composer

SCREENS = Path(__file__).resolve().parent / "fixtures" / "screens" / "composer"
ROWS = 300


def _screen(name: str) -> str:
    return (SCREENS / f"opencode_composer_300rows_{name}.txt").read_text(encoding="utf-8")


def _tail(screen: str, n: int) -> str:
    return "\n".join(screen.splitlines()[-n:])


@pytest.fixture()
def oc_reads(monkeypatch):
    """Install a capture double that serves one screen and RECORDS every window asked for.

    The ptyd session list is stubbed too, because the window is not a caller's opinion any more:
    ``holo_terminal._state_capture_lines`` resolves it off the pane's own ptyd record — ``None``
    (the complete visible screen) for a runtime that centres its canvas, ``PANE_VIEW_LINES`` for
    everything else — and the verifier reads through that ONE seam.
    """
    def _install(screen: str, *, kind: str = "opencode"):
        asked: list = []

        def _capture(target, *, lines=None, scrollback=None):
            asked.append(lines)
            if lines is None:
                return screen
            n = int(lines)
            return "\n".join(screen.splitlines()[-n:])

        monkeypatch.setattr(holo_terminal, "capture", _capture)
        monkeypatch.setattr(actions.holo_terminal, "capture", _capture)
        monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [
            {"id": "oc-pane", "label": kind, "argv": [f"/usr/bin/{kind or 'bash'}"], "rows": ROWS},
        ])
        return asked
    return _install


# ------------------------------------------------------ (1) the verifier can SEE the composer

def test_the_pre_fix_tail_read_cannot_see_the_opencode_composer():
    """THE MEASURED FALSE VERDICT, reproduced from the fixture rather than described.

    Read the same 30 rows the verifier read before, and the composer box is not among them: no
    border pair, so ``_split_screen`` answers None, composer evidence is inconclusive, and the
    matrix — ledger event present, composer None, no echo — returns exactly the
    ``submitted:false`` the operator captured on a send opencode had already answered."""
    typed = _screen("typed")
    tail = _tail(typed, config.PANE_VIEW_LINES)
    assert "PROBEHEAD" not in tail and pane_composer._OC_LEFT_BORDER not in tail
    assert actions._split_screen(tail, "opencode") is None
    assert actions._submit_verdict(True, None, False, "opencode") == (
        False, "no_positive_session_acceptance")


def test_the_verifier_reads_an_opencode_pane_through_the_state_capture_seam(oc_reads):
    """ONE seam, not two. The window comes from ``holo_terminal._state_capture_lines`` — the same
    function the visual-state machine reads this pane through — and for opencode that is ``None``,
    the complete visible screen. A verifier that answered this a second way is exactly how a pane
    whose STATUS was read at full height had its COMPOSER read at 30 rows."""
    asked = oc_reads(_screen("typed"))
    assert holo_terminal._state_capture_lines("oc-pane") is None
    actions._composer_still_holds("oc-pane", "whatever", "opencode")
    assert asked == [None]


@pytest.mark.parametrize("kind", ["claude", "codex", "qwen", "grok", "hermes", "kimi",
                                  "antigravity", "wavefront", "bash"])
def test_the_verifier_window_is_unchanged_for_every_other_runtime(kind, oc_reads):
    """The whole point of the narrow boundary: a runtime that pins its composer to the bottom of
    the grid must keep reading the rows it reads today — PANE_VIEW_LINES, byte for byte."""
    asked = oc_reads(_screen("typed"), kind=kind)
    assert holo_terminal._state_capture_lines("oc-pane") == config.PANE_VIEW_LINES
    actions._composer_still_holds("oc-pane", "whatever", kind)
    assert asked == [config.PANE_VIEW_LINES]


def test_the_window_is_resolved_ONCE_per_verification(monkeypatch):
    """``_verify_submit`` polls, and the answer cannot change mid-verification: one ptyd lookup,
    reused by every read. A per-read lookup would multiply ptyd traffic by the poll count."""
    calls = []
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions",
                        lambda: calls.append(1) or [
                            {"id": "oc-pane", "label": "opencode", "argv": ["/usr/bin/opencode"]}])
    monkeypatch.setattr(actions.holo_terminal, "capture",
                        lambda *a, **k: _screen("after_submit"))
    monkeypatch.setattr(actions, "_send_bytes", lambda *a, **k: True)
    out = actions._verify_submit("oc-pane", "hi", "observatory_sendbox",
                                 {"input_events": [{"seq": 1}]}, "opencode")
    assert out["submitted"] is True
    assert len(calls) == 1, f"the read window was resolved {len(calls)} times, not once"


def test_a_body_held_in_the_centred_composer_is_reported_HELD(oc_reads):
    """The dangerous direction. A prompt still sitting in the box must never read as delivered."""
    oc_reads(_screen("typed"))
    body = ("PROBEHEAD alpha bravo charlie delta echo foxtrot golf hotel india juliett kilo lima "
            "mike november oscar papa quebec romeo sierra tango uniform victor whiskey xray "
            "yankee zulu PROBETAIL")
    assert actions._composer_still_holds("oc-pane", body, "opencode") is True
    assert actions._submit_verdict(True, False, None, "opencode") == (
        False, "composer_still_holds_message")


def test_a_submitted_body_leaves_the_composer_and_verifies(oc_reads):
    """The same pane after the submit: the box is empty, the message is in the transcript above
    it, and the verdict is submitted — with POSITIVE session evidence, not merely a clear box."""
    oc_reads(_screen("after_submit"))
    briefing = ("You are RS#2 on research crew 2026-08-18_probe. FIRST run "
                "/home/user/agent_observatory_v1/train_runs/probe/bin/rs2 join in your shell, "
                "then read /home/user/agent_observatory_v1/train_runs/probe/briefing_rs2.md and "
                "follow it. Work only in your slot")
    assert actions._composer_still_holds("oc-pane", briefing, "opencode") is False
    assert actions._session_shows_message("oc-pane", briefing, "opencode") is True
    assert actions._submit_verdict(True, True, True, "opencode") == (
        True, "positive_session_acceptance")


def test_a_submitted_prompt_in_the_transcript_is_not_a_live_composer(oc_reads):
    """opencode keeps every submitted message on screen in the SAME gutter it draws the composer
    in. Widening the window without locating the box would make that copy read as a prompt that
    never left, which is how the next prompt of the same text gets answered with a bare Enter."""
    screen = _screen("after_submit")
    transcript, composer, _footer = actions._split_screen(screen, "opencode")
    assert "You are RS#2" in transcript
    assert "You are RS#2" not in composer
    assert actions._logical_composer_lines(composer, "opencode") == []


def test_an_active_turn_is_positive_acceptance_for_opencode(oc_reads):
    """opencode's busy footer reads ``esc interrupt`` — no "to" — and it is painted BELOW the
    composer box, in the footer region. A streaming reply may have scrolled the echo away; the
    running turn is the evidence that survives."""
    screen = _screen("after_submit")
    _t, _c, footer = actions._split_screen(screen, "opencode")
    assert "esc interrupt" in footer
    oc_reads(screen)
    assert actions._session_shows_message("oc-pane", "nothing like this ever sent",
                                          "opencode") is True


def test_an_assistant_sentence_is_not_acceptance_evidence():
    """A complete recognized USER row only. Assistant prose lives in opencode's un-guttered
    indent, so it is never yielded — and even a guttered row must MATCH the message whole."""
    transcript = "\n".join([
        "     the word hi appears in this assistant sentence",
        "  ┃  hi",
        "     hi again, says the model",
    ])
    rows = list(actions._echo_rows(transcript, "opencode"))
    assert rows == ["hi"]
    assert actions._message_matches_region("hi", rows, anchored=True) is True
    assert actions._message_matches_region(
        "hi", ["the word hi appears in this assistant sentence"], anchored=True) is False


# --------------------------------------------------- (2) the composer BODY, peeled by structure

def _box(*rows: str) -> str:
    return "\n".join(rows)


RULE = "╹" + "▀" * 78


def test_the_box_status_row_is_dropped_only_when_it_is_separated_from_the_body():
    """opencode draws its model/agent status INSIDE the composer box, under a BLANK gutter row.
    That separation is the discriminator — not the words in it. A body that runs right down to
    the bottom of the box keeps every row it has."""
    separated = _box("┃", "┃  hi", "┃", "┃  Build · MiniMax-M3 MiniMax (minimax.io) · thinking",
                     RULE)
    assert pane_composer.oc_body_lines(separated) == ["hi"]
    unseparated = _box("┃", "┃  hi", "┃  and a second line the operator typed", RULE)
    assert pane_composer.oc_body_lines(unseparated) == [
        "hi", "and a second line the operator typed"]


def test_the_body_peel_is_not_keyed_on_one_providers_words():
    """THE LESSON THIS REPOSITORY ALREADY PAID FOR (``opencode_screen._composer_rows``): a
    composer rule keyed on ``Build · MiniMax`` / ``minimax.io`` walked straight past the same box
    under another provider, with the whole suite green. Same box, different provider, same answer."""
    minimax = _box("┃", "┃  hi", "┃", "┃  Build · MiniMax-M3 MiniMax (minimax.io) · thinking", RULE)
    openai = _box("┃", "┃  hi", "┃", "┃  Build · gpt-5 OpenAI (openai.com) · thinking", RULE)
    assert pane_composer.oc_body_lines(openai) == pane_composer.oc_body_lines(minimax) == ["hi"]


def test_the_right_hand_sidebar_is_peeled_off_the_body():
    """opencode paints cwd/branch/context into the composer's own rows, far to the right."""
    box = _box("┃", "┃  hi" + " " * 40 + "~/repo/worktree:main", "┃",
               "┃  Build · m · thinking" + " " * 30 + "2_opencode:main", RULE)
    assert pane_composer.oc_body_lines(box) == ["hi"]


def test_an_empty_composer_peels_to_nothing():
    """Which is exactly the answer a "did it leave the box?" check wants."""
    assert pane_composer.oc_body_lines(_box("┃", "┃", "┃", "┃  Build · m · thinking", RULE)) == []


def test_the_bottom_rule_is_never_content():
    assert all(not ln.startswith("╹") for ln in pane_composer.oc_body_lines(
        _box("┃", "┃  hi", "┃", "┃  Build · m · thinking", RULE)))


# ------------------------------------------------- (3) the STATUS detector / the robot's state

def _sessions(kind: str):
    return lambda: [{"id": "oc-pane", "label": kind,
                     "argv": [f"/usr/bin/{kind or 'bash'}"], "rows": ROWS}]


def _recording_capture(current: dict, asked: list):
    def _capture(target, *, lines=None, scrollback=None):
        asked.append(lines)
        text = current["screen"]
        if lines is None:
            return text
        n = int(lines)
        return "\n".join(text.splitlines()[-n:])
    return _capture


def test_pane_state_reads_an_opencode_pane_at_full_height(monkeypatch):
    asked: list = []
    monkeypatch.setattr(holo_terminal, "capture",
                        _recording_capture({"screen": _screen("idle")}, asked))
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", _sessions("opencode"))
    holo_terminal.PaneState().update("oc-pane", 0.0, kind="opencode")
    assert asked == [None]      # None = the complete visible screen


@pytest.mark.parametrize("kind", ["claude", "codex", "qwen", "grok", "hermes", "kimi",
                                  "wavefront", "shell"])
def test_pane_state_keeps_the_historical_tail_for_every_other_runtime(kind, monkeypatch):
    asked: list = []
    monkeypatch.setattr(holo_terminal, "capture",
                        _recording_capture({"screen": _screen("idle")}, asked))
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", _sessions(kind))
    holo_terminal.PaneState().update("oc-pane", 0.0, kind=kind)
    assert asked == [config.PANE_VIEW_LINES]


def test_antigravity_state_adds_only_the_stripped_repaint_history_read(monkeypatch):
    """Antigravity alone needs the ring history that bridges a busy repaint between polls."""
    asked: list = []

    def _capture(_target, *, lines=None, scrollback=None):
        asked.append((lines, scrollback))
        return _screen("idle")

    monkeypatch.setattr(holo_terminal, "capture", _capture)
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", _sessions("antigravity"))
    holo_terminal.PaneState().update("oc-pane", 0.0, kind="antigravity")
    assert asked == [
        (config.PANE_VIEW_LINES, None),
        (None, config.LIVE_PANE_SCROLLBACK),
    ]


def _pane_state_over(frames, monkeypatch, *, lines):
    """Drive a fresh PaneState over `frames`, one poll a second, through a FIXED row budget.

    `lines` stands in for what ``_state_capture_lines`` would answer, so a test can put the
    pre-fix window and the shipped one side by side over the identical frames."""
    current = {"screen": frames[0]}

    def _capture(target, *, lines=None, scrollback=None):
        text = current["screen"]
        if lines is None:
            return text
        n = int(lines)
        return "\n".join(text.splitlines()[-n:])

    monkeypatch.setattr(holo_terminal, "capture", _capture)
    monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _t: lines)
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", _sessions("opencode"))
    ps = holo_terminal.PaneState()
    hashes = []
    for i, frame in enumerate(frames):
        current["screen"] = frame
        ps.update("oc-pane", float(i), kind="opencode")
        hashes.append(ps._panes["oc-pane"]["hash"])
    return ps, hashes


def test_a_fresh_pane_that_CHANGES_is_frozen_through_the_old_tail(monkeypatch):
    """THE ROBOT-STUCK-ON-IDLE MECHANISM, from the real captures rather than from prose.

    Two frames of the same fresh opencode pane: empty composer, then a body typed into it. They
    differ — that is the whole point of the pair — but they differ at rows ~149-156, and their
    last-``PANE_VIEW_LINES`` rows are BYTE-IDENTICAL. So the tail hash the visual-state machine
    keys every "has this pane moved?" decision on never changes: `last_change_ts` is never
    restamped, and the pane settles to IDLE while it is plainly being used.

    Read at full height and the same two frames hash differently, which is the signal the machine
    needed all along."""
    frames = [_screen("idle"), _screen("typed")]
    assert frames[0] != frames[1]
    assert (_tail(frames[0], config.PANE_VIEW_LINES)
            == _tail(frames[1], config.PANE_VIEW_LINES)), (
        "the fixtures no longer share a tail — this pair no longer demonstrates the blindness")

    _blind, blind_hashes = _pane_state_over(frames, monkeypatch, lines=config.PANE_VIEW_LINES)
    assert blind_hashes[0] == blind_hashes[1]      # the pre-fix window: nothing ever happened

    _seeing, seeing_hashes = _pane_state_over(frames, monkeypatch, lines=None)
    assert seeing_hashes[0] != seeing_hashes[1]    # the shipped window: the pane moved, and it shows


def test_the_activity_clock_only_restarts_when_the_change_is_visible(monkeypatch):
    """The consequence of the hash above, in the field callers actually read. `last_change_ts` is
    what IDLE_MS is measured from — a pane whose changes are invisible has an activity clock that
    never restarts, which is the "idle" the robot was stuck on."""
    frames = [_screen("idle"), _screen("typed")]
    blind, _h = _pane_state_over(frames, monkeypatch, lines=config.PANE_VIEW_LINES)
    assert blind._panes["oc-pane"]["last_change_ts"] == 0.0

    seeing, _h = _pane_state_over(frames, monkeypatch, lines=None)
    assert seeing._panes["oc-pane"]["last_change_ts"] == 1.0


def test_the_busy_footer_of_a_settled_opencode_pane_is_still_read(monkeypatch):
    """The other direction, and the honest limit of the claim above: ONCE a session has content
    opencode bottom-anchors its box and paints ``esc interrupt`` on the pane's last row, so the
    30-row tail does see a running turn there. The blindness is the FRESH, centred layout — the
    one every autonomous pane starts in — and the full-height read keeps the settled case working
    exactly as it did."""
    for lines in (config.PANE_VIEW_LINES, None):
        ps, _h = _pane_state_over([_screen("after_submit")], monkeypatch, lines=lines)
        assert ps._panes["oc-pane"]["state"] == "PROCESSING"


def test_status_busy_token_reads_the_same_seam(monkeypatch):
    """The presence-class busy token for opencode is its spinner-led ``Thinking`` line, which sits
    beside the centred composer — never in the pane's tail."""
    asked: list = []
    screen = "\n".join([""] * 148 + ["  ⠋ Thinking"] + [""] * 151)
    monkeypatch.setattr(holo_terminal, "capture", _recording_capture({"screen": screen}, asked))
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", _sessions("opencode"))
    assert holo_terminal.status_busy_token("oc-pane") == "present:1"
    assert asked == [None]


def test_the_window_seam_degrades_to_the_fixed_tail_when_ptyd_is_down(monkeypatch):
    """A lookup failure must never widen a read it cannot justify."""
    def _down():
        raise OSError("ptyd is down")

    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", _down)
    assert holo_terminal._state_capture_lines("p") == config.PANE_VIEW_LINES


def test_the_window_seam_reads_ONE_list_of_floating_runtimes(monkeypatch):
    """The sensing half and the delivery half must not carry separate lists of which CLIs centre
    their canvas — that is how they come to disagree about the same runtime. Both read
    ``pane_composer.FLOATING_COMPOSER_KINDS``, so removing opencode from it moves both."""
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", _sessions("opencode"))
    assert holo_terminal._state_capture_lines("oc-pane") is None
    monkeypatch.setattr(pane_composer, "FLOATING_COMPOSER_KINDS", frozenset())
    assert holo_terminal._state_capture_lines("oc-pane") == config.PANE_VIEW_LINES
    assert pane_composer.window_lines("opencode", ROWS) == pane_composer.TAIL_LINES


# -------------------------------------------------------- (4) the shared window contract itself

def test_the_delivery_paths_keep_their_own_historical_tail():
    """The crew driver and the train conveyor are a DIFFERENT caller from the status seam: they
    read a bounded 44-row tail today and must keep reading exactly that for a bottom-anchored
    runtime. Only the floating one is widened to the pane's own grid height."""
    assert pane_composer.window_lines("claude", ROWS) == pane_composer.TAIL_LINES == 44
    assert pane_composer.window_lines(
        "claude", ROWS, tail=config.PANE_VIEW_LINES) == config.PANE_VIEW_LINES == 30
    assert pane_composer.window_lines("opencode", ROWS) == ROWS


def test_a_floating_window_is_never_smaller_than_the_callers_tail():
    """A shrunk pane (an attached browser tile) must not shrink the read below what the caller
    read before."""
    assert pane_composer.window_lines("opencode", 12, tail=config.PANE_VIEW_LINES) == 30
    assert pane_composer.window_lines("opencode", 12) == 44


def test_a_floating_window_stays_bounded():
    assert pane_composer.window_lines("opencode", 10_000) == pane_composer.MAX_WINDOW_LINES


# ------------------------------------------- (5) THIS repository's own live captures, pinned

V2 = {
    "idle": SCREENS / "v2_opencode_composer_300rows_idle.txt",
    "typed": SCREENS / "v2_opencode_composer_300rows_typed.txt",
    "after_long_reply": SCREENS / "v2_opencode_300rows_after_long_reply.txt",
}
V2_PROBE = ("PROBEHEAD alpha bravo charlie delta echo foxtrot golf hotel india juliett kilo lima "
            "mike november oscar papa quebec romeo sierra tango uniform victor whiskey xray "
            "yankee zulu PROBETAIL")


def _v2(name: str) -> str:
    return V2[name].read_text(encoding="utf-8")


def test_the_v2_captures_are_the_real_spawn_geometry():
    """Taken live on 2026-08-18 from the candidate pair at :8171/:8172, on the production spawn
    path (``POST /api/terminal/new {agent: opencode}``), BEFORE any browser resize."""
    for name in ("idle", "typed"):
        rows = _v2(name).splitlines()
        assert 290 <= len(rows) <= 300, (name, len(rows))
        box = pane_composer.locate_opencode(rows)
        assert box is not None, f"{name}: no composer box located"
        top, bottom = box
        assert 140 <= top <= 160, (name, box)     # CENTRED, not bottom-anchored
        assert bottom < len(rows) - config.PANE_VIEW_LINES, (
            f"{name}: the box is inside the pre-fix tail — this capture no longer shows the seam")


def test_the_v2_typed_body_is_absent_from_the_pre_fix_window_and_present_on_screen():
    """The measured ``submitted:false``, as bytes. The same body the live probe typed with
    ``enter:false`` is on the screen and NOT in the rows the verifier used to read."""
    screen = _v2("typed")
    assert "PROBEHEAD" in screen
    assert "PROBEHEAD" not in _tail(screen, config.PANE_VIEW_LINES)
    assert actions._split_screen(_tail(screen, config.PANE_VIEW_LINES), "opencode") is None


def test_the_v2_typed_body_is_seen_at_the_panes_own_height():
    screen = _v2("typed")
    box = actions._composer_region(screen, "opencode")
    assert box is not None
    logical = actions._logical_composer_lines(box, "opencode")
    assert actions._message_matches_region(V2_PROBE, logical, anchored=True) is True
    assert actions._submit_verdict(True, False, None, "opencode") == (
        False, "composer_still_holds_message")


def test_a_box_that_has_scrolled_OFF_the_screen_is_not_guessed_at():
    """After a very long reply opencode's box leaves the visible grid entirely. The locator must
    say "not found" — composer evidence inconclusive, decided by session evidence — rather than
    point a verdict at rows that are not a composer."""
    screen = _v2("after_long_reply")
    assert pane_composer.locate_opencode(screen.splitlines()) is None
    assert actions._split_screen(screen, "opencode") is None
    assert actions._composer_region(screen, "opencode") is None
    # …and the pane is plainly alive in the same capture, so this is a degrade, not a blind spot.
    assert "Build ·" in screen
