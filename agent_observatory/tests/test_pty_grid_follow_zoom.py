"""Terminal Page: an arranged grid follows the browser zoom; a hand-made layout is never moved.

Tiles are sized in CSS px, so zooming out (Ctrl/Cmd -) makes the grid wider in CSS px and more
900px columns fit. Arrange already counted the columns, but nothing re-ran it, so 50 panels at
25% zoom stayed in 2 columns. These tests load the REAL static/pty_grid.js into a fake DOM (one
fresh context per scenario, so the saved-mode inference at load is exercised too) and drive it
through window.PtyGridTest.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GRID_JS = ROOT / "static/pty_grid.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

# Each scenario gets a fresh vm context: fake grid (mutable clientWidth), fake localStorage,
# fake tiles whose element boxes are plain inline-style objects (what the code reads and writes).
HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8').replace(/\npollTick\(\);\s*$/, '\n');
const POS = 'obs.pty.geom', LAYOUT = 'obs.pty.layout';

function load(storage, width, win) {
  const store = storage instanceof Map ? storage : new Map(Object.entries(storage || {}));
  const writes = [];
  const grid = {clientWidth: width};
  const btnClasses = new Set();
  const btn = {attrs: {}, title: '', blur() {},
    classList: {toggle(c, on) { if (on) btnClasses.add(c); else btnClasses.delete(c); }},
    setAttribute(k, v) { this.attrs[k] = v; }, addEventListener() {}};
  const nums = new Map();
  const ctx = {
    console, TextEncoder, TextDecoder,
    setInterval: () => 1, clearInterval: () => {}, setTimeout: () => 1, clearTimeout: () => {},
    localStorage: {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => { writes.push(k); store.set(k, String(v)); },
    },
    IntersectionObserver: class { observe() {} unobserve() {} disconnect() {} },
    ResizeObserver: class { observe() {} disconnect() {} },
    fetch: async () => ({json: async () => ({terminals: []})}),
    document: {hidden: false, addEventListener: () => {}, querySelectorAll: () => [],
      querySelector: (s) => (s === '#grid' ? grid : s === '.arrange-tiles' ? btn : null)},
  };
  const listeners = {};
  ctx.window = Object.assign({PaneNum: {numFor: (sid) => nums.get(sid) || 99, freeNum: () => {}, reap: () => {}},
                addEventListener: (type, fn) => { listeners[type] = fn; }}, win || {});
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  const h = ctx.window.PtyGridTest;
  function addTile(sid, num, style) {
    nums.set(sid, num);
    const el = {style: Object.assign({}, style || {}), offsetLeft: 0, offsetTop: 0};
    h.tiles.set(sid, {el, settling: true, attached: false});
    return el;
  }
  const geom = () => JSON.parse(store.get(POS) || '{}');
  const pos = () => Object.fromEntries([...h.tiles].map(([sid, t]) => [sid, [t.el.style.left, t.el.style.top]]));
  return {h, grid, btn, btnClasses, store, writes, addTile, geom, pos, listeners};
}
const px = (n) => n + 'px';
const out = {};

// 1. Column count from the grid's CSS width (zoomed-out page = wider grid).
{
  const w = load({}, 1000);
  out.cols = [2335, 2788, 3736, 5660, 7472, 500].map((cw) => { w.grid.clientWidth = cw; return w.h.gridCols(); });
}

// 2. Saved-mode inference at load.
out.modeFresh = load({}, 2335).h.layoutMode();
out.modeHasLayout = load({[POS]: JSON.stringify({old: {left: 40, top: 40}})}, 2335).h.layoutMode();
out.modeSavedAuto = load({[POS]: JSON.stringify({old: {left: 40}}), [LAYOUT]: 'auto'}, 2335).h.layoutMode();
out.modeSavedManual = load({[LAYOUT]: 'manual'}, 2335).h.layoutMode();
{
  const fresh = load({}, 2335);
  out.freshStored = fresh.store.get(LAYOUT);
  fresh.addTile('p1', 1);
  fresh.h.reflowForWidth();                       // the first-load pack saves geometry
  out.freshReload = load(fresh.store, 2335).h.layoutMode();
}
out.modeGarbage = load({[LAYOUT]: 'sideways', [POS]: JSON.stringify({old: {left: 40}})}, 2335).h.layoutMode();

// 3. Auto: first reflow packs in panel order; a zoom-out packs into more columns; the same
//    column count leaves every tile alone; one geometry write per pack.
{
  const w = load({[LAYOUT]: 'auto'}, 2335);
  for (let i = 1; i <= 10; i++) w.addTile('p' + i, 11 - i, {left: '5000px', top: '5000px'});   // p10 is panel 1
  w.h.reflowForWidth();
  out.autoLoad = w.pos();
  w.grid.clientWidth = 3736;
  w.writes.length = 0;
  w.h.reflowForWidth();
  out.autoZoomOut = w.pos();
  out.autoZoomOutWrites = w.writes.filter((k) => k === POS).length;
  w.h.tiles.get('p1').el.style.left = '777px';            // sentinel: must survive a same-width reflow
  w.grid.clientWidth = 3740;
  w.h.reflowForWidth();
  out.autoSameCols = w.h.tiles.get('p1').el.style.left;
  out.autoSaved = w.geom().p10;
  out.autoBtn = {on: w.btnClasses.has('on'), pressed: w.btn.attrs['aria-pressed']};
}

// 4. Manual: a real drag (moved) switches to manual and persists it; zoom then moves nothing.
//    A click on the header that did not move keeps auto.
{
  const w = load({[LAYOUT]: 'auto'}, 2335);
  for (let i = 1; i <= 4; i++) w.addTile('p' + i, i);
  w.h.reflowForWidth();
  const el = w.h.tiles.get('p2').el;
  el.offsetLeft = 916; el.offsetTop = 8;
  w.h.noteUserMove(el, 916, 8);
  out.clickKeepsAuto = w.h.layoutMode();
  el.offsetLeft = 300; el.offsetTop = 40; el.style.left = '300px'; el.style.top = '40px';
  w.h.noteUserMove(el, 916, 8);
  out.dragMode = w.h.layoutMode();
  out.dragStored = w.store.get(LAYOUT);
  out.dragBtnOn = w.btnClasses.has('on');
  const before = JSON.stringify(w.pos());
  w.grid.clientWidth = 7472;
  w.h.reflowForWidth();
  out.manualZoomUnmoved = JSON.stringify(w.pos()) === before;
  // Arrange from manual: packs and turns auto back on.
  w.h.arrangeTiles();
  out.arrangeMode = w.h.layoutMode();
  out.arrangeStored = w.store.get(LAYOUT);
  out.arrangePos = w.pos();
}

// 5. Corner resize: only a size other than DEF flips to manual.
{
  const w = load({[LAYOUT]: 'auto'}, 2335);
  const el = w.addTile('p1', 1);
  w.h.reflowForWidth();
  w.h.noteUserResize(el);
  out.resizeSameKeepsAuto = w.h.layoutMode();
  el.style.width = '1200px';
  w.h.noteUserResize(el);
  out.resizeMode = w.h.layoutMode();
}

// 6. New tiles: the first free slot for the current zoom (auto ignores a stale saved spot);
//    manual keeps a saved spot and fills gaps around a large hand-sized tile.
{
  const w = load({[LAYOUT]: 'auto', [POS]: JSON.stringify({late: {left: 8, top: 8, width: 900, height: 700}})}, 2335);
  w.addTile('a', 1, {left: px(8), top: px(8), width: '900px', height: '700px'});      // slot 0
  w.addTile('b', 2, {left: px(916), top: px(8), width: '900px', height: '700px'});    // slot 1
  w.addTile('c', 3, {left: px(916), top: px(716), width: '900px', height: '700px'});  // slot 3; slot 2 is a gap
  const el = w.addTile('late', 4);
  out.autoNeedsSlot = !w.h.placeTile(el, 'late');
  w.h.placeInFreeSlots([['late', el]]);
  out.autoNew = [el.style.left, el.style.top, el.style.width, el.style.height];
  out.autoNewSaved = w.geom().late;
}
{
  const w = load({[LAYOUT]: 'manual', [POS]: JSON.stringify({kept: {left: 123, top: 45, width: 640}})}, 2335);
  w.addTile('big', 1, {left: px(8), top: px(8), width: '1800px', height: '1400px'});  // covers slots 0-3
  const kept = w.addTile('kept', 2);
  out.manualKeptPlaced = w.h.placeTile(kept, 'kept');
  out.manualKept = [kept.style.left, kept.style.top, kept.style.width];
  const fresh = w.addTile('fresh', 3);
  w.h.placeTile(fresh, 'fresh');
  w.h.placeInFreeSlots([['fresh', fresh]]);
  out.manualFresh = [fresh.style.left, fresh.style.top];
}
// F4: in one poll, a tile with no saved place is created BEFORE a tile whose saved place is slot 0.
{
  const w = load({[LAYOUT]: 'manual', [POS]: JSON.stringify({p10: {left: 8, top: 8}})}, 2335);
  const pending = [];
  for (const [sid, num] of [['p01', 1], ['p10', 10], ['p02', 2]]) {
    const el = w.addTile(sid, num);
    if (!w.h.placeTile(el, sid)) pending.push([sid, el]);
  }
  w.h.placeInFreeSlots(pending);
  out.samePoll = w.pos();
}
// F2: another tab switched the mode -> follow it without writing; auto also packs for this width.
{
  const w = load({[LAYOUT]: 'auto'}, 2335);
  for (let i = 1; i <= 3; i++) w.addTile('p' + i, i);
  w.h.reflowForWidth();
  w.writes.length = 0;
  w.listeners.storage({key: LAYOUT, newValue: 'manual'});
  out.otherTabManual = {mode: w.h.layoutMode(), writes: w.writes.length, on: w.btnClasses.has('on')};
  const before = JSON.stringify(w.pos());
  w.grid.clientWidth = 7472;
  w.h.reflowForWidth();
  out.otherTabManualUnmoved = JSON.stringify(w.pos()) === before;
  w.listeners.storage({key: 'something.else', newValue: 'auto'});
  w.listeners.storage({key: LAYOUT, newValue: null});
  out.otherKeysIgnored = w.h.layoutMode();
  w.listeners.storage({key: LAYOUT, newValue: 'auto'});
  out.otherTabAuto = {mode: w.h.layoutMode(), pos: w.pos(), layoutWrites: w.writes.filter((k) => k === LAYOUT).length};
}
// F3: the drag slop is 4 SCREEN px: 4 CSS px at 100%, 16 at 25% zoom, never under 4.
out.slop = [[1868, 1880], [7472, 1868], [3736, 1868], [0, 0], [800, 1600]].map(
  ([iw, ow]) => load({}, 2335, {innerWidth: iw, outerWidth: ow}).h.dragSlopCss());
console.log(JSON.stringify(out));
"""


