"""P1a/P1c — GET /api/session_log/{addr}/latest_reply (HoloChat voice-out source).

The endpoint returns the COMPLETE latest assistant reply for a pane so the talk page can
speak it (TTS) without brittle client-side reflow stitching. Read-only.

P1c: the reply TEXT is sourced from the pane's STORED clean chat (the deduped, role-tagged turns
`/api/chat_history` serves), via `_convo_from_history` → marker lines — NOT a re-parse of the raw
PTY screen. Its hash is therefore a stable per-turn identity (dedupe survives screen repaints), and
a `covered` flag lets the page degrade gracefully for a CLI with no stored-chat parser.

We test the parser (`_latest_reply_from_lines`) as a pure function across the cases the plan calls
out — tool-interrupted multi-fragment replies, "agent hasn't replied yet", no user marker — and the
endpoint's JSON shape / hash / `complete` / `covered` with `_convo_from_history` + the working-state
capture monkeypatched (no real pane needed).
"""
from __future__ import annotations

import asyncio
import json

import app
# A11: /api/session_log/{addr}/latest_reply and its `_convo_from_history` helper live in
# api/pane_live.py now; `app.<name>` is only a re-export, so the stubs below must patch the
# OWNER module or the handler would keep calling the real helper.
from api import pane_live as pane_live_mod
from observatory import transcript as transcript_mod
from observatory import holo_terminal


def _call(addr):
    resp = asyncio.run(app.api_session_log_latest_reply(addr))
    return json.loads(resp.body)


# --------------------------------------------------------------------- parser (pure)
def test_parser_basic_single_reply():
    lines = ["❯ user", "do X", "", "● assistant", "Here is X", "line2", ""]
    assert app._latest_reply_from_lines(lines) == ("assistant", "Here is X\nline2")


def test_parser_concatenates_fragments_after_last_user():
    # an earlier turn, then the latest user, then TWO assistant fragments (tool-interrupted)
    lines = ["● assistant", "old reply", "",
             "❯ user", "q", "",
             "● assistant", "part one", "",
             "● assistant", "part two", ""]
    assert app._latest_reply_from_lines(lines) == ("assistant", "part one\npart two")


def test_parser_none_when_agent_has_not_replied_yet():
    # the latest message is the user's; no assistant text follows it
    lines = ["● assistant", "earlier", "", "❯ user", "new question", ""]
    assert app._latest_reply_from_lines(lines) == ("none", "")


def test_parser_empty_input():
    assert app._latest_reply_from_lines([]) == ("none", "")


def test_parser_no_user_marker_takes_all_assistant():
    lines = ["● assistant", "hi", "there", ""]
    assert app._latest_reply_from_lines(lines) == ("assistant", "hi\nthere")


# --------------------------------------------------------------------- endpoint
# P1c: the endpoint now sources the reply from the pane's STORED clean chat (the deduped, role-tagged
# turns `/api/chat_history` serves) via `_convo_from_history` → marker lines — NOT a re-parse of the
# raw PTY screen. So we patch `_convo_from_history` to feed the stored reply. The pane KIND (via the
# real `_screen_parser_for`) only decides the `covered` flag + source tag; `capture(lines=...)` still
# supplies the live tail for the `complete` working-state gate.
def _patch(monkeypatch, *, convo, kind, visible=""):
    monkeypatch.setattr(pane_live_mod, "_convo_from_history", lambda a: list(convo))
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: visible)
    monkeypatch.setattr(holo_terminal, "pane_pid", lambda *a, **k: 4321)
    monkeypatch.setattr(holo_terminal, "list_panes", lambda: [])
    monkeypatch.setattr(transcript_mod, "_agent_process", lambda pid: (4321, kind))


def test_endpoint_shape_complete_reply(monkeypatch):
    _patch(monkeypatch, convo=["❯ user", "q", "", "● assistant", "hello world", ""], kind="claude")
    d = _call("%99")
    assert d["addr"] == "%99"
    assert d["role"] == "assistant" and d["text"] == "hello world"
    assert d["source"] == "claude"
    assert d["complete"] is True            # no 'esc to interrupt' -> reply is final
    assert d["covered"] is True             # claude has a dedicated stored-chat parser
    assert isinstance(d["hash"], str) and len(d["hash"]) == 16


