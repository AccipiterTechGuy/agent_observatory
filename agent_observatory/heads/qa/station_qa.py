#!/usr/bin/env python3
"""Station QA helper: geometry lookup + real XTEST typing into the LIVE app.

The Station has no scripting port on purpose (nothing outside the desktop app
may drive a guarded send), so the QA path is exactly what an operator does: a
pointer click on the real widget and keyboard events through XTEST.

  geometry            print the absolute centre of every reachable Station
                      control (measured by instantiating the same layout in a
                      throwaway StationWindow of the live window's size; it is
                      mapped for ~0.3 s, so it flashes)
  click   NAME        XTEST-click one of those controls in the live window
  type    NAME TEXT   click the control, type TEXT, optionally press Enter
                      (--enter = the Entry's activate -> the SAME guarded send
                      path the operator's Enter key takes)

Run with SYSTEM python on the live desktop:
  DISPLAY=:0 /usr/bin/python3 heads/qa/station_qa.py geometry --config <cfg>
"""
from __future__ import annotations

import argparse
import logging
import glob
import math
import time
import json
import os
import sys

import gi
gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

from Xlib import XK, X, display  # noqa: E402
from Xlib.ext import xtest  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))                                   # agent_observatory
from heads import config as _heads_config  # noqa: E402

TITLE = "HologramChat Station"


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))


def live_station_geometry(title_part: str = TITLE) -> list[dict]:
    """Find the mapped Station window and its root-relative position/size."""
    d = display.Display()
    root = d.screen().root
    found: list[dict] = []

    def rec(win, depth=0):
        try:
            kids = win.query_tree().children
        except Exception:
            return
        for k in kids:
            try:
                name = k.get_wm_name() or ""
                g = k.get_geometry()
                a = k.get_attributes()
            except Exception:
                continue
            if a.map_state == 2 and title_part.lower() in name.lower():
                # skip windows owned by THIS process (the measurement probe)
                try:
                    pid = k.get_full_property(d.intern_atom("_NET_WM_PID"),
                                              X.AnyPropertyType)
                    if pid and int(pid.value[0]) == os.getpid():
                        continue
                except Exception:
                    pass
                # python-Xlib: translate_coords(target, 0, 0) returns the
                # NEGATED origin of `win` inside `target` (skill note)
                try:
                    t = k.translate_coords(root, 0, 0)
                    x, y = -t.x, -t.y
                except Exception:
                    x, y = g.x, g.y
                try:
                    p = k.get_full_property(d.intern_atom("_NET_WM_PID"),
                                            X.AnyPropertyType)
                    pid = int(p.value[0]) if p and len(p.value) else 0
                except Exception:
                    pid = 0
                found.append({"name": name, "w": g.width, "h": g.height,
                              "x": x, "y": y, "xid": int(k.id), "pid": pid})
            else:
                rec(k, depth + 1)
    rec(root)
    return found


log = logging.getLogger("station_qa")

PRIMARY_LOG = _heads_config.log_path()
STALE_SCRATCH = ("/tmp/live*.log", "/tmp/borrow*.log", "/tmp/mapverify.log",
                 "/tmp/probe.log")
# A scratch log is a *fallback*, never an authority: those files are written by
# earlier QA runs of any era, and one of them once carried a 1385x880 map that
# beat the live 1120x760 window's own map, sending every click ~220 px off
# (AU round #7 item 3). The old code iterated sources in glob order and kept the
# LAST map it happened to read, which made the bug order-dependent.
MAP_TTL_S = float(os.environ.get("STATION_QA_MAP_TTL", 600))


def _last_map_in(path: str):
    """(map, line_index) of the newest [station-map] line in one log."""
    best, idx = None, -1
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for i, l in enumerate(fh):
                if "[station-map]" in l:
                    try:
                        best = json.loads(l.split("[station-map]", 1)[1].strip())
                        idx = i
                    except Exception:
                        pass
    except OSError:
        return None, -1
    return best, idx


