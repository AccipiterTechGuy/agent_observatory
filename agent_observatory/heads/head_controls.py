"""Shared head view parts: the avatar bridge + the CURRENT compact round controls.

Both presentations render a lane's head with exactly these pieces:

  * HeadOverlay (head mode): a transparent always-on-top desktop window that
    dodges, wanders and can be dragged by its handle.
  * StationHead (Station mode): the same avatar + round channel / push-to-talk
    / gear buttons, LOCKED in place inside the HologramChat Station layout.

Everything here is presentation only. Capture, sends, speech and transcripts
belong to StationController; a view never owns state that would have to be
migrated when the presentation changes.
"""
from __future__ import annotations

import json
import logging
import time
from urllib.parse import quote

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gdk, Gtk, WebKit2  # noqa: E402

log = logging.getLogger("heads.head")

HEAD_HTML = "/head_animator/shell_lab/lumencore_avatar_v2.html"

CSS = b"""
.head-btn {
  min-width: 38px; min-height: 38px; padding: 0; border-radius: 999px;
  background-color: rgba(20, 24, 34, 0.82); color: #cfe3ff;
  border: 1px solid rgba(122, 162, 255, 0.55);
  font-size: 17px;
}
.head-btn:hover { background-color: rgba(34, 42, 60, 0.92); }
.head-btn.state-listening { border-color: #37d4ff; color: #37d4ff; }
.head-btn.channel-on {
  background-color: rgba(20, 120, 160, 0.92);
  border: 2px solid #7fe9ff; color: #ffffff;
}
.head-btn.state-recording { border-color: #ff5470; color: #ff5470; background-color: rgba(64, 16, 28, 0.9); }
.head-btn.state-transcribing { border-color: #ffc857; color: #ffc857; }
.head-btn.state-muted { border-color: #6b7280; color: #6b7280; background-color: rgba(18, 20, 26, 0.75); }
.head-btn.state-error { border-color: #ff2d2d; color: #ff2d2d; }
.grab-handle {
  min-width: 26px; min-height: 26px; padding: 0; border-radius: 999px;
  background-color: rgba(20, 24, 34, 0.34); color: rgba(207, 227, 255, 0.8);
  border: 1px solid rgba(122, 162, 255, 0.35); font-size: 12px;
}
.grab-handle:hover { background-color: rgba(20, 24, 34, 0.72); color: #eaf3ff; }
.head-close {
  min-width: 22px; min-height: 22px; padding: 0; border-radius: 999px;
  background-color: rgba(20, 24, 34, 0.34); color: rgba(207, 227, 255, 0.72);
  border: 1px solid rgba(122, 162, 255, 0.32); font-size: 11px;
}
.head-close:hover { background-color: rgba(70, 22, 30, 0.86); color: #ffd6dc;
  border-color: rgba(255, 107, 107, 0.75); }
.lane-pill {
  background-color: rgba(12, 14, 20, 0.66); color: #9fd0ff; border-radius: 9px;
  padding: 1px 8px; font-size: 10.5px; border: 1px solid rgba(122,162,255,0.28);
}
"""

_css_installed = False


def _install_css():
    global _css_installed
    if _css_installed:
        return
    provider = Gtk.CssProvider()
    provider.load_from_data(CSS)
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(), provider,
        Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 10)
    _css_installed = True


def _icon_button(symbol: str, tooltip: str) -> Gtk.Button:
    b = Gtk.Button()
    b.set_image(Gtk.Label(label=symbol))
    b.set_tooltip_text(tooltip)
    b.set_can_focus(False)
    b.get_style_context().add_class("head-btn")
    b.set_size_request(40, 40)
    return b


