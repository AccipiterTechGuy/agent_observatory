"""
Phase D — REAL read-adapter test: holo_terminal.py public functions over a LIVE suite ptyd.

This is the actual drift gate (T-D): it spawns real ptyd sessions and asserts the
ptyd-backed holo_terminal.list_panes/list_panes_rich/capture/pane_pid/pane_in_mode return the
historical shapes the rest of the observatory depends on. Skips if ptyd is down.

The target is this checkout's own ptyd (V2 default :8132); a resolved V1 port is refused
— see tests/live_suite_target.py.
"""
import os
import sys
import time

import pytest

from live_suite_target import ptyd_base

ptyd_base()  # pins PTYD_BASE to the V2 target before observatory.config reads it

from observatory import holo_terminal, ptyd_client as pc  # noqa: E402


def _require():
    if not pc.health().get("ok"):
        pytest.skip("suite ptyd not reachable")


@pytest.mark.live_suite
def test_read_adapter_shapes_against_live_ptyd():
    _require()
    info = pc.spawn(["/bin/bash", "--norc", "-i"], os.getcwd(), label="td", cols=90, rows=30)
    sid = info["id"]
    try:
        # list_panes: addr == pane_id == ptyd id; command is the basename
        panes = holo_terminal.list_panes()
        mine = next((p for p in panes if p["pane_id"] == sid), None)
        assert mine is not None
        assert mine["addr"] == sid and mine["pane_id"] == sid
        assert mine["command"] == "bash"

        # list_panes_rich: rich shape + ptyd extras
        rich = next((p for p in holo_terminal.list_panes_rich() if p["pane_id"] == sid), None)
        assert rich is not None
        assert rich["dead"] is False and rich["alive"] is True
        assert rich["pane_width"] == 90 and rich["pane_height"] == 30
        assert rich["agent_kind"] == "shell"
        for k in ("addr", "session", "window_name", "title", "active", "command"):
            assert k in rich

        # capture: snapshot text, tail-limited
        pc.input(sid, b"echo TD_CAPTURE_OK\n")
        time.sleep(0.6)
        full = holo_terminal.capture(sid)
        assert "TD_CAPTURE_OK" in full
        tail = holo_terminal.capture(sid, lines=1)
        assert tail.count("\n") == 0  # exactly one line

        # pane_pid: real local pid == ptyd-reported pid
        assert holo_terminal.pane_pid(sid) == info["pid"]

        # pane_in_mode: always False (no copy-mode)
        assert holo_terminal.pane_in_mode(sid) is False

        # gone session degrades cleanly
        assert holo_terminal.capture("deadbeefdead") == ""
        assert holo_terminal.pane_pid("deadbeefdead") is None
    finally:
        pc.kill(sid, force=True)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