def _last_map_dirty(paths, pid: int, xid: int):
    """Newest invalidation for this exact Station process/window identity."""
    newest = None
    for path in paths or ():
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "[station-map-dirty]" not in line:
                        continue
                    try:
                        item = json.loads(line.split("[station-map-dirty]", 1)[1].strip())
                        if int(item.get("pid", 0)) != int(pid) or int(
                                item.get("window_xid", 0)) != int(xid):
                            continue
                        key = (int(item.get("generation", 0)),
                               float(item.get("wall_time", 0)))
                        if newest is None or key > newest[0]:
                            newest = (key, item)
                    except (TypeError, ValueError, OverflowError):
                        continue
        except OSError:
            continue
    return newest[1] if newest else None


def validate_control_map(m: dict, now: float = None, ttl_s: float = MAP_TTL_S,
                         expect_window_size: tuple = None,
                         expect_window: dict = None,
                         dirty_meta: dict = None) -> tuple[str, float | None]:
    """Validate embedded freshness and live window identity/position.

    Log-file mtimes are not evidence that a coordinate map is current: normal
    logging can append unrelated lines after the Station moved. The app embeds
    the exact publish time, process/window identity, and map generation instead.
    """
    now = time.time() if now is None else float(now)
    meta = (m or {}).get("__map")
    if not isinstance(meta, dict):
        return "identity-missing", None
    try:
        published = float(meta["wall_time"])
        mono = float(meta["monotonic_time"])
        pid = int(meta["pid"])
        xid = int(meta["window_xid"])
        generation = int(meta["generation"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return "identity-invalid", None
    if (not math.isfinite(published) or not math.isfinite(mono)
            or pid <= 0 or xid <= 0 or generation <= 0):
        return "identity-invalid", None
    age = now - published
    if age < -5:
        return "clock-skew", age
    if ttl_s and age > float(ttl_s):
        return "stale", age
    if isinstance(dirty_meta, dict):
        try:
            dirty_generation = int(dirty_meta.get("generation", 0))
            dirty_wall = float(dirty_meta.get("wall_time", 0))
        except (TypeError, ValueError, OverflowError):
            dirty_generation, dirty_wall = 0, 0.0
        if dirty_generation > generation and dirty_wall >= published:
            return "map-dirty", age

    win = (m or {}).get("_window") or []
    if len(win) != 4:
        return "window-geometry-missing", age
    try:
        x, y, w, h = (int(v) for v in win)
    except (TypeError, ValueError, OverflowError):
        return "window-geometry-invalid", age
    if expect_window_size:
        ew, eh = (int(expect_window_size[0]), int(expect_window_size[1]))
        if abs(w - ew) > 8 or abs(h - eh) > 8:
            return "size-mismatch", age
    if expect_window:
        for key, actual in (("pid", pid), ("xid", xid)):
            raw_expected = expect_window.get(key)
            expected = int(raw_expected or 0)
            if expected > 0 and actual != expected:
                return "identity-mismatch", age
        for key, actual in (("x", x), ("y", y), ("w", w), ("h", h)):
            raw_expected = expect_window.get(key)
            if raw_expected is None:
                continue
            expected = int(raw_expected)
            if abs(actual - expected) > 8:
                return "position-mismatch" if key in ("x", "y") else "size-mismatch", age
    return "", age


def app_control_map_with_source(log_path: str = "", ttl_s: float = None,
                                expect_window_size: tuple = None,
                                expect_window: dict = None) -> tuple:
    """The RUNNING app's own published control map, plus where it came from.

    Selection rule, in order: an explicit ``log_path``, then the app's primary
    log (and its rotations), then — only if none of those has a map — scratch
    logs. Inside a source the LAST map line wins. A map older than ``ttl_s`` is
    refused rather than clicked. When live geometry is supplied, embedded
    process/window identity, position, and dimensions must also match."""
    ttl_s = MAP_TTL_S if ttl_s is None else float(ttl_s)
    primary = []
    if log_path:
        primary.append(log_path)
    else:
        primary = sorted(glob.glob(PRIMARY_LOG + "*"))
    # each entry is a glob (absolute by default, e.g. "/tmp/live*.log"); tests
    # and other hosts may point them anywhere, so glob them directly instead of
    # hard-coding /tmp and re-matching basenames
    fallback = sorted({f for pat in STALE_SCRATCH for f in glob.glob(pat)
                       if os.path.isfile(f)})

    def scan(paths, tier):
        cands = []
        for path in paths:
            m, idx = _last_map_in(path)
            if not m:
                continue
            meta = m.get("__map") or {}
            try:
                age = time.time() - float(meta["wall_time"])
            except (KeyError, TypeError, ValueError, OverflowError):
                age = None
            cands.append((age, idx, path, m, tier))
        return cands

    ranked = scan(primary, 0) or scan(fallback, 1)
    if not ranked:
        return {}, "none", None
    # Newest embedded publish time wins; log-file mtime is deliberately ignored.
    ranked.sort(key=lambda c: (c[4], c[0] if c[0] is not None else 1e99, -c[1]))
    age, _idx, path, m, tier = ranked[0]
    # CONTRACT: a source beginning with "app:" means AN ACCEPTED APP MAP was
    # returned (non-empty). Refusals are prefixed "app-refused:" so callers can
    # distinguish them by prefix alone. station_qa's CLI compared the literal
    # "app:control_map" (which layout() stopped returning in rework #7) and fell
    # back to probe_layout on a perfectly good map - AU round #9 defect.
    src = ("app:" + os.path.basename(path) + ("(scratch-fallback)" if tier else ""))

    meta = m.get("__map") or {}
    dirty = _last_map_dirty(primary + fallback, int(meta.get("pid", 0)),
                            int(meta.get("window_xid", 0)))
    reason, age = validate_control_map(
        m, ttl_s=ttl_s, expect_window_size=expect_window_size,
        expect_window=expect_window, dirty_meta=dirty)
    if reason:
        detail = "stale:%.0fs" % (age or 0) if reason == "stale" else reason
        log.warning("[station-qa] refusing map from %s: %s", src, detail)
        return {}, "app-refused:" + os.path.basename(path) + ":" + detail, age
    return m, src, age


def app_control_map(log_path: str = "", ttl_s: float = None,
                    expect_window_size: tuple = None,
                    expect_window: dict = None) -> dict:
    """Back-compatible wrapper: the map dict only (see the _with_source form)."""
    m, _src, _age = app_control_map_with_source(
        log_path, ttl_s=ttl_s, expect_window_size=expect_window_size,
        expect_window=expect_window)
    return m


def layout(cfg_path: str, width: int, height: int,
           log_path: str = "", live_window: dict = None) -> tuple[dict, str]:
    """(control map, source) preferring the live app's own numbers, and telling
    the caller WHICH log they came from so a stale source can never pass
    unnoticed."""
    m, src, _age = app_control_map_with_source(
        log_path, expect_window_size=(width, height) if width and height else None,
        expect_window=live_window)
    if m:
        return (m, src)
    lay = probe_layout(cfg_path, width, height)
    ctl = lay.get("controls") or {}
    if lay.get("size_mismatch"):
        return (ctl, "probe:size_mismatch:" + str(lay["size_mismatch"]))
    return (ctl, "probe_layout(measured)")


def probe_layout(cfg_path: str, width: int, height: int,
                 settle_s: float = 2.5) -> dict:
    """Measure REAL widget allocations at the LIVE window's size.

    A previous version measured whatever size the WM felt like giving the probe
    window, so the coordinates were off (an AU click intended for the Station's
    Voice channel toggle landed on the 'earlier sessions' checkbox). Now: resize
    to the live size, wait until the window is ALLOCATED that size, and if that
    never happens report `size_mismatch` and refuse to hand out coordinates.
    """
    sys.path.insert(0, _repo_root())
    from heads.config import Config
    from heads.controller import StationController
    from heads.station import StationWindow

    cfg = Config(cfg_path)
    ctrl = StationController(cfg)
    win = StationWindow(ctrl, cfg)
    out: dict = {"measured_at": None, "size_mismatch": f"{width}x{height}"}
    deadline = time.time() + settle_s
    done = {"quit": False}

    def centre(w, ox=0, oy=0):
        a = w.get_allocation()
        return [int(ox + a.x + a.width / 2), int(oy + a.y + a.height / 2)]

    def collect():
        try:
            o = win.get_window().get_origin()
            ox, oy = int(o.x), int(o.y)
        except Exception:
            ox, oy = 0, 0
        got = win.get_allocated_width(), win.get_allocated_height()
        out["measured_at"] = list(got)
        if got != (width, height):
            out["size_mismatch"] = f"asked {width}x{height}, allocated {got[0]}x{got[1]}"
            return None
        out["size_mismatch"] = ""
        c = {}
        for lid, panel in win.panels.items():
            c[f"{lid}.entry"] = centre(panel.entry, ox, oy)
            c[f"{lid}.transcript"] = centre(panel.transcript, ox, oy)
            c[f"{lid}.chan_btn"] = centre(panel.chan_btn, ox, oy)
            c[f"{lid}.status"] = centre(panel.status_lbl, ox, oy)
            c[f"{lid}.pane_combo"] = centre(panel.pane_combo, ox, oy)
            for box in panel.widget.get_children():
                for child in getattr(box, "get_children", lambda: [])():
                    if isinstance(child, Gtk.Button) and child.get_label() == "Send":
                        c[f"{lid}.send"] = centre(child, ox, oy)
            c[f"{lid}.all_sessions_chk"] = centre(panel.all_sessions_chk, ox, oy)
        c["mic_bar"] = centre(win.mic_bar, ox, oy)
        c["local_status"] = centre(win.local_status, ox, oy)
        c["backend_combo"] = centre(win.backend_combo, ox, oy)
        c["model_combo"] = centre(win.model_combo, ox, oy)
        c["in_combo"] = centre(win.in_combo, ox, oy)
        c["out_combo"] = centre(win.out_combo, ox, oy)
        c["level"] = centre(win.level, ox, oy)
        c["mute_chk"] = centre(win.mute_chk, ox, oy)
        c["second_chk"] = centre(win.second_chk, ox, oy)
        c["heads_top_chk"] = centre(win.heads_top_chk, ox, oy)
        c["speak_test_btn"] = centre(win.svc_lbl, ox, oy)
        c["hk_ptt_accel"] = centre(win.hk_rows["ptt"]["accel"], ox, oy)
        c["hk_ptt_status"] = centre(win.hk_rows["ptt"]["status"], ox, oy)
        c["_window"] = [ox, oy, got[0], got[1]]
        return c

    def tick():
        if win.get_allocated_width() == width and win.get_allocated_height() == height:
            c = collect()
            if c is not None:
                out["controls"] = c
                if not done["quit"]:
                    done["quit"] = True
                    Gtk.main_quit()
                return False
        if time.time() > deadline:
            c = collect()
            out["controls"] = c or {}
            if not done["quit"]:
                done["quit"] = True
                Gtk.main_quit()
            return False
        return True

    win.set_default_size(width, height)
    win.show_all()
    win.resize(width, height)
    GLib.timeout_add(60, tick)
    Gtk.main()
    win.destroy()
    while Gtk.events_pending():
        Gtk.main_iteration()
    return out


def click(x: int, y: int, hold: float = 0.06):
    d = display.Display()
    xtest.fake_input(d, X.MotionNotify, x=x, y=y)
    d.flush()
    xtest.fake_input(d, X.ButtonPress, 1)
    d.flush()
    time.sleep(hold)
    xtest.fake_input(d, X.ButtonRelease, 1)
    d.flush()


def keysym_to_keycode(d, ch: str) -> int:
    ks = {",": "comma", ".": "period", "?": "question", "!": "exclam",
          "'": "apostrophe", '"': "quotedbl", "(": "parenleft",
          ")": "parenright", ":": "colon", ";": "semicolon",
          "-": "minus", "/": "slash", "%": "percent", "#": "numbersign",
          "*": "asterisk", "+": "plus", "=": "equal", "&": "ampersand",
          "@": "at", "_": "underscore"}.get(ch)
    name = "space" if ch == " " else (ks or ch)
    sym = XK.string_to_keysym(name)
    code = d.keysym_to_keycode(sym) if sym else 0
    if not code and sym:
        # try every modifier that maps to the same keysym group
        for i in range(8, 256):
            if d.keycode_to_keysym(i, 0) == sym or d.keycode_to_keysym(i, 1) == sym:
                return i
    return code


def type_text(text: str, enter: bool = False, shift_map=None):
    d = display.Display()
    for ch in text:
        want_upper = ch.isupper()
        base = ch.lower()
        code = keysym_to_keycode(d, base)
        if not code:
            continue
        shift = d.keysym_to_keycode(XK.XK_Shift_L)
        special = base in ",.?!'\"():;-/%#*+=@&_ "
        if want_upper and not special:
            xtest.fake_input(d, X.KeyPress, shift)
        xtest.fake_input(d, X.KeyPress, code)
        xtest.fake_input(d, X.KeyRelease, code)
        if want_upper and not special:
            xtest.fake_input(d, X.KeyRelease, shift)
        d.flush()
        time.sleep(0.012)
    if enter:
        code = d.keysym_to_keycode(XK.XK_Return)
        xtest.fake_input(d, X.KeyPress, code)
        xtest.fake_input(d, X.KeyRelease, code)
        d.flush()


def preview(cfg_path: str, seconds: float = 20.0) -> int:
    """Open THIS revision's real Station window on the live desktop and hold it
    on screen for `seconds`, so the layout (clipping, wrapping, reachability,
    device/banner text) can be screenshotted and inspected. It builds the real
    StationWindow against the real controller + audio engine (device reads only
    — nothing is captured, sent or spoken), so what is on screen is the shipped
    widget code, not a mockup."""
    sys.path.insert(0, _repo_root())
    from heads.config import Config
    from heads.controller import StationController
    from heads.audio import AudioEngine
    from heads.station import StationWindow

    cfg = Config(cfg_path)
    ctrl = StationController(cfg)
    ctrl.audio = AudioEngine(ctrl, cfg)
    win = StationWindow(ctrl, cfg)
    win.set_default_size(1120, 880)
    win.show_all()
    ctrl.station = win
    win._visible = True
    win._fill_devices(force=True)
    win._fill_local_models()
    for p in win.panels.values():
        p.apply_settings()
        p.render(force=True)
    win._update_mic_bar()
    win._update_local_label()
    # seed representative LONG content through the real model+view path so the
    # screenshot proves wrapping/clipping, not just an empty layout
    long_q = ("Reply with exactly one short spoken sentence: what is twelve plus "
              "thirty? And please also confirm you understood the question correctly.")
    long_a = ("Twelve plus thirty is forty-two, and yes I understood your question "
              "correctly - this line exists to prove that a long reply wraps inside "
              "the transcript instead of running past the window edge.")
    ctrl.note_you_said("cli", long_q)
    ctrl.note_reply_from("cli", {"text": long_a, "hash": "seed1", "turn": 1,
                                 "source": "codex", "complete": True})
    ctrl.note_you_said("local_llm", "Name the planet fourth from the sun in one short "
                                    "sentence, and say whether you answered from the "
                                    "local router.")
    ctrl.note_reply_from("local_llm", {"text": "Mars - answered from the installed local "
                                               "model through the router, and this long "
                                               "line must wrap nicely inside the panel.",
                                       "hash": "seed2", "turn": 1, "source": "router",
                                       "complete": True, "final": True})
    for panel in win.panels.values():
        panel.render(force=True)
    win.move(300, 90)
    win.present()
    GLib.timeout_add(int(seconds * 1000), lambda: (Gtk.main_quit(), False)[1])
    Gtk.main()
    win.destroy()
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="station_qa.py")
    ap.add_argument("action", choices=["geometry", "click", "type", "preview"])
    ap.add_argument("--seconds", type=float, default=20.0)
    ap.add_argument("name", nargs="?", default="")
    ap.add_argument("text", nargs="?", default="")
    ap.add_argument("--config",
                    default=_heads_config.config_path())
    ap.add_argument("--enter", action="store_true")
    ap.add_argument("--title", default=TITLE)
    ap.add_argument("--log", default="", help="app log to read [station-map] from")
    a = ap.parse_args(argv)

    if a.action == "preview":
        return preview(a.config, a.seconds)

    g = live_station_geometry(a.title)
    if not g:
        print(json.dumps({"error": "no live Station window is open"}))
        return 2
    w = g[0]
    lay, src = layout(a.config, w["w"], w["h"], a.log or "", live_window=w)
    if src.startswith("app:"):
        # The app published ROOT coordinates for THIS window: use them as-is,
        # no delta maths (the delta exists only for the second-process probe).
        ctl = dict(lay)
        ctl["__source"] = src
        ctl["_live_window"] = [w["x"], w["y"], w["w"], w["h"]]
        ctl["size_mismatch"] = ""
        lay = {"controls": ctl, "size_mismatch": "", "measured_at": None}
    else:
        reason = ("app map REFUSED, reason: " + src.split("app-refused:", 1)[-1]
                  if src.startswith("app-refused:") else
                  "no [station-map] published yet (open the Station window)")
        strict = not os.environ.get("STATION_QA_ALLOW_PROBE")
        print(json.dumps({
            "warning": reason + (" - REFUSING to click stale probe coordinates"
                                 if strict else " - falling back to layout probe"),
            "source": src,
            "reason": reason,
            "fell_back_to_probe_layout": not strict,
            "hint": "the live app map is the only authority for clicks "
                    "(AU round #9); start the app and open the Station, or set "
                    "STATION_QA_ALLOW_PROBE=1 to opt into the second-process "
                    "probe deliberately"}), flush=True)
        if strict:
            # Fail loudly. The round-#9 defect was a SILENT fallback: the CLI
            # could not match the map source, used probe coordinates, and every
            # click landed on the wrong widget while still reporting success.
            return 4
        px, py = (lay.get("_window") or [0, 0])[:2] if isinstance(lay.get("_window"), list) \
            else (lay.get("controls") or {}).get("_window", [0, 0])[:2]
        ctl = lay.get("controls") or {}
        px, py = (ctl.get("_window") or [0, 0])[:2]
        dx, dy = w["x"] - px, w["y"] - py
        for k, v in list(ctl.items()):
            if k.startswith("_") or not (isinstance(v, list) and len(v) == 2):
                continue
            ctl[k] = [v[0] + dx, v[1] + dy]
        ctl["_live_window"] = [w["x"], w["y"], w["w"], w["h"]]
        ctl["_probe_window"] = [px, py]
        ctl["_delta"] = [dx, dy]
        ctl["_measured_at"] = lay.get("measured_at")
        ctl["__source"] = src
        lay = {"controls": ctl,
               "size_mismatch": lay.get("size_mismatch", ""),
               "measured_at": lay.get("measured_at")}
    ctl = lay["controls"]
    if a.action == "geometry":
        print(json.dumps({"live_window": w, "source": src,
                          "size_mismatch": lay.get("size_mismatch", ""),
                          "controls": ctl}, indent=1))
        return 0
    if lay.get("size_mismatch"):
        print(json.dumps({"error": "measurement refused: " + str(lay["size_mismatch"]),
                          "hint": "the Station must be at this size; or pass the "
                                  "live window's own geometry"}))
        return 3
    pt = ctl.get(a.name)
    if not pt:
        print(json.dumps({"error": f"unknown control {a.name!r}", "source": src,
                          "known": sorted(k for k in ctl
                                          if not k.startswith("_"))}))
        return 2
    click(pt[0], pt[1])
    print(json.dumps({"clicked": a.name, "at": pt, "live_window": w}))
    if a.action == "type":
        time.sleep(0.3)
        type_text(a.text or "", enter=a.enter)
        print(json.dumps({"typed": a.text, "enter": a.enter}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
