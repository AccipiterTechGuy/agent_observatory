"""The send door's SUBMIT contract (run 2026-08-16_0001): a human message either enters the
session or the caller is TOLD it did not.

THE DEFECT THIS PINS AGAINST, measured live on pane 25e01b939308 (claude 2.1.229, 2026-08-15
23:24–23:49): the browser assembled a submit from TWO HTTP calls — {text}, then {key:"enter"}
from a 300 ms setTimeout — and both composers had silent skip paths before the second call. The
server log shows four text calls arriving WITHOUT their Enter; the text sat in claude's composer
as unsubmitted lint, the NEXT send's Enter submitted the accumulated blob, and ptyd's ledger
recorded the merged-prompt fingerprint ("say exactly: cursor test readytell a long story",
seq 3) while the route kept answering ok:true. Three contract halves, each a test group here:

  1. ONE CALL SUBMITS: {text, enter:true} writes the message (atomic) and its Enter as two
     separate PTY writes with the settle between them SERVER-SIDE — nothing client-side can
     drop the Enter any more. Multi-line text into an AGENT pane is bracket-wrapped
     (\\x1b[200~…\\x1b[201~) so its newlines are unambiguously text; shell panes are never
     wrapped (a readline without paste mode would take the markers as literal input).
  2. SUBMIT VERIFICATION: a send carrying a human source proves the message LEFT the composer
     (composer-region screen check + ptyd ledger event), retries a bounded number of Enters
     while the composer still holds it, and answers `submitted:false` + `submit_error` when it
     cannot prove submission. Machine callers (no source) are exempt — crew/conveyor have their
     own delivery recipes and latency budgets.
  3. THE OPERATOR SEES IT: `sendNotice` (static/app.js) outranks every other notice with
     "NOT SUBMITTED — …" when `submitted:false` arrives, and the two-call submit shape is
     extinct in app.js (no literal `{ key: "enter" }` send remains — the answer pop-up's
     dynamic key path is a menu answer, not a message submit).

The ptyd double below captures (sid, bytes, source, atomic) — the full input signature — and
commits a ledger event for a bare \\r exactly like ptyd's input ledger does (submit closes the
pending message), so the ledger-evidence half of the verifier is exercised against the real
event shape, not a hand-waved boolean.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
import time
from pathlib import Path

import pytest

from observatory import actions, holo_terminal

SENDBOX = "observatory_sendbox"   # chat_history.ingress.SENDBOX, spelled as the wire spells it


# --------------------------------------------------------------------------- fixtures
@pytest.fixture(autouse=True)
def fast_verify(monkeypatch):
    """Shrink the verifier's settles so the bounded-retry path runs in milliseconds. The
    CONSTANTS are the contract (their live values are asserted separately below); the sleeps
    are not what these tests prove."""
    monkeypatch.setattr(actions, "_PRE_ENTER_SETTLE_S", 0.0)
    monkeypatch.setattr(actions, "_SUBMIT_FIRST_CHECK_S", 0.0)
    monkeypatch.setattr(actions, "_SUBMIT_RETRY_SETTLE_S", 0.0)
    monkeypatch.setattr(actions, "_SUBMIT_CONFIRM_SETTLE_S", 0.0)
    monkeypatch.setattr(actions, "_SUBMIT_ECHO_POLL_S", 0.001)
    monkeypatch.setattr(actions, "_SUBMIT_DEADLINE_S", 0.02)
    monkeypatch.setattr(actions, "_ANTIGRAVITY_READY_CONFIRM_S", 0.0)
    monkeypatch.setattr(actions, "_ANTIGRAVITY_READY_WAIT_S", 0.02)
    monkeypatch.setattr(actions, "_ANTIGRAVITY_REPAINT_SETTLE_S", 0.0)
    monkeypatch.setattr(actions, "_ANTIGRAVITY_FIRST_SWALLOW_RETRY_S", 0.0)
    actions._antigravity_ready_panes.clear()
    yield
    actions._antigravity_ready_panes.clear()


@pytest.fixture
def agy_ready_wait(monkeypatch):
    """An antigravity pane that DOES turn ready is waited for with ``_READY_S``, not the 20 ms
    budget the readiness-timeout tests wait out (two looks can straddle one Windows clock tick)."""
    monkeypatch.setattr(actions, "_ANTIGRAVITY_READY_WAIT_S", _READY_S)


@pytest.fixture
def pane(monkeypatch):
    """A live claude pane + a ptyd double that records the full input signature and commits a
    ledger event when a bare Enter submits pending text (the input-ledger rule)."""
    state = {"writes": [], "pending": "", "seq": 0, "events_on_enter": True,
             "screen": "", "captures": 0, "command": "claude", "resizes": [],
             "cols": 300, "rows": 300, "ledger_events": []}

    def _fake_input(sid, data, source=None, atomic=False):
        state["writes"].append((sid, data, source, atomic))
        out = {"ok": True, "written": len(data), "dropped": 0,
               "session_started_at": 111.0}
        text = data.decode("utf-8", "replace")
        if atomic:
            state["pending"] += (text.replace("\x1b[200~", "").replace("\x1b[201~", "")
                                 .rstrip("\r\n"))
        elif text == "\r" and state["pending"] and state["events_on_enter"]:
            if source:
                state["seq"] += 1
                event = {"seq": state["seq"], "source": source, "at": 112.0,
                         "text": state["pending"], "sources": [source]}
                state["ledger_events"].append(event)
                out["input_seq"] = state["seq"]
                out["input_events"] = [event]
            state["pending"] = ""
            if source and state.get("screen_after_enter") is not None:
                state["screen"] = state["screen_after_enter"]
            elif not source and state.get("screen_after_unattributed_enter") is not None:
                state["screen"] = state["screen_after_unattributed_enter"]
        return out

    def _fake_input_log(sid, after=0):
        return {"ok": True, "seq": state["seq"], "first_seq": 1, "gap": 0,
                "session_started_at": 111.0,
                "events": [event for event in state["ledger_events"]
                           if event["seq"] > int(after or 0)]}

    def _fake_capture(pane_id, lines=0):
        state["captures"] += 1
        if state.get("screens"):                # an ordered sequence, last one sticks
            state["screen"] = state["screens"].pop(0)
        return state["screen"]

    monkeypatch.setattr(actions.ptyd_client, "input", _fake_input)
    monkeypatch.setattr(actions.ptyd_client, "input_log", _fake_input_log)

    def _fake_resize(sid, cols, rows):
        state["resizes"].append((sid, cols, rows))
        state["cols"], state["rows"] = cols, rows
        return {"ok": True}

    monkeypatch.setattr(actions.ptyd_client, "resize", _fake_resize)
    monkeypatch.setattr(holo_terminal, "capture", _fake_capture)
    monkeypatch.setattr(actions.holo_terminal, "capture", _fake_capture)
    # The send funnel's pop-up guard (2026-11-12) reads the screen before every AUTOMATED write
    # through the CHECKED capture (None = unreadable = refused). This pane's screen is readable: a
    # read-only peek at it — it neither counts as a capture nor advances an ordered `screens` list,
    # so the capture counts and sequences these tests pin are exactly what they were.
    monkeypatch.setattr(holo_terminal, "capture_checked",
                        lambda pane_id, lines=None: state["screen"])
    # Exercise the real list_panes mapping.  The failed implementation's fixture fabricated
    # pane_width/pane_height on this seam even though production list_panes discarded daemon
    # cols/rows, so its geometry-neutral claim could pass without product wiring.
    monkeypatch.setattr(
        holo_terminal.ptyd_client, "list_sessions",
        lambda: [{"id": "p1", "argv": [state["command"]],
                  "agent_kind": state["command"], "alive": True,
                  "cols": state["cols"], "rows": state["rows"]}])
    return state


def _claude_screen(composer_content: str, transcript: str = "say exactly: probe one") -> str:
    """A claude-shaped viewport: transcript, then the bordered composer, then the footer. The
    transcript deliberately holds a submitted message's echo — the composer check must read
    the COMPOSER REGION only (or every already-submitted prompt reads as unsubmitted
    forever), while the echo check reads the TRANSCRIPT only. ``transcript`` is the echoed
    message a successful submit leaves there."""
    return "\n".join([
        "❯ " + transcript,
        "● probe one",
        "─" * 120,
        "❯ " + composer_content,
        "─" * 120,
        "  ⏵⏵ auto mode on (shift+tab to cycle)",
    ])


def _agy_screen(composer_content: str = "", transcript: str = "", width: int = 120) -> str:
    return "\n".join([
        transcript,
        "─" * width,
        "> " + composer_content,
        "─" * width,
        "? for shortcuts",
    ])


def _enters(state) -> list:
    return [w for w in state["writes"] if w[1] == b"\r"]


# ----------------------------------------------------- 1. the one-call submit write sequence
def test_text_enter_is_two_pty_writes_message_then_keystroke(pane):
    """The message goes ATOMIC (ledger: embedded newlines are text), the Enter goes as a
    KEYSTROKE in a separate write — the ledger contract the route's turn recording keys on."""
    pane["screen"] = _claude_screen("", "say hi")   # empty composer + the submit's echo
    r = actions.send_to_pane_by_id("p1", text="say hi", enter=True, source=SENDBOX)
    assert r["ok"] is True and r["sent"] is True
    assert [(w[1], w[3]) for w in pane["writes"]] == [(b"say hi", True), (b"\r", False)]
    assert [w[2] for w in pane["writes"]] == [SENDBOX, SENDBOX]   # source on BOTH writes


