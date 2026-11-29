"""The CREW boxes' EXPLICIT-SAVE contract — EXERCISED, in a real browser.

The rest of the crew-box suite string-asserts ``static/crew_prompt_boxes.js`` (house style: it is a
browser IIFE). That cannot prove the contract this card exists for, because the contract is a
NEGATIVE one:

    "Editing a box and blurring it saves NOTHING; the store is byte-unchanged until Save."   (A1)

No grep proves a POST did not happen — and the regression it replaces (an auto-save wired to the
textarea's ``change`` event, which made a stray keystroke permanent and wiped the S1 CO box on
2026-07-14) would pass every assertion about a save button being present.

So this runs the REAL module in headless Chrome against a fake ``/api/crew/prompt_boxes`` that
RECORDS every request (``tests/js/crew_prompt_boxes_harness.html``), drives the operator's actual
gestures — type · change · blur · clear · Load defaults · Save — and asserts on what was sent.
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
_HARNESS = _ROOT / "tests" / "js" / "crew_prompt_boxes_harness.html"


@pytest.fixture(scope="module")
def ui():
    """Drive the real editor in headless Chrome; return the harness's observations."""
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        pytest.skip("no chrome/chromium to run the browser harness")
    out = subprocess.run(
        [chrome, "--headless", "--disable-gpu", "--no-sandbox", "--dump-dom",
         "--virtual-time-budget=8000", _HARNESS.as_uri()],
        capture_output=True, text=True, timeout=120,
     encoding="utf-8")
    assert out.returncode == 0, out.stderr[:600]
    m = re.search(r'<pre id="results">(.*?)</pre>', out.stdout, re.S)
    assert m, f"harness produced no results:\n{out.stdout[:800]}"
    data = json.loads(html.unescape(m.group(1)))
    assert "error" not in data, data.get("error")
    return data


# ------------------------------------------------------------------ A1: an edit saves NOTHING
def test_editing_a_box_and_blurring_it_saves_nothing(ui):
    """THE REGRESSION. Type into a box, fire `change`, blur it — and the store hears NOTHING."""
    assert ui["posts_after_typing_and_blur"] == 0
    assert ui["posts_after_retyping"] == 0


def test_an_unsaved_edit_says_so_on_the_box_and_on_the_collapsed_row(ui):
    """…and the operator cannot walk away thinking it stuck: both the box and the preset row
    (the part still visible once the row is collapsed) show the unsaved mark."""
    assert ui["dirty_hint_on_box"] is True
    assert ui["dirty_hint_on_row"] is True
    assert ui["save_enabled_when_dirty"] is True
    assert ui["untouched_box_not_dirty"] is False      # only the box that changed is marked
    assert ui["clean_save_disabled"] is True           # nothing to save on a freshly loaded panel
    # the hint is the TRUTH, not a latch: type the saved body back and the box is clean again
    assert ui["dirty_clears_when_text_matches_disk"] is True


# --------------------------------------------------------- A2: Save posts exactly what changed
def test_save_prompts_posts_exactly_the_changed_slots(ui):
    assert ui["saved_posts"] == [["S1", "CO", "A DELIBERATE EDIT"]]     # AU was NOT rewritten
    assert ui["status_after_save"] == "Saved 1 box"
    assert ui["dirty_gone_after_save"] is True
    assert ui["save_disabled_after_save"] is True


# ------------------------------------------------------------------- A3: clear, then (only) Save
def test_clear_empties_the_textarea_and_saves_nothing_until_save(ui):
    assert ui["cleared_textarea"] == ""
    assert ui["posts_after_clear"] == 0                              # clear is a TEXTAREA edit
    assert ui["clear_marks_dirty"] is True
    assert ui["status_after_clear"] == (
        "Cleared — an empty box falls back to the built-in default; click Save prompts to keep it")
    # only the save reaches the store — with the empty body that removes the box file, so the
    # engine serves its built-in briefing again (the mechanism the old label misdescribed)
    assert ui["clear_saved_as"] == ["S1", "AU", ""]


# -------------------------------------------------------- A4: Load defaults fills, never persists
def test_load_defaults_fills_from_the_seeded_mirror_and_persists_nothing(ui):
    assert ui["after_load_defaults"] == ["SEEDED CO", "SEEDED AU"]   # the mirror's bodies
    assert ui["posts_after_load_defaults"] == 0                      # a client-side FILL
    assert ui["load_defaults_marks_dirty"] is True
    assert ui["status_after_load_defaults"] == "Loaded defaults — click Save prompts to keep it"
    # …and it only lands when the operator saves — through the ordinary one-box-per-call route
    assert ui["defaults_saved_posts"] == [["S1", "CO", "SEEDED CO"], ["S1", "AU", "SEEDED AU"]]


def test_load_defaults_is_offered_only_where_the_mirror_seeded_something(ui):
    assert ui["load_defaults_shown_seeded"] is True                  # S1: seeded
    assert ui["load_defaults_hidden_unseeded"] is True               # S3: no seeds, no button


def test_a_preset_the_engines_do_not_read_yet_says_so_on_its_row(ui):
    """The honest replacement for the page-wide "PLACEHOLDER: the engines do not read these boxes"
    note, which stayed on both surfaces long after S1–S5 were wired. The badge is rendered from the
    API's `wired` flag — which IS roles.WIRED_BOX_PRESETS — so it cannot outlive the truth."""
    assert ui["unwired_row_badge"] == "not served yet"               # S3: wired=false
    assert ui["wired_row_has_no_badge"] is True                      # S1: wired=true, no badge


def test_the_editor_only_ever_writes_the_one_box_endpoint(ui):
    """No path in the UI can reach the defaults mirror: there is one write URL, and it is the API."""
    assert ui["all_post_urls"] == ["/api/crew/prompt_boxes"]


# ---------------------------------------------------------------- the panel still works as before
def test_the_panel_still_loads_the_boxes_and_shows_the_builtin_as_placeholder(ui):
    assert ui["get_calls"] == 1                                      # one GET, cache:no-store
    assert ui["rendered_presets"] == ["S1", "S3"]
    assert ui["boxes_show_saved_body"] == "LIVE CO BODY"             # the LIVE tree's text
    assert ui["placeholder_is_builtin"] == "built-in default: BUILTIN CO"


def test_a_refetch_does_not_eat_an_unsaved_edit(ui):
    """Re-opening a surface REFETCHES (the other surface may have edited a box). With auto-save
    gone, that repaint must not throw away work the operator has not saved yet."""
    assert ui["unsaved_edit_survives_refetch"] == "UNSAVED WORK IN PROGRESS"
    assert ui["still_dirty_after_refetch"] is True                   # still marked unsaved
    assert ui["posts_during_refetch"] == 0                           # and still not saved
    assert ui["untouched_box_took_server_body"] == "LIVE AU BODY"    # clean boxes take the truth
