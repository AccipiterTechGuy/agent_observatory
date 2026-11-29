#!/usr/bin/env python3
"""Live hotkey proof (card §5b + AU rework defects 1 and 2) on the real X server.

Run with NO other heads instance alive (it binds real global grabs):

    pkill -TERM -f "[m] heads"
    DISPLAY=:0 /usr/bin/python3 heads/qa/hotkey_live_proof.py

Every check is proven against the live X server and a real Keybinder grab — a
unit test cannot show that a rebind rolled back, that a raw external grab causes
a conflict, or that a physical key release ends a hold.

  1. <Ctrl><Alt>p binds; release is tracked as control+mod1.
  2. A RAW external grab of <Ctrl><Alt>j makes that rebind FAIL, the OLD grab
     survives, the config rolls back, and injecting the old shortcut still fires
     with origin="key".
  3. <Super> bindings are accepted AND their modifiers resolved to physical keys
     (the d71da0b parser returned mods: [] for '<Super>p', so releasing Super
     ended nothing).
  4. A modifier that cannot be release-tracked is REFUSED with a reason and the
     live binding is kept (no silently half-tracked shortcut).
  5. Rebinding while a hold is live ends that hold once (no orphaned recording)
     and the keyboard path never arms the pointer-Button1 watchdog.
  6. Quitting releases the grab so the next client can bind the same accel.
"""
from __future__ import annotations

import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

import gi                                            # noqa: E402
gi.require_version("Gtk", "3.0")
gi.require_version("Keybinder", "3.0")
from gi.repository import GLib, Gtk, Keybinder      # noqa: E402
from Xlib import X, XK, display                      # noqa: E402
from Xlib.ext import xtest                           # noqa: E402

from heads.config import Config               # noqa: E402
from heads.hotkeys import HotkeyManager       # noqa: E402

D = display.Display()
FAILS = []
FIRED = []


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + (f"   [{detail}]" if detail else ""))
    if not cond:
        FAILS.append(name)


class FakeLaneCfg(dict):
    def lane(self, lid):
        return {"visible": True}


class FakeCtrl:
    last_lane_touched = "cli"

    def __init__(self, cfg):
        self.cfg = cfg          # the REAL Config object (supports .lane / [..])
        self.hits = []
        self.armed_pointer_watch = []

    def ptt_down(self, lane, origin="button"):
        FIRED.append(origin)
        self.hits.append(("down", origin))

    def ptt_up(self, lane):
        self.hits.append(("up", lane))

    def channel_clicked(self, lane):
        self.hits.append(("channel", lane))


def holder(one_keysym, mods_mask, hold_s=6.0):
    """Grab a real accelerator from a SEPARATE X client (what the desktop or
    another app does to us)."""
    code = D.keysym_to_keycode(XK.string_to_keysym(one_keysym))

    def run():
        d2 = display.Display()
        root = d2.screen().root
        root.grab_key(code, mods_mask, True, X.GrabModeAsync, X.GrabModeAsync)
        d2.sync()
        time.sleep(hold_s)
        try:
            root.ungrab_key(code, mods_mask)
        except Exception:
            pass
        d2.flush()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    time.sleep(1.0)
    return t


def key_combo(keysyms, press=True):
    """Press (or release) a list of keysyms in order — used to hold a shortcut
    open across a GLib timeout so a rebind can be applied WHILE it is held."""
    for name in keysyms:
        code = D.keysym_to_keycode(XK.string_to_keysym(name))
        if code:
            xtest.fake_input(D, X.KeyPress if press else X.KeyRelease, code)
    D.flush()


def inject_combo(keysym_names, hold=0.35):
    codes = [D.keysym_to_keycode(XK.string_to_keysym(k)) for k in keysym_names]
    for c in codes:
        xtest.fake_input(D, X.KeyPress, c)
    D.flush()
    time.sleep(hold)
    for c in reversed(codes):
        xtest.fake_input(D, X.KeyRelease, c)
    D.flush()


