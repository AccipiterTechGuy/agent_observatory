"""Station mode pieces: the LOCKED in-layout head and the command-center theme.

StationHead renders a lane's avatar inside the HologramChat Station with the
SAME compact round channel / push-to-talk / gear controls the floating head
uses (head_controls.HeadControls). It never dodges, wanders or drags and is
not a desktop window: in Station mode the floaters are unmapped, so exactly one
presentation of each head exists.

station_css() ports the HologramChat browser scene (talk.html + app.css
`.talk-body::before`: the command-center photo under a dark vertical gradient)
and Observatory's palette/cards/typography to GTK; the background and a theme's
overrides come from themes.py (Settings → Appearance). Head mode stays
genuinely transparent; only the Station carries the scene.
"""
from __future__ import annotations

import logging
import os

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gtk  # noqa: E402

from . import themes
from .head_controls import HeadControls, _icon_button, _install_css, make_avatar_view

log = logging.getLogger("heads.station_head")

ASSET_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")

# Observatory tokens (agent_observatory/static/app.css :root) + the gold brand
# accent used on /live_pty. Kept as named constants so the CSS below reads like
# the web stylesheet it mirrors.
TOKENS = {
    "bg": "#0c0f14", "strip": "#11151c", "card": "#1b2230", "card_hov": "#232c3d",
    "border": "#2c3647", "border_lt": "#3a465b", "text": "#f2f5fa",
    "text2": "#ccd5e3", "text3": "#aab4c6", "accent": "#5aa6ff",
    "holo": "#5fd0ff", "gold": "#E6B84A", "ok": "#38d99a", "bad": "#ff6b6b",
    "wait": "#ffb454",
}


