"""HeadOverlay — one transparent floating 3D head window (GTK3 + WebKitGTK).

Per lane (cli / local_llm) the window shows exactly the shell_lab v2 avatar
(three.js WebGL, served by Observatory so the real HGC-gallery head assets +
assignments are reused), driven over the documented avatar bridge:

    window.postMessage({type:'holo-phase', phase})   # idle|thinking|working|talking|sleeping
    window.postMessage({type:'holo-mouth',  rms})    # live TTS envelope (ENV_GAIN 4.0 inside)

Window behavior (card Deliverable A): always-on-top, not in taskbar, never
accepts keyboard focus, click-through except the control cluster (grab handle,
voice buttons, gear), dodge/shoo from a fast cursor that suppresses while the
pointer is on the controls or dragging, gentle wander, and the position
persisted to Config on every deliberate release.

Adapted-with: the click-through / no-focus / work-area approach mirrors the
proven native pet at /home/user/prototype_a (window.py).
"""
from __future__ import annotations

import logging
import math
import time

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from .motion import (Rect, clamp_into, dodge_step, union_contains,
                     wander_allowed)  # noqa: E402
from . import screens  # noqa: E402

log = logging.getLogger("heads.overlay")

from .head_controls import (HEAD_HTML, HeadControls, _icon_button,  # noqa: E402,F401
                            _install_css, channel_appearance, make_avatar_view)


HEAD_SCALES = (0.5, 1.0, 1.5)       # Settings → Heads: smaller · default · larger


def head_scale(cfg) -> float:
    try:
        v = float((cfg["ui"] or {}).get("head_scale", 1.0))
    except Exception:
        v = 1.0
    return min(HEAD_SCALES, key=lambda s: abs(s - v))


def head_size(lane: dict, cfg) -> tuple[int, int]:
    """The floater's window size: the lane's base size times the head scale."""
    s = head_scale(cfg)
    return (int(round(int(lane.get("w", 460)) * s)),
            int(round(int(lane.get("h", 560)) * s)))


