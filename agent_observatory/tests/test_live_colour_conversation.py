"""Locks the LIVE Conversation panel's colour path (card: wire the colour classifier into the live
chat panel — on-demand re-parse, never the sweep).

The sibling card proved the colour CLASSIFIER on real captures. This card makes the panel the
operator looks at USE it for a LIVE claude/opencode pane. What could ship broken and look fine:

  * the panel falls back to the STORED chat when the store has settled turns — the store-first
    precedence (train 2026-07-31_0005) superseded the original colour-over-store wiring; the
    endpoint integration test feeds a distinct STORED sentinel and proves the store wins, with
    colour serving only when the store is still empty;
  * the colour path runs when it must NOT — a kind it never validated, a closed pane, an uncoloured
    capture — instead of falling back byte-for-byte (the None contract);
  * the never-on-the-sweep contract erodes because the endpoint now names the colour modules
    directly (the api/ scan) — pinned here AND by the two existing `..._is_never_wired...` tests.
"""
import json
from pathlib import Path

import pytest

pyte = pytest.importorskip("pyte")

from observatory import colour_transcript as ct  # noqa: E402
from observatory import claude_transcript  # noqa: E402
from observatory import opencode_screen  # noqa: E402
from colour_reparse import COLOUR_KINDS, reparse_conversation  # noqa: E402

RAW = Path(__file__).resolve().parent / "fixtures" / "raw"


def _load_raw(stem: str):
    """A live-recorded raw capture, rendered with its own geometry. ``newline=""`` is load-bearing —
    a raw capture positions text with carriage returns; universal-newline translation shreds it."""
    geom = json.loads((RAW / f"{stem}.geom.json").read_text(encoding="utf-8"))
    with open(RAW / f"{stem}.ansi", encoding="utf-8", newline="") as fh:
        return ct.render(fh.read(), geom["cols"], geom["rows"])


def _load_grid(stem: str):
    d = json.loads((RAW / f"{stem}.grid.json").read_text(encoding="utf-8"))
    pane = ct.PaneRender(cols=d["cols"], rows=d["rows"])
    pane.lines = [[ct.CellRun(fg=fg, bg=bg, text=text) for fg, bg, text in line]
                  for line in d["lines"]]
    return pane


# ── the sibling: what it returns, and when it falls back (None) ──────────────

def test_only_the_two_validated_clis_are_colour_driven():
    """A "per-CLI" capability is done only for the CLIs actually proven on real captures. Every other
    kind returns None here so its stored/shape path is untouched — even with a coloured pane in hand."""
    assert COLOUR_KINDS == ("claude", "opencode")
    pane = _load_raw("claude_live_user_and_prose")
    for kind in ("codex", "qwen", "grok", "antigravity", "kimi", "wavefront", "hermes", "shell", ""):
        assert reparse_conversation("addr", kind, pane=pane) is None, kind


def test_no_live_ring_falls_back(monkeypatch):
    """A closed/archived pane (or ptyd down / pyte missing) yields no ring — capture_attrs returns
    None — so the sibling returns None and the caller drops to the stored path."""
    from observatory import holo_terminal
    monkeypatch.setattr(holo_terminal, "capture_attrs", lambda addr: None)
    assert reparse_conversation("dead-pane", "claude") is None


def test_an_uncoloured_capture_falls_back():
    """The core fallback: a capture with no colour at all (NO_COLOR, a pipe, a dumb terminal, an
    already-stripped capture) must return None — never an all-prose guess."""
    pane = ct.render("hi\r\nthere\r\nno colour here\r\n", 40, 6)
    assert not ct.has_attributes(pane)            # precondition: genuinely uncoloured
    assert reparse_conversation("addr", "claude", pane=pane) is None
    assert reparse_conversation("addr", "opencode", pane=pane) is None


def test_the_sibling_is_a_faithful_wiring_not_a_reimplementation():
    """reparse_conversation must equal exactly the sanctioned pipeline the CLI script runs —
    classify(with the CLI's gutter setting) then parse(colours=). If it drifts, colour in the panel
    would diverge from colour on the command line, and only one could be right."""
    claude_pane = _load_raw("claude_live_user_and_prose")
    expect = claude_transcript.parse(claude_pane.text_lines(),
                                     colours=ct.classify(claude_pane, gutter_marker=False))
    assert reparse_conversation("addr", "claude", pane=claude_pane) == expect

    oc_pane = _load_raw("opencode_live_probe")
    expect_oc = opencode_screen.parse(oc_pane.text_lines(),
                                      colours=ct.classify(oc_pane, gutter_marker=True))
    assert reparse_conversation("addr", "opencode", pane=oc_pane) == expect_oc