def station_css(theme: str = themes.DEFAULT_THEME,
                background: str = themes.DEFAULT_BACKGROUND,
                custom_background: str = "") -> bytes:
    """Base Station CSS + the chosen background (custom_background: the
    operator's uploaded image for the "custom" one) + the chosen chat
    template's overrides (heads/themes.py)."""
    t = TOKENS
    css = themes.scene_css(background, ASSET_DIR, custom_background) + """
.hc-scene { color: %(text)s; }
.hc-scene label { color: %(text2)s; }
.hc-header {
  background-color: rgba(17,21,28,0.86);
  border-bottom: 1px solid %(border)s;
  padding: 8px 12px;
}
.hc-brand { color: %(accent)s; font-size: 19px; font-weight: 700; }
.hc-badge {
  color: %(text)s; font-size: 11px; padding: 1px 7px; border-radius: 6px;
  border: 1px solid %(border_lt)s; background-color: rgba(27,34,48,0.9);
}
.hc-chip {
  font-size: 11.5px; padding: 2px 6px; border-radius: 999px;
  border: 1px solid %(border_lt)s; background-color: rgba(27,34,48,0.78); color: %(text3)s;
}
.hc-chip.ok { color: %(ok)s; border-color: rgba(56,217,154,0.55); }
.hc-chip.bad { color: %(bad)s; border-color: rgba(255,107,107,0.6); }
.hc-chip.warn { color: %(wait)s; border-color: rgba(255,180,84,0.6); }

/* the Conversation / Settings switch reads like Observatory's nav pills */
.hc-tabs { background-color: rgba(17,21,28,0.7); border: 1px solid %(border)s;
  border-radius: 10px; padding: 3px; }
.hc-tabs button { background-image: none; background-color: transparent; border: 0;
  border-radius: 7px; color: %(text2)s; padding: 4px 9px; box-shadow: none;
  text-shadow: none; min-height: 0; }
.hc-tabs button:checked { background-color: rgba(35,44,61,0.95); color: %(text)s; }
.hc-tabs button:hover { color: %(text)s; }

.hc-scene button.hc-btn, .hc-scene .hc-btn {
  background-image: none; background-color: rgba(27,34,48,0.92); color: %(text2)s;
  border: 1px solid %(border_lt)s; border-radius: 8px; padding: 4px 12px;
  box-shadow: none; text-shadow: none; min-height: 0; font-size: 12.5px;
}
.hc-scene button.hc-btn:hover { background-color: rgba(35,44,61,0.98); color: %(text)s;
  border-color: %(accent)s; }
.hc-scene button.hc-btn:checked { color: %(holo)s; border-color: %(holo)s; }
.hc-scene button.hc-btn.primary { color: %(accent)s; border-color: rgba(90,166,255,0.7); }
.hc-scene button.hc-btn.gold { color: %(gold)s; border-color: rgba(230,184,74,0.75); }
.hc-scene button.hc-btn.danger { color: %(bad)s; border-color: rgba(255,107,107,0.65); }
.hc-scene button.hc-btn.spawn { padding: 2px 9px; font-size: 12px; }

.hc-lane-label { color: %(holo)s; font-family: monospace; font-size: 12px;
  font-weight: 700; letter-spacing: 2px; }
.hc-head-name { color: %(text3)s; font-size: 12px; }
.hc-state {
  background-color: rgba(12,15,20,0.62); border: 1px solid rgba(90,166,255,0.35);
  border-radius: 14px; padding: 4px 14px;
}
.hc-state-title { color: %(accent)s; font-family: monospace; font-size: 12.5px;
  font-weight: 700; letter-spacing: 1.5px; }
.hc-state-sub { color: %(text3)s; font-family: monospace; font-size: 11.5px; }

.hc-card {
  background-color: rgba(17,21,28,0.80); border: 1px solid %(border)s;
  border-radius: 10px; padding: 10px 12px;
}
.hc-card-title { color: %(gold)s; font-size: 12px; font-weight: 700; letter-spacing: 1px; }
.hc-card-note { color: %(text3)s; font-size: 11.5px; }
.hc-field-label { color: %(text3)s; font-size: 11px; letter-spacing: 0.5px; }
.hc-banner {
  background-color: rgba(51,24,24,0.86); border: 1px solid rgba(255,107,107,0.55);
  border-radius: 9px; padding: 7px 12px; color: %(text)s; margin: 8px 14px 0 14px;
}
.hc-banner.warn { background-color: rgba(51,38,16,0.86); border-color: rgba(255,180,84,0.6); }
.hc-banner.info { background-color: rgba(18,30,48,0.82); border-color: rgba(90,166,255,0.45); }

.hc-scene textview.hc-transcript, .hc-scene textview.hc-transcript text {
  background-color: rgba(12,15,20,0.72); color: %(text)s; font-size: 13px;
}
.hc-scene .hc-transcript-frame { border: 1px solid %(border)s; border-radius: 8px;
  background-color: rgba(12,15,20,0.72); }
.hc-scene entry {
  background-image: none; background-color: rgba(12,15,20,0.85); color: %(text)s;
  border: 1px solid %(border_lt)s; border-radius: 8px; padding: 5px 10px;
  box-shadow: none; caret-color: %(accent)s;
}
.hc-scene entry:focus { border-color: %(accent)s; }
.hc-scene combobox button, .hc-scene spinbutton, .hc-scene spinbutton button {
  background-image: none; background-color: rgba(12,15,20,0.85); color: %(text)s;
  border-color: %(border_lt)s; box-shadow: none; text-shadow: none;
}
.hc-scene combobox button { border-radius: 8px; padding: 3px 8px; }
.hc-scene combobox cellview, .hc-scene combobox button cellview,
.hc-scene combobox label { color: %(text)s; }
.hc-scene combobox arrow { color: %(text3)s; }
.hc-scene combobox button:hover { border-color: %(accent)s; }
.hc-scene checkbutton label { color: %(text2)s; }
.hc-scene levelbar trough { background-color: rgba(12,15,20,0.85);
  border: 1px solid %(border)s; border-radius: 5px; min-height: 8px; }
.hc-scene levelbar block.filled { background-color: %(ok)s; border-radius: 4px; }
.hc-scene scrolledwindow, .hc-scene viewport { background-color: transparent; }
.hc-scene scrollbar { background-color: transparent; border: 0; }
.hc-scene scrollbar slider { background-color: rgba(122,162,255,0.38); border-radius: 6px;
  min-width: 7px; min-height: 7px; border: 0; }
.hc-off-card { padding: 22px 18px; }

/* dropdown popups are separate windows outside .hc-scene: without this they
   drew near-white text on the theme's white menu (unreadable) */
menu, .menu { background-color: %(card)s; color: %(text)s; border: 1px solid %(border_lt)s; }
menu menuitem { color: %(text)s; padding: 5px 12px; }
menu menuitem label { color: %(text)s; }
menu menuitem:hover { background-color: %(card_hov)s; }
menu menuitem:hover label { color: #ffffff; }

/* ---- spawn menu: the browser HologramChat's agent row in a header popover.
   The popover is not inside .hc-scene, so these selectors stand alone. */
popover.hc-spawn-pop { background-color: rgba(17,21,28,0.97); border: 1px solid %(border_lt)s;
  border-radius: 10px; }
popover.hc-spawn-pop label { color: %(text2)s; }
.hc-spawn-label { color: %(text3)s; font-size: 12px; }
button.hc-spawn { background-image: none; background-color: rgba(27,34,48,0.92);
  border: 1px solid %(border_lt)s; border-radius: 7px; padding: 4px 10px; min-height: 0;
  box-shadow: none; text-shadow: none; }
button.hc-spawn label { font-size: 12.5px; }
button.hc-spawn:hover { background-color: rgba(35,44,61,0.98); }
button.hc-spawn:disabled { opacity: 0.55; }
button.agent-claude { border-color: #d97757; } button.agent-claude label { color: #e89171; }
button.agent-codex { border-color: #3d8fe0; } button.agent-codex label { color: #5ab4ff; }
button.agent-opencode { border-color: #9070e8; } button.agent-opencode label { color: #b89cff; }
button.agent-qwen { border-color: #847ace; } button.agent-qwen label { color: #b8a8ef; }
button.agent-antigravity { border-color: #548DEA; }
button.agent-hermes { border-color: #2fa890; } button.agent-hermes label { color: #4fd1b5; }
button.agent-grok { border-color: #a85050; } button.agent-grok label { color: #e0a0a0; }
button.agent-kimi { border-color: #4aa8e0; } button.agent-kimi label { color: #7fd1ff; }
button.agent-local { border-color: #4b5568; } button.agent-local label { color: %(text2)s; }
button.hc-think { border-color: rgba(56,217,154,0.55); }
button.hc-think label { color: %(ok)s; }
button.hc-think.off label { color: %(text3)s; }
button.hc-think.off { border-color: %(border_lt)s; }
.hc-scene button.hc-spawn-menu { font-weight: 700; }

/* ---- lanes: heads in a row, the chat below (operator mockup :8140); the
   chat template (themes.theme_css) re-colours both lanes */
.hc-lane-label { color: #5ab4ff; background-color: rgba(10,14,22,0.72);
  border: 1px solid rgba(90,180,255,0.28); border-radius: 999px; padding: 2px 12px; }
.hc-lane-local .hc-lane-label { color: #ffb84d; border-color: rgba(255,184,77,0.30); }
.hc-heads-label { color: %(text3)s; font-size: 11.5px; padding: 0 8px 0 6px; }
/* the header's Template / BG / 📥 Image group and lifecycle buttons: compact
   so the whole header stays ONE row at 1920 px even with the longest status
   chips (Observatory down · Voice down · Mic hearing you · Speaker no output) */
.hc-appearance-bar .hc-heads-label { padding: 0 3px 0 6px; }
.hc-scene .hc-appearance-bar combobox button { padding: 1px 2px 1px 6px; min-height: 0;
  border-radius: 7px; }
.hc-scene .hc-appearance-bar combobox arrow { margin-left: 2px; }
.hc-scene .hc-appearance-bar button.hc-btn { padding: 2px 6px; border-radius: 7px; }
.hc-scene .hc-header button.hc-btn { padding: 4px 9px; }
.hc-pick-bar { background-color: rgba(14,20,32,0.80); border: 1px solid rgba(90,180,255,0.28);
  border-radius: 10px; padding: 6px 12px; }
.hc-lane-local .hc-pick-bar { border-color: rgba(255,184,77,0.28); }
.hc-pick-bar .hc-field-label { font-family: monospace; font-weight: 700; letter-spacing: 1px;
  color: #aab4c6; }
.hc-head-chip { background-color: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.08);
  border-radius: 6px; padding: 2px 9px; }
.hc-head-chip-label { color: %(text3)s; font-size: 11.5px; }
.hc-head-chip .hc-head-name { color: #00f0ff; font-weight: 700; font-size: 12px; }
.hc-lane-local .hc-head-chip .hc-head-name { color: #ffb84d; }
.hc-chat-card { background-color: rgba(12,19,32,0.80); border: 1px solid rgba(90,180,255,0.28);
  border-radius: 14px; }
.hc-lane-local .hc-chat-card { background-color: rgba(26,20,14,0.80);
  border-color: rgba(255,184,77,0.28); }
.hc-dock { background-color: rgba(10,14,24,0.75); border-top: 1px solid rgba(255,255,255,0.08);
  border-radius: 0 0 14px 14px; padding: 10px 14px; }
.hc-scene entry.hc-dock-input { min-height: 34px; border-radius: 10px; padding: 4px 70px 4px 14px;
  border-color: rgba(90,180,255,0.30); font-size: 13.5px; }
.hc-scene entry.hc-dock-input:focus { border-color: #00f0ff; }
.hc-lane-local entry.hc-dock-input { border-color: rgba(255,184,77,0.30); }
.hc-lane-local entry.hc-dock-input:focus { border-color: #ffb84d; }
.hc-dock-hint { color: %(text3)s; font-family: monospace; font-size: 11px;
  background-color: rgba(255,255,255,0.08); border-radius: 4px; padding: 1px 6px; }
.hc-scene button.hc-send { color: #00f0ff; border: 1px solid #00f0ff; border-radius: 10px;
  background-image: linear-gradient(135deg, rgba(0,240,255,0.22), rgba(90,166,255,0.18));
  font-weight: 700; padding: 6px 18px; }
.hc-scene button.hc-send:hover { color: #ffffff; }
.hc-lane-local button.hc-send { color: #ffb84d; border-color: #ffb84d;
  background-image: linear-gradient(135deg, rgba(255,184,77,0.22), rgba(255,140,0,0.18)); }
.hc-scene button.hc-dock-btn { border-radius: 10px; padding: 6px 12px; }
.hc-attach-rail { background-color: rgba(10,14,24,0.75); padding: 8px 14px 0 14px; }
.hc-attach-chip { background-color: rgba(20,30,48,0.92); border: 1px solid rgba(90,180,255,0.35);
  border-radius: 10px; padding: 4px 4px 4px 6px; }
.hc-attach-ready { border-color: #38d99a; }
.hc-attach-uploading { border-color: #ffb454; }
.hc-attach-error { border-color: #ff6b6b; background-color: rgba(60,20,24,0.92); }
.hc-attach-name { color: %(text)s; font-family: monospace; font-size: 11.5px; }
.hc-attach-sub { color: %(text3)s; font-family: monospace; font-size: 10.5px; }
.hc-attach-error .hc-attach-sub { color: #ff6b6b; }
.hc-scene button.hc-attach-x { min-width: 22px; min-height: 22px; padding: 0 6px;
  border-radius: 11px; font-size: 11px; }
""" % t
    return (css + themes.theme_css(theme)).encode("utf-8")


