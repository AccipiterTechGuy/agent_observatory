"""Operator-controlled Terminal Page scaling and detached-screen regressions."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "settings.yaml"))
    from operator_settings import store as _store
    return _store


def _request(method: str, path: str, body=None):
    import httpx
    import app as appmod

    async def go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, path, json=body)

    return asyncio.run(go())


def test_missing_section_keeps_the_exact_previous_defaults(store):
    assert store.load()["pane_grid"] == {
        "max_live": 6,
        "scrollback": 3000,
        "detached_render": "snapshot",
        "attach_margin_px": 200,
        "repaint_ms": 500,
    }


@pytest.mark.parametrize("field,bad", [
    ("max_live", 0), ("max_live", 25), ("max_live", "6"),
    ("scrollback", 499), ("scrollback", 20001), ("scrollback", 3000.0),
    ("attach_margin_px", -1), ("attach_margin_px", 2001),
    ("repaint_ms", 99), ("repaint_ms", 5001),
    ("detached_render", "canvas"), ("detached_render", True),
])
def test_bad_write_is_400_and_writes_nothing(store, field, bad):
    store.save({"pane_grid": {"max_live": 9, "scrollback": 4500}})
    path = store.settings_path()
    before = path.read_bytes()
    response = _request("POST", "/api/settings", {"pane_grid": {field: bad}})
    assert response.status_code == 400
    assert path.read_bytes() == before


def test_partial_update_preserves_omitted_fields_and_unrelated_save(store):
    first = store.save({"pane_grid": {
        "max_live": 10, "scrollback": 8000, "detached_render": "blank",
        "attach_margin_px": 750, "repaint_ms": 900,
    }})
    assert first["settings"]["pane_grid"]["max_live"] == 10
    partial = store.save({"pane_grid": {"max_live": 4}})
    assert partial["settings"]["pane_grid"] == {
        "max_live": 4, "scrollback": 8000, "detached_render": "blank",
        "attach_margin_px": 750, "repaint_ms": 900,
    }

    # M2: _normalize() must carry this known block through an unrelated save.
    store.save({"holy_center": {"planning_enabled": False}})
    assert store.load()["pane_grid"] == partial["settings"]["pane_grid"]


@pytest.mark.parametrize("field,bad,expected", [
    ("max_live", 100, 6),
    ("scrollback", "many", 3000),
    ("detached_render", "black-hole", "snapshot"),
    ("attach_margin_px", -5, 200),
    ("repaint_ms", None, 500),
])
def test_lenient_hand_edit_defaults_only_the_invalid_knob(store, field, bad, expected):
    import yaml
    raw = {"pane_grid": {
        "max_live": 12, "scrollback": 9000, "detached_render": "blank",
        "attach_margin_px": 600, "repaint_ms": 700,
    }}
    raw["pane_grid"][field] = bad
    store.settings_path().write_text(yaml.safe_dump(raw), encoding="utf-8")
    loaded = store.load()["pane_grid"]
    assert loaded[field] == expected
    for name, value in raw["pane_grid"].items():
        if name != field:
            assert loaded[name] == value


def test_settings_http_round_trip(store):
    payload = {"pane_grid": {
        "max_live": 11, "scrollback": 7000, "detached_render": "snapshot",
        "attach_margin_px": 950, "repaint_ms": 1200,
    }}
    saved = _request("POST", "/api/settings", payload)
    assert saved.status_code == 200
    got = _request("GET", "/api/settings")
    assert got.status_code == 200
    assert got.json()["settings"]["pane_grid"] == payload["pane_grid"]


def _terminal_row(pane_id: str, activity: float, *, alive: bool = True) -> dict:
    return {
        "addr": pane_id, "pane_id": pane_id, "command": "codex", "title": "codex",
        "session": "codex", "active": False, "dead": not alive, "alive": alive,
        "agent_kind": "codex", "last_activity": activity, "pid": None, "cwd": "",
    }


def test_terminals_delivers_settings_and_batches_only_requested_cached_screens(store, monkeypatch):
    from api import pane_live

    store.save({"pane_grid": {"max_live": 8, "scrollback": 6500}})
    state = {"rows": [_terminal_row("p1", 10), _terminal_row("p2", 20, alive=False)]}
    calls: list[str] = []
    monkeypatch.setattr(pane_live.holo_terminal, "list_panes_rich", lambda: list(state["rows"]))
    monkeypatch.setattr(pane_live.holo_terminal, "capture",
                        lambda pane_id, **_kw: calls.append(pane_id) or f"frame {pane_id}")
    monkeypatch.setattr(pane_live.transcript_mod, "agent_process_for", lambda *_a, **_k: None)
    pane_live._PANE_SCREEN_CACHE.clear()

    first = json.loads(asyncio.run(pane_live.api_terminals(detached="p2")).body)
    assert first["pane_grid"]["max_live"] == 8
    assert first["pane_grid"]["scrollback"] == 6500
    assert first["screen_tail"] == {"p2": "frame p2"}
    assert calls == ["p2"]  # alive=false is still renderable; p1 was not requested

    second = json.loads(asyncio.run(pane_live.api_terminals(detached="p2")).body)
    assert second["screen_tail"] == first["screen_tail"]
    assert calls == ["p2"]  # unchanged last_activity reuses the frame

    state["rows"][1]["last_activity"] = 21
    # The pane list is one shared build reused for ~1 s (capacity card 2026-11-20_0001); the
    # changed ptyd row reaches the NEXT build. Expire it, as the next poll a second later would.
    pane_live._reset_terminals_shared()
    refreshed = json.loads(asyncio.run(pane_live.api_terminals(detached="p2")).body)
    assert refreshed["screen_tail"] == {"p2": "frame p2"}
    assert calls == ["p2", "p2"]

    state["rows"] = []
    pane_live._reset_terminals_shared()
    asyncio.run(pane_live.api_terminals(detached="p2"))
    assert not pane_live._PANE_SCREEN_CACHE  # no-longer-listed panes are evicted


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_real_grid_policy_evicts_lru_and_reapplies_every_live_knob():
    harness = r"""