# ── acceptance: the leaks the panel showed are gone under the colour path ────

def test_claude_model_dialog_is_not_a_typed_turn():
    """A live `/model` picker must not be archived/shown as a Claude user turn — the leak the whole
    series is about, now read off the terminal's own attributes through the live entry point."""
    pane = _load_raw("claude_live_choice_dialog")
    out = reparse_conversation("addr", "claude", pane=pane)
    assert out is not None
    assert "❯ user" not in out
    assert not any("Opus" in line and line.strip().startswith(("6.", "❯")) for line in out)


def test_claude_keeps_the_real_user_message_and_prose():
    """The typed message survives as a user turn (including its wrapped rows), and the model's prose
    is present — the correct-turns half of the acceptance."""
    pane = _load_raw("claude_live_user_and_prose")
    out = reparse_conversation("addr", "claude", pane=pane)
    assert out is not None
    assert "❯ user" in out
    assert any("You have joined coding session" in line for line in out)


def test_claude_code_and_diff_rows_are_not_shown_as_prose():
    """Code/diff rows classify as code and are kept out of the conversation prose — not dumped as
    text the way the shape sweep leaves them. Non-vacuous: the fixture genuinely renders these source
    fragments, and the Conversation view (include_tools=False) must carry none of them."""
    pane = _load_grid("claude_live_code_and_diff")
    raw = "\n".join(pane.text_lines())
    code_frags = ["return body, bg_block", "_classify_row", "accent_fgs", "has_attributes(pane)"]
    assert all(f in raw for f in code_frags)                 # the fixture DOES render this code
    out = reparse_conversation("addr", "claude", pane=pane)
    assert out is not None
    body = "\n".join(out)
    assert not any(f in body for f in code_frags)            # none of it leaks into the conversation


def test_live_claude_toolresult_diff_never_becomes_a_user_turn():
    """The regression this card's OWN live verification caught: a claude pane showing a tool-result
    compact diff (a file write / edit) must not have its diff rows archived as things the operator
    typed. Recorded live from a claude coder pane whose screen holds BOTH the real briefing user turn
    AND several diff hunks — through the live entry point, the real turn survives and NOT ONE line of
    the ` 190 +` / ` 193 -` diff block joins it as a typed turn (it is tool-result code, not a
    message). Covers the two live leak shapes: content diff rows AND the bare ` 163 +` empty-line
    rows that carry only a line-number accent."""
    pane = _load_grid("claude_live_toolresult_diff")
    out = reparse_conversation("addr", "claude", pane=pane)
    assert out is not None
    users = []
    cur = None
    for ln in out:
        if ln in ("❯ user", "● assistant"):
            cur = ln
        elif cur == "❯ user" and ln.strip():
            users.append(ln.strip())
    diff_leaks = [u for u in users if u[:5].rstrip("+- ").strip().isdigit()]
    assert diff_leaks == [], f"a compact diff row leaked into a user turn: {diff_leaks[:3]}"
    assert any("joined coding session" in u for u in users), "the real user turn must survive"


def test_opencode_drops_ls_output_and_click_to_expand_keeps_the_reply():
    """The sibling card's opencode win, now through the live panel path: the pane's `ls` output and
    its `Click to expand` chrome — which today's rules archive as things the operator typed — are
    gone, and the genuine reply survives."""
    pane = _load_raw("opencode_live_probe")
    before = opencode_screen.parse(pane.text_lines())
    after = reparse_conversation("addr", "opencode", pane=pane)
    assert after is not None
    assert any("oc_dialog_probe" in line for line in before)          # the leak, today's shape path
    assert any("Click to expand" in line for line in before)
    assert not any("oc_dialog_probe" in line for line in after)       # gone, by colour
    assert not any("Click to expand" in line for line in after)
    assert "Done. hello.py now prints bye." in after                  # the real reply survives


# ── the api/ wrapper + endpoint integration ─────────────────────────────────