def test_multiline_text_is_bracket_wrapped_for_an_agent_pane(pane):
    pane["screen"] = _claude_screen("")
    r = actions.send_to_pane_by_id("p1", text="line one\nline two", enter=True, source=SENDBOX)
    assert r["ok"] is True
    assert pane["writes"][0][1] == b"\x1b[200~line one\nline two\x1b[201~"
    assert pane["writes"][0][3] is True   # still ONE atomic message


def test_multiline_text_is_not_wrapped_for_a_shell_pane(pane):
    """bash without bracketed-paste mode would take the markers as literal input — the wrap is
    agent-panes only, keyed on the pane's command from the same list the identity gate reads."""
    pane["command"] = "bash"
    actions.send_to_pane_by_id("p1", text="echo a\necho b", enter=True)
    assert pane["writes"][0][1] == b"echo a\necho b"


def test_single_line_text_is_never_wrapped(pane):
    pane["screen"] = _claude_screen("")
    actions.send_to_pane_by_id("p1", text="say hi", enter=True, source=SENDBOX)
    assert b"\x1b[200~" not in pane["writes"][0][1]


# ----------------------------------------------------------------- 2. the submit verification
def test_submit_verified_when_the_composer_clears(pane):
    pane["screen"] = _claude_screen("", "say exactly: probe two")
    r = actions.send_to_pane_by_id("p1", text="say exactly: probe two", enter=True,
                                   source=SENDBOX)
    assert r["submitted"] is True
    assert r["submit_verify"] == {"ledger_event": True, "composer_cleared": True,
                                  "session_echo": True, "extra_enters": 0}
    assert "submit_error" not in r
    assert len(_enters(pane)) == 1        # no retry Enter was needed
    assert r["input_events"][0]["text"] == "say exactly: probe two"


def test_submit_failure_is_surfaced_and_the_retries_are_bounded(pane):
    """THE BUG'S SHAPE, MADE VISIBLE: the composer keeps holding the message whatever we do.
    The verifier presses its bounded extra Enters, then answers submitted:false with a reason —
    a send that silently became composer lint is the defect; silence is the failure mode."""
    pane["screen"] = _claude_screen("say exactly: probe three")
    r = actions.send_to_pane_by_id("p1", text="say exactly: probe three", enter=True,
                                   source=SENDBOX)
    assert r["ok"] is True and r["sent"] is True   # the bytes DID reach the pane
    assert r["submitted"] is False
    assert "still in the pane's composer" in r["submit_error"]
    assert r["submit_verify"]["composer_cleared"] is False
    assert len(_enters(pane)) == 1 + actions._SUBMIT_EXTRA_ENTERS


def test_a_pasted_content_placeholder_counts_as_still_unsubmitted(pane):
    """Ink collapses a long body into "[Pasted text #1 +N lines]" — the composer then HOLDS the
    whole message while showing none of it, so the placeholder is the tell (V1 drive.py's
    measured behaviour, kept)."""
    pane["screen"] = _claude_screen("[Pasted text #1 +9 lines]")
    r = actions.send_to_pane_by_id("p1", text="a very long body", enter=True, source=SENDBOX)
    assert r["submitted"] is False
    assert len(_enters(pane)) == 1 + actions._SUBMIT_EXTRA_ENTERS


