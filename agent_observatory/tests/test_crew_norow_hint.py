"""The drawer's "no prompt boxes" hint — EXERCISED against the real editor module.

Supervisor defect: applyScope checked ``!rows[currentPreset]`` while ``rows`` was empty DURING the
fetch, so a preset that HAS boxes (S5) flashed a false "S5 has no prompt boxes…" line (~26ms), and
on a slow/failed load it stayed. The hint may appear only after a SUCCESSFUL load shows the preset
has no row; a failed load shows only the failure line.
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
_HARNESS = _ROOT / "tests" / "js" / "crew_norow_hint_harness.html"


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


def test_no_hint_before_any_load(ui):
    """Rows are empty before the fetch returns — that is NOT "this preset has no boxes"."""
    assert ui["notloaded_hint"] == ""


def test_no_hint_for_a_preset_that_has_boxes(ui):
    assert ui["success_s5_hint"] == ""
    assert ui["success_s5_again"] == ""      # and it stays absent after focus returns to S5


def test_hint_for_a_preset_with_no_row_only_after_a_successful_load(ui):
    assert ui["success_r8_hint"] == "R8 has no prompt boxes in this drawer"
    assert ui["success_r9_hint"] == "R9 has no prompt boxes in this drawer"


def test_s7_has_a_row_so_it_gets_no_hint(ui):
    """Operator ruling on this run: the drawer covers S1–S7, so S7 opens its own row."""
    assert ui["success_s7_hint"] == ""
    assert ui["success_s7_open"] is True


def test_no_hint_while_a_slow_fetch_is_in_flight(ui):
    assert ui["during_slow_fetch_hint"] == ""
    assert ui["after_slow_fetch_hint"] == ""  # S5 really has boxes once the fetch lands


def test_a_failed_load_shows_only_the_failure_line(ui):
    assert ui["failed_hint"] == ""
    assert ui["failed_text"].startswith("Failed to load: forced by harness")
    assert "no prompt boxes" not in ui["failed_text"]
