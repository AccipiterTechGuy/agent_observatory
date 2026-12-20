"""The pop-up guard, LIVE: a real ptyd, a real pty, a real child, the REAL train transport.

``tests/test_popup_guard.py`` proves the guard against scripted screens. This file proves it through
the whole chain: ptyd's own app runs in-process (the ``real_ptyd`` pattern of
``test_chat_ingress_real_ptyd.py`` — ``config.PTYD_BASE`` pinned to a dead address, so the live
daemon is never reached), a tiny fake CLI (``fixtures/popups/fake_popup_cli.py``, spawned under the
name ``claude``) draws the screen on a real pty, and the train departs it through
``panes.spawn_and_brief_role`` → ``LiveTransport`` → ``observatory.actions`` → ptyd.

* the UPSELL child records which option it received: it must be "Not now", and every setup line and
  the briefing must reach its prompt — none of them its menu;
* the UNKNOWN child records every byte it receives: there must be none, and the boot gate refuses.
"""
from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from observatory import config

#: Written for the guard's STRICT mode (every unknown screen refuses and holds); the default
#: owner rule of 2026-12-15 is tested in test_popup_guard_owner_rule.py.
pytestmark = pytest.mark.usefixtures("strict_unknown")

_FAKE = Path(__file__).resolve().parent / "fixtures" / "popups" / "fake_popup_cli.py"
_CFG = {"agents": {"claude": {"setup_template": ["/model {model}", "/effort {effort}"]}}}
_CARD = {"slug": "pop", "loadout": {"CO": {"agent": "claude", "model": "opus", "effort": "high"}}}


@pytest.fixture
def real_ptyd(monkeypatch, posix_tty):
    """ptyd's own app, in-process, under the real client (copied from the chat-ingress suite)."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pty_terminal"))
    from fastapi.testclient import TestClient

    from ptyd import daemon
    from ptyd import session as ptyd_session

    from observatory import ptyd_client

    monkeypatch.setattr(daemon, "KILL_CHILDREN_ON_EXIT", True)
    monkeypatch.setattr(ptyd_session, "DEFAULT_WRITE_DEADLINE", 2.0)
    monkeypatch.setattr(config, "PTYD_BASE", "http://127.0.0.1:1")   # dead: never the live daemon
    for var in ("PTYD_BASE", "PTYD_PORT", "PTYD_HOST", "PTYD_MAX_SESSIONS",
                "OBSERVATORY_PORT", "WEB_PORT", "WEB_URL"):
        monkeypatch.delenv(var, raising=False)
    ptyd_client.reset()
    try:
        with TestClient(daemon.app) as client:
            monkeypatch.setattr(ptyd_client, "_c", lambda: client)   # THE ONLY SEAM
            spawned: list[str] = []

            def spawn(argv, cwd, rows=50):
                info = ptyd_client.spawn(argv, cwd=cwd, cols=120, rows=rows)
                spawned.append(info["id"])
                return info["id"]

            try:
                yield client, spawn
            finally:
                for sid in spawned:
                    client.delete(f"/sessions/{sid}", params={"force": 1})
    finally:
        daemon.manager.shutdown(kill_children=True)
        daemon.manager._sessions.clear()
        daemon.manager._loop = None
        ptyd_client.reset()
        sys.path.remove(str(Path(__file__).resolve().parents[2] / "pty_terminal"))


def _fake_claude(tmp_path: Path) -> Path:
    """The fake CLI as an executable called ``claude`` (argv[0] is how the suite names a pane)."""
    exe = tmp_path / "bin" / "claude"
    exe.parent.mkdir()
    exe.write_text(f"#!{sys.executable}\n" + _FAKE.read_text(encoding="utf-8"), encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe


def _recorded(path: Path) -> list:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _wait_for(pred, timeout=15.0):
    import time
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.2)
    return False


def test_live_upsell_is_answered_NOT_NOW_and_no_setup_text_reaches_it(real_ptyd, tmp_path):
    from conveyor_engine import panes
    from observatory import holo_terminal

    _client, spawn = real_ptyd
    rec = tmp_path / "record.txt"
    sid = spawn([str(_fake_claude(tmp_path)), "upsell", str(rec)], str(tmp_path))
    assert _wait_for(lambda: "Try the new fullscreen renderer?" in holo_terminal.capture(sid))
    handle = panes.PaneHandle(role="CO", runtime="claude", session_id=sid, cwd=str(tmp_path))

    out = panes.spawn_and_brief_role("CO", _CARD, {"run_id": "r", "workspace": str(tmp_path)},
                                     panes.LiveTransport(), cfg=_CFG, handle=handle,
                                     briefing_for=lambda *_a: "BRIEFING go")
    assert out is handle
    assert _wait_for(lambda: "LINE BRIEFING go" in _recorded(rec))
    got = _recorded(rec)
    assert got[0] == "PICKED Not now", got
    assert not [g for g in got if g.startswith("TYPED_INTO_POPUP")], got
    assert [g for g in got if g.startswith("LINE ")] == [
        "LINE /model opus", "LINE /effort high", "LINE BRIEFING go"], got


def test_live_unknown_menu_receives_ZERO_bytes_and_the_boot_gate_refuses(real_ptyd, tmp_path):
    from conveyor_engine import panes
    from observatory import holo_terminal

    _client, spawn = real_ptyd
    rec = tmp_path / "record.txt"
    sid = spawn([str(_fake_claude(tmp_path)), "unknown", str(rec)], str(tmp_path))
    assert _wait_for(lambda: "experimental memory sync" in holo_terminal.capture(sid))
    handle = panes.PaneHandle(role="CO", runtime="claude", session_id=sid, cwd=str(tmp_path))

    with pytest.raises(panes.PopupRefused) as exc:
        panes.spawn_and_brief_role("CO", _CARD, {"run_id": "r", "workspace": str(tmp_path)},
                                   panes.LiveTransport(), cfg=_CFG, handle=handle,
                                   briefing_for=lambda *_a: "BRIEFING go")
    assert "Turn on the experimental memory sync?" in exc.value.line()
    # a key sent at the very end would still be in flight: give the child time to record it
    assert not _wait_for(lambda: _recorded(rec), timeout=3.0)
    assert _recorded(rec) == [], "a byte reached the unknown pop-up"


def test_live_TALL_pane_menu_far_above_the_bottom_gets_ZERO_bytes(real_ptyd, tmp_path):
    """Audit rework #2: OpenCode draws its dialogs ~150 rows up a 300-row pane, with only
    cwd/version chrome on the bottom row. The funnel's read used to be the last 40 rows — blank +
    chrome — and an automated Enter went in. It now reads the whole visible screen."""
    from observatory import actions, holo_terminal

    _client, spawn = real_ptyd
    rec = tmp_path / "record.txt"
    sid = spawn([str(_fake_claude(tmp_path)), "tall", str(rec)], str(tmp_path), rows=300)
    assert _wait_for(lambda: "experimental memory sync" in holo_terminal.capture(sid))
    assert "experimental memory sync" not in holo_terminal.capture(sid, lines=40), (
        "the menu must sit above a 40-row tail, as on a real 300-row pane")
    r = actions.send_to_pane_by_id(sid, key="enter")
    assert r["ok"] is False and r["popup"]["state"] == "unknown", r
    r = actions.send_to_pane_by_id(sid, text="/model opus", enter=True)
    assert r["ok"] is False
    assert not _wait_for(lambda: _recorded(rec), timeout=2.0)
    assert _recorded(rec) == [], "a byte reached the tall pane's unknown menu"
