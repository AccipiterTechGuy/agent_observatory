"""The Station header on ACTUAL GTK allocations (card 2026-10-28, AU rework #1).

Adding the Template / BG / 📥 Image group must neither raise the window's
minimum width (it welded onto the brand group and forced a 900 px window to
1023 px) nor wrap the header at 1920 px when the status chips carry their
longest real values. Measured on a private Xvfb in a subprocess (GTK binds to
one display per process), with the operator desktop's font/theme/dpi.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
OBS = os.path.dirname(os.path.dirname(HERE))

PROBE = r'''
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
import gi
gi.require_version("Gtk", "3.0"); gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gtk
s = Gtk.Settings.get_default()
for k, v in {"gtk-font-name": "Ubuntu 10", "gtk-theme-name": "Mint-Y-Dark-Blue",
             "gtk-xft-dpi": 98304}.items():
    s.set_property(k, v)
from heads.config import Config
from heads.controller import StationController
from heads.station import StationWindow
try:
    from heads.station_widgets import _WrapBox
except ImportError:          # measured on an older tree: header checks still run
    _WrapBox = None

def pump(sec=0.6):
    end = time.monotonic() + sec
    while time.monotonic() < end:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        time.sleep(0.01)

out = {}
if _WrapBox is not None:
    # the wrap box alone: three 300 px children
    w = Gtk.Window(); wb = _WrapBox(column_spacing=10, row_spacing=4)
    kids = []
    for _ in range(3):
        b = Gtk.Box(); b.set_size_request(300, 20); wb.insert(b, -1); kids.append(b)
    w.add(wb); w.show_all()
    for width in (1000, 700, 300):
        w.resize(width, 100); pump(0.4)
        out[f"wrap_{width}"] = [list(k.translate_coordinates(wb, 0, 0)) for k in kids]
    out["wrap_min"] = wb.get_preferred_width()[0]
    w.destroy()

cfg = Config(os.path.join(sys.argv[2], "config.json")); cfg["audio"]["mute_all"] = True
ctrl = StationController(cfg); win = StationWindow(ctrl, cfg); win.show_all(); pump()
hdr = win.scene.get_children()[0]
ctl = {"switch": win.switch, "theme": win.hdr_theme_combo, "bg": win.hdr_bg_combo,
       "image": win.hdr_bg_upload_btn, "chip_obs": win.chip_obs, "chip_out": win.chip_out,
       "spawn": win.spawn_menu_btn, "mute": win.mute_chk, "back": win.back_btn,
       "quit": win.quit_btn}

def boxes():
    r = {}
    for k, wd in ctl.items():
        xy = wd.translate_coordinates(win, 0, 0); a = wd.get_allocation()
        r[k] = [xy[0], xy[1], a.width, a.height, bool(wd.get_mapped())]
    return r

for width, height in ((900, 700), (760, 600)):
    win.relayout_for_width(width); win.resize(width, height); pump(1)
    win.resize(width, height); pump(1)
    out[f"win_{width}"] = {"actual": win.get_allocated_width(), "boxes": boxes()}
out["header_min"] = hdr.get_preferred_width()[0]
win.relayout_for_width(1920); win.resize(1920, 1080); pump(1)
win._visible = True
win._update_mic_bar = lambda: None
ctrl.services_ok = {"observatory": False, "sidecar": False}
win._mic_cache = {"state": "ok", "open": True, "usable": True,
                  "signal": {"capture": "running", "sound": "speech"},
                  "output": {"playable": False, "state": "no_output", "label": "QA"}}
win._refresh(); pump(0.8)
out["chips"] = [c.get_text() for c in (win.chip_obs, win.chip_voice, win.chip_mic, win.chip_out)]
out["win_1920"] = {"actual": win.get_allocated_width(), "boxes": boxes()}
print("RESULT " + json.dumps(out), flush=True)
win.destroy(); pump(0.1)
'''


@pytest.fixture(scope="module")
def measured(tmp_path_factory):
    xvfb = shutil.which("Xvfb")
    if not xvfb or sys.platform != "linux":
        pytest.skip("needs Xvfb (Linux desktop stack)")
    pytest.importorskip("gi")
    tmp = tmp_path_factory.mktemp("hdrfit")
    xv = subprocess.Popen([xvfb, "-displayfd", "1", "-screen", "0", "1920x1080x24",
                           "-nolisten", "tcp"], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
    try:
        disp = xv.stdout.readline().strip()
        env = dict(os.environ, DISPLAY=":" + disp, XDG_CONFIG_HOME=str(tmp / "c"),
                   XDG_STATE_HOME=str(tmp / "s"), XDG_DATA_HOME=str(tmp / "d"))
        env.pop("WAYLAND_DISPLAY", None)
        p = subprocess.run([sys.executable, "-c", PROBE, OBS, str(tmp)], env=env,
                           capture_output=True, text=True, timeout=120, encoding="utf-8")
    finally:
        xv.terminate()
        xv.wait(timeout=5)
    line = next((l for l in p.stdout.splitlines() if l.startswith("RESULT ")), None)
    if line is None and "Namespace" in p.stderr and "not available" in p.stderr:
        pytest.skip("GTK/WebKit introspection missing: " + p.stderr[-300:])
    assert line, p.stdout[-2000:] + p.stderr[-3000:]
    return json.loads(line[len("RESULT "):])


def test_wrap_box_wraps_child_by_child(measured):
    assert {tuple(xy)[1] for xy in measured["wrap_1000"]} == {0}          # one row
    rows700 = [xy[1] for xy in measured["wrap_700"]]
    assert rows700[0] == rows700[1] < rows700[2]                          # 2 + 1
    assert measured["wrap_700"][2][0] == 0                                # new row starts left
    assert len({xy[1] for xy in measured["wrap_300"]}) == 3
    assert measured["wrap_min"] == 300                                    # widest child, not sum


def _one_row(boxes):
    centres = [b[1] + b[3] / 2 for b in boxes.values()]
    return max(centres) - min(centres) < 12


def test_header_is_one_row_at_1920_with_the_longest_status_chips(measured):
    assert measured["chips"] == ["● Observatory down", "● Voice down", "● Mic hearing you",
                                 "● Speaker no output"]
    m = measured["win_1920"]
    assert m["actual"] == 1920
    assert all(b[4] for b in m["boxes"].values())
    assert _one_row(m["boxes"]), m["boxes"]
    quit_ = m["boxes"]["quit"]
    assert quit_[0] + quit_[2] <= 1920 - 12


@pytest.mark.parametrize("width", [900, 760])
def test_narrow_window_keeps_its_width_and_every_header_control(measured, width):
    """BASE fit 900 px exactly (and 760 → 793); the header must not raise that."""
    m = measured[f"win_{width}"]
    assert m["actual"] <= max(width, 793), m["actual"]
    for name, (x, _y, w, _h, mapped) in m["boxes"].items():
        assert mapped and 0 <= x and x + w <= m["actual"], (name, x, w)
    assert measured["header_min"] <= 760