def test_endpoint_incomplete_while_processing(monkeypatch):
    _patch(monkeypatch, convo=["❯ user", "q", "", "● assistant", "partial", ""], kind="codex",
           visible="thinking...  esc to interrupt")
    d = _call("%1")
    assert d["text"] == "partial"
    assert d["complete"] is False           # 'esc to interrupt' present -> still working
    assert d["source"] == "codex" and d["covered"] is True
    assert d["hash"]                         # non-empty hash for non-empty text


def test_endpoint_no_coverage_for_shell(monkeypatch):
    # A shell pane: _agent_process finds no agent → no dedicated parser → covered:false + empty
    # "none" reply. The page renders a "no transcript" note (never a raw-screen dump) and never speaks.
    monkeypatch.setattr(pane_live_mod, "_convo_from_history", lambda a: [])
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: "shell, no agent")
    monkeypatch.setattr(holo_terminal, "pane_pid", lambda *a, **k: 7)
    monkeypatch.setattr(holo_terminal, "list_panes", lambda: [])
    monkeypatch.setattr(transcript_mod, "_agent_process", lambda pid: (None, None))
    d = _call("%7")
    assert d["role"] == "none" and d["text"] == "" and d["hash"] == ""
    assert d["source"] == "none" and d["covered"] is False


def test_endpoint_covered_false_when_kind_not_archived(monkeypatch):
    # `covered` is honest about STORED-CHAT coverage, not just a screen parser: a kind that HAS a
    # parser but is excluded from CHAT_HISTORY_ARCHIVE_KINDS never gets a stored chat, so it must
    # degrade to the "no transcript" note (covered:false) rather than a permanent "working…".
    monkeypatch.setattr(app.config, "CHAT_HISTORY_ARCHIVE_KINDS", ("claude",))   # opencode NOT archived
    _patch(monkeypatch, convo=["❯ user", "q", "", "● assistant", "hi", ""], kind="opencode")
    d = _call("%8")
    assert d["covered"] is False and d["role"] == "none" and d["text"] == "" and d["hash"] == ""
    # a claude pane stays covered under the same narrowed archive set
    _patch(monkeypatch, convo=["❯ user", "q", "", "● assistant", "hi", ""], kind="claude")
    assert _call("%8")["covered"] is True


def test_endpoint_covered_but_no_reply_yet(monkeypatch):
    # A claude pane whose stored chat has NO assistant turn after the latest user message yet:
    # covered:true (a parser exists) but role "none" → the page shows "working…", NOT "no transcript"
    # (so the head keeps mirroring the agent's thinking/working state while it replies).
    _patch(monkeypatch, convo=["● assistant", "old", "", "❯ user", "new q", ""], kind="claude")
    d = _call("%5")
    assert d["role"] == "none" and d["text"] == ""
    assert d["covered"] is True and d["source"] == "claude"


# ---------------------------------------------------- live-screen FALLBACK (crew 2026-07-17_0002)
# The stored chat is written by the 8s archive sweep, so a FINISHED reply can be missing there
# while it is plainly visible in the pane (sweep lag / a store hiccup / a long reply whose block
# header scrolled off the captured screen). Observed live: an opencode story reply completed on
# screen while latest_reply stayed {role:"none"} — so /talk never spoke it (mandatory live test B
# failure, auditor 2026-07-17). The endpoint now parses the LIVE capture (screen, then scrollback)
# with the SAME dedicated parser before answering "no reply". Read-only — nothing is minted.
_OPENCODE_SCREEN = "\n".join([
    "  ┃  hi tell a story",
    "",
    "    Once upon a time, a curious shell script",
    "    wandered into a directory it did not recognise.",
    "",
    "  ▣  Build · MiniMax-M3 · 3.6s",          # completion chip = chrome, must not leak into prose
])