_station_provider = None


def install_station_css(theme: str = themes.DEFAULT_THEME,
                        background: str = themes.DEFAULT_BACKGROUND,
                        custom_background: str = ""):
    """(Re)install the Station CSS; called again when Settings → Appearance
    changes, replacing the previous provider."""
    global _station_provider
    screen = Gdk.Screen.get_default()
    provider = Gtk.CssProvider()
    provider.load_from_data(station_css(theme, background, custom_background))
    if _station_provider is not None:
        Gtk.StyleContext.remove_provider_for_screen(screen, _station_provider)
    Gtk.StyleContext.add_provider_for_screen(
        screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 5)
    _station_provider = provider


class StationHead(HeadControls, Gtk.Overlay):
    """One lane's avatar + attached round controls, locked inside the Station."""

    def __init__(self, lane_id: str, controller, config, on_gear=None,
                 width: int = 340, height: int = 330):
        Gtk.Overlay.__init__(self)
        _install_css()
        self.lane_id = lane_id
        self.ctrl = controller
        self.cfg = config
        self._ptt_held = False
        self._last_activity = 0.0
        self.webview = make_avatar_view()
        self.webview.set_size_request(width, height)
        self.add(self.webview)
        # the head name shows under the lane label (not over the face)
        self.pill = Gtk.Label(label=lane_id)
        self.pill.get_style_context().add_class("hc-head-name")

        self.btn_channel = _icon_button("🎧", "Toggle hands-free voice channel")
        self.btn_ptt = _icon_button("🎙", "Push to talk — hold to record, release to send")
        self.btn_gear = _icon_button("⚙", "HologramChat settings")
        row = Gtk.Box(spacing=28)
        row.set_halign(Gtk.Align.CENTER)
        row.set_valign(Gtk.Align.END)
        row.set_margin_bottom(4)
        for b in (self.btn_channel, self.btn_ptt, self.btn_gear):
            row.pack_start(b, False, False, 0)
        self.add_overlay(row)
        self.controls = row

        self.btn_ptt.connect("button-press-event", self._on_ptt_press)
        self.btn_ptt.connect("button-release-event", self._on_ptt_release)
        self.btn_channel.connect("clicked",
                                 lambda *a: self.ctrl.channel_clicked(self.lane_id))
        if on_gear is not None:
            self.btn_gear.connect("clicked", lambda *a: on_gear())
        self.webview.connect("load-changed", self._on_load_changed)
        self.connect("map", lambda *a: self.set_phase(
            self.ctrl.current_phase(self.lane_id), force=True))
        self._set_voice_state("idle")

    def set_head_size(self, width: int, height: int):
        self.webview.set_size_request(int(width), int(height))

    def shutdown(self):
        try:
            self.webview.run_javascript("window.__holo_desktp_shutdown=1", None, None)
        except Exception:
            pass
