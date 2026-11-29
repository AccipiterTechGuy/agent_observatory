"""The submit verifier reads a BOTTOM-anchored composer and a TOP-anchored transcript.

THE MEASUREMENT THIS PINS (operator, live V2, 2026-09-08 11:56:58). ``/model opus`` was typed
into the Live Sessions send box against pane ``cc5c06d476db``. The claude CLI executed it — the
pane's own scrollback carries ``❯ /model opus`` followed by ``⎿  Set model to Opus 5 and saved as
your default for new sessions`` — and the send box reported *delivery failed: the CLI did not
accept this submitted turn*. The server log records the verdict's own evidence::

    SUBMIT VERIFICATION FAILED for cc5c06d476db: ... no positive session acceptance ...
    (ledger_event=True, composer_cleared=None, session_echo=False, extra_enters=0)

``session_echo=False`` on a prompt that is ON THE SCREEN is a reader defect, and it is a SECOND
geometry seam — the sibling of the opencode one ``pane_composer``'s module docstring measures,
reached by the opposite route. opencode is blind because it CENTRES its canvas; claude is blind
because it pins the composer to the LAST row of a 300-row pane and paints the transcript from
the FIRST one. Until a session has produced ~290 rows of output, everything between is blank:

    1    ▐▛███▛█   Claude Code v2.1.263
    6   ❯ /model opus                      <- the acceptance evidence
    7     ⎿  Set model to Opus 5 and saved as your default for new sessions
    8-294  (blank)
    296 ────────────────────────────────────────  <- the composer, 290 rows below its echo
    297 ❯
    298 ────────────────────────────────────────

``config.PANE_VIEW_LINES`` is 30, so the echo check read rows 270-299 — blanks and the empty
box — and answered False for as long as it was asked (measured live: still False at t+12 s).
So the defect is not a race the deadline could out-wait, and it self-heals only once the
transcript reaches the bottom of the grid, which is why it looks like a start-of-session one-off.

The fix is ONE window, not one policy: the echo check reads the complete visible screen, the
composer check keeps ``PANE_VIEW_LINES`` byte-for-byte (the composer really is at the bottom, and
a wider window there could pair a transcript divider with the box's closing rule — the codex
banner failure mode the width gate closed). The verdict matrix in :func:`actions._submit_verdict`
is untouched: claude stays in ``_ECHO_VETO_COMMANDS``, a clear composer still proves nothing on
its own, and the ledger event is still necessary.

The fixture is a real capture off a live ``claude`` 2.1.263 pane spawned at 300 rows, driven
through the same ptyd input path the send box uses.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from observatory import actions, config, holo_terminal

SCREEN = (Path(__file__).resolve().parent / "fixtures" / "screens" / "composer"
          / "claude_composer_300rows_after_model_command.txt")
MESSAGE = "/model opus"


@pytest.fixture()
def claude_reads(monkeypatch):
    """Serve the recorded screen and RECORD every window the verifier asks for."""
    screen = SCREEN.read_text(encoding="utf-8").rstrip("\n")
    asked: list = []

    monkeypatch.setattr(
        holo_terminal.ptyd_client, "list_sessions",
        lambda: [{"id": "cl-pane", "label": "claude", "argv": ["/usr/bin/claude"]}])

    def _capture(target, *, lines=None, scrollback=None):
        asked.append(lines)
        if lines is None:
            return screen
        n = int(lines)
        return "\n".join(screen.splitlines()[-n:])

    monkeypatch.setattr(actions.holo_terminal, "capture", _capture)
    monkeypatch.setattr(actions, "_send_bytes", lambda *a, **k: True)
    return screen, asked


def test_the_grid_really_does_hold_the_echo_290_rows_above_the_composer(claude_reads):
    """The fixture is the claim. If claude stops bottom-pinning its box this test says so first."""
    rows = claude_reads[0].splitlines()
    assert len(rows) == 300
    assert rows[6].strip() == "❯ /model opus"
    assert actions._is_composer_border(rows[296], 20)
    assert actions._is_composer_border(rows[298], 20)
    assert not any(r.strip() for r in rows[8:295])


def test_the_tail_window_cannot_see_the_echo(claude_reads):
    """The defect itself, stated as the reader saw it: 30 rows of blank + empty box."""
    assert actions._session_shows_message(
        "cl-pane", MESSAGE, "claude", config.PANE_VIEW_LINES) is False


def test_the_echo_check_reads_the_complete_visible_screen(claude_reads):
    """The fix. ``None`` is the window, and it is bounded — a pane is a fixed grid."""
    assert actions._session_shows_message("cl-pane", MESSAGE, "claude", None) is True


def test_an_executed_slash_command_verifies_as_submitted(claude_reads):
    """End to end on the real screen: the send the operator was told had failed."""
    out = actions._verify_submit("cl-pane", MESSAGE, "observatory_sendbox",
                                 {"input_events": [{"seq": 1}]}, "claude")
    assert out["submitted"] is True
    assert out["submit_verify"]["session_echo"] is True
    assert out["submit_verify"]["extra_enters"] == 0


def test_the_composer_check_keeps_its_own_bottom_anchored_window(claude_reads):
    """The narrow boundary. Only the echo read widened; the composer read is byte-for-byte the
    rows it read before, so nothing that depends on where the box is can have moved."""
    _screen, asked = claude_reads
    asked.clear()
    actions._composer_still_holds("cl-pane", MESSAGE, "claude",
                                 holo_terminal._state_capture_lines("cl-pane"))
    assert asked == [config.PANE_VIEW_LINES]


def test_the_verifier_asks_for_both_windows_and_never_a_third(claude_reads):
    """One read window per evidence source, resolved once: the composer's tail and the full
    screen. A per-read ptyd lookup would multiply traffic by the poll count."""
    _screen, asked = claude_reads
    asked.clear()
    actions._verify_submit("cl-pane", MESSAGE, "observatory_sendbox",
                           {"input_events": [{"seq": 1}]}, "claude")
    assert set(asked) == {config.PANE_VIEW_LINES, None}


def test_a_message_never_sent_is_still_not_acceptance(claude_reads):
    """The widened window must not become a fuzzy search: the whole screen is read, but only a
    complete recognized USER echo row counts, exactly as before."""
    assert actions._session_shows_message(
        "cl-pane", "nothing like this was ever typed", "claude", None) is False
    assert actions._session_shows_message(
        "cl-pane", "Set model to Opus 5", "claude", None) is False