const fs = require('fs');
let src = fs.readFileSync(process.argv[1], 'utf8').replace(/\npollTick\(\);\s*$/, '\n');
let nextTimer = 0;
const intervals = new Map();
global.setInterval = (fn, ms) => { const id = ++nextTimer; intervals.set(id, ms); return id; };
global.clearInterval = (id) => intervals.delete(id);
global.setTimeout = () => ++nextTimer;
global.clearTimeout = () => {};
global.window = {PaneNum:{numFor:()=>1,freeNum:()=>{},reap:()=>{}}, addEventListener:()=>{}};
global.document = {hidden:false, querySelector:()=>null, querySelectorAll:()=>[], addEventListener:()=>{}};
global.IntersectionObserver = class {
  constructor(cb, opts) { this.cb=cb; this.opts=opts; this.observed=[]; }
  observe(el) { this.observed.push(el); }
  unobserve() {}
  disconnect() { this.disconnected=true; }
};
global.ResizeObserver = class { observe(){} };
global.fetch = async () => ({json: async () => ({terminals:[]})});
eval(src);
const h = window.PtyGridTest;
const box = {classList:{add(){this.on=true},remove(){this.on=false}}};
function tile(dirty) {
  const pre={textContent:''}; const frame={hidden:false,querySelector:()=>pre};
  return {attached:true,alive:true,lastDirtyAt:dirty,dirty:false,ws:{close(){}},
    term:{options:{scrollback:3000}},detachedFrame:frame,snapshotText:'screen',
    el:{querySelector:()=>box}};
}
h.tiles.set('a',tile(1)); h.tiles.set('b',tile(3)); h.tiles.set('c',tile(1)); h.tiles.set('d',tile(2));
for (const sid of h.tiles.keys()) h.visible.add(sid);
h.applyPaneGrid({max_live:6,scrollback:7000,detached_render:'blank',attach_margin_px:900,repaint_ms:700});
// The rebuilt observer classifies the four tiles again before a later cap-only settings poll.
for (const t of h.tiles.values()) t.attached=true;
for (const sid of h.tiles.keys()) h.visible.add(sid);
h.applyPaneGrid({max_live:2,scrollback:7000,detached_render:'blank',attach_margin_px:900,repaint_ms:700});
const attached=[...h.tiles].filter(x=>x[1].attached).map(x=>x[0]);
const detached=[...h.tiles].filter(x=>!x[1].attached).map(x=>x[0]);
const scrollbacks=[...h.tiles.values()].map(t=>t.term.options.scrollback);
h.applyPaneGrid({max_live:2,scrollback:7000,detached_render:'snapshot',attach_margin_px:900,repaint_ms:700});
const frames=[...h.tiles.values()].map(t=>t.detachedFrame.hidden);