def run_harness(js_path: Path = GRID_JS) -> dict:
    run = subprocess.run([shutil.which("node"), "-e", HARNESS, str(js_path)],
                         capture_output=True, text=True, check=True, encoding="utf-8")
    return json.loads(run.stdout)


@pytest.fixture(scope="module")
def result():
    return run_harness()


def _slot(i: int, cols: int) -> list[str]:
    return [f"{8 + (i % cols) * 908}px", f"{8 + (i // cols) * 708}px"]


def test_column_count_follows_the_grid_css_width(result):
    # 80% / 67% / 50% / 33% / 25% zoom on a ~1868px window, and a too-narrow grid.
    assert result["cols"] == [2, 3, 4, 6, 8, 1]


def test_mode_at_load_never_takes_over_a_saved_layout(result):
    assert result["modeFresh"] == "auto"            # nothing saved: nothing to protect
    assert result["modeHasLayout"] == "manual"      # saved geometry, no mode yet: hands off
    assert result["modeSavedAuto"] == "auto"
    assert result["modeSavedManual"] == "manual"
    assert result["modeGarbage"] == "manual"        # unknown value falls back to the inference


def test_the_first_guess_is_stored_so_a_reload_stays_auto(result):
    # A fresh browser guessed "auto"; the first pack saved geometry. Without the stored guess the
    # next load would see geometry and no mode, and read "manual" (audit F1).
    assert result["freshStored"] == "auto"
    assert result["freshReload"] == "auto"


