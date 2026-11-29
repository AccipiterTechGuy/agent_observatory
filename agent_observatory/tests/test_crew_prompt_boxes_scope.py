"""The /crew drawer's Focused/All preset SCOPE — EXERCISED, in a real browser.

The card's contract: clicking ``.cpb-preset-toggle`` on a NON-active preset while Focused scope
hides its row must automatically switch scope to ``"all"`` so the row becomes visible and its
``.cpb-preset-body`` displays (``display: block``). The row is ``display:none`` in Focused mode, so
a real pointer click cannot target it — the harness drives the DOM click event (``element.click()``)
the handler listens for, against a fake seven-preset API, and observes scope classes + computed display.

This pins the behaviour; the string-level suite cannot prove a click switches scope.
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
_HARNESS = _ROOT / "tests" / "js" / "crew_prompt_boxes_scope_harness.html"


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


SEVEN = ["S1", "S2", "S3", "S4", "S5", "S6", "S7"]


def test_the_drawer_mounts_every_preset_the_api_serves(ui):
    """Operator ruling on this run: the drawer covers S1–S7, overriding the card's six."""
    assert ui["rendered"] == SEVEN


def test_no_surface_narrows_the_drawer_or_still_says_six():
    for rel in ("static/crew.js", "static/crew_prompt_boxes.js", "templates/crew.html"):
        source = (_ROOT / rel).read_text(encoding="utf-8")
        assert "presetCodes" not in source, rel
        assert "S1–S6" not in source, rel
    template = (_ROOT / "templates" / "crew.html").read_text(encoding="utf-8")
    assert "All Presets (S1–S7)" in template
    assert "(S1–S7 shown here)" in template


def test_focused_scope_shows_only_the_active_preset_row(ui):
    assert ui["before_visible"] == ["S1"]
    assert ui["before_active"] == ["S1"]           # .active-preset-row only on the active preset
    assert ui["before_open"] == ["S1"]             # only the active row's body is open
    assert "scope-active" in ui["before_host_class"].split()
    assert ui["before_active_btn"] == "cpb-scope-btn active"


def test_clicking_a_hidden_non_active_toggle_switches_scope_to_all_and_shows_its_body(ui):
    """THE REQUIREMENT: the click must escape Focused scope, not leave the row hidden."""
    assert ui["after_visible"] == SEVEN
    assert "scope-active" not in ui["after_host_class"].split()
    assert ui["after_all_btn"] == "cpb-scope-btn active"
    assert ui["after_active_btn"] == "cpb-scope-btn"
    assert ui["after_s3_body_display"] == "block"      # the clicked row's body really displays
    assert ui["after_s3_body_display"] == ui["after_s1_body_display"]
    assert ui["after_open"] == ["S1", "S3"]            # the active row stayed open; S3 now open
    assert ui["after_active"] == ["S1"]                # active mark stays on the real preset only


def test_the_focused_button_returns_to_strictly_the_active_preset(ui):
    assert ui["focus_visible"] == ["S1"]
    assert ui["focus_active"] == ["S1"]
    assert ui["focus_open"] == ["S1"]
    assert "scope-active" in ui["focus_host_class"].split()


def test_focused_s7_opens_its_own_row_with_its_real_slots(ui):
    assert ui["s7_visible"] == ["S7"]
    assert ui["s7_open"] == ["S7"]
    assert ui["s7_hint"] is False
    assert ui["s7_slots"] == ["CO", "TE", "AU", "SU"]


def test_s7_edits_send_nothing_until_save(ui):
    """Typing, change, blur, [clear] and [Load defaults] each post nothing."""
    assert ui["s7_posts_after_typing"] == 0
    assert ui["s7_clear_value"] == ""
    assert ui["s7_posts_after_clear"] == 0
    assert ui["s7_load_value"] == "SEED S7 AU"
    assert ui["s7_posts_after_load"] == 0


def test_s7_save_posts_only_the_changed_box(ui):
    assert ui["s7_posts_after_save"] == [{"preset": "S7", "role": "AU", "body": "SAVED TEXT"}]
