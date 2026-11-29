"""A delivered message and a STARTED TURN are two facts, and only the second animates the robot.

WHY THIS EXISTS. The submit verifier answers "did the child accept this turn?" and the send route
used to hand that same answer to the visual state machine, whose hook means something else:
``notify_prompt_submitted`` latches ``thinking`` and tells the machine WORK ENTERED THIS SESSION.
For a prompt the two coincide. For a CLI-LOCAL slash command they do not: ``/model opus`` is
executed by the CLI itself, returns before the verifier has finished looking, and calls no model.

MEASURED 2026-09-08 through ``POST /api/pane/{addr}/send`` against a fresh claude 2.1.263 pane::

    send -> submitted:true            (correct — the CLI did take it)
    t+0.5  thinking / prompt_submitted
    t+4    thinking / prompt_echo_observed
    t+14   thinking / awaiting_tool_or_settle
    t+30   thinking / awaiting_work_evidence      <- still animating, 30 s into a config change

It never settled either: the ``WORK_SETTLE_S`` branch waits on a tail hash that stays still, and
claude's composer hint (``● high · /effort``) flickers, so the stability clock kept resetting and
only ``THINKING_TIMEOUT_S`` (45 s) ended it.

THE DISCRIMINATOR IS MEASURED, NOT ASSUMED. On the same pane, in the same footer region
``_ACTIVITY_MARKERS`` is already matched against:

    /model opus                     esc to interrupt absent at t+0.4 … t+25   (every sample)
    a real prompt                   esc to interrupt present at t+0.4 and t+1.0

So the marker's ABSENCE at verdict time is real evidence for claude — and claude is the only
runtime this claims anything about (:data:`actions._TURN_MARKER_COMMANDS`). Every other runtime
answers ``None``, "cannot tell", and keeps the unconditional latch it has always had.

THE GATE IS A PAIR, AND THE SECOND HALF IS SYNTAX. The measured marker alone is too broad a rule:
the suite's own contract tests drive verified PROSE sends through screens that carry no busy footer
(``test_a_failed_submit_does_not_latch_prompt_submitted``,
``test_verified_send_latch_carries_committed_input_identity``), and gating on turn evidence alone
stopped latching those — the existing contract said so, loudly, and it was right. So the skip also
requires the message to be syntactically a slash directive. Ordinary prose can never reach the
branch, whatever the footer says, and "a proven submit latches" survives intact for every prompt.

THE FAILURE DIRECTIONS ARE NOT SYMMETRIC, which is what makes the pair safe. Wrongly skipping the
latch on a slash command that does start a turn costs the ~1.5 s the status sweep needs to see the
busy marker and animate anyway — the exact path a message typed straight into the terminal already
rides. Wrongly latching a local command costs 45 s of a robot that says it is thinking when nothing
is running.

The delivery verdict is NOT gated on this: ``submitted`` stays true for a local command, because
the message really was delivered. Only the visual latch reads it.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from observatory import actions

SCREEN = (Path(__file__).resolve().parent / "fixtures" / "screens" / "composer"
          / "claude_composer_300rows_after_model_command.txt")
BUSY_FOOTER = "  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt · ← 5 agents"


def _screen(*, busy: bool) -> str:
    """The recorded screen, optionally wearing the busy footer claude paints while a turn runs."""
    rows = SCREEN.read_text(encoding="utf-8").rstrip("\n").splitlines()
    if busy:
        rows[-1] = BUSY_FOOTER
    return "\n".join(rows)


@pytest.fixture()
def pane(monkeypatch):
    """Serve one screen to every capture; return a setter so a test can swap it."""
    held = {"screen": _screen(busy=False)}

    def _capture(target, *, lines=None, scrollback=None):
        if lines is None:
            return held["screen"]
        n = int(lines)
        return "\n".join(held["screen"].splitlines()[-n:])

    monkeypatch.setattr(actions.holo_terminal, "capture", _capture)
    monkeypatch.setattr(actions.holo_terminal, "_state_capture_lines", lambda target: 30)
    monkeypatch.setattr(actions, "_send_bytes", lambda *a, **k: True)
    return held


def test_an_executed_local_command_reports_no_running_turn(pane):
    """The footer claude paints when nothing is running. The marker's absence is the evidence."""
    assert actions._session_turn_running("cl-pane", "claude", None) is False


def test_a_streaming_turn_reports_a_running_turn(pane):
    """The same screen wearing the busy footer measured off a real prompt."""
    pane["screen"] = _screen(busy=True)
    assert actions._session_turn_running("cl-pane", "claude", None) is True


def test_a_runtime_we_have_not_measured_answers_cannot_tell(pane):
    """The set is an allowlist of MEASURED runtimes. Anything else must stay ``None`` so the send
    route keeps its unconditional latch rather than inventing evidence from a footer we never
    proved is painted — a buffered runtime prints nothing at all mid-turn."""
    for kind in ("codex", "qwen", "grok", "opencode", "hermes", "kimi", "antigravity",
                 "wavefront", "bash", ""):
        assert actions._session_turn_running("cl-pane", kind, None) is None