def test_short_hi_does_not_match_thinking_high_footer(pane):
    pane["screen"] = "\n".join([
        "❯ hi", "● hello", "─" * 120, "❯ ", "─" * 120,
        "thinking: high",
    ])
    assert actions._composer_still_holds("p1", "hi") is False
    r = actions.send_to_pane_by_id("p1", text="hi", enter=True, source=SENDBOX)
    assert r["submitted"] is True
    assert r["submit_verify"]["extra_enters"] == 0


def test_short_prompt_matches_only_the_complete_composer_body(pane):
    pane["screen"] = _claude_screen("hi", "some older prompt")
    assert actions._composer_still_holds("p1", "hi") is True
    assert actions._composer_still_holds("p1", "this") is False
    r = actions.send_to_pane_by_id("p1", text="hi", enter=True, source=SENDBOX)
    assert r["submitted"] is False
    assert r["submit_verify"]["composer_cleared"] is False
    assert len(_enters(pane)) == 1 + actions._SUBMIT_EXTRA_ENTERS


def test_antigravity_composer_protocol_residue_is_not_a_draft(pane):
    """Antigravity 1.1.14 enables kitty keyboard mode with
    ``ESC[>4;2m ESC[=1;1u``.  pyte consumes the first sequence but paints the
    unsupported CSI-u body's ``1;1u`` into the composer on every repaint.  That
    renderer residue is not an unsent human draft; real text beside it still is.
    """
    residue = "1;1u" * 38  # the measured 152-character rendered composer body
    pane["command"] = "agy"
    pane["screen"] = _agy_screen(residue, width=300)
    assert actions._composer_still_holds("p1", "hi", "agy") is False

    pane["screen"] = _agy_screen("hello there" + residue, width=300)
    assert actions._composer_still_holds("p1", "hello there", "agy") is True


@pytest.mark.parametrize(
    "captured",
    [
        "\x1b[>4;2m\x1b[=1;1u",
        "[>4;2m[=1;1u",
        "1;1u" * 38,
    ],
)
def test_composer_protocol_sanitizer_matches_keyboard_protocol_shapes(captured):
    assert actions._strip_terminal_protocol_residue(captured) == ""


def test_composer_protocol_sanitizer_handles_a_grid_wrapped_report():
    captured = ("1;1u" * 4) + "1;\n1u" + ("1;1u" * 4)
    assert actions._strip_terminal_protocol_residue(captured) == ""


def test_composer_region_excludes_rows_after_the_closing_border():
    screen = _claude_screen("", "hi").replace(
        "  ⏵⏵ auto mode on (shift+tab to cycle)", "thinking: high")
    transcript, composer, footer = actions._split_screen(screen)
    assert "hi" in transcript
    assert "thinking: high" not in composer
    assert footer == "thinking: high"


def test_inconclusive_composer_never_retries_enter(pane):
    pane["screen"] = "unreadable borderless screen"
    r = actions.send_to_pane_by_id("p1", text="hi", enter=True, source=SENDBOX)
    assert r["submitted"] is False
    assert r["submit_verify"]["composer_cleared"] is None
    assert r["submit_verify"]["extra_enters"] == 0
    assert len(_enters(pane)) == 1


def test_inconclusive_composer_without_session_acceptance_is_failure(pane):
    """Ledger-only is PTY delivery, not positive evidence that the child accepted the turn."""
    pane["screen"] = ""
    r = actions.send_to_pane_by_id("p1", text="say hi", enter=True, source=SENDBOX)
    assert r["submitted"] is False
    assert "no positive session acceptance" in r["submit_error"]
    assert r["submit_verify"] == {"ledger_event": True, "composer_cleared": None,
                                  "session_echo": None, "extra_enters": 0}


def test_no_evidence_at_all_is_a_surfaced_failure(pane):
    pane["screen"] = ""
    pane["events_on_enter"] = False       # ptyd committed nothing for the Enter
    r = actions.send_to_pane_by_id("p1", text="say hi", enter=True, source=SENDBOX)
    assert r["submitted"] is False and "recorded no submit event" in r["submit_error"]


def test_an_empty_composer_cannot_outvote_a_missing_ledger_event(pane):
    """THE WEDGE, measured live (run 2026-08-16_0001): a pane stuck in an OPEN bracketed paste
    BUFFERS everything without rendering it, so its composer looks empty while nothing has
    submitted. Screen evidence alone false-verified exactly this state; the ledger event is
    necessary, the composer check can only veto."""
    pane["screen"] = _claude_screen("")   # composer looks clear…
    pane["events_on_enter"] = False       # …but no submit crossed the PTY
    r = actions.send_to_pane_by_id("p1", text="say hi", enter=True, source=SENDBOX)
    assert r["submitted"] is False
    assert "recorded no submit event" in r["submit_error"]
    assert r["submit_verify"] == {"ledger_event": False, "composer_cleared": True,
                                  "session_echo": False, "extra_enters": 0}


def test_a_narrow_banner_box_is_not_a_composer_border(pane):
    """codex's shape, measured (run 2026-08-16_0001 cross-CLI probe): a NARROW decorative
    banner box at the top, NO full-width composer divider, and every submitted prompt kept in
    the transcript with a `›` prefix. V1's any-length border rule took the banner as the
    composer's opening edge, the "composer" swallowed the transcript, and the verifier
    reported NOT SUBMITTED for sends codex had already answered. Border rows must be WIDE
    (≥ half the widest row); codex then honestly has no readable composer and the ledger
    decides."""
    pane["command"] = "codex"
    pane["screen"] = "\n".join([
        "╭─────────────────────────╮",
        "│ >_ codex     v0.99      │",
        "╰─────────────────────────╯",
        "  Tip: use /fast for faster inference" + " " * 80,
        "› say exactly: codex probe ok",
        "• codex probe ok",
        "› Implement {feature}",
        "  gpt · " + "/some/long/workdir/path" + " " * 40,
    ])
    r = actions.send_to_pane_by_id("p1", text="say exactly: codex probe ok", enter=True,
                                   source=SENDBOX)
    assert r["submitted"] is True
    assert r["submit_verify"] == {"ledger_event": True, "composer_cleared": None,
                                  "session_echo": True, "extra_enters": 0}


