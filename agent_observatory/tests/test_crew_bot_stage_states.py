"""No square seam on a /crew robot, in ANY visual state, on EITHER surface that draws one.

The crew page paints ``.bot-stage`` as an opaque #02070f box so the robot PNGs blend into it. Two
global motions from static/app.css are built for a transparent stage and outline that box:

* ``m-working`` adds ``::before``/``::after`` particle and scanline layers masked by ``--sprite``.
  /crew never sets ``--sprite``, so nothing masks them and they cover the whole square.
* ``m-waiting`` and ``m-finished`` animate ``filter: drop-shadow`` on the stage itself.

This fix was lost once already: a rewrite of the style block added the waiting/finished rules and
dropped the working one, leaving only its comment behind. Two more seams came from geometry: art
reaching the PNG frame was clipped into a straight edge, and the idle float lifted a pipeline stage
through its tile's top border. So this renders the REAL template style
block over the REAL app.css in a browser and reads computed styles, for every status the gallery
model defines, on the roster card and on the pipeline tile. The control tile outside /crew proves
the harness can see these layers at all, and that the suppression stayed scoped to /crew.
"""
from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from gallery_store.model import STATUSES

_ROOT = Path(__file__).resolve().parent.parent
_APP_CSS = _ROOT / "static" / "app.css"
_TEMPLATE = _ROOT / "templates" / "crew.html"
_CREW_JS = _ROOT / "static" / "crew.js"

_SURFACES = {
    "roster": '<div class="crew-bot" data-state="{st}" data-surface="roster">'
              '<div class="bot-stage m-{st}"><img class="bot-img" alt=""></div></div>',
    "pipeline": '<div class="crew-card"><div class="pnode" data-state="{st}" data-surface="pipeline">'
                '<div class="bot-stage m-{st}"><img class="bot-img" alt=""></div></div></div>',
    # Outside /crew's cards: the same classes, as the terminal holo deck renders them.
    "control": '<div class="holo-bot" data-state="{st}" data-surface="control">'
               '<div class="bot-stage m-{st}"><img class="bot-img" alt=""></div></div>',
}

# Read styles from the same document so the keyframes are visible to cssRules (a linked file:// sheet
# is cross-origin to the page and throws). Rule order matches the page: app.css, then crew's block.
_PROBE = """
<pre id="results">{"error":"harness did not finish"}</pre>
<script>
function keyframesTouchFilter(name) {
  for (const sheet of document.styleSheets) {
    for (const rule of sheet.cssRules) {
      if (rule.type === CSSRule.KEYFRAMES_RULE && rule.name === name) {
        return Array.from(rule.cssRules).some(function (frame) { return !!frame.style.filter; });
      }
    }
  }
  return false;
}
// The furthest the stage leaves its tile at any phase of its motion, in px (0 = stays inside).
function maxEscape(tile, stage) {
  var worst = 0;
  stage.getAnimations().forEach(function (a) { a.pause(); });
  [0, 0.125, 0.25, 0.375, 0.5, 0.625, 0.75, 0.875].forEach(function (phase) {
    stage.getAnimations().forEach(function (a) {
      a.currentTime = phase * a.effect.getComputedTiming().duration;
    });
    var t = tile.getBoundingClientRect(), s = stage.getBoundingClientRect();
    worst = Math.max(worst, t.top - s.top, s.bottom - t.bottom, t.left - s.left, s.right - t.right);
  });
  return worst;
}
var out = {};
document.querySelectorAll("[data-surface]").forEach(function (tile) {
  var stage = tile.querySelector(".bot-stage");
  var name = getComputedStyle(stage).animationName;
  var img = getComputedStyle(stage.querySelector(".bot-img"));
  out[tile.dataset.surface + ":" + tile.dataset.state] = {
    before: getComputedStyle(stage, "::before").content,
    after: getComputedStyle(stage, "::after").content,
    animation: name,
    animates_filter: name !== "none" && keyframesTouchFilter(name),
    escape: maxEscape(tile, stage),
    mask: img.maskImage,
    mask_composite: img.maskComposite,
  };
});
document.getElementById("results").textContent = JSON.stringify(out);
</script>
"""


def _page() -> str:
    style = re.search(r"<style>(.*?)</style>", _TEMPLATE.read_text(encoding="utf-8"), re.S)
    assert style, "templates/crew.html has no <style> block"
    tiles = "".join(tpl.format(st=st) for tpl in _SURFACES.values() for st in STATUSES)
    return (
        '<!DOCTYPE html><meta charset="utf-8"><title>crew stage states</title>'
        f"<style>{_APP_CSS.read_text(encoding='utf-8')}</style><style>{style.group(1)}</style>"
        f"<body>{tiles}{_PROBE}"
    )