def test_auto_layout_packs_in_panel_order_and_repacks_on_zoom_out(result):
    # p10 is panel 1 ... p1 is panel 10.
    assert result["autoLoad"] == {f"p{11 - n}": _slot(n - 1, 2) for n in range(1, 11)}
    assert result["autoZoomOut"] == {f"p{11 - n}": _slot(n - 1, 4) for n in range(1, 11)}
    assert result["autoZoomOutWrites"] == 1          # one geometry write for the whole pack
    assert result["autoSameCols"] == "777px"         # same column count: nothing moved
    assert result["autoSaved"] == {"left": 8, "top": 8, "width": 900, "height": 700}
    assert result["autoBtn"] == {"on": True, "pressed": "true"}


def test_a_drag_keeps_the_hand_made_layout_through_any_zoom(result):
    assert result["clickKeepsAuto"] == "auto"
    assert result["dragMode"] == "manual"
    assert result["dragStored"] == "manual"
    assert result["dragBtnOn"] is False
    assert result["manualZoomUnmoved"] is True
    assert result["arrangeMode"] == "auto"
    assert result["arrangeStored"] == "auto"
    assert result["arrangePos"] == {f"p{n}": _slot(n - 1, 8) for n in range(1, 5)}


def test_a_corner_resize_switches_to_manual(result):
    assert result["resizeSameKeepsAuto"] == "auto"
    assert result["resizeMode"] == "manual"


