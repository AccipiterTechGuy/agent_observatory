"""P2c leftovers — the server-gated pane STOP, which outlived the browser HologramChat.

The browser voice-in half of P2c (voice.js stop-word matcher + mic capture, startTalk wiring and
the per-browser engine keys) was retired on 2026-10-30 with talk.html; the desktop app owns
capture now. The /api/pane/{addr}/stop route and its PROCESSING gate are shared and stay pinned.
"""
from __future__ import annotations

import app
from route_introspect import route_paths


def test_stop_pane_is_server_gated():
    # the server /stop must recompute PROCESSING and send ONLY when the pane is genuinely working —
    # so a stale client poll can never Ctrl-C a just-idled CLI.
    from observatory import actions, holo_terminal
    import pytest as _pt
    sent = []
    _mp = _pt.MonkeyPatch()
    try:
        _mp.setattr(holo_terminal, "list_panes", lambda: [{"pane_id": "%5"}])
        _mp.setattr(holo_terminal, "pane_in_mode", lambda t: False)
        # stop_pane now interrupts by writing raw bytes to the PTY via ptyd_client.input:
        # Escape == b"\x1b" (soft), Ctrl-C == b"\x03" (hard, destructive).
        _mp.setattr(actions.ptyd_client, "input",
                    lambda sid, data, source=None, atomic=False: (sent.append((sid, data)),
                                                                 {"ok": True})[1])
        # NOT processing -> refuse to send anything (esp. the destructive Ctrl-C)
        _mp.setattr(holo_terminal, "capture", lambda *a, **k: "idle — waiting for input")
        r = actions.stop_pane("%5", hard=True)
        assert r["ok"] is True and r["stopped"] is False and r["processing"] is False
        assert sent == [], "must NOT send when not processing"
        # PROCESSING + soft -> Escape bytes ; + hard -> Ctrl-C bytes
        _mp.setattr(holo_terminal, "capture", lambda *a, **k: "working...  esc to interrupt")
        sent.clear(); r = actions.stop_pane("%5", hard=False)
        assert r["stopped"] is True and sent == [("%5", b"\x1b")]
        sent.clear(); r = actions.stop_pane("%5", hard=True)
        assert r["stopped"] is True and sent == [("%5", b"\x03")]
        # pane gone -> refused
        _mp.setattr(holo_terminal, "list_panes", lambda: [])
        assert actions.stop_pane("%5", hard=True)["ok"] is False
    finally:
        _mp.undo()


def test_stop_endpoint_registered():
    assert "/api/pane/{addr}/stop" in route_paths(app.app)
