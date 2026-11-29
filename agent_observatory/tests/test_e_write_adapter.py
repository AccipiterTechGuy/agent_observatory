"""
Phase E — REAL write-adapter test: actions.py over a LIVE suite ptyd.

Proves the gated write path end-to-end with no mocks: spawn → send → snapshot,
the identity gate REFUSES a send to a killed session, Ctrl-C interrupts, close kills.
Skips if ptyd is down.

The target is this checkout's own ptyd (V2 default :8132); a resolved V1 port is refused
— see tests/live_suite_target.py.
"""
import os
import sys
import time
from pathlib import Path

import pytest

from live_suite_target import ptyd_base

ptyd_base()  # pins PTYD_BASE to the V2 target before observatory.config reads it

from observatory import config  # noqa: E402
os.environ.setdefault("AGENT_SPAWN_CWD", str(config.SUITE_ROOT / "sandbox"))
# Ensure the spawn cwd exists in THIS checkout — a worktree has no sandbox/ by default and ptyd
# validates cwd (400s otherwise). Idempotent; a no-op in the main tree. Realizes the worktree-safe
# target so the real spawn lands in this checkout's own tree, not the live main tree's sandbox.
Path(os.environ["AGENT_SPAWN_CWD"]).mkdir(parents=True, exist_ok=True)

from observatory import actions, holo_terminal, ptyd_client as pc  # noqa: E402


def _require():
    if not pc.health().get("ok"):
        pytest.skip("suite ptyd not reachable")


@pytest.mark.live_suite
def test_write_path_send_and_identity_gate():
    _require()
    # spawn a real shell via the write surface
    sp = actions.spawn_shell_pane()
    assert sp["ok"] is True
    sid = sp["pane_id"]
    try:
        # send text via the by-id path (real gate: id must be in holo_terminal.list_panes())
        r = actions.send_to_pane_by_id(sid, text="echo GATEVAL_OK", enter=True)
        assert r["ok"] is True and r["sent"] is True
        time.sleep(0.6)
        assert "GATEVAL_OK" in holo_terminal.capture(sid)

        # IDENTITY GATE: kill the session out-of-band, then re-send -> must REFUSE
        pc.kill(sid, force=True)
        time.sleep(0.4)
        r2 = actions.send_to_pane_by_id(sid, text="should not arrive", enter=True)
        assert r2["ok"] is False and r2["sent"] is False
        assert "no longer exists" in r2["error"]
    finally:
        pc.kill(sid, force=True)


@pytest.mark.live_suite
def test_stop_pane_interrupts_only_when_processing(monkeypatch):
    _require()
    # a session whose output contains the PROCESSING marker -> Ctrl-C reaches it
    info = pc.spawn(["/bin/sh", "-c", "echo 'press esc to interrupt'; sleep 60"],
                    os.environ["AGENT_SPAWN_CWD"], label="stopper")
    sid = info["id"]
    try:
        time.sleep(0.5)
        # the marker is present -> hard stop sends Ctrl-C
        r = actions.stop_pane(sid, hard=True)
        assert r["ok"] is True and r["stopped"] is True and r["processing"] is True
        time.sleep(0.5)
        s = pc.get_session(sid)
        assert s is None or not s.get("alive"), "Ctrl-C should have ended the sleep"
    finally:
        pc.kill(sid, force=True)


@pytest.mark.live_suite
def test_close_pane_kills_real_session():
    _require()
    info = pc.spawn(["/bin/sleep", "120"], os.environ["AGENT_SPAWN_CWD"], label="closeme")
    sid = info["id"]
    r = actions.close_pane(sid)
    assert r["ok"] is True and r["closed"] is True
    time.sleep(0.4)
    assert pc.get_session(sid) is None


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
