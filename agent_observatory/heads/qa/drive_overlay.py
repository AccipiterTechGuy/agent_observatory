#!/usr/bin/env python3
"""QA driver for the floating head on the real desktop (X11).

Usage: /usr/bin/python3 heads/qa/drive_overlay.py <action> [args]
Actions:
  find                      print head window geometry (json)
  poke [dx dy]              swing the cursor at the head quickly, report move
  drag dx dy                deliberate drag of the grab handle, report geometry
  click what                click 'channel' | 'ptt-down' | 'ptt-up' | 'gear' |
                            'handle-menu-second'
  rest                      park the cursor far from the head
Prints JSON results for the harness. Requires $DISPLAY of the live desktop.
"""
import json
import sys
import time

from Xlib import X, display
from Xlib.ext import xtest
from Xlib.xobject import drawable  # noqa

HEAD_CLASS = "desktop-head"


def find_heads(d):
    out = []

    def walk(w):
        try:
            kids = w.query_tree().children
        except Exception:
            return
        for c in kids:
            try:
                cls = c.get_wm_class()
            except Exception:
                cls = None
            if cls and HEAD_CLASS in (cls[0].lower(), cls[1].lower()):
                try:
                    g = c.get_geometry()
                    # translate_coords((0,0) self->root) returns NEGATED origin
                    t = c.translate_coords(d.screen().root, 0, 0)
                    role = ""
                    try:
                        prop = c.get_property(d.intern_atom("WM_WINDOW_ROLE"),
                                              d.intern_atom("STRING"), False, 64)
                        if prop and prop.value:
                            role = bytes(prop.value).decode("utf-8", "replace")
                    except Exception:
                        role = ""
                    out.append({"x": -t.x, "y": -t.y, "w": g.width, "h": g.height,
                                "role": role,
                                "lane": role.split(":")[-1] if ":" in role else ""})
                except Exception:
                    pass
            else:
                walk(c)
    walk(d.screen().root)
    return out


def warp(d, x, y):
    xtest.fake_input(d, X.MotionNotify, x=int(x), y=int(y))
    d.flush()


def click(d, x, y, button=1, press=True, release=True):
    if press:
        xtest.fake_input(d, X.ButtonPress, detail=button, x=int(x), y=int(y))
    if release:
        xtest.fake_input(d, X.ButtonRelease, detail=button, x=int(x), y=int(y))
    d.flush()


def move_rel(d, dx, dy, button1_down=False):
    # XMotionNotify: detail=1 means button1 held in fake_input? use xtest Motion with coordinate
    xtest.fake_input(d, X.MotionNotify, x=int(dx), y=int(dy))
    d.flush()


def head_center(h):
    return h["x"] + h["w"] // 2, h["y"] + int(h["h"] * 0.35)