def test_render_lag_cannot_fake_a_cleared_composer(pane):
    """AU finding 2 (rework #1), live-shaped: after an immediate Ctrl-C on a wedged pane, the
    ledger is clean again (the Enter commits an event) but claude still holds the old paste
    buffer — and it RENDERS that buffer with a lag, so the check right after the Enter reads
    an EMPTY composer whose unsubmitted text paints a beat later. A clear composer must
    therefore read clear TWICE before it counts; the confirming read sees the text and vetoes."""
    stuck = _claude_screen("say exactly: lagged onesay exactly: lagged two")
    pane["screens"] = [
        _claude_screen(""),    # baseline capture before the write
        _claude_screen(""),    # first post-Enter check: render lag, box still looks empty
        stuck,                 # the confirming read catches the stuck buffer (and sticks)
    ]
    r = actions.send_to_pane_by_id("p1", text="say exactly: lagged two", enter=True,
                                   source=SENDBOX)
    assert r["submitted"] is False                       # ledger_event True could not outvote
    assert r["submit_verify"]["ledger_event"] is True
    assert r["submit_verify"]["composer_cleared"] is False
    assert "still in the pane's composer" in r["submit_error"]


def test_a_failed_submit_does_not_latch_prompt_submitted(pane, monkeypatch):
    """AU finding 1 (rework #1): the prompt-submitted hook tells the visual machine "work
    entered this session" — a send whose verification answered submitted:false must not fire
    it (the pane stays idle), and a verified submit must still fire it exactly as before."""
    latched = []
    monkeypatch.setattr(actions, "_prompt_submitted_hook",
                        lambda pid, at, base: latched.append(pid))
    pane["screen"] = _claude_screen("say exactly: stuck text")
    r = actions.send_to_pane_by_id("p1", text="say exactly: stuck text", enter=True,
                                   source=SENDBOX)
    assert r["submitted"] is False and latched == []     # failed submit: no latch
    pane["screen"] = _claude_screen("", "say exactly: fine now")
    r = actions.send_to_pane_by_id("p1", text="say exactly: fine now", enter=True,
                                   source=SENDBOX)
    assert r["submitted"] is True and latched == ["p1"]  # proven submit: latched


def test_a_machine_send_still_latches_immediately(pane, monkeypatch):
    """The unverified machine path (no source) keeps the latch it has always had — deferring
    it would regress crew/conveyor/loop-engine status behaviour for no evidence gain."""
    latched = []
    monkeypatch.setattr(actions, "_prompt_submitted_hook",
                        lambda pid, at, base: latched.append(pid))
    actions.send_to_pane_by_id("p1", text="machine briefing", enter=True)
    assert latched == ["p1"]


def test_verified_send_latch_carries_committed_input_identity(pane, monkeypatch):
    latched = []

    def _hook(pid, at, baseline, *, input_seq=None, source=""):
        latched.append((pid, input_seq, source))

    monkeypatch.setattr(actions, "_prompt_submitted_hook", _hook)
    pane["screen"] = _claude_screen("", "say exactly: identity joined")
    result = actions.send_to_pane_by_id(
        "p1", text="say exactly: identity joined", enter=True, source=SENDBOX)

    assert result["submitted"] is True
    assert latched == [("p1", 1, SENDBOX)]


def test_an_invisible_swallow_cannot_claim_submitted(pane):
    """The THIRD measured variant (rework #1, tight-timing re-measure): a pane wedged in an
    open paste swallows the message into a buffer it never renders — ledger clean (an earlier
    Ctrl-C reset it, so the Enter commits an event), composer clean at every read, and no
    reply ever comes. The session shows NO echo and no running turn; that absence vetoes."""
    pane["screen"] = _claude_screen("", "some older message")   # no echo of THIS message
    r = actions.send_to_pane_by_id("p1", text="say exactly: swallowed", enter=True,
                                   source=SENDBOX)
    assert r["submitted"] is False
    assert r["submit_verify"]["ledger_event"] is True
    assert r["submit_verify"]["composer_cleared"] is True
    assert r["submit_verify"]["session_echo"] is False
    assert "no positive session acceptance" in r["submit_error"]


def test_grok_clear_composer_keeps_its_measured_echo_advisory_policy(pane):
    """The missing-echo VETO is per-CLI, measured not assumed (the briefing's own asymmetry
    rule): grok shows ONE turn at a time and clears it within ~2 s — its transcript never
    retains the echo, and requiring one reported NOT SUBMITTED for sends grok had verifiably
    answered (instrumented probe, rework #1). For non-claude kinds the echo is RECORDED
    evidence but cannot veto a send that ledger and composer both cleared."""
    pane["command"] = "grok"
    pane["screen"] = _claude_screen("", "some older turn")   # bordered, no echo of this text
    r = actions.send_to_pane_by_id("p1", text="say exactly: grok style", enter=True,
                                   source=SENDBOX)
    assert r["submitted"] is True                             # echo advisory, not a veto
    assert r["submit_verify"]["session_echo"] is False        # …but still recorded honestly


def test_borderless_codex_exact_user_echo_is_positive_acceptance(pane):
    pane["command"] = "codex"
    pane["screen"] = "\n".join([
        "Welcome to Codex", "› hi", "• hello", "gpt-5.6 · /workspace",
    ])
    r = actions.send_to_pane_by_id("p1", text="hi", enter=True, source=SENDBOX)
    assert r["submitted"] is True
    assert r["submit_verify"] == {"ledger_event": True, "composer_cleared": None,
                                  "session_echo": True, "extra_enters": 0}


@pytest.mark.parametrize(
    "pane_cmd,ledger,composer,echo,want",
    [
        ("claude", True, True, True, True),   # measured short hi
        ("kimi", True, True, True, True),
        ("qwen", True, True, True, True),
        ("grok", True, True, True, True),
        ("claude", True, True, True, True),   # measured merged Claude line ending in hi
        ("agy", True, None, None, False),     # swallowed first hi
        ("agy", True, True, False, False),    # boot swallow with apparently clear composer
        ("antigravity", True, True, False, False),
    ],
)
def test_measured_five_false_failures_and_one_false_pass_verdict_matrix(
        pane_cmd, ledger, composer, echo, want):
    assert actions._submit_verdict(ledger, composer, echo, pane_cmd)[0] is want


