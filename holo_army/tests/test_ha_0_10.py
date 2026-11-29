"""HA-T-0.10 — the minimal TUI rendered in a REAL wavefront pane, driving the HA-0.2 edit task.

BUILD_PLAN HA-0.10 wants a headless screenshot of the observatory grid asserting: streamed text, a
one-line tool entry, a colorized diff, and a model-name header. We assert the same four observable
behaviours against the REAL ptyd pane via ``snapshot(id)`` — the documented text/ANSI oracle the
INTEGRATION_PLAN used in place of pixels (``T-UI``): the ``raw`` snapshot is the exact xterm byte
stream the grid renders, so the SGR colour codes in it ARE the grid's colours.

  * model-name HEADER (the banner headline is the model label, never "wavefront"/"claude");
  * a one-line TOOL entry (``▸ <tool> …`` with a ✓);
  * a COLORIZED unified diff (real SGR green/red around the +/- lines);
  * the edit actually LANDS on disk (the real model did the work — not just render plumbing).

Plus a fast, deterministic renderer unit (no pane) so the colour/format contract can't silently rot.
"""
from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from rich.console import Console

from holo_army.wavefront.tui import Renderer
from tests.conftest import assert_pane_runs_this_checkout, pane_transcript_root

_VENV_BIN = Path(sys.executable).parent  # …/.venv/bin (unresolved — venv python is a symlink)
_SGR = re.compile(r"\x1b\[[0-9;]*m")  # an ANSI SGR (colour) escape


# --------------------------------------------------------------------------- renderer unit (no pane)
def test_ha_t_0_10_renderer_colorizes_diff_and_tool_line():
    buf = io.StringIO()
    # force_terminal + color_system so rich emits truecolor SGR regardless of COLORTERM in env.
    # no_color=False too — rich honours NO_COLOR=1 from the RUNNER's env even under force_terminal,
    # which strips every SGR but bold and fails this contract for an environment reason.
    r = Renderer("qwen3-coder", console=Console(file=buf, force_terminal=True,
                                                color_system="truecolor", no_color=False, width=80))
    r.banner(endpoint="http://127.0.0.1:8090/v1", family="qwen3")
    r.assistant_text("Renaming the function.")
    r.tool_line("edit_file", arg="app.py", ok=True)
    r.diff("--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-def foo():\n+def bar():\n")
    out = buf.getvalue()

    assert "qwen3-coder" in out                       # model-name header
    assert "edit_file" in out and "app.py" in out     # one-line tool entry
    assert "\x1b[" in out                              # SGR colour present
    # the +/- lines are colorized on the Option C truecolor palette (2026-10-30):
    # add `#9ECE6A` -> SGR 38;2;158;206;106 ; del `#F7768E` -> SGR 38;2;247;118;142.
    assert "38;2;158;206;106" in out and "38;2;247;118;142" in out
    # never the forbidden brand words in the rendered surface.
    assert "claude" not in out.lower()


# --------------------------------------------------------------------------- real pane (ptyd + model)
def test_ha_t_0_10_real_pane_renders_stream_tool_diff_header(require_wavefront_binary, require_ptyd,
                                                             require_live_model,
                                                             wavefront_from_this_checkout):
    ptyd_client = require_ptyd

    # wavefront must be resolvable for the ptyd child's execvpe (it uses the spawn env's PATH).
    prev_path = os.environ.get("PATH", "")
    if str(_VENV_BIN) not in prev_path.split(os.pathsep):
        os.environ["PATH"] = str(_VENV_BIN) + os.pathsep + prev_path
    from observatory import actions

    repo = Path("/tmp") / f"ha010_{uuid.uuid4().hex[:8]}"
    repo.mkdir()
    (repo / "app.py").write_text("def foo():\n    return 1\n")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)

    model_label = "qwen3-coder"
    env = actions.spawn_wavefront_pane(model_label, cwd=str(repo))
    assert env.get("ok"), env
    sid = env["pane_id"]
    root = ""
    try:
        # the pane renders THIS checkout's TUI (not the venv .pth's main checkout)
        assert_pane_runs_this_checkout(ptyd_client, sid)
        root = pane_transcript_root(ptyd_client, sid)
        time.sleep(1.0)
        # drive the HA-0.2-style edit task by typing a goal line + Enter (a real pane keystroke).
        actions.send_to_pane_by_id(
            sid,
            text="Rename the function foo to bar in app.py using edit_file, then call finish.",
            enter=True,
        )
        # wait for the real model to land the edit (bounded).
        landed = False
        for _ in range(50):
            time.sleep(1.0)
            if "bar" in (repo / "app.py").read_text():
                landed = True
                break
            snap = ptyd_client.snapshot(sid, render="strip")
            if "✓ done" in snap or "done" in snap.lower()[-40:]:
                landed = "bar" in (repo / "app.py").read_text()
                break
        assert landed, ptyd_client.snapshot(sid, render="strip")[-600:]

        strip = ptyd_client.snapshot(sid, render="strip")
        raw = ptyd_client.snapshot(sid, render="raw")

        # (1) model-name HEADER (never "wavefront"/"claude").
        assert model_label in strip
        assert "▸ wavefront" not in strip  # the tool log never labels itself "wavefront"

        # (2) one-line TOOL entry for the edit, with a ✓.
        assert re.search(r"▸ edit_file .*app\.py", strip), strip[-500:]
        assert "✓" in strip
        # Layout #2: the tool line sits two columns in under the column-0 prompt
        assert re.search(r"^  ▸ edit_file\s+app\.py", strip, re.M), strip[-500:]

        # (3) a COLORIZED unified diff: the diff text is present AND the raw stream carries the
        #     BRAND truecolor add/del SGR (POLISH_PLAN §0 P3) — the grid's colours.
        assert "--- a/app.py" in strip and "+++ b/app.py" in strip
        assert _SGR.search(raw) is not None
        assert "38;2;158;206;106" in raw and "38;2;247;118;142" in raw, \
            "expected Option C add/del truecolor SGR around the diff +/- lines"
    finally:
        ptyd_client.kill(sid, force=True)
        shutil.rmtree(repo, ignore_errors=True)
        if root:   # the managed root this test's pane wrote (pane_logs/wavefront_sessions/<uuid>)
            shutil.rmtree(root, ignore_errors=True)
        os.environ["PATH"] = prev_path