class HeadOverlay(HeadControls, Gtk.Window):
    """One lane's floating head + control cluster."""

    def __init__(self, lane_id: str, controller, config):
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.lane_id = lane_id
        self.ctrl = controller
        self.cfg = config
        self.lane = config.lane(lane_id)
        _install_css()

        self.set_decorated(False)
        self.set_resizable(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_keep_above(True)
        self.set_accept_focus(False)
        self.set_focus_on_map(False)
        self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        try:
            self.set_wmclass("desktop-head", "desktop-head")
            # WM_WINDOW_ROLE carries the lane: desktop-head:cli / :local_llm.
            # Invisible in the UI, and it lets the QA driver (and any window
            # tooling) address ONE head deterministically instead of "the first
            # window that happens to match the shared class".
            self.set_role(f"desktop-head:{lane_id}")
        except Exception:
            pass
        screen = self.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)
        self.set_app_paintable(True)

        w, h = head_size(self.lane, self.cfg)
        self.set_default_size(w, h)
        self.set_size_request(w, h)

        self._fixed = Gtk.Fixed()
        self.add(self._fixed)

        # ---- the 3D head (WebView) ----
        self.webview = make_avatar_view()
        self._fixed.put(self.webview, 0, 0)
        self.webview.set_size_request(w, h)

        # ---- control cluster ----
        self.btn_ptt = _icon_button("🎙", "Push to talk — hold to record, release to send")
        self.btn_channel = _icon_button("🎧", "Toggle hands-free voice channel")
        self.btn_gear = _icon_button("⚙", "Open HologramChat Station (conversation "
                                          "and settings) — the floating heads step aside")
        self.handle = _icon_button("✥", "Drag to move · right-click for menu")
        self.handle.get_style_context().remove_class("head-btn")
        self.handle.get_style_context().add_class("grab-handle")
        # Small, discreet close X beside the handle (operator reference image
        # 2026-10-22 20:20). Same subtle language as the handle; its hit region
        # is part of the control strip, so the head never dodges away from it.
        self.btn_close = _icon_button("✕", "Close this head — stops its listening "
                                           "and speech (closing the last head quits)")
        self.btn_close.get_style_context().remove_class("head-btn")
        self.btn_close.get_style_context().add_class("head-close")
        self.btn_close.set_size_request(26, 26)
        try:
            acc = self.btn_close.get_accessible()
            acc.set_name(f"Close {lane_id} head")
            acc.set_description("Closes this floating head; closing the last head "
                                "quits HologramChat")
        except Exception:
            pass
        # NOTE: no ellipsize here — inside a Gtk.Fixed the label's natural width
        # is not recomputed after set_text, and an ellipsizing label collapsed
        # to "..." (AU NEEDS_FIX defect 5). Lane names are short.
        self.pill = Gtk.Label(label=lane_id)
        self.pill.get_style_context().add_class("lane-pill")

        for wdg in (self.btn_channel, self.btn_ptt, self.btn_gear, self.handle,
                    self.btn_close, self.pill):
            self._fixed.put(wdg, 0, 0)
        self._place_controls(w, h)
        self._fixed.show_all()

        # ---- runtime state ----
        self._phase_sent = ""
        self._loaded_slug = ""
        self._want_url = None
        self._dragging = False
        self._drag_off = (0, 0)
        self._suppress_until = 0.0
        self._ptt_held = False
        self._menu_open = False
        self._last_pointer = None
        self._cursor_v = (0.0, 0.0)
        self._last_pointer_t = 0.0
        self._wander = {"target": None, "next_change_t": 0.0}
        self._wander_warp = dict(self.cfg["motion"])
        self._input_rects = None
        self._last_saved = (None, None)
        self._mouth_last = 0.0
        self._last_activity = time.monotonic()
        self._motion_state: dict = {}
        self._tick_msec = 60
        self._tick_id = None
        self._closing = False

        # signals
        self.handle.connect("button-press-event", self._on_handle_press)
        self.handle.connect("button-release-event", self._on_handle_release)
        self.handle.connect("motion-notify-event", self._on_handle_motion)
        self.handle.connect("leave-notify-event", lambda *a: self._set_cursor(None))
        self.btn_ptt.connect("button-press-event", self._on_ptt_press)
        self.btn_ptt.connect("button-release-event", self._on_ptt_release)
        self.btn_channel.connect("clicked", lambda *a: self.ctrl.channel_clicked(self.lane_id))
        self.btn_gear.connect("clicked", lambda *a: self.ctrl.open_station())
        self.btn_close.connect("clicked", lambda *a: self.ctrl.close_head(self.lane_id))
        self.webview.connect("load-changed", self._on_load_changed)
        self.connect("realize", lambda *a: self._reassert_shape())
        self.connect("map-event", lambda *a: (self._reassert_shape(), False)[1])
        # a restack/configure can silently drop the region -> re-arm the rebuild
        self.connect("configure-event", lambda *a: (self._reassert_shape(), False)[1])
        self.connect("focus-out-event", lambda *a: (self._reassert_shape(), False)[1])
        self.connect("style-updated", lambda *a: (setattr(self, "_shape_dirty", True), False)[1])
        self.btn_channel.set_can_focus(False)
        self.btn_close.set_can_focus(False)
        self.btn_ptt.set_can_focus(False)
        self.btn_gear.set_can_focus(False)
        self.handle.set_can_focus(False)
        self._set_voice_state("idle")

        pos = self._restore_position(w, h)
        self.move(*pos)
        self.show_all()
        self._load_avatar()
        self._tick_id = GLib.timeout_add(self._tick_msec, self._tick)

    # dragging -----------------------------------------------------------
    def _on_handle_press(self, widget, event):
        if event.button == 1:
            win = self.get_window()
            ox, oy = win.get_position()
            self._dragging = True
            self._drag_off = (int(event.x_root) - ox, int(event.y_root) - oy)
            widget.grab_add()
            self._set_cursor("grabbing")
            self._motion_paused(True)
            return True
        if event.button == 3:
            self._popup_menu(event)
            return True
        return False

    def _on_handle_motion(self, widget, event):
        if self._dragging:
            nx = int(event.x_root) - self._drag_off[0]
            ny = int(event.y_root) - self._drag_off[1]
            area = self._area_for(nx + self.get_allocated_width() / 2,
                                  ny + self.get_allocated_height() / 2)
            nx, ny = clamp_into(nx, ny, self.get_allocated_width(),
                                self.get_allocated_height(), area)
            self.move(nx, ny)
            return True
        self._set_cursor("grab")
        return False

    def _on_handle_release(self, widget, event):
        if event.button == 1 and self._dragging:
            self._dragging = False
            widget.grab_remove()
            self._set_cursor("grab")
            self._motion_paused(False)
            self._save_position()
            return True
        return False

    def _set_cursor(self, name):
        win = self.handle.get_window()
        if win is None:
            return
        if name is None:
            win.set_cursor(None)
            return
        try:
            cur = Gdk.Cursor.new_from_name(self.get_display(), name)
            win.set_cursor(cur)
        except Exception:
            pass

    def _popup_menu(self, event):
        menu = Gtk.Menu()
        item2 = Gtk.CheckMenuItem(label="Second head (local-LLM lane)")
        item2.set_active(bool(self.cfg.lane("local_llm").get("visible")))

        def toggle_second(m):
            self.ctrl.set_lane_visible("local_llm", m.get_active())
        item2.connect("toggled", toggle_second)
        item_stat = Gtk.MenuItem(label="Open HologramChat Station")
        item_stat.connect("activate", lambda *a: self.ctrl.open_station())
        item_mute = Gtk.CheckMenuItem(label="Mute all voice")
        item_mute.set_active(bool(self.cfg["audio"].get("mute_all")))
        item_mute.connect("toggled", lambda m: self.ctrl.set_mute_all(m.get_active()))
        item_close = Gtk.MenuItem(label="Close this head")
        item_close.connect("activate", lambda *a: self.ctrl.close_head(self.lane_id))
        item_quit = Gtk.MenuItem(label="Quit HologramChat")
        item_quit.connect("activate", lambda *a: self.ctrl.quit())
        for it in (item2, item_stat, item_mute, Gtk.SeparatorMenuItem(), item_close,
                   item_quit):
            menu.append(it)
        self._menu_open = True
        menu.connect("selection-done", lambda *a: self._menu_done())
        menu.show_all()
        menu.popup_at_pointer(event)

    def _menu_done(self):
        self._menu_open = False
        self._suppress_until = time.monotonic() + 0.4

    def _motion_paused(self, paused: bool):
        if paused:
            self._suppress_until = time.monotonic() + 3600 * 12
        else:
            self._suppress_until = time.monotonic() + 0.8

    # ----------------------------------------------------------------- motion
    def _areas(self):
        return screens.work_areas(self.get_display())

    def _area_for(self, cx, cy):
        return screens.area_at(self._areas(), cx, cy)

    def _control_rects_root(self) -> list[Rect]:
        win = self.get_window()
        if win is None:
            return []
        ox, oy = win.get_position()

        def rect_of(widget, dx=0, dy=0):
            a = widget.get_allocation()
            return Rect(ox + a.x + dx, oy + a.y + dy, a.width, a.height)
        try:
            return [rect_of(self.handle), rect_of(self.btn_ptt),
                    rect_of(self.btn_channel), rect_of(self.btn_gear),
                    rect_of(self.btn_close)]
        except Exception:
            return []

    def _control_rects_local(self) -> list[Rect]:
        """Control rects in WINDOW coordinates — what input_shape_combine_region
        expects (root coords would offset the clickable region off the window).

        The buttons live in a Gtk.Fixed and re-allocate when their style changes
        (the ON state adds a 2px ring), and an exactly-fitted region can then
        miss the widget: a live run showed the FIRST click on 🎧 landing and the
        next clicks falling through to the window underneath — the same class of
        "I clicked it again and nothing happened" the operator reported. So the
        clickable area is padded AND the whole control strip at the bottom of
        the window is kept solid: pass-through is only given up where buttons
        actually are."""
        out = []
        try:
            for wdg in (self.handle, self.btn_ptt, self.btn_channel, self.btn_gear,
                        self.btn_close):
                a = wdg.get_allocation()
                out.append(Rect(a.x - 8, a.y - 8, a.width + 16, a.height + 16))
            # the bottom strip that carries the round buttons
            w = self.get_allocated_width()
            h = self.get_allocated_height()
            out.append(Rect(0, max(0, h - 70), w, 70))
            # and the grab handle + close strip at the top-right
            out.append(Rect(max(0, w - 84), 0, 84, 46))
        except Exception:
            return []
        return out

    def _root_pos(self) -> Rect:
        win = self.get_window()
        ox, oy = win.get_position() if win else (0, 0)
        w = self.get_allocated_width()
        h = self.get_allocated_height()
        return Rect(ox, oy, w, h)

    def _tick(self):
        if self._closing:
            return False
        now = time.monotonic()
        root = self.get_display().get_default_screen().get_root_window()
        dev = self.get_display().get_default_seat().get_pointer()
        ok = root.get_device_position(dev)
        cursor = None
        if ok is not None:
            _w, px, py, _mods = ok
            px, py = float(px), float(py)
            dt = max(now - self._last_pointer_t, 1e-3)
            if self._last_pointer is not None:
                vx = (px - self._last_pointer[0]) / dt * 0.06  # px per 60ms tick
                vy = (py - self._last_pointer[1]) / dt * 0.06
                self._cursor_v = (vx, vy)
            self._last_pointer = (px, py)
            self._last_pointer_t = now
            cursor = (px, py)
        pos = self._root_pos()
        over_controls = bool(cursor) and union_contains(
            self._control_rects_root(), cursor[0], cursor[1])
        if over_controls:
            # Touching the control cluster CALMS the head: no evasion fires for
            # 800 ms after any control hover, so a pointer that lands directly
            # on a button (warp / high-DPI jump / automated click) can never be
            # chased away by its own approach velocity. Genuine shoo still works:
            # the cursor approaches the FACE from outside and never touches the
            # controls first. (Card A.5: buttons clickable while dodging.)
            self._suppress_until = max(self._suppress_until, now + 0.8)
            self._cursor_v = (0.0, 0.0)
        self._motion_state.update({k: v for k, v in self.cfg["motion"].items()
                                   if not str(k).startswith("_")})
        self._motion_state["_cursor_v"] = self._cursor_v
        area = self._area_for(pos.cx, pos.cy)
        move = dodge_step(pos, cursor, now, area, self._motion_state,
                          self._dragging, over_controls or self._menu_open,
                          self._suppress_until)
        if move is not None:
            self.move(*move)
        # gentle wander when idle & not interacting
        elif wander_allowed(
                now, self._last_activity,
                self._motion_state.get("wander", True), self._dragging,
                over_controls, self._menu_open, self._ptt_held,
                self._suppress_until):
            self._wander_tick(now, pos, area, self._motion_state)
        # long idle -> sleeping
        if now - self._last_activity > float(self._motion_state.get("long_idle_s", 600)):
            if self.ctrl.current_phase(self.lane_id) == "idle":
                self.set_phase("sleeping")
        self._update_input_region(over_controls)   # self-heals a dropped region
        if self.ctrl.current_phase(self.lane_id) not in ("idle", "sleeping"):
            self._last_activity = now
        return True

    def _wander_tick(self, now, pos, area, mcfg):
        tx, ty = self._wander.get("target", (pos.x, pos.y))
        dist = math.hypot(pos.x - tx, pos.y - ty)
        speed = float(mcfg.get("wander_px_s", 8.0)) * self._tick_msec / 1000.0
        if dist <= max(2.0, speed):
            if now >= self._wander.get("next_change_t", 0.0) or self._wander.get("target") is None:
                import random
                self._wander["target"] = (
                    random.randint(area.x, max(area.x, area.x + area.w - pos.w)),
                    random.randint(area.y, max(area.y, area.y + area.h - pos.h)))
                self._wander["next_change_t"] = now + 6.0 + random.random() * 10.0
            return
        ux, uy = (tx - pos.x) / dist, (ty - pos.y) / dist
        nx = int(round(pos.x + ux * speed))
        ny = int(round(pos.y + uy * speed))
        nx, ny = clamp_into(nx, ny, pos.w, pos.h, area)
        self.move(nx, ny)

    # --------------------------------------------------------------- click-thru
    def _reassert_shape(self):
        """The input shape can be dropped by the WM on (re)map AND on any
        restack (keep-above toggling, raise/lower, compositing changes). When
        that happens the round buttons keep LOOKING normal but stop receiving
        mouse clicks — the click falls through the click-through region to the
        window underneath, and an open voice channel can then never be closed
        with the mouse (operator report, 2026-10-21). So: never trust the cache,
        re-assert periodically as well as on the events."""
        self._input_rects = None
        self._shape_dirty = True

    def _update_input_region(self, pointer_in_controls=False, force=False):
        win = self.get_window()
        if win is None:
            return
        rects = self._control_rects_local()
        if not rects:
            return
        key = tuple((r.x, r.y, r.w, r.h) for r in rects)
        now = time.monotonic()
        stale = getattr(self, "_shape_dirty", False) or force or \
            (now - getattr(self, "_last_shape_assert", 0.0)) > 2.0
        if key == self._input_rects and not stale:
            return
        self._input_rects = key
        self._shape_dirty = False
        self._last_shape_assert = now
        region = self._build_region(rects)
        if region is not None:
            win.input_shape_combine_region(region, 0, 0)

    def _build_region(self, rects):
        # PyGObject hands GTK the pycairo region; Gdk.Region is not in the GI namespace.
        import cairo
        region = cairo.Region()
        for r in rects:
            piece = cairo.Region([cairo.RectangleInt(int(r.x), int(r.y), int(r.w), int(r.h))])
            region.union(piece)   # pycairo mutates in place
        return region

    # ------------------------------------------------------------- persistence
    def _restore_position(self, w: int, h: int):
        x, y = int(self.lane.get("x", -1)), int(self.lane.get("y", -1))
        areas = self._areas()
        area = areas[0] if areas else Rect(0, 0, 1920, 1080)
        if x < 0 or y < 0:
            x = area.x + max(0, area.w - w - 60)
            y = area.y + 40
        x, y = clamp_into(x, y, w, h, self._area_for(x + w / 2, y + h / 2))
        return x, y

    def _save_position(self):
        win = self.get_window()
        if win is None:
            return
        x, y = win.get_position()
        if (x, y) == self._last_saved:
            return
        self._last_saved = (x, y)
        self.lane["x"], self.lane["y"] = x, y
        try:
            self.cfg.save()
        except Exception as e:  # pragma: no cover
            log.exception("save position failed: %s", e)

    # ----------------------------------------------------------------- helpers
    def reclamp_into_workarea(self):
        win = self.get_window()
        if win is None:
            return
        x, y = win.get_position()
        w, h = self.get_allocated_width(), self.get_allocated_height()
        nx, ny = clamp_into(x, y, w, h, self._area_for(x + w / 2, y + h / 2))
        if (nx, ny) != (x, y):
            self.move(nx, ny)
        self._save_position()

    def hide_head(self):
        """Station mode took over: unmap this floater (state and saved place kept).

        Deliberately NOT saving the current position: wander/dodge drift is not a
        placement choice, and head mode must come back where the operator last
        put the head (drag release / Place), not where it happened to float."""
        if self._tick_id:
            GLib.source_remove(self._tick_id)
            self._tick_id = None
        self._dragging = False
        self._ptt_held = False
        self.hide()

    def _place_controls(self, w: int, h: int):
        """Controls keep their size; only their places follow the head size."""
        by = h - 54
        third = w // 4
        self._fixed.move(self.btn_channel, third - 20, by)
        self._fixed.move(self.btn_ptt, 2 * third - 20, by)
        self._fixed.move(self.btn_gear, 3 * third - 20, by)
        self._fixed.move(self.handle, w - 40, 6)
        self._fixed.move(self.btn_close, w - 72, 6)
        self._fixed.move(self.pill, 10, 8)

    def _force_size(self, w: int, h: int):
        """A non-resizable GTK toplevel grows to a larger request but never
        shrinks below the size it already has (seen live: a 50 % head drawn
        inside a 150 % transparent window). Resizable for one resize, then
        locked again."""
        self.set_resizable(True)
        self.resize(w, h)
        win = self.get_window()
        if win is not None:
            win.resize(w, h)

        def relock():
            self.set_resizable(False)
            return False
        GLib.timeout_add(250, relock)

    def apply_scale(self):
        """Re-size this floater to the configured head size (Settings → Heads),
        keeping its centre where it is, then clamp into the work area."""
        w, h = head_size(self.lane, self.cfg)
        win = self.get_window()
        old_w, old_h = self.get_size()
        self.set_size_request(w, h)
        self.webview.set_size_request(w, h)
        self._place_controls(w, h)
        self.set_default_size(w, h)
        self._force_size(w, h)
        if win is not None and self.get_visible():
            x, y = win.get_position()
            nx, ny = x + (old_w - w) // 2, y + (old_h - h) // 2
            nx, ny = clamp_into(nx, ny, w, h, self._area_for(nx + w / 2, ny + h / 2))
            self.move(nx, ny)
            self.lane["x"], self.lane["y"] = nx, ny     # a deliberate change: saved
            self._last_saved = (nx, ny)
        GLib.idle_add(lambda: (self._reassert_shape(), False)[1])
        log.info("[%s] head size %dx%d (scale %.1f)", self.lane_id, w, h,
                 head_scale(self.cfg))

    def present_head(self):
        """Head mode again: back at the SAVED desktop placement, re-armed."""
        if self._closing:
            return
        w, h = head_size(self.lane, self.cfg)
        self.move(*self._restore_position(w, h))
        self.show_all()
        win = self.get_window()
        real = (win.get_width(), win.get_height()) if win is not None else (w, h)
        if real != (w, h):
            # the size changed while hidden (Settings → head size): GTK already
            # believes the new size, the X window does not — compare the REAL one
            self._force_size(w, h)
        self._reassert_shape()
        self._suppress_until = time.monotonic() + 1.0
        self._last_pointer = None
        if not self._tick_id:
            self._tick_id = GLib.timeout_add(self._tick_msec, self._tick)
        self.set_phase(self.ctrl.current_phase(self.lane_id), force=True)
        self.update_state()

    def shutdown(self):
        self._closing = True
        if self._tick_id:
            GLib.source_remove(self._tick_id)
            self._tick_id = None
        try:
            self.webview.run_javascript("window.__holo_desktp_shutdown=1", None, None)
        except Exception:
            pass
        # no _save_position() here: quitting must not turn wander/dodge drift into
        # the operator's placement (drag release, Place and reclamp save it)
