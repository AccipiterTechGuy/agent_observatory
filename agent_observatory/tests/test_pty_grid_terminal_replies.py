"""The pane grid's xterm never types a terminal reply into an agent's prompt.

On attach xterm replays a pane's history; an old `CSI c` (device attributes) query then gets a fresh `ESC[?1;2c`
answer that reached the agent as typed text (2026-10-18: a Hermes message sent as `[?1;2cwhat day ...`).
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GRID_JS = ROOT / "static/pty_grid.js"


def test_the_grid_answers_no_device_attributes_query():
    js = GRID_JS.read_text(encoding="utf-8")
    assert 'registerCsiHandler(id, () => true)' in js
    for ident in ('{ final: "c" }', '{ prefix: ">", final: "c" }', '{ prefix: "=", final: "c" }'):
        assert ident in js
    assert '.replace(OSC_COLOR_REPLY, "").replace(TERM_ID_REPLY, "")' in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_input_filter_strips_device_attributes_replies_and_keeps_keys():
    js = GRID_JS.read_text(encoding="utf-8")
    regex = re.search(r"const TERM_ID_REPLY = (/.*/g);", js).group(1)
    cases = ["\x1b[?1;2c", "\x1b[?1;2chello", "\x1b[>0;276;0c", "\x1b[=1c", "plain c text", "\x1b[A", "\x1b[1;5C", "\r"]
    harness = f"const re = {regex}; const cases = JSON.parse(process.argv[1]); " \
              "console.log(JSON.stringify(cases.map((c) => c.replace(re, ''))));"
    out = subprocess.run([shutil.which("node"), "-e", harness, json.dumps(cases)],
                         capture_output=True, text=True, check=True, encoding="utf-8").stdout
    assert json.loads(out) == ["", "hello", "", "", "plain c text", "\x1b[A", "\x1b[1;5C", "\r"]