def test_new_tiles_take_the_first_free_slot(result):
    assert result["autoNeedsSlot"] is True
    assert result["manualKeptPlaced"] is True
    assert result["autoNew"] == [*_slot(2, 2), "900px", "700px"]   # the gap, not the stale saved spot
    assert result["autoNewSaved"] == {"left": 8, "top": 716, "width": 900, "height": 700}  # merged into its record
    assert result["manualKept"] == ["123px", "45px", "640px"]      # a saved hand-made spot is kept
    assert result["manualFresh"] == _slot(4, 2)                    # first slot clear of the big tile


def test_a_saved_place_wins_over_a_free_slot_in_the_same_poll(result):
    # p01 (no saved place) is created before p10 (saved at slot 0): p01 must not take slot 0 (audit F4).
    assert result["samePoll"] == {"p01": _slot(1, 2), "p10": _slot(0, 2), "p02": _slot(2, 2)}


def test_a_mode_switch_in_another_tab_is_followed(result):
    # A tab still in auto must stop repacking once another tab goes manual, or its next repack
    # overwrites the drag made there (audit F2). Following writes nothing (no echo between tabs).
    assert result["otherTabManual"] == {"mode": "manual", "writes": 0, "on": False}
    assert result["otherTabManualUnmoved"] is True
    assert result["otherKeysIgnored"] == "manual"
    assert result["otherTabAuto"]["mode"] == "auto"
    assert result["otherTabAuto"]["pos"] == {f"p{n}": _slot(n - 1, 8) for n in range(1, 4)}


def test_drag_slop_is_four_screen_pixels_at_any_zoom(result):
    # A shaky header click must not count as a drag (audit F3); zoomed out, 1 screen px = several CSS px.
    assert result["slop"] == [4, 16, 8, 4, 4]