def main():
    argv = [a for a in sys.argv[1:] if not a.startswith("--lane=")]
    action = argv[1 - 1] if len(argv) > 0 else "find"
    d = display.Display()
    heads = find_heads(d)
    if not heads:
        print(json.dumps({"err": "no head window found"}))
        return 1
    # optional lane selector: `--lane=cli` works with every action
    want_lane = ""
    for arg in sys.argv[1:]:
        if arg.startswith("--lane="):
            want_lane = arg.split("=", 1)[1]
    if want_lane:
        picked = [x for x in heads if x.get("lane") == want_lane]
        if not picked:
            print(json.dumps({"err": f"no head with lane {want_lane!r}",
                              "lanes": [x.get("lane") for x in heads]}))
            return 1
        heads = picked
    h = heads[0]
    cx, cy = head_center(h)

    if action == "find":
        print(json.dumps({"heads": heads}))
        return 0

    if action == "rest":
        warp(d, 100, 100)
        print(json.dumps({"ok": True}))
        return 0

    if action == "poke":
        warp(d, cx + 400, cy)
        time.sleep(0.3)
        before = dict(h)
        # approach in 3 fast hops inside the dodge radius
        for off in (240, 170, 120):
            warp(d, cx + off, cy)
            d.flush()
            time.sleep(0.05)
        time.sleep(0.45)
        heads2 = find_heads(d)
        h2 = heads2[0] if heads2 else None
        moved = h2 and (abs(h2["x"] - before["x"]) + abs(h2["y"] - before["y"])) > 8
        warp(d, 100, 100)  # retreat so it doesn't keep fleeing
        print(json.dumps({"moved": bool(moved), "before": before, "after": h2}))
        return 0

    if action == "drag":
        dx, dy = int(argv[2 - 1]), int(argv[3 - 1])
        hx, hy = h["x"] + h["w"] - 40 + 13, h["y"] + 6 + 13   # handle center
        warp(d, hx, hy)
        time.sleep(0.25)
        click(d, hx, hy, press=True, release=False)
        time.sleep(0.1)
        steps = 12
        for i in range(1, steps + 1):
            warp(d, hx + dx * i / steps, hy + dy * i / steps)
            time.sleep(0.03)
        warp(d, hx + dx, hy + dy)
        time.sleep(0.15)
        xtest.fake_input(d, X.ButtonRelease, detail=1, x=hx + dx, y=hy + dy)
        d.flush()
        time.sleep(0.5)
        h2 = find_heads(d)[0]
        print(json.dumps({"from": h, "to": h2,
                          "delta": [h2["x"] - h["x"], h2["y"] - h["y"]],
                          "want": [dx, dy]}))
        return 0

    if action == "hold-ptt":
        # ONE process for press AND release, re-resolving the head's position
        # before each: the head DODGES the cursor, so a press in one process and
        # a release in another (the old live_battery pattern) could release on
        # empty desktop after the head moved, leaving the button grabbed and the
        # utterance stranded (AU round #7: ptt_down with no ptt_release).
        hold = float(argv[2 - 1]) if len(argv) > 1 else 1.5
        x0 = h["x"] + 2 * (h["w"] // 4) - 20 + 19
        y0 = h["y"] + h["h"] - 54 + 19
        warp(d, x0, y0)
        time.sleep(0.15)
        click(d, x0, y0, press=True, release=False)
        d.sync()
        time.sleep(hold)
        h2 = find_heads(d)[0]              # where is the head NOW
        x1 = h2["x"] + 2 * (h2["w"] // 4) - 20 + 19
        y1 = h2["y"] + h2["h"] - 54 + 19
        warp(d, x1, y1)
        time.sleep(0.1)
        xtest.fake_input(d, X.ButtonRelease, detail=1, x=x1, y=y1)
        d.flush()
        d.sync()
        print(json.dumps({"pressed": [x0, y0], "released": [x1, y1],
                          "head_moved": [x0 != x1, y0 != y1], "hold_s": hold}))
        return 0

    if action.startswith("click"):
        what = argv[2 - 1]
        by = h["y"] + h["h"] - 54 + 19
        if what == "channel":
            x = h["x"] + h["w"] // 4 - 20 + 19
        elif what in ("ptt-down", "ptt-up", "ptt"):
            x = h["x"] + 2 * (h["w"] // 4) - 20 + 19
        elif what == "gear":
            x = h["x"] + 3 * (h["w"] // 4) - 20 + 19
        else:
            print(json.dumps({"err": "unknown click target"}))
            return 1
        y = by
        warp(d, x, y)
        time.sleep(0.2)
        if what == "ptt-down":
            click(d, x, y, press=True, release=False)
        elif what == "ptt-up":
            xtest.fake_input(d, X.ButtonRelease, detail=1, x=x, y=y)
            d.flush()
        else:
            click(d, x, y)
        print(json.dumps({"clicked": what, "at": [x, y]}))
        return 0

    print(json.dumps({"err": f"unknown action {action}"}))
    return 1


if __name__ == "__main__":
    sys.exit(main())