def test_antigravity_first_send_waits_for_two_ready_footers_before_writing(pane, agy_ready_wait):
    pane["command"] = "agy"
    boot = "Signing in…\nDo you trust the contents of this folder?\n↑/↓ Navigate · enter Confirm"
    ready = _agy_screen()
    accepted = _agy_screen("", "> hi")
    pane["screens"] = [boot, ready, ready, accepted, accepted, accepted, accepted]
    r = actions.send_to_pane_by_id("p1", text="hi", enter=True, source=SENDBOX)
    assert r["submitted"] is True
    assert [(data, atomic) for _sid, data, _source, atomic in pane["writes"]] == [
        (b"hi", True), (b"\r", False)]
    assert pane["resizes"] == [("p1", 300, 299), ("p1", 300, 300)]
    assert pane["captures"] >= 7


def test_antigravity_repaint_trigger_turns_a_slow_unpainted_pane_ready(pane, monkeypatch, agy_ready_wait):
    pane["command"] = "antigravity"
    pane["screen"] = ""
    ready = _agy_screen()
    pane["screen_after_enter"] = _agy_screen("", "> hi")

    def _paint_on_restore(sid, cols, rows):
        pane["resizes"].append((sid, cols, rows))
        if rows == 300:
            pane["screen"] = ready
        return {"ok": True}

    monkeypatch.setattr(actions.ptyd_client, "resize", _paint_on_restore)
    r = actions.send_to_pane_by_id("p1", text="hi", enter=True, source=SENDBOX)
    assert r["submitted"] is True
    assert pane["resizes"] == [("p1", 300, 299), ("p1", 300, 300)]


def test_antigravity_repaint_trigger_restores_live_geometry_after_composer_painted(pane):
    pane["command"] = "agy"
    pane["screen"] = _agy_screen()
    pane["cols"], pane["rows"] = 100, 30
    before = pane["screen"]
    assert actions._wait_until_prompt_ready("p1", "agy", time.monotonic() + _READY_S)
    assert pane["resizes"] == [("p1", 100, 29), ("p1", 100, 30)]
    assert (pane["cols"], pane["rows"]) == (100, 30)
    assert pane["screen"] == before


def test_antigravity_repaint_skips_when_live_geometry_is_not_proven(pane, monkeypatch):
    pane["command"] = "agy"
    pane["screen"] = _agy_screen()
    monkeypatch.setattr(
        holo_terminal.ptyd_client, "list_sessions",
        lambda: [{"id": "p1", "argv": ["agy"], "agent_kind": "agy", "alive": True}])
    assert actions._wait_until_prompt_ready("p1", "agy", time.monotonic() + _READY_S)
    assert pane["resizes"] == []


@pytest.mark.parametrize("pane_cmd", [
    "claude", "codex", "opencode", "qwen", "grok", "hermes", "kimi",
])
def test_antigravity_repaint_trigger_never_reaches_other_runtimes(pane, pane_cmd):
    pane["command"] = pane_cmd
    assert actions._wait_until_prompt_ready("p1", pane_cmd, time.monotonic() + _READY_S)
    assert pane["resizes"] == []
    assert pane["captures"] == 0


def test_antigravity_protocol_residue_is_ready_but_a_real_draft_is_not(pane):
    residue = "1;1u" * 38
    pane["command"] = "agy"
    pane["screen"] = _agy_screen(residue, width=300)
    assert actions._wait_until_prompt_ready("p1", "agy", time.monotonic() + _READY_S)

    actions._antigravity_ready_panes.clear()
    pane["screen"] = _agy_screen("hello there")
    assert not actions._wait_until_prompt_ready(
        "p1", "agy", time.monotonic() + 0.02)


_AGY_MODE_HINT = "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)"


def _agy_1527_screen(composer_content: str = _AGY_MODE_HINT, transcript: str = "") -> str:
    """Antigravity 1.5.27's fresh pane (live 2026-12-13): banner, a model warning, and the
    agent-mode hint drawn INSIDE the empty composer, with the model in the footer."""
    return "\n".join([
        "          ▄▀▀▄        Antigravity CLI 1.5.27",
        "⚠ Warning",
        '  ⎿  "Gemini 4 Argon (High)" is no longer available. Using "Gemini 4 Neon (High)".',
        transcript,
        "─" * 300,
        "> " + composer_content,
        "─" * 300,
        "? for shortcuts" + " " * 200 + "auto · Gemini 4 Neon · high",
    ])


def test_antigravity_mode_hint_in_the_empty_composer_is_ready(pane):
    """The mode hint is a catalogued placeholder, not a draft. Reading it as text held a fresh
    pane "not ready" for the whole budget, and the first send was refused after a long spinner."""
    pane["command"] = "antigravity"
    pane["screen"] = _agy_1527_screen()
    assert actions._wait_until_prompt_ready("p1", "antigravity", time.monotonic() + _READY_S)

    actions._antigravity_ready_panes.clear()
    pane["screen"] = _agy_1527_screen("hello there")
    assert not actions._wait_until_prompt_ready(
        "p1", "antigravity", time.monotonic() + 0.02)


def test_antigravity_first_send_lands_with_the_mode_hint_showing(pane, agy_ready_wait):
    pane["command"] = "antigravity"
    pane["screen"] = _agy_1527_screen()
    pane["screen_after_enter"] = _agy_1527_screen(transcript="> hi\n  Hello!")
    r = actions.send_to_pane_by_id("p1", text="hi", enter=True, source=SENDBOX)
    assert r.get("submit_error") is None
    assert r["submitted"] is True
    assert [(data, atomic) for _sid, data, _source, atomic in pane["writes"]] == [
        (b"hi", True), (b"\r", False)]


def test_antigravity_overwritten_closing_rule_and_shortcut_footer_are_still_ready(pane):
    """Once the kitty reports span several 300-column rows they overwrite both the closing
    composer rule and ``? for shortcuts``.  The model footer plus an empty one-rule composer is
    still an idle prompt; a genuine draft in that same shape remains a veto.
    """
    residue = ("1;1u" * 20) + "1;\n1u" + ("1;1u" * 20)
    pane["command"] = "agy"
    pane["screen"] = "\n".join([
        "> hi", "  Hello!", "─" * 300,
        "> " + residue,
        # By this repaint even the ready/model footer has been completely overwritten.
    ])
    assert actions._wait_until_prompt_ready("p1", "agy", time.monotonic() + _READY_S)

    actions._antigravity_ready_panes.clear()
    pane["screen"] = pane["screen"].replace("> " + residue, "> hello there" + residue)
    assert not actions._wait_until_prompt_ready(
        "p1", "agy", time.monotonic() + 0.02)