def channel_appearance(channel_on: bool, voice_state: str):
    """(css_classes, tooltip) for the floater's 🎧 channel button — the ONE
    place that decides what "on" looks like.

    `channel_on` is the engine's real flag; a transient voice_state may only add
    detail. A refused open (dead/wrong input, muted, capture owned by the other
    head) is OFF. Its persistent reason is shown in Station, not as two red
    controls that look stuck or actively recording.
    Every state returns a tooltip — the old code skipped the update for idle, so
    "Voice channel OPEN — listening" survived the channel closing and read as
    "stays on and does not go off when clicked again" (operator report,
    2026-10-21). ON also gets a filled background + ● so colour is never the
    only cue (accessibility)."""
    st = str(voice_state or "idle").lower()
    if channel_on:
        cls = (["state-error", "channel-on"] if st == "error"
               else ["state-listening", "channel-on"])
        tip = "Voice channel ON — hands-free. Click to turn off."
        if st == "transcribing":
            tip = "Voice channel ON — transcribing what you said."
        elif st == "recording":
            tip = "Voice channel ON — recording this segment."
        return cls, tip
    if st == "error":
        return ([],
                "Voice channel OFF — the channel did not open; open Station for "
                "the microphone or capture status")
    if st == "muted":
        return ([], "Voice channel OFF — voice is muted")
    return ([], "Voice channel OFF — click to start hands-free listening")




def make_avatar_view() -> WebKit2.WebView:
    """A transparent WebGL WebView for the shell_lab avatar (no page background)."""
    view = WebKit2.WebView()
    try:
        view.set_background_color(Gdk.RGBA(0, 0, 0, 0))
    except Exception as e:  # pragma: no cover
        log.warning("webview transparent bg failed: %s", e)
    st = view.get_settings()
    for prop, val in (("enable-webgl", True),
                      ("enable-write-console-messages-to-stdout", True),
                      ("enable-developer-extras", True),
                      ("media-playback-requires-user-gesture", False)):
        try:
            st.set_property(prop, val)
        except Exception:
            pass  # property removed in this WebKitGTK build
    view.connect("close", lambda w: True)
    return view