// Stable tie-break: only ONE of three equally-old tiles may go, so tile order is observable.
h.tiles.clear(); h.visible.clear();
h.tiles.set('t1',tile(5)); h.tiles.set('t2',tile(5)); h.tiles.set('t3',tile(5)); h.tiles.set('t4',tile(9));
for (const sid of h.tiles.keys()) h.visible.add(sid);
h.applyPaneGrid({max_live:3,scrollback:7000,detached_render:'snapshot',attach_margin_px:900,repaint_ms:700});
const tieAttached=[...h.tiles].filter(x=>x[1].attached).map(x=>x[0]);
const tieDetached=[...h.tiles].filter(x=>!x[1].attached).map(x=>x[0]);
console.log(JSON.stringify({attached,detached,scrollbacks,rootMargin:h.observer().opts.rootMargin,
  intervalCount:intervals.size,intervalMs:[...intervals.values()][0],frames,tieAttached,tieDetached}));
"""
    run = subprocess.run(
        [shutil.which("node"), "-e", harness, str(ROOT / "static/pty_grid.js")],
        capture_output=True, text=True, check=True,
     encoding="utf-8")
    result = json.loads(run.stdout)
    assert result["detached"] == ["a", "c"]  # both members of the oldest activity cohort leave
    assert result["attached"] == ["b", "d"]
    assert result["scrollbacks"] == [7000] * 4
    assert result["rootMargin"] == "900px"
    assert (result["intervalCount"], result["intervalMs"]) == (1, 700)
    assert result["frames"] == [False, True, False, True]  # only detached a/c show the static frame
    assert result["tieDetached"] == ["t1"]  # stable Map order breaks the three-way activity tie
    assert result["tieAttached"] == ["t2", "t3", "t4"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_cost_formula_proves_all_nine_tile_values():
    # The script's PATH, not its text, goes on the command line: settings.js is longer than a
    # Windows command line may be (CreateProcess: WinError 206, "filename or extension is too long").
    source = str(ROOT / "static/settings.js")
    harness = r"""
const src=require('fs').readFileSync(process.argv[1], 'utf8');
const match=src.match(/function paneGridCostMb\(tileCount, scrollback\) \{[\s\S]*?\n  \}/);
if (!match) throw new Error('paneGridCostMb not found');
eval(match[0]);
console.log(JSON.stringify([500,3000,20000].map(v=>paneGridCostMb(9,v).toFixed(2))));
"""
    run = subprocess.run([shutil.which("node"), "-e", harness, source],
                         capture_output=True, text=True, check=True, encoding="utf-8")
    assert json.loads(run.stdout) == ["25.92", "106.92", "657.72"]


def test_static_snapshot_is_dom_only_and_settings_surface_is_complete():
    grid_js = (ROOT / "static/pty_grid.js").read_text(encoding="utf-8")
    html = (ROOT / "templates/settings.html").read_text(encoding="utf-8")
    settings_js = (ROOT / "static/settings.js").read_text(encoding="utf-8")
    assert grid_js.count("new Terminal(") == 1
    assert 'className = "detached-frame"' in grid_js
    assert "term.dispose()" in grid_js  # retained across detach; disposal remains session-removal only
    assert "?detached=" in grid_js and "screen_tail" in grid_js
    for control in ("pg-max-live", "pg-scrollback", "pg-detached-render",
                    "pg-attach-margin", "pg-repaint-ms"):
        assert f'id="{control}"' in html
        assert control in settings_js
    assert "a dozen attached terminals" in html
    assert "Two open Terminal Page tabs" in html
    assert "terminal_grid.png" in html