def test_antigravity_readiness_timeout_writes_no_bytes_ledger_or_chat_turn(pane):
    pane["command"] = "antigravity"
    pane["screen"] = "Do you trust the contents of this folder?\n↑/↓ Navigate · enter Confirm"
    r = actions.send_to_pane_by_id("p1", text="hi", enter=True, source=SENDBOX)
    assert r == {
        "ok": False, "sent": False, "submitted": False,
        "submit_error": "Antigravity is not ready to accept prompts",
        "submit_verify": {"ledger_event": False, "composer_cleared": None,
                          "session_echo": None, "extra_enters": 0,
                          "readiness": "timeout"},
    }
    assert pane["resizes"] == [("p1", 300, 299), ("p1", 300, 300)]
    assert pane["writes"] == []


def test_antigravity_trust_and_signing_screens_are_not_ready():
    assert actions._antigravity_capture_is_unblocked(
        "Do you trust the contents?\n↑/↓ Navigate · enter Confirm") is False
    assert actions._antigravity_capture_is_unblocked("Signing in…") is False
    assert actions._antigravity_capture_is_unblocked(
        "You are currently not signed in") is False
    assert actions._antigravity_capture_is_unblocked(
        "Verifying your account...") is False
    assert actions._antigravity_capture_is_unblocked("⠋ Running...") is False


def test_antigravity_boot_swallow_with_clear_composer_is_visible_failure(pane):
    pane["command"] = "antigravity"
    ready = _agy_screen()
    # Readiness is painted, but after Enter the CLI clears the box without ever echoing the
    # human turn — the auditor's 8/8 live boot-swallow shape.
    pane["screens"] = [ready, ready, ready, ready, ready, ready, ready]
    result = actions.send_to_pane_by_id("p1", text="hi", enter=True, source=SENDBOX)
    assert result["submitted"] is False
    assert result["submit_verify"] == {
        "ledger_event": True, "composer_cleared": True,
        "session_echo": False, "extra_enters": 0,
    }
    assert "no positive session acceptance" in result["submit_error"]


def test_antigravity_first_account_swallow_replays_without_a_second_human_event(pane, agy_ready_wait):
    pane["command"] = "antigravity"
    pane["screen"] = _agy_screen()
    pane["screen_after_enter"] = _agy_screen(
        "", "⚠ Verifying your account...\nWe're finishing verifying your account eligibility.")
    pane["screen_after_unattributed_enter"] = _agy_screen("", "> hi")

    result = actions.send_to_pane_by_id("p1", text="hi", enter=True, source=SENDBOX)

    assert result["submitted"] is True
    assert result["submit_verify"] == {
        "ledger_event": True, "composer_cleared": True,
        "session_echo": True, "extra_enters": 0,
    }
    assert result["input_seq"] == 1
    assert len(pane["ledger_events"]) == 1
    assert [(data, source, atomic) for _sid, data, source, atomic in pane["writes"]] == [
        (b"hi", SENDBOX, True), (b"\r", SENDBOX, False),
        (b"hi", None, True), (b"\r", None, False),
    ]


@pytest.mark.parametrize("unsafe", ["ledger_advanced", "operator_draft", "later_turn"])
def test_antigravity_account_replay_aborts_when_exact_first_turn_guard_is_lost(pane, unsafe):
    pane["command"] = "antigravity"
    pane["screen"] = _agy_screen(
        "operator draft" if unsafe == "operator_draft" else "",
        "⚠ Verifying your account...\nWe're finishing verifying your account eligibility.")
    first = {"seq": 1, "source": SENDBOX, "at": 112.0,
             "text": "hi", "sources": [SENDBOX]}
    pane["seq"] = 1
    pane["ledger_events"] = [first]
    if unsafe == "ledger_advanced":
        pane["seq"] = 2
        pane["ledger_events"].append({
            "seq": 2, "source": "direct_terminal", "at": 113.0,
            "text": "new input", "sources": ["direct_terminal"],
        })
    ledger = {"input_seq": 2 if unsafe == "later_turn" else 1,
              "input_events": [first], "session_started_at": 111.0}
    failed = {"submitted": False, "submit_verify": {
        "ledger_event": True, "composer_cleared": True,
        "session_echo": False, "extra_enters": 0,
    }}

    result = actions._recover_antigravity_first_swallow(
        "p1", "hi", b"hi", SENDBOX, ledger, failed, "antigravity")

    assert result is failed
    assert pane["writes"] == []


def test_antigravity_dismissed_trust_scrollback_does_not_block_ready_composer(pane, agy_ready_wait):
    pane["command"] = "agy"
    stale_trust = "\n".join([
        "Accessing workspace:",
        "Do you trust the contents of this project?",
        "Antigravity CLI requires permission to read, edit, and execute files here.",
        "> Yes, I trust this folder",
        "↑/↓ Navigate · enter Confirm",
    ])
    ready = _agy_screen("", stale_trust)
    accepted = _agy_screen("", stale_trust + "\n> hi")
    pane["screens"] = [ready, ready, accepted, accepted, accepted, accepted]

    r = actions.send_to_pane_by_id("p1", text="hi", enter=True, source=SENDBOX)

    assert r["submitted"] is True
    assert [(data, atomic) for _sid, data, _source, atomic in pane["writes"]] == [
        (b"hi", True), (b"\r", False)]


def test_a_running_turn_counts_as_session_evidence(pane):
    """A long streaming reply can scroll the echo out of the viewport — but only while an
    active-turn footer is showing, and that footer is itself the positive evidence."""
    pane["screen"] = "\n".join([
        "…streamed prose that scrolled the echo away…",
        "─" * 120,
        "❯ ",
        "─" * 120,
        "  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt",
    ])
    r = actions.send_to_pane_by_id("p1", text="tell me a long story", enter=True,
                                   source=SENDBOX)
    assert r["submitted"] is True and r["submit_verify"]["session_echo"] is True