def _patch_captures(monkeypatch, *, kind, convo, visible="", screen="", scroll=""):
    """Like _patch, but capture() answers per call shape: the working-state probe (lines=N), the
    plain screen fallback, and the scrollback fallback each get their own canned text."""
    monkeypatch.setattr(pane_live_mod, "_convo_from_history", lambda a: list(convo))

    def cap(*a, **k):
        if k.get("scrollback") is not None:
            return scroll
        if k.get("lines") is not None:
            return visible
        return screen

    monkeypatch.setattr(holo_terminal, "capture", cap)
    monkeypatch.setattr(holo_terminal, "pane_pid", lambda *a, **k: 4321)
    monkeypatch.setattr(holo_terminal, "list_panes", lambda: [])
    monkeypatch.setattr(transcript_mod, "_agent_process", lambda pid: (4321, kind))


def test_endpoint_falls_back_to_live_screen_when_store_lags(monkeypatch):
    # Stored chat carries ONLY the user turn (the auditor's exact live symptom) — the finished
    # reply is on the live screen: the endpoint must serve it, chrome-free.
    _patch_captures(monkeypatch, kind="opencode", convo=["❯ user", "hi tell a story", ""],
                    screen=_OPENCODE_SCREEN)
    d = _call("%41")
    assert d["role"] == "assistant"
    assert d["text"] == ("Once upon a time, a curious shell script wandered into a directory "
                         "it did not recognise.")
    assert "Build" not in d["text"] and d["complete"] is True and d["covered"] is True


def test_endpoint_falls_back_to_scrollback_when_screen_lost_it(monkeypatch):
    # The visible screen no longer holds a parseable reply (scrolled/repainted) — the scrollback
    # still does: second fallback stage recovers it.
    _patch_captures(monkeypatch, kind="opencode", convo=[],
                    screen="  ▣  Build · MiniMax-M3 · 3.6s", scroll=_OPENCODE_SCREEN)
    d = _call("%42")
    assert d["role"] == "assistant" and d["text"].startswith("Once upon a time")


def test_endpoint_no_fallback_while_the_pane_is_working(monkeypatch):
    # A reply mid-stream must NOT be spoken early: while the pane shows `esc to interrupt` the
    # completeness gate holds and the fallback stays out of it — role stays "none".
    _patch_captures(monkeypatch, kind="opencode", convo=["❯ user", "hi tell a story", ""],
                    visible="working… esc to interrupt", screen=_OPENCODE_SCREEN)
    d = _call("%43")
    assert d["role"] == "none" and d["text"] == "" and d["complete"] is False


def test_endpoint_stored_chat_still_wins_when_it_has_the_reply(monkeypatch):
    # The sweep remains the store of record: when the stored chat HAS the reply, the live screen
    # is never consulted for text (the fallback is a recovery path, not a second source of truth).
    _patch_captures(monkeypatch, kind="opencode",
                    convo=["❯ user", "hi tell a story", "", "● assistant", "the stored reply", ""],
                    screen=_OPENCODE_SCREEN)
    d = _call("%44")
    assert d["role"] == "assistant" and d["text"] == "the stored reply"


def test_endpoint_hash_is_stable_turn_identity(monkeypatch):
    # Req 5 (no double-speak): the dedupe key is the stored TURN, not a screen repaint — the same
    # reply turn hashes identically across polls, and only a NEW assistant turn changes the hash
    # (so the page speaks each reply exactly once, keyed on turn identity).
    _patch(monkeypatch, convo=["❯ user", "q", "", "● assistant", "answer one", ""], kind="claude")
    h1 = _call("%2")["hash"]
    assert _call("%2")["hash"] == h1        # unchanged stored turn → identical hash (no re-speak)
    _patch(monkeypatch, convo=["❯ user", "q", "", "● assistant", "answer one", "",
                               "❯ user", "q2", "", "● assistant", "answer two", ""], kind="claude")
    d2 = _call("%2")
    assert d2["text"] == "answer two" and d2["hash"] != h1   # a new turn → a new hash → spoken once