def test_wrapper_returns_sibling_output_and_guards(monkeypatch):
    """`_live_colour_convo` runs the sibling over the LIVE ring (capture_attrs) and never raises —
    a sibling explosion degrades to None (fall back), it does not 500 the Conversation view."""
    from api import pane_live as pane_live_mod
    from observatory import holo_terminal
    pane = _load_raw("claude_live_user_and_prose")
    monkeypatch.setattr(holo_terminal, "capture_attrs", lambda addr: pane)
    out = pane_live_mod._live_colour_convo("addr", "claude")
    assert out is not None and "❯ user" in out
    assert pane_live_mod._live_colour_convo("addr", "codex") is None   # unsupported kind -> fall back

    import colour_reparse
    monkeypatch.setattr(colour_reparse, "reparse_conversation",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert pane_live_mod._live_colour_convo("addr", "claude") is None  # guarded, never raises


def _drive_session_log(monkeypatch, *, addr, command, capture_attrs, stored_convo):
    """Drive the real /api/session_log endpoint for one agent pane, isolated from ptyd/the store."""
    import app
    from api import pane_live as pane_live_mod
    from observatory import holo_terminal, config
    from observatory import transcript as transcript_mod
    from observatory import pane_cache

    pane_cache.SESSIONLOG.clear()
    monkeypatch.setattr(pane_cache, "pane_sig", lambda a: None)         # no caching -> always builds
    monkeypatch.setattr(holo_terminal, "pane_pid", lambda a: 4242)
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: "some screen text")
    monkeypatch.setattr(holo_terminal, "list_panes",
                        lambda: [{"pane_id": addr, "command": command}])
    monkeypatch.setattr(transcript_mod, "_agent_process", lambda pid: ("", command))
    monkeypatch.setattr(holo_terminal, "capture_attrs", lambda a: capture_attrs)
    monkeypatch.setattr(pane_live_mod, "_convo_from_history", lambda a: list(stored_convo))
    monkeypatch.setattr(pane_live_mod, "_session_log_chat_sig", lambda a: None)
    # keep the endpoint's best-effort assistant sync from touching the real store
    monkeypatch.setattr(config, "CHAT_HISTORY_ASSISTANT_ENABLED", False)
    import asyncio
    resp = asyncio.run(app.api_session_log(addr, tail=0, tools=0))
    return json.loads(resp.body)


def test_endpoint_serves_the_store_over_colour(monkeypatch):
    """STORE-FIRST (train 2026-07-31_0005 — this supersedes the colour-over-store precedence this
    file originally pinned): for a LIVE claude pane with settled turns in the store, the
    Conversation is the ACCUMULATED .md, and the colour re-derivation of the live ring must NOT
    replace it. The stored sentinel proves the store lane served; the colour text must be absent."""
    pane = _load_raw("claude_live_user_and_prose")
    stored = ["❯ user", "STORED_PHANTOM_SENTINEL", "", "● assistant", "stored reply", ""]
    data = _drive_session_log(monkeypatch, addr="claudepane", command="claude",
                              capture_attrs=pane, stored_convo=stored)
    assert data["source"] == "claude"
    body = "\n".join(data["lines"])
    assert "STORED_PHANTOM_SENTINEL" in body               # the store won
    assert "You have joined coding session" not in body    # colour did NOT replace it


def test_endpoint_falls_back_to_stored_when_the_ring_has_no_colour(monkeypatch):
    """Mandatory fallback, at the endpoint: a live pane whose capture carries NO colour (or a closed
    pane with no ring) serves the stored/shape path byte-for-byte — the sentinel reappears."""
    uncoloured = ct.render("just some plain text\r\non a dumb terminal\r\n", 40, 6)
    stored = ["❯ user", "STORED_PHANTOM_SENTINEL", "", "● assistant", "stored reply", ""]
    data = _drive_session_log(monkeypatch, addr="claudepane2", command="claude",
                              capture_attrs=uncoloured, stored_convo=stored)
    assert data["source"] == "claude"
    assert "STORED_PHANTOM_SENTINEL" in "\n".join(data["lines"])   # fell back to the stored path

    # and a closed pane (no ring at all) falls back the same way
    data2 = _drive_session_log(monkeypatch, addr="claudepane3", command="claude",
                               capture_attrs=None, stored_convo=stored)
    assert "STORED_PHANTOM_SENTINEL" in "\n".join(data2["lines"])


