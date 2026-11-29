"""The roster state pill mapping — EXERCISED against the real static/crew.js.

Supervisor defect: backend ``WAITING`` (PaneState: "tail changed recently") was rendered as the
ASKING pill, i.e. "needs you", for a shell that was only printing. The reference (crew_view.js)
maps PROCESSING -> WORKING and everything else -> IDLE; a real ASKING stays ASKING. This loads the
real browser IIFE against a fake API and pins the mapping, not just the string text.
"""
from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_HARNESS = _ROOT / "tests" / "js" / "crew_state_pill_harness.html"


@pytest.fixture(scope="module")
def ui():
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        pytest.skip("no chrome/chromium to run the browser harness")
    out = subprocess.run(
        [chrome, "--headless", "--disable-gpu", "--no-sandbox", "--dump-dom",
         "--virtual-time-budget=8000", _HARNESS.as_uri()],
        capture_output=True, text=True, timeout=120, encoding="utf-8")
    assert out.returncode == 0, out.stderr[:600]
    m = re.search(r'<pre id="results">(.*?)</pre>', out.stdout, re.S)
    assert m, f"harness produced no results:\n{out.stdout[:800]}"
    data = json.loads(html.unescape(m.group(1)))
    assert "error" not in data, data.get("error")
    return data


def test_waiting_reads_idle_not_asking(ui):
    """THE REGRESSION: a printing shell is WAITING, not asking for the operator."""
    assert ui["WAITING"] == "IDLE"
    assert ui["WAITING_lower"] == "IDLE"       # the backend value is case-tolerant


def test_a_real_asking_prompt_stays_asking(ui):
    assert ui["ASKING"] == "ASKING"


def test_processing_reads_working(ui):
    assert ui["PROCESSING"] == "WORKING"


def test_every_other_state_reads_idle(ui):
    assert ui["THINKING"] == "IDLE"
    assert ui["IDLE"] == "IDLE"
    assert ui["GONE"] == "IDLE"
    assert ui["empty"] == "IDLE"