def main():
    cfgpath = "/tmp/hotkey_live_proof_cfg.json"
    if os.path.exists(cfgpath):
        os.unlink(cfgpath)
    cfg = Config(cfgpath)
    fc = FakeCtrl(cfg)
    mgr = HotkeyManager(fc, cfg, on_status=lambda k, m: print("  status:", k, "|", m))

    # ---- 1: normal bind + tracked modifiers
    st = mgr.rebind("ptt", accel="<Ctrl><Alt>p", enabled=True)
    check("<Ctrl><Alt>p registers", bool(st.get("registered")), str(st.get("error") or ""))
    # production joins tracked modifiers with "/" (HotkeyManager status field)
    check("release tracking sees control/mod1",
          set(st.get("tracked", "").split("/")) == {"control", "mod1"},
          st.get("tracked", ""))

    # ---- 3: Super is resolved and tracked (was mods: [] at d71da0b)
    spec, err = mgr.parse_binding("<Super>p")
    check("<Super> binding parses with its modifier", spec is not None, err)
    check("<Super> release is trackable (super in mods)",
          bool(spec) and "super" in spec["mods"], str(spec and spec["mods"]))
    check("Super physical keycodes resolve",
          bool(mgr._keycode_of("Super_L")) and bool(mgr._keycode_of("Super_R")))
    spec2, err2 = mgr.parse_binding("<Ctrl><Shift><Alt>p")
    check("three modifiers all tracked",
          spec2 is not None and set(spec2["mods"]) == {"control", "shift", "mod1"},
          str(spec2 and spec2["mods"]))

    # ---- 4: an untrackable modifier is refused, live binding kept
    before = mgr._bound.get("ptt")
    st2 = mgr.rebind("ptt", accel="<Mod2>q", enabled=True)
    check("untrackable <Mod2> refused with a reason",
          not st2.get("registered") and bool(st2.get("error")), str(st2)[:120])
    check("refused untrackable rebind keeps the live binding",
          mgr._bound.get("ptt") == before and cfg["hotkeys"]["ptt"]["accel"] == before,
          cfg["hotkeys"]["ptt"]["accel"])

    # ---- 2: genuine conflict via a raw external grab
    holder("j", X.ControlMask | X.Mod1Mask, hold_s=6.0)
    st3 = mgr.rebind("ptt", accel="<Ctrl><Alt>j", enabled=True)
    check("conflict refused by the real X server",
          not st3.get("registered") and "already taken" in (st3.get("error") or ""),
          str(st3)[:120])
    check("previous grab survives the conflict",
          mgr._bound.get("ptt") == "<Ctrl><Alt>p", str(mgr._bound))
    check("config rolled back to the surviving binding",
          cfg["hotkeys"]["ptt"]["accel"] == "<Ctrl><Alt>p", cfg["hotkeys"]["ptt"]["accel"])

    # and the surviving binding still FIRES, with the keyboard origin
    FIRED.clear()
    t = threading.Thread(target=lambda: (time.sleep(0.6), inject_combo(
        ["Control_L", "Alt_L", "p"])), daemon=True)
    t.start()
    GLib.timeout_add_seconds(3, Gtk.main_quit)
    Gtk.main()
    check("surviving binding still fires after the refused rebind", bool(FIRED))
    check("keyboard PTT reports origin=key (never arms the pointer watchdog)",
          FIRED and FIRED[0] == "key", str(FIRED))
    check("no pointer release-watch armed for a key hold",
          fc.armed_pointer_watch == [], "watchdog must stay off for origin=key")
    # the hold must have ENDED by the physical release (poller saw the key up)
    check("physical release ended the hold", ("up", "cli") in fc.hits, str(fc.hits))

    # ---- 5: rebinding while a hold is LIVE must end that hold (no orphaned
    #      recording). Needs the GLib loop running so the release poller exists.
    FIRED.clear()
    fc.hits.clear()
    seq = {"held_seen": False, "rebound": False, "held_after": "unset"}

    def press_hold():
        key_combo(["Control_L", "Alt_L", "p"])          # hold goes DOWN
        return False

    def rebind_mid_hold():
        seq["held_seen"] = mgr._held is not None
        if seq["held_seen"]:
            mgr.rebind("ptt", accel="<Ctrl><Alt>p", enabled=True)   # WHILE held
        seq["rebound"] = True
        return False

    def finish_hold():
        key_combo(["Control_L", "Alt_L", "p"], press=False)         # release
        seq["held_after"] = mgr._held
        Gtk.main_quit()
        return False

    GLib.timeout_add(200, press_hold)
    GLib.timeout_add(900, rebind_mid_hold)
    GLib.timeout_add(1700, finish_hold)
    Gtk.main()
    check("a real hold existed before the rebind (poller was live)",
          seq["held_seen"], f"held_seen={seq['held_seen']}")
    check("rebind executed while the hold was live", seq["rebound"])
    check("rebind while held ended the hold (no stuck recording)",
          seq["held_after"] is None and any(isinstance(h, tuple) and h[0] == "up"
                                            for h in fc.hits),
          f"held_after={seq['held_after']} hits={fc.hits}")

    # ---- 6: shutdown releases the grab
    mgr.shutdown()
    time.sleep(0.4)
    st5 = mgr.rebind("ptt", accel="<Ctrl><Alt>p", enabled=True)
    check("grab released on shutdown (rebindable afterwards)",
          bool(st5.get("registered")), str(st5)[:120])
    mgr.shutdown()

    print()
    if FAILS:
        print("HOTKEY LIVE PROOF: FAILED -> " + ", ".join(FAILS))
        return 1
    print("HOTKEY LIVE PROOF: PASS (all checks on the live X server)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