@pytest.mark.parametrize(
    "kind,user_rows",
    [
        ("qwen", ["> tell me a long story about a", "lighthouse"]),
        ("hermes", ["● tell me a long story about a", "lighthouse"]),
    ],
)
def test_wrapped_long_prompt_echo_is_positive_session_acceptance(pane, kind, user_rows):
    message = "tell me a long story about a lighthouse"
    pane["command"] = kind
    pane["screen"] = "\n".join([
        *user_rows,
        "A reply that must not be mistaken for the user echo.",
        "─" * 120,
        "❯ ",
        "─" * 120,
        "idle footer",
    ])
    assert actions._session_shows_message("p1", message, kind) is True


@pytest.mark.parametrize("kind,marker", [("qwen", ">"), ("hermes", "●")])
def test_genuinely_absent_long_prompt_is_not_session_acceptance(pane, kind, marker):
    pane["command"] = kind
    pane["screen"] = "\n".join([
        f"{marker} tell me a long story about a mountain",
        "A different reply.",
        "─" * 120,
        "❯ ",
        "─" * 120,
        "idle footer",
    ])
    assert actions._session_shows_message(
        "p1", "tell me a long story about a lighthouse", kind) is False


def test_old_activity_marker_above_composer_is_not_current_acceptance(pane):
    pane["screen"] = _claude_screen("", "older turn\nesc to interrupt")
    r = actions.send_to_pane_by_id(
        "p1", text="new swallowed turn", enter=True, source=SENDBOX)
    assert r["submitted"] is False
    assert r["submit_verify"]["composer_cleared"] is True
    assert r["submit_verify"]["session_echo"] is False
    assert r["submit_verify"]["extra_enters"] == 0


def test_a_transcript_copy_above_the_composer_is_not_a_false_failure(pane):
    """The screen fixture keeps the submitted message in the TRANSCRIPT; only the composer
    region may decide. A verifier reading raw screen rows would fail every send forever after
    its first success — the exact false-positive V1's drive.py documents."""
    pane["screen"] = _claude_screen("")   # transcript holds "say exactly: probe one"
    r = actions.send_to_pane_by_id("p1", text="say exactly: probe one", enter=True,
                                   source=SENDBOX)
    assert r["submitted"] is True and r["submit_verify"]["composer_cleared"] is True


def test_machine_sends_are_exempt_from_verification(pane):
    """No declared source = a machine caller (crew, conveyor, loop engine). They keep their own
    delivery recipes; the send result shape is unchanged for them — no submitted field, no
    retry Enters, no verification captures beyond the baseline read."""
    # The box is empty when the machine types (pop-up guard, audit rework #6: text already sitting
    # in a box that nobody here typed is not a ready input, so a machine send would be refused);
    # after its Enter the text is STILL in the composer — a submit that did not take, which a
    # machine send must neither verify nor retry.
    pane["screen"] = _claude_screen("")
    pane["screen_after_unattributed_enter"] = _claude_screen("machine text still here")
    r = actions.send_to_pane_by_id("p1", text="machine text still here", enter=True)
    assert r["ok"] is True and "submitted" not in r and "submit_verify" not in r
    assert len(_enters(pane)) == 1


def test_text_without_enter_is_not_verified(pane):
    """enter=False types WITHOUT submitting (the review-first path) — there is nothing to
    verify, and 'still in the composer' is the DESIRED state."""
    r = actions.send_to_pane_by_id("p1", text="draft", source=SENDBOX)
    assert r["ok"] is True and "submitted" not in r


def test_the_live_settle_constants_are_the_proven_ones():
    """The fixture zeroes the sleeps; THESE are the shipped values. 0.35 s is V1 crew/drive.py's
    battle-proven pre-Enter settle (its _PRE_ENTER_SETTLE), 0.6 s its post-Enter settle; the
    retry bound matches its _EXTRA_ENTERS. Import-time read, before the fixture patches."""
    import importlib
    src = Path(actions.__file__).read_text(encoding="utf-8")
    assert "_PRE_ENTER_SETTLE_S = 0.35" in src
    assert "_SUBMIT_RETRY_SETTLE_S = 0.6" in src
    assert "_SUBMIT_EXTRA_ENTERS = 2" in src


# ------------------------------------------------------------------ the route passes it through
def test_route_serves_the_submit_verdict(pane, monkeypatch):
    """The send door's response carries the verdict — 200 (the bytes were delivered) with
    submitted:false + submit_error, which the UI's sendNotice turns into the operator's
    notice. The route must not laund a failed submit into a bare ok:true."""
    import asyncio
    import importlib
    import httpx
    appmod = importlib.import_module("app")
    pane["screen"] = _claude_screen("say exactly: probe four")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.post("/api/pane/p1/send",
                                json={"pane_id": "p1", "text": "say exactly: probe four",
                                      "enter": True})
    r = asyncio.run(_go())
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["submitted"] is False
    assert "still in the pane's composer" in body["submit_error"]


# --------------------------------------------------------------- 3. the operator-visible half
_STATIC = Path(__file__).resolve().parent.parent / "static"
_APP_JS = (_STATIC / "app.js").read_text(encoding="utf-8")

requires_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