def test_the_delivery_verdict_is_not_gated_on_a_running_turn(pane):
    """THE REGRESSION THIS MUST NOT REINTRODUCE. A local command IS delivered; reporting it as a
    failed send is the defect the echo-window fix closed, and the turn evidence must not undo it."""
    out = actions._verify_submit("cl-pane", "/model opus", "observatory_sendbox",
                                 {"input_events": [{"seq": 1}]}, "claude")
    assert out["submitted"] is True
    assert out["turn_running"] is False


def test_the_verdict_carries_the_turn_evidence_for_a_real_prompt(pane):
    """Both facts, both true, reported separately."""
    pane["screen"] = _screen(busy=True)
    out = actions._verify_submit("cl-pane", "/model opus", "observatory_sendbox",
                                 {"input_events": [{"seq": 1}]}, "claude")
    assert out["submitted"] is True
    assert out["turn_running"] is True


def test_an_unmeasured_runtime_leaves_the_field_unset_rather_than_false(pane):
    """``None`` and ``False`` are different answers and the send route branches on ``is False``.
    A runtime we cannot read must never be reported as "no turn started"."""
    out = actions._verify_submit("cl-pane", "hello there", "observatory_sendbox",
                                 {"input_events": [{"seq": 1}]}, "codex")
    assert out["turn_running"] is None


# ---------------------------------------------------------------- the route's own branch

class _Recorder:
    def __init__(self):
        self.latched = []

    def __call__(self, pane_id, baseline_text="", *, input_seq=None, source=""):
        self.latched.append((pane_id, input_seq, source))


@pytest.fixture()
def latches(monkeypatch, pane):
    """Drive ``send_to_pane_by_id`` far enough to reach the latch branch, recording every latch."""
    rec = _Recorder()
    monkeypatch.setattr(actions, "notify_prompt_submitted", rec)
    monkeypatch.setattr(actions, "_pane_cmd_of", lambda pid: "claude", raising=False)
    return rec


def test_the_route_skips_the_latch_when_no_turn_started(latches, monkeypatch, pane):
    """The whole point: a delivered ``/model opus`` leaves the robot exactly as it found it."""
    monkeypatch.setattr(actions, "_verify_submit", lambda *a, **k: {
        "submitted": True,
        "turn_running": False,
        "submit_verify": {"ledger_event": True, "composer_cleared": True,
                          "session_echo": True, "extra_enters": 0}})
    assert _run_send(monkeypatch) == []


def test_the_route_latches_when_a_turn_is_running(latches, monkeypatch, pane):
    """The other door. A real prompt must still animate on the same tick it is verified."""
    monkeypatch.setattr(actions, "_verify_submit", lambda *a, **k: {
        "submitted": True,
        "turn_running": True,
        "submit_verify": {"ledger_event": True, "composer_cleared": True,
                          "session_echo": True, "extra_enters": 0}})
    assert len(_run_send(monkeypatch)) == 1


def test_an_unmeasured_runtime_keeps_the_unconditional_latch(latches, monkeypatch, pane):
    """``None`` must behave exactly like the code did before this gate existed."""
    monkeypatch.setattr(actions, "_verify_submit", lambda *a, **k: {
        "submitted": True,
        "turn_running": None,
        "submit_verify": {"ledger_event": True, "composer_cleared": True,
                          "session_echo": True, "extra_enters": 0}})
    assert len(_run_send(monkeypatch)) == 1


def _run_send(monkeypatch, text="/model opus"):
    """One ``send_to_pane_by_id`` with a human source, with ptyd stubbed to a delivered write."""
    monkeypatch.setattr(actions.holo_terminal.ptyd_client, "list_sessions",
                        lambda **k: [{"id": "cl-pane", "label": "claude",
                                      "argv": ["/usr/bin/claude"], "rows": 300}])
    monkeypatch.setattr(actions, "_send_bytes",
                        lambda *a, **k: {"input_events": [{"seq": 1, "at": 1.0,
                                                           "source": "observatory_sendbox",
                                                           "text": text}]})
    hook = actions.notify_prompt_submitted
    actions.send_to_pane_by_id("cl-pane", text=text, enter=True,
                               source="observatory_sendbox")
    return hook.latched


def test_prose_is_never_a_local_directive_whatever_the_footer_says(latches, monkeypatch, pane):
    """THE CONTRACT THE SUITE ALREADY PINS. A verified prose send latches even when no busy marker
    is on screen — that is `test_verified_send_latch_carries_committed_input_identity`'s claim, and
    the turn evidence must not be allowed to overrule it."""
    monkeypatch.setattr(actions, "_verify_submit", lambda *a, **k: {
        "submitted": True,
        "turn_running": False,
        "submit_verify": {"ledger_event": True, "composer_cleared": True,
                          "session_echo": True, "extra_enters": 0}})
    assert len(_run_send(monkeypatch, text="say exactly: identity joined")) == 1


@pytest.mark.parametrize("text,expected", [
    ("/model opus", True),
    ("  /clear  ", True),
    ("/status", True),
    ("say exactly: ok", False),
    ("", False),
    ("   ", False),
    # A pasted document whose first line happens to start with a slash is prose, not a directive.
    ("/srv/example/notes.md\nplease read this and summarise it", False),
    ("path is /usr/local/bin", False),
])
def test_the_syntactic_half_reads_only_the_text(text, expected):
    assert actions._is_cli_local_directive(text) is expected
