"""HA-T-0.8 — the gate: risk classes enforced + the cross-pane effect router (fail-closed).

Per BUILD_PLAN HA-0.8 / 07 §3d / 01 §7:

  (a) READ class auto-runs with no prompt;
  (b) WRITE inside the workspace auto-runs AND yields an inline unified diff; a write targeting a
      path OUTSIDE the workspace root is gated/refused (the path containment guard);
  (c) EXEC (``bash``) is gated — it does NOT run until approval is given, then it runs and captures
      output;
  (d) a CROSS-PANE effect routes through the REAL observatory ``actions.py``: spawn a throwaway bash
      pane via the REAL ptyd, route a literal-text ``send_to_pane`` effect through the gate, assert via
      ``snapshot(id)`` it landed; then delete the pane out-of-band and assert a re-send is REFUSED by
      the identity gate (mirrors INTEGRATION_PLAN ``T-GATE``).

No mocks: real files, real ptyd pane, real ``actions.py`` envelopes. (d) skips cleanly if ptyd is down.
"""
from __future__ import annotations

import time

from holo_army.wavefront.gate import Gate, ObservatoryGate, diff_for_write
from holo_army.wavefront.tools import ToolContext
from holo_army.wavefront.tools.edit_tool import edit_file
from holo_army.wavefront.tools.fs import read_file, write_file
from holo_army.wavefront.tools.shell import bash


def _ctx(repo, **gkw):
    return ToolContext(workspace=repo, gate=Gate(repo, **gkw))


# --------------------------------------------------------------------------- (a) read auto-runs
def test_ha_t_0_8_read_class_auto_runs(repo_fixture):
    repo = repo_fixture({"README.md": "# Project\nhello\n"})
    ctx = _ctx(repo)  # no approver, exec NOT auto-approved
    out = read_file({"path": "README.md"}, ctx)
    # read is auto-run: no approval needed, real content returned with line numbers.
    assert "hello" in out and "error" not in out.lower()
    # the gate's own decision agrees: read is allowed inside the workspace, no prompt.
    assert ctx.gate.authorize("read", path=str(repo / "README.md")).allowed


# --------------------------------------------------------------------------- (b) write in/out + diff
def test_ha_t_0_8_write_inside_auto_runs_with_diff(repo_fixture):
    repo = repo_fixture({"app.py": "def foo():\n    return 1\n"})
    ctx = _ctx(repo)
    before = (repo / "app.py").read_text()

    msg = edit_file({"path": "app.py", "search": "def foo():", "replace": "def bar():"}, ctx)
    assert not msg.lower().startswith("error"), msg
    after = (repo / "app.py").read_text()
    assert "def bar():" in after  # the write landed inside the workspace (auto-run)

    # the gate renders the inline unified diff the TUI colorizes.
    diff = diff_for_write("app.py", before, after)
    assert diff.startswith("--- a/app.py")
    assert "-def foo():" in diff and "+def bar():" in diff


def test_ha_t_0_8_write_outside_root_is_refused(repo_fixture, tmp_path):
    repo = repo_fixture({"app.py": "x = 1\n"})
    ctx = _ctx(repo)
    outside = tmp_path / "escape.txt"
    # write_file to an absolute path outside the workspace must be refused, file never created.
    out = write_file({"path": str(outside), "content": "pwned"}, ctx)
    assert out.lower().startswith("error") and "workspace" in out.lower()
    assert not outside.exists()
    # the gate decision itself refuses the out-of-root write.
    assert not ctx.gate.authorize("write", path=str(outside)).allowed


# --------------------------------------------------------------------------- (c) bash gated
def test_ha_t_0_8_bash_is_gated_until_approved(repo_fixture):
    repo = repo_fixture({"README.md": "hi\n"})

    # No approver, no auto-approve: bash must NOT run — it is refused. (The refusal text has read
    # "— bash execution is refused" since fe1a1d78, 2026-07-19 — it no longer says "approval".)
    denied = bash({"cmd": "echo HA0_8_GATED"}, _ctx(repo))
    assert denied.lower().startswith("error") and "bash execution is refused" in denied
    assert "exit 0" not in denied, "a refused command must not have run"

    # Record what the approver was shown, then approve: now it runs and captures output.
    shown: list[str] = []

    def approver(detail: str) -> bool:
        shown.append(detail)
        return True

    ok = bash({"cmd": "echo HA0_8_GATED"}, _ctx(repo, approver=approver))
    assert shown == ["echo HA0_8_GATED"]            # the human saw the exact command first
    assert "HA0_8_GATED" in ok and "exit 0" in ok    # then it ran and captured stdout + exit


# --------------------------------------------------------------------------- (d) real cross-pane route
def test_ha_t_0_8_cross_pane_send_then_stale_refused(repo_fixture, require_ptyd):
    ptyd_client = require_ptyd
    repo = repo_fixture({"README.md": "hi\n"})
    gate = ObservatoryGate(repo)

    info = ptyd_client.spawn(["/bin/bash", "-l"], "/tmp", label="ha08-target", cols=80, rows=24)
    sid = info["id"]
    try:
        time.sleep(0.4)  # let the shell come up
        # route a LITERAL-text effect through the gate -> actions.send_to_pane_by_id
        res = gate.route("send_to_pane", sid, text="echo HA0_8_XPANE", enter=True)
        assert res.ok, res.detail
        time.sleep(0.7)
        snap = ptyd_client.snapshot(sid, render="strip")
        assert "HA0_8_XPANE" in snap, snap[-400:]

        # fail-closed: an unknown effect is refused before any send.
        bad = gate.route("rm_rf", sid, text="x")
        assert not bad.ok and "fail-closed" in bad.detail
    finally:
        # delete the pane OUT-OF-BAND, then assert a re-send is REFUSED by the identity gate.
        ptyd_client.kill(sid, force=True)

    time.sleep(0.4)
    stale = gate.route("send_to_pane", sid, text="echo SHOULD_NOT_LAND", enter=True)
    assert not stale.ok, stale  # the identity gate refuses a send to a vanished pane
    assert "no longer exists" in stale.detail or "refused" in stale.detail.lower()
