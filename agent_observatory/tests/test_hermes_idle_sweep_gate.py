"""The archive sweep's skip gate for a pane that NEVER goes quiet (hermes) — F1, run 2026-07-26_0005.

Hermes paints a ticking clock in its footer (``⏲ 59s │ ✓ 6m``) and, at the prompt, a bare
elapsed-seconds counter at column 0. On the strip feed the sweep reads, each repaint arrives as NEW
ROWS: live 2026-07-26 an IDLE hermes pane (7b84503383db) grew its capture from 782 to 826 rows in
12 seconds while nothing happened. So ptyd's ``last_activity`` tracked wall clock and the raw
capture hash changed every tick — the activity pre-gate could never skip the pane and every sweep
re-parsed it and re-synced three stores that never changed (run 2026-07-26_0003 AU finding F1).

The fix is a PER-KIND branch at the gate: hermes' skip signature is the capture with the repaint
frame masked out (``hermes_transcript.sweep_signature_lines``); every other kind keeps the
last_activity tuple and the verbatim capture hash, byte-identical. Both halves are pinned here.
"""
from __future__ import annotations

import hashlib

import pytest

from observatory import config, holo_terminal
from observatory import hermes_transcript as HT
from runtime import loops as L


# The live frame, verbatim from pane 7b84503383db (122x43): a settled reply, then hermes'
# footer + rules + hint bar, then the idle counter rows it repaints once a second.
_REPLY = [
    "╭─ ⚕ Hermes ─────────────────────────────────────────╮",
    "    hey! what are we working on today?",
    "╰────────────────────────────────────────────────────╯",
]
_FOOTER = [
    "",
    " ⚕ MiniMax-M3 │ 18.4K/1M │ [░░░░░░░░░░] 2% │ 55s │ ⏲ 2s │ ✓ 26s",
    "──────────────────────────────────────────────────────",
    "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel",
    "──────────────────────────────────────────────────────",
]


def _idle_churn(n: int) -> list:
    """What an idle hermes pane appends to its strip: the counter, ticking, and blank padding."""
    out = []
    for i in range(2, 2 + n):
        out += ["", str(i), "", "", ""]
        out += [" ⚕ MiniMax-M3 │ 18.4K/1M │ [░░░░░░░░░░] 2% │ 55s │ ⏲ 2s │ ✓ {}m".format(i),
                "──────────────────────────────────────────────────────"]
    return out


# ── the signature itself ──────────────────────────────────────────────────────

def test_non_hermes_signature_is_the_verbatim_capture_hash():
    """THE PIN: no other kind's gating changes by one byte."""
    cap = "\n".join(_REPLY + _FOOTER + _idle_churn(3))
    want = hashlib.sha1(cap.encode("utf-8", "replace")).hexdigest()
    for kind in ("claude", "codex", "opencode", "kimi", "qwen", "grok", "wavefront", "", None):
        assert L._capture_signature(kind, cap) == want, kind
    # …including antigravity's second stream (extra), which is concatenated exactly as before.
    extra = "the live screen\nsecond stream"
    want_extra = hashlib.sha1((cap + extra).encode("utf-8", "replace")).hexdigest()
    assert L._capture_signature("antigravity", cap, extra) == want_extra
    assert L._capture_signature("claude", cap, None) == want


def test_hermes_idle_churn_leaves_the_signature_unchanged():
    a = "\n".join(_REPLY + _FOOTER)
    b = "\n".join(_REPLY + _FOOTER + _idle_churn(6))
    assert hashlib.sha1(a.encode()).hexdigest() != hashlib.sha1(b.encode()).hexdigest()  # raw: churns
    assert L._capture_signature("hermes", a) == L._capture_signature("hermes", b)
    assert L._capture_signature("HERMES", b) == L._capture_signature("hermes", b)


def test_hermes_signature_changes_on_a_new_prose_row():
    idle = "\n".join(_REPLY + _FOOTER + _idle_churn(4))
    active = "\n".join(_REPLY + _FOOTER + _idle_churn(4)
                       + ["╭─ ⚕ Hermes ───╮", "    and here is the next reply.", "╰──────────────╯"])
    assert L._capture_signature("hermes", idle) != L._capture_signature("hermes", active)


def test_hermes_signature_changes_on_a_new_tool_row():
    idle = "\n".join(_REPLY + _FOOTER + _idle_churn(2))
    working = "\n".join(_REPLY + _FOOTER + _idle_churn(2) + ["  ┊ 💻 $         echo probe  0.1s"])
    assert L._capture_signature("hermes", idle) != L._capture_signature("hermes", working)


def test_the_mask_keeps_every_content_row_and_drops_only_chrome():
    kept = HT.sweep_signature_lines(_REPLY + _FOOTER + _idle_churn(3)
                                    + ["  ┊ 💻 $         echo probe  0.1s"])
    assert kept == [_REPLY[0].strip(), "hey! what are we working on today?", _REPLY[2].strip(),
                    "┊ 💻 $         echo probe  0.1s"]


# ── the gate, end to end ──────────────────────────────────────────────────────

@pytest.fixture
def swept(tmp_path, monkeypatch):
    """A sweep over one fake live pane, with the three stores in tmp_path."""
    from chat_history import store as ch
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "chat")
    monkeypatch.setattr(config, "CODE_HISTORY_DIR", tmp_path / "code")
    monkeypatch.setattr(config, "TOOL_CALLS_DIR", tmp_path / "tools")
    for d in (config.CHAT_HISTORY_DIR, config.CODE_HISTORY_DIR, config.TOOL_CALLS_DIR):
        d.mkdir(parents=True)
    monkeypatch.setattr(ch, "resolve_pane", lambda pid: {
        "pane_id": pid, "addr": pid, "runtime": "hermes", "command": "hermes",
        "cwd": "/tmp/ws", "created_at": 1.0})
    L._archive_watch.clear()
    yield tmp_path
    L._archive_watch.clear()