class HeadControls:
    """Mixin: avatar loading/phase/mouth + round-button state and PTT handling.

    Host classes provide: lane_id, ctrl, cfg, webview, pill, btn_ptt,
    btn_channel, and `_motion_paused(bool)` (a no-op for a locked head)."""

    _ptt_held = False
    _phase_sent = ""
    _loaded_slug = ""
    _want_url = None
    _mouth_last = 0.0

    def _motion_paused(self, paused: bool):
        return None

    # ------------------------------------------------------------------ avatar
    def avatar_base(self) -> str:
        return self.cfg["observatory_base"].rstrip("/")

    def _load_avatar(self):
        slug = self.ctrl.head_slug(self.lane_id)
        name = self.ctrl.head_name(self.lane_id)
        self.pill.set_text(name or self.lane_id)
        if not slug or slug == self._loaded_slug:
            return
        self._loaded_slug = slug
        url = (f"{self.avatar_base()}{HEAD_HTML}?head={slug}"
               f"&name={quote(name or slug)}")
        if self._want_url == url:
            return
        self._want_url = url
        log.info("[%s] loading avatar %s", self.lane_id, url)
        self.webview.load_uri(url)

    def sync_avatar(self):
        """Load (or reload) the avatar when the lane's assigned head changes."""
        slug = self.ctrl.head_slug(self.lane_id)
        if slug and slug != getattr(self, "_loaded_slug", None):
            self._load_avatar()

    def reload_avatar(self):
        self._loaded_slug = None
        self._want_url = None
        self._phase_sent = ""
        self._load_avatar()

    def _on_load_changed(self, view, event):
        if event == WebKit2.LoadEvent.FINISHED:
            self._phase_sent = ""
            self.set_phase(self.ctrl.current_phase(self.lane_id), force=True)

    # ------------------------------------------------------------------ bridge
    def set_phase(self, phase: str, force: bool = False):
        phase = phase or "idle"
        if not force and phase == self._phase_sent:
            return
        self._phase_sent = phase
        if not self.get_mapped():
            return
        js = "window.postMessage({'type':'holo-phase','phase':%s},'*')" % json.dumps(phase)
        try:
            self.webview.run_javascript(js, None, None)
        except Exception as e:  # pragma: no cover
            log.debug("postMessage phase failed: %s", e)

    def set_mouth(self, rms: float):
        now = time.monotonic()
        if now - self._mouth_last < 0.033:
            return
        self._mouth_last = now
        js = "window.postMessage({'type':'holo-mouth','rms':%s},'*')" % ("%.4f" % max(0.0, float(rms)))
        try:
            self.webview.run_javascript(js, None, None)
        except Exception:
            pass

    # ---------------------------------------------------------------- controls
    def _set_voice_state(self, state: str):
        map_cls = {"listening": "state-listening", "recording": "state-recording",
                   "transcribing": "state-transcribing", "muted": "state-muted",
                   "error": "state-error", "channel-on": "channel-on"}
        for b in (self.btn_channel, self.btn_ptt):
            for c in map_cls.values():
                b.get_style_context().remove_class(c)
        cls = map_cls.get(state)
        if cls:
            if state == "recording":
                self.btn_ptt.get_style_context().add_class(cls)
            elif state == "error":
                # An error is not a held microphone. Only show the PTT error
                # while this pointer/key action still owns a capture; failed
                # starts are OFF and their useful reason remains in Station.
                if self._ptt_held or self._owns_ptt_capture():
                    self.btn_ptt.get_style_context().add_class(cls)
            elif state != "listening":
                self.btn_channel.get_style_context().add_class(cls)
        # The CHANNEL button is painted from the engine's channel flag, never
        # from a transient voice_state, and it ALWAYS gets a tooltip (the old
        # code left the last "OPEN — listening" tip in place after a close).
        lane = self.ctrl.lanes.get(self.lane_id)
        is_on, vstate = False, state
        try:
            is_on, vstate = self.ctrl.channel_visual(self.lane_id)
        except Exception:
            is_on = bool(getattr(lane, "channel_on", False))
        classes, tip = channel_appearance(is_on, vstate)
        for c in classes:
            self.btn_channel.get_style_context().add_class(c)
        self.btn_channel.set_tooltip_text(
            "🎧 " + ("● " if is_on else "○ ") + tip)
        self.btn_ptt.set_tooltip_text({
            "recording": "🎙 ● Recording… release to send",
            "transcribing": "🎙 Transcribing…",
            "error": "🎙 Voice error — open Station",
            "muted": "🎙 Voice muted"}.get(state, "🎙 Hold to talk, release to send"))
        self._shape_dirty = True     # class change can resize the button cluster

    def _owns_ptt_capture(self):
        try:
            own = self.ctrl.audio.capture_owner()
            return bool(own and own[1] == self.lane_id
                        and own[0] in ("ptt", "channel"))
        except Exception:
            return False

    def update_state(self):
        """Called by the controller on voice-state transitions."""
        self._set_voice_state(self.ctrl.voice_state(self.lane_id))
        self._last_activity = time.monotonic()

    def _on_ptt_press(self, widget, event):
        if event.button == 1:
            self.ctrl.ptt_down(self.lane_id)
            self._last_activity = time.monotonic()
            # AudioEngine refuses unsafe, missing, muted, or busy input before
            # it creates a capture owner. Do not latch the UI in a held state
            # when there is nothing to release.
            if not self._owns_ptt_capture():
                self._ptt_held = False
                self._motion_paused(False)
                self.update_state()
                return True
            # FREEZE the head for the whole hold. Motion is otherwise suppressed
            # only by hover/drag, and a press without a qualifying motion event
            # (a synthetic XTEST press, a fast click-through warp) left dodge
            # armed: the head slid out from under the button mid-speech, the
            # button-release landed on the desktop, and the MICROPHONE STAYED
            # OPEN: seen in the journal as ptt_down with no ptt_release, and as
            # a live capture in `pactl list short source-outputs`. A held button
            # must keep the widget that took it, wherever the head has gone.
            self._motion_paused(True)
            self._ptt_held = True
            return True
        return False

    def _on_ptt_release(self, widget, event):
        if event.button == 1:
            self.ctrl.ptt_up(self.lane_id)
            self._ptt_held = False
            self._motion_paused(False)
            return True
        return False

    def clear_ptt_hold(self):
        """Clear the pressed presentation after capture was cancelled elsewhere."""
        if self._ptt_held:
            self._ptt_held = False
            self._motion_paused(False)
            self.update_state()