def _drive_with_sync_probe(monkeypatch, *, addr, capture_attrs, stored_convo=None,
                           screen="some screen text"):
    """Drive /api/session_log for a claude pane with the assistant write-sync ENABLED, capturing
    whether the on-view sync was submitted to the chat-write pool (never actually writing)."""
    import app
    from api import pane_live as pane_live_mod
    from observatory import holo_terminal, config
    from observatory import transcript as transcript_mod
    from observatory import pane_cache
    from chat_history import store as ch

    pane_cache.SESSIONLOG.clear()
    monkeypatch.setattr(pane_cache, "pane_sig", lambda a: None)
    monkeypatch.setattr(holo_terminal, "pane_pid", lambda a: 4242)
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen)
    monkeypatch.setattr(holo_terminal, "list_panes", lambda: [{"pane_id": addr, "command": "claude"}])
    monkeypatch.setattr(transcript_mod, "_agent_process", lambda pid: ("", "claude"))
    monkeypatch.setattr(holo_terminal, "capture_attrs", lambda a: capture_attrs)
    monkeypatch.setattr(pane_live_mod, "_convo_from_history",
                        lambda a: list(stored_convo) if stored_convo is not None else [
                            "❯ user", "stored user", "", "● assistant", "stored reply", ""])
    monkeypatch.setattr(pane_live_mod, "_session_log_chat_sig", lambda a: None)
    monkeypatch.setattr(config, "CHAT_HISTORY_ASSISTANT_ENABLED", True)   # source 'claude' is trusted
    submitted = {"n": 0}
    monkeypatch.setattr(pane_live_mod._CHAT_WRITE_POOL, "submit",
                        lambda fn, *a, **k: submitted.__setitem__("n", submitted["n"] + 1))
    import asyncio
    asyncio.run(app.api_session_log(addr, tail=0, tools=0))
    return submitted["n"]


def test_the_colour_served_path_does_not_drive_the_write_sync(monkeypatch):
    """Read-path only: when the LIVE colour path serves the Conversation, the on-view assistant
    write-sync must NOT fire — the archive sweep is the authoritative writer, and colour is a display
    re-derivation. Feeding colour-parsed lines to the sync is the only way this card could touch the
    store; the guard forecloses it."""
    pane = _load_raw("claude_live_user_and_prose")            # carries colour -> colour path served
    assert _drive_with_sync_probe(monkeypatch, addr="cp1", capture_attrs=pane,
                                  stored_convo=[]) == 0       # empty store -> colour lane serves


def test_the_store_served_path_does_not_drive_the_write_sync(monkeypatch):
    """The observer-effect fix (run 2026-07-24_0003, live-proven 16:21:59): when the Conversation
    is served FROM the durable .md, the on-view write-sync must NOT fire either — the served stream
    went through conversation_markers' blank-line strip, so served ≠ stored, and re-ingesting it
    re-appended the store's own turns as new sections. Serving never writes, on either lane."""
    uncoloured = ct.render("plain text\r\nno colour\r\n", 40, 4)   # no colour -> stored fallback
    assert _drive_with_sync_probe(monkeypatch, addr="cp2", capture_attrs=uncoloured) == 0


def test_the_pty_parse_lane_still_drives_the_write_sync(monkeypatch):
    """The gate must not over-block: a pane whose store is still EMPTY falls through to the live
    PTY parse — the lane that can genuinely learn a turn — and its sync fires exactly as before."""
    uncoloured = ct.render("plain text\r\nno colour\r\n", 40, 4)
    assert _drive_with_sync_probe(monkeypatch, addr="cp3", capture_attrs=uncoloured,
                                  stored_convo=[],
                                  screen="❯ hi\n\n● Hello there friend\n") == 1


# ── the never-on-the-sweep contract, extended to the new wiring ─────────────

def test_the_live_wiring_reaches_colour_only_through_the_sibling():
    """The endpoint must reach the colour modules ONLY through the `colour_reparse` sibling. If
    someone inlines the render/classify into api/, the two existing `..._is_never_wired...` scans
    catch it; this pins the positive half (the sibling IS the seam) so the intent is legible right
    where the wiring lives."""
    src = (Path(__file__).resolve().parent.parent / "api" / "pane_live.py").read_text(encoding="utf-8")
    assert "colour_reparse" in src, "the live view must reach colour through the colour_reparse sibling"
    assert "colour_transcript" not in src        # forbidden by test_colour_classification_is_never_wired