@requires_node
def test_sendNotice_outranks_everything_with_NOT_SUBMITTED():
    """The shipped sendNotice, executed (not grepped): submitted:false wins even when the body
    also carries a transcript refusal — a turn that never entered the session has no transcript
    status worth reporting."""
    from test_item3_ui_half import _extract_js_function
    harness = textwrap.dedent("""
        const [src, casesJson] = process.argv.slice(1);
        const sendNotice = new Function(src + "\\nreturn sendNotice;")();
        console.log(JSON.stringify(JSON.parse(casesJson).map((c) => sendNotice(c, "sent ✓"))));
    """)
    src = _extract_js_function(_APP_JS, "sendNotice")
    cases = [
        {"ok": True, "sent": True, "submitted": False,
         "submit_error": "message did not submit — still in the pane's composer after 3 Enter(s)"},
        {"ok": True, "submitted": False,
         "chat_history_skipped": [{"reason": "size_cap", "queued": False}]},
        {"ok": True, "sent": True, "submitted": True},   # a verified send is an ordinary send
    ]
    node = subprocess.run(["node", "-e", harness, "--", src, json.dumps(cases)],
                          capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert node.returncode == 0, node.stderr
    got = json.loads(node.stdout)
    assert got[0]["cls"] == "bad" and got[0]["msg"].startswith("NOT SUBMITTED — ")
    assert "still in the pane's composer" in got[0]["msg"]
    assert got[1]["cls"] == "bad" and got[1]["msg"].startswith("NOT SUBMITTED")
    assert got[2] == {"msg": "sent ✓", "cls": "ok"}


def test_the_two_call_submit_shape_is_extinct_in_app_js():
    """No send caller may assemble a submit client-side any more: the literal `{ key: "enter" }`
    send is gone from app.js (comment-blanked scan, so prose naming the old shape does not
    count). The answer pop-up's dynamic `{ key: k }` path is a menu answer, not a message
    submit, and stays."""
    from test_item3_ui_half import _code_only
    assert 'key: "enter"' not in _code_only(_APP_JS)


def test_both_composers_submit_in_one_call():
    """The live composer posts {text, enter:true} — found in the code, not the comments. The live
    composer lives in static/attach_composer.js now (app.js only mounts it). (Talk's autoSend, the
    other composer, retired on 2026-10-30 with the browser HologramChat.)"""
    from test_item3_ui_half import _code_only
    code = _code_only(_APP_JS)
    assert code.count("enter: true") >= 1   # /exit
    module = (Path(__file__).resolve().parent.parent / "static" / "attach_composer.js"
              ).read_text(encoding="utf-8")
    assert _code_only(module).count("enter: true") >= 1   # the live composer


#: Deadline for a pane that IS ready: returns at once, so a generous budget costs nothing — and
#: 20 ms was shorter than one tick of Windows' monotonic clock (~15.6 ms), so it could expire
#: before the first look. (The vetoes keep their short deadline: they wait it out by design.)
_READY_S = 2.0


# ------------------------------------------- long messages go in pieces, one turn, never cut
_START, _END = b"\x1b[200~", b"\x1b[201~"


def _long_message(target_bytes: int = 24_000) -> str:
    """A multi-line message the size that broke Antigravity live (24,309 bytes, 2026-12-13), with
    multi-byte characters so a careless cut would split one."""
    line = "Section — the engine’s memory ladder keeps procedures, notes and tables in order. "
    out, n = [], 0
    while n < target_bytes:
        out.append(f"{len(out):04d} {line}")
        n += len(out[-1].encode()) + 1
    return "\n".join(out) + "\nWhat is the memory ladder for?"


@pytest.mark.parametrize("size", [16, 100, 2048])
def test_message_pieces_rejoin_exactly_and_cut_only_on_safe_bytes(size):
    body = _long_message(6_000).encode()
    for payload in (body, _START + body + _END, ("x" * 50 + "\r\n" * 40 + "é" * 300).encode()):
        pieces = actions._message_pieces(payload, size)
        assert b"".join(pieces) == payload
        for i, piece in enumerate(pieces):
            piece.decode("utf-8")                        # no character split across pieces
            if i < len(pieces) - 1:
                assert piece[-1:] not in (b"\r", b"\n", b"\x1b")   # no early submit, no ESC carry
        if payload.startswith(_START):
            assert pieces[0].startswith(_START) and pieces[-1].endswith(_END)
            assert all(_START not in p and _END not in p for p in pieces[1:-1])


def test_a_short_message_is_still_one_write(pane):
    pane["screen"] = _claude_screen("", "hi")
    actions.send_to_pane_by_id("p1", text="hi", enter=True, source=SENDBOX)
    assert [(w[1], w[3]) for w in pane["writes"]] == [(b"hi", True), (b"\r", False)]


def _guarded_input(pane, monkeypatch, fail_at=None):
    """The fixture's ptyd double, taught the line_guard keyword; ``fail_at`` (a write index)
    answers that write as cut short, the way ptyd reports a deadline drop."""
    inner = actions.ptyd_client.input
    guards = []

    def _input(sid, data, source=None, atomic=False, line_guard="", expect=None):
        guards.append(line_guard)
        if fail_at is not None and len(guards) - 1 == fail_at:
            pane["writes"].append((sid, data, source, atomic))
            return {"ok": False, "written": len(data) // 2, "dropped": len(data) - len(data) // 2}
        return inner(sid, data, source=source, atomic=atomic)

    monkeypatch.setattr(actions.ptyd_client, "input", _input)
    return guards


def test_a_long_human_message_goes_in_pieces_and_lands_as_one_turn(pane, monkeypatch):
    """24 KB in one write outlived ptyd's 10 s budget on a slow reader: the tail and the paste
    terminator were dropped and the send refused. In pieces, each write has its own budget."""
    guards = _guarded_input(pane, monkeypatch)
    text = _long_message()
    pane["screen"] = _claude_screen("", " ".join(text.splitlines()[-2:]))   # the echoed tail
    r = actions.send_to_pane_by_id("p1", text=text, enter=True, source=SENDBOX)

    *pieces, enter = pane["writes"]
    assert enter[1] == b"\r" and enter[3] is False
    assert len(pieces) > 1 and all(atomic for _s, _d, _src, atomic in pieces)
    assert all(len(d) <= actions._MESSAGE_CHUNK_BYTES + len(_START) for _s, d, _src, _a in pieces)
    assert b"".join(d for _s, d, _src, _a in pieces) == _START + text.encode() + _END
    assert all(src == SENDBOX for _s, _d, src, _a in pane["writes"])
    assert guards[0] == "" and set(guards[1:len(pieces)]) == {"own"}   # nobody joins mid-message
    assert [e["text"] for e in pane["ledger_events"]] == [text]          # ONE turn, whole
    assert r["submitted"] is True


def test_a_long_message_cut_mid_way_is_not_submitted(pane, monkeypatch):
    _guarded_input(pane, monkeypatch, fail_at=2)
    pane["screen"] = _claude_screen("")
    r = actions.send_to_pane_by_id("p1", text=_long_message(), enter=True, source=SENDBOX)
    assert r["ok"] is False and r.get("submitted") is not True
    assert len(pane["writes"]) == 3                          # stopped at the cut piece…
    assert all(w[1] != b"\r" for w in pane["writes"])        # …and never pressed Enter
    assert pane["ledger_events"] == []


def test_a_long_machine_write_is_unchanged(pane, monkeypatch):
    """Crew briefings and engine commands carry no source: they keep their single write and the
    pop-up guard's one look (this change is the composer's)."""
    _guarded_input(pane, monkeypatch)
    text = _long_message(6_000)
    pane["screen"] = _claude_screen("")
    actions.send_to_pane_by_id("p1", text=text, enter=False)
    assert [w[1] for w in pane["writes"]] == [_START + text.encode() + _END]