def _drive(monkeypatch, kind, captures, activities):
    """Run one sweep per capture; return (capture_calls, parse_calls)."""
    seen = {"cap": 0, "parse": 0}
    state = {"i": 0}

    def _list_panes_rich():
        i = min(state["i"], len(activities) - 1)
        return [{"pane_id": "pane0001abcd", "addr": "pane0001abcd", "agent_kind": kind,
                 "command": kind, "cwd": "/tmp/ws", "created_at": 1.0,
                 "last_activity": activities[i], "pane_width": 122, "pane_height": 43}]

    def _capture(addr, scrollback=None, **kw):
        seen["cap"] += 1
        return captures[min(state["i"], len(captures) - 1)]

    parsers = {"hermes": L.hermes_transcript_mod, "claude": L.claude_transcript_mod}
    real_parse = parsers[kind].parse

    def _parse(lines, **kw):
        seen["parse"] += 1
        return real_parse(lines, **kw)

    monkeypatch.setattr(holo_terminal, "list_panes_rich", _list_panes_rich)
    monkeypatch.setattr(holo_terminal, "capture", _capture)
    monkeypatch.setattr(parsers[kind], "parse", _parse)
    for i in range(len(captures)):
        state["i"] = i
        L._archive_chat_history_once()
    return seen


def test_an_idle_hermes_pane_is_swept_once_not_every_tick(swept, monkeypatch):
    """The F1 pin: the pane emits bytes every second (last_activity moves, the raw capture grows),
    but no CONTENT row is painted — so only the first sweep parses and syncs."""
    caps = ["\n".join(_REPLY + _FOOTER + _idle_churn(n)) for n in (1, 3, 6, 9)]
    seen = _drive(monkeypatch, "hermes", caps, [100.0, 101.0, 102.0, 103.0])
    assert seen["parse"] == 1, "an idle hermes pane was re-parsed on every sweep"
    md = list((config.CHAT_HISTORY_DIR).glob("*.md"))
    assert len(md) == 1
    before = md[0].read_bytes()
    _drive(monkeypatch, "hermes", caps[-1:] * 3, [110.0, 111.0, 112.0])
    assert md[0].read_bytes() == before, "an idle sweep rewrote the chat file"


def test_a_new_hermes_turn_is_captured_on_the_next_sweep(swept, monkeypatch):
    """The other direction: masking must never make the sweep blind to real output."""
    idle = "\n".join(_REPLY + _FOOTER + _idle_churn(2))
    grown = "\n".join(_REPLY + _FOOTER + _idle_churn(2)
                      + ["╭─ ⚕ Hermes ───╮", "    the second reply lands here.", "╰──────────────╯"]
                      + _FOOTER)
    seen = _drive(monkeypatch, "hermes", [idle, idle, grown], [100.0, 101.0, 102.0])
    assert seen["parse"] == 2, "the new turn did not re-open the gate"
    md = list((config.CHAT_HISTORY_DIR).glob("*.md"))[0].read_text(encoding="utf-8")
    assert "the second reply lands here." in md
    assert "hey! what are we working on today?" in md


def test_a_non_hermes_pane_still_skips_before_the_capture(swept, monkeypatch):
    """THE PIN, live: an unchanged last_activity tuple means a non-hermes pane is not even
    captured — the cheap gate every other CLI relies on is untouched.

    claude's FIRST pass costs two captures since 2026-08-11: the chat screen plus the
    scrollback strip the code/tool sync reads now that claude is in SCROLLBACK_EXTRACT_KINDS
    (measured scroll-off under the direct spawn). TWO is the whole budget — the strip and the
    screen are the two frames `loops._extract_frames` reads, and the screen frame is the
    capture the sweep already took, not a third ptyd call. The pin is about the IDLE sweeps
    after it: they still add nothing."""
    from chat_history import store as ch
    monkeypatch.setattr(ch, "resolve_pane", lambda pid: {
        "pane_id": pid, "addr": pid, "runtime": "claude", "command": "claude",
        "cwd": "/tmp/ws", "created_at": 1.0})
    cap = "\n".join(["❯ hi", "", "● hello there", ""])
    seen = _drive(monkeypatch, "claude", [cap] * 4, [100.0, 100.0, 100.0, 100.0])
    assert seen["cap"] == 2, "an idle claude pane captured MORE than screen + strip"
    assert seen["parse"] == 1


def test_a_tool_row_glued_behind_the_hint_bar_still_moves_the_signature():
    """The mask must not swallow a real tool call: at the 300x300 spawn geometry hermes glues the
    hint bar in front of its ``┊`` rows (live pane 0af56f46a533), and the hint bar alone IS chrome.
    Re-anchored first, the row counts as content — so the sweep that runs the call is not skipped."""
    idle = "\n".join(_REPLY + _FOOTER + _idle_churn(3))
    ran = "\n".join(_REPLY + _FOOTER + _idle_churn(3)
                    + ["⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel"
                       "  ┊ 💻 $         echo probe  0.1s"])
    assert L._capture_signature("hermes", idle) != L._capture_signature("hermes", ran)
    assert HT.sweep_signature_lines(ran.splitlines())[-1] == "┊ 💻 $         echo probe  0.1s"