def _runtime_py_files():
    """Every .py under runtime/ — the never-wired scan's real list, so the recount
    guard grades the list the scan actually walks."""
    root = Path(__file__).resolve().parent.parent
    return sorted((root / "runtime").rglob("*.py"))


def test_the_sibling_stays_out_of_the_sweep():
    """The sibling renders a full ring through pyte — far heavier than the ~8s stripped sweep — so
    nothing under runtime/ may import it, exactly like the colour modules themselves."""
    root = Path(__file__).resolve().parent.parent
    offenders = [str(p.relative_to(root)) for p in _runtime_py_files()
                 if "colour_reparse" in p.read_text(encoding="utf-8", errors="replace")]
    assert not offenders, f"colour_reparse must not be reachable from the sweep: {offenders}"


def test_the_never_wired_scan_walks_the_tree_it_claims():
    """The scan above passed with no guard of its own: a root mistake or an over-eager
    filter would scan zero files and report the contract as holding. The scanned set
    must equal an independent recount of the same scope (os.walk pruned by bare dir
    NAME — root-relative by construction), failing in BOTH directions."""
    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    root = Path(__file__).resolve().parent.parent
    assert_sweep_matches_recount(
        _runtime_py_files(),
        recount_tree_files([root / "runtime"], suffixes=(".py",)),
        what="the colour_reparse runtime never-wired scan")


# ── option A (train 2026-07-25_0001 FIX 3): colour is the live panel's display ──
# derivation ONLY; a SEND-BOX chat's /api/session_log serves the durable .md again (the
# `2c1b656` three-surface invariant, broken live on run 2026-07-24_0007 where the colour lane
# replaced the store serve wholesale and rendered an unsent input-box draft as a user turn).

def test_sendbox_chat_serves_the_store_not_colour(monkeypatch):
    """The invariant restored: with colour genuinely available on the ring AND a send-box-driven
    chat mapped, the endpoint serves the STORED sentinel — not the colour re-derivation."""
    from api import pane_live as pane_live_mod
    pane = _load_raw("claude_live_user_and_prose")          # carries colour (colour would win pre-fix)
    stored = ["❯ user", "STORED_PHANTOM_SENTINEL", "", "● assistant", "stored reply", ""]
    monkeypatch.setattr(pane_live_mod, "_sendbox_driven_chat", lambda a: True)
    data = _drive_session_log(monkeypatch, addr="claudesendbox", command="claude",
                              capture_attrs=pane, stored_convo=stored)
    assert data["source"] == "claude"
    body = "\n".join(data["lines"])
    assert "STORED_PHANTOM_SENTINEL" in body                     # the .md was served
    assert "You have joined coding session" not in body          # colour did NOT replace it


def test_pane_driven_chat_falls_back_to_colour_when_the_store_is_empty(monkeypatch):
    """The screen-fallback half of store-first (train 2026-07-31_0005): a PANE-DRIVEN claude pane
    with NOTHING stored yet (fresh spawn / first turn in flight) still renders — via the colour
    re-derivation of the live ring — and the payload says so honestly (no store provenance)."""
    from api import pane_live as pane_live_mod
    pane = _load_raw("claude_live_user_and_prose")
    monkeypatch.setattr(pane_live_mod, "_sendbox_driven_chat", lambda a: False)
    data = _drive_session_log(monkeypatch, addr="claudepanedriven", command="claude",
                              capture_attrs=pane, stored_convo=[])
    body = "\n".join(data["lines"])
    assert "You have joined coding session" in body        # the colour fallback served
    assert data["path"] is None                            # honestly NOT from the store
    assert "turns" not in data                             # a PTY re-derivation carries no stamps


def test_sendbox_store_serve_keeps_the_write_sync_off(monkeypatch):
    """The `_served_store` write-gate under option A: serving the durable .md for a send-box
    chat (colour available on the ring) never drives the on-view write-sync — serving never
    writes, on either lane."""
    from api import pane_live as pane_live_mod
    pane = _load_raw("claude_live_user_and_prose")
    monkeypatch.setattr(pane_live_mod, "_sendbox_driven_chat", lambda a: True)
    assert _drive_with_sync_probe(monkeypatch, addr="cpsendbox", capture_attrs=pane) == 0