@pytest.fixture(scope="module")
def computed(tmp_path_factory):
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        pytest.skip("no chrome/chromium to run the browser harness")
    page = tmp_path_factory.mktemp("crew_stage") / "states.html"
    page.write_text(_page(), encoding="utf-8")
    out = subprocess.run(
        [chrome, "--headless", "--disable-gpu", "--no-sandbox", "--dump-dom",
         "--virtual-time-budget=2000", page.as_uri()],
        capture_output=True, text=True, timeout=120, encoding="utf-8")
    assert out.returncode == 0, out.stderr[:600]
    found = re.search(r'<pre id="results">(.*?)</pre>', out.stdout, re.S)
    assert found, f"harness produced no results:\n{out.stdout[-800:]}"
    data = json.loads(html.unescape(found.group(1)))
    assert "error" not in data, data["error"]
    return data


@pytest.mark.parametrize("state", STATUSES)
@pytest.mark.parametrize("surface", ["roster", "pipeline"])
def test_no_pseudo_layer_paints_the_square_stage(computed, surface, state):
    """THE REGRESSION: WORKING's unmasked layers drew a dot field and scanline across the stage."""
    tile = computed[f"{surface}:{state}"]
    assert (tile["before"], tile["after"]) == ("none", "none"), tile


@pytest.mark.parametrize("state", STATUSES)
@pytest.mark.parametrize("surface", ["roster", "pipeline"])
def test_no_animation_filters_the_square_stage(computed, surface, state):
    """A drop-shadow on an opaque stage outlines the box, so no stage motion may animate filter."""
    tile = computed[f"{surface}:{state}"]
    assert tile["animates_filter"] is False, tile


@pytest.mark.parametrize("surface", ["roster", "pipeline"])
@pytest.mark.parametrize("state, motion", [
    ("working", "holo-bob"), ("long_idle", "holo-flicker"), ("exited", "holo-glitch"),
])
def test_seam_free_motions_still_play_on_crew(computed, surface, state, motion):
    """The suppression removes only what draws a seam. Robots keep moving on the crew page."""
    assert computed[f"{surface}:{state}"]["animation"] == motion


def test_idle_keeps_moving_on_both_surfaces(computed):
    assert computed["roster:idle"]["animation"] == "holo-float"
    assert computed["pipeline:idle"]["animation"] == "holo-bob"     # a float would leave the tile


@pytest.mark.parametrize("state", STATUSES)
def test_a_pipeline_stage_never_leaves_its_tile(computed, state):
    """THE REGRESSION: the idle float cut a square notch in the top border of the pipeline tile."""
    assert computed[f"pipeline:{state}"]["escape"] <= 0, computed[f"pipeline:{state}"]


@pytest.mark.parametrize("state", STATUSES)
@pytest.mark.parametrize("surface", ["roster", "pipeline"])
def test_robot_art_fades_before_the_frame_edge(computed, surface, state):
    """THE REGRESSION: the radial mask alone left art at the PNG frame clipped into a square."""
    tile = computed[f"{surface}:{state}"]
    # Chrome serialises "circle at 50% 50%" as "circle" and transparent as rgba(0, 0, 0, 0).
    assert "radial-gradient(circle, rgb(0, 0, 0) 55%, rgba(0, 0, 0, 0.7) 74%, rgba(0, 0, 0, 0) 95%)" in tile["mask"], tile
    assert tile["mask"].count("linear-gradient") == 2, tile
    assert tile["mask_composite"].startswith("intersect"), tile


def test_the_cards_radial_mask_is_kept_as_written():
    template = _TEMPLATE.read_text(encoding="utf-8")
    assert "radial-gradient(circle at 50% 50%, #000 55%, rgba(0, 0, 0, 0.7) 74%, transparent 95%)" in template


@pytest.mark.parametrize("state, motion", [("waiting", "holo-pulse"), ("finished", "holo-finish")])
def test_other_pages_keep_their_filter_motions(computed, state, motion):
    tile = computed[f"control:{state}"]
    assert tile["animation"] == motion
    assert tile["animates_filter"] is True    # also proves the keyframe probe can see a filter


def test_other_pages_keep_the_working_layers(computed):
    """Also proves the harness detects the layers, so the assertions above are not vacuous."""
    tile = computed["control:working"]
    assert tile["before"] != "none" and tile["after"] != "none", tile


def test_crew_js_still_emits_the_classes_this_file_renders():
    """The markup above is a copy, so pin that both real renderers still produce those classes."""
    source = _CREW_JS.read_text(encoding="utf-8")
    assert 'bot.stage.className = "bot-stage m-" + st;' in source      # roster: updateBot
    assert """'<div class="bot-stage m-' + st + '">'""" in source       # pipeline: stillBot
    assert """'<div class="pnode'""" in source
    assert 'card.className = "crew-bot";' in source
    assert 'card.className = "crew-card";' in source
