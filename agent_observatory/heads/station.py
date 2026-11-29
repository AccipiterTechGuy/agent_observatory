"""StationWindow — HologramChat's Station mode (the complete desktop product).

Native GTK on the SAME StationController as the floating heads. The app has two
presentations and exactly ONE is on screen: head mode (transparent floaters)
or this Station, whose heads are LOCKED in its layout (station_head.StationHead)
with the same round channel / push-to-talk / gear controls. Opening it moves
no audio, sends nothing and attaches no second microphone; "Back to heads" or
the window close returns to head mode at the saved desktop places; Quit is
explicit and clean (stops capture, playback, timers, grabs).

Design source: the HologramChat browser scene (talk.html, app.css
`.talk-body::before` + bg_command_center.jpg), Observatory's palette and card
language, and the operator's chat mockup (http://127.0.0.1:8140/). Module map:
ARCHITECTURE.md. Pieces:

  header       — Conversation/Settings, Heads switch (Coding agent | Both |
                 Local LLM), service chips, ＋ Spawn ▾ menu, Mute, Back, Quit.
  Conversation — one LanePanel per visible head (station_lane.py): locked head
                 + round controls, state chip, target bar, chat (station_chat.py),
                 composer. One head = full width; two = equal columns.
  Settings     — masonry cards: microphone & speaker, voice, local model,
                 shortcuts, appearance (themes.py), heads & startup.

Both pages scroll and reflow, so every control stays reachable at 1920×1080,
1120×760 and 760×600.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
import urllib.request

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

from . import backends, themes
# LanePanel and the widget helpers live in their own modules; re-exported here
# because tests and QA tools import them from heads.station
from .station_lane import LanePanel  # noqa: F401
from .station_widgets import (_btn, _card, _CardColumns, _field, _hc,  # noqa: F401
                              _no_wheel_all, _ReflowBox, _set_text, _shrink_combo,
                              _WrapBox)

log = logging.getLogger("heads.station")

VAD_CHOICES = [("400", "0.4 s"), ("600", "0.6 s"), ("800", "0.8 s"),
               ("1000", "1 s"), ("1200", "1.2 s"), ("1500", "1.5 s"),
               ("2000", "2 s"), ("3000", "3 s"), ("4000", "4 s"), ("5000", "5 s"),
               ("6000", "6 s")]
# longest single hands-free message (audio.MAX_UTTERANCE_RANGE_S has the measured basis)
UTTERANCE_CHOICES = [("60", "1 min"), ("120", "2 min"), ("180", "3 min"),
                     ("300", "5 min"), ("600", "10 min")]
STT_ENGINES = ["parakeet", "nemotron"]
TTS_ENGINES = ["kokoro", "chatterbox"]
LANES = (("cli", "Coding-agent head"), ("local_llm", "Local-LLM head"))

# the browser HologramChat's spawn row, same order and labels (POST /api/heads/sessions)
_AG = "".join(f"<span foreground='{c}'>{ch}</span>" for ch, c in zip(
    "Antigravity", ("#548DEA", "#DE574D", "#F2C14E", "#4CAF6E") * 3))
SPAWN_AGENTS = (("claude", "+ Claude"), ("codex", "+ Codex"), ("opencode", "+ opencode"),
                ("qwen", "+ Qwen"), ("antigravity", f"+ <b>{_AG}</b>"),
                ("hermes", "+ Hermes"), ("grok", "+ Grok"), ("kimi", "+ Kimi"))
# the Settings disclosure for the Bluetooth headset wake (audio._wake_bt_headset)
MIC_NOTE = ('HologramChat records only the input chosen here and never changes the system default input/output or PipeWire settings. A Bluetooth headset in high-quality playback (A2DP) mode has no microphone: when Automatic uses its mic, your own 🎙/🎧 press opens a call-style stream and the system switches the headset to headset mode only while you talk (playback quality drops), then back to high quality about 2 s after. Nothing is changed permanently.')

def mic_problem(truth: dict):
    """(headline, advice) for a microphone that is OPEN but not healthy, or
    None. The ONE wording shared by the banner, the header chip and each
    lane's status line (card B: they must agree). Quiet audio is NOT a
    problem — it is listening, waiting for speech."""
    if not truth.get("open"):
        return None
    sig = truth.get("signal") or {}
    label = truth.get("label") or "the microphone"
    if sig.get("muted"):
        return (f"🔇 {label} is muted in the system",
                "unmute it (system sound settings or the headset's mute) to be heard")
    if sig.get("capture") == "no-data":
        age = sig.get("data_age_s")
        return (f"⚠ No audio data from {label}",
                "the capture stopped delivering sound"
                + (f" {age:.0f} s ago" if isinstance(age, (int, float)) else "")
                + " — reconnect it, or pick another microphone in Settings")
    if sig.get("sound") == "digital-silence":
        return (f"🔇 {label} sends pure silence",
                "it is probably muted (a hardware mute switch or system mute)")
    return None


def mic_word(truth: dict) -> str:
    """Short header-chip word for the microphone."""
    if not truth.get("open"):
        return "ready" if truth.get("usable") else "setup"
    if mic_problem(truth):
        return "check"
    sig = truth.get("signal") or {}
    if sig.get("capture") == "waking":
        return "starting"
    return "hearing you" if sig.get("sound") == "speech" else "listening"


SPAWN_TIPS = {"qwen": "open Qwen in YOLO mode — all actions auto-approved",
              "antigravity": "open Antigravity with permissions skipped — all actions "
                             "auto-approved",
              "kimi": "open a new Kimi Code pane"}
_MOD_KEYSYMS = (65027, 65025, 65513, 65514, 65511, 65516, 65515, 65307,
               65506, 65508)   # shift/ctrl/alt/meta/super pairs + esc-ish


def control_map_anchor(widget, check_button_type):
    """Use the visible label as a check button's click-map anchor.

    A check button can be allocated a wide header slot whose geometric center
    lands in blank space, outside both the indicator and its label.
    """
    try:
        if isinstance(widget, check_button_type):
            child = widget.get_child()
            if child is not None and child.get_visible():
                return child
    except Exception:
        pass
    return widget


def station_map_signature(control_map: dict) -> str:
    """Stable signature for the coordinates/layout, excluding publish metadata."""
    return json.dumps({k: v for k, v in (control_map or {}).items()
                       if k != "__map"}, sort_keys=True, separators=(",", ":"))


class StationWindow(Gtk.Window):
    """The HologramChat Station: Station-mode presentation of the ONE controller.

    Exactly one presentation is active (StationController.mode). While this
    window is the presentation the floating heads are unmapped and each lane's
    head is a LOCKED StationHead inside the layout. "Back to heads" and the
    window's close button return to head mode; Quit exits the app."""

    def __init__(self, controller, config):
        Gtk.Window.__init__(self, title="HologramChat")
        from .station_head import install_station_css
        install_station_css(themes.theme_key(config), themes.background_key(config),
                            config["ui"].get("custom_background", ""))
        self.ctrl = controller
        self.cfg = config
        self.client = controller.client
        self.set_role("holo-head-station")
        try:
            self.set_wmclass("desktop-head", "desktop-head")
        except Exception:
            pass
        self.set_default_size(1120, 760)
        # The minimum must be SMALLER than the smallest desktop we claim to fit
        # (760x600 inside the work area), otherwise the WM allocates content
        # wider than the screen. Everything scrolls vertically below that.
        self._min_w, self._min_h = 700, 520
        self.set_size_request(self._min_w, self._min_h)
        self._stacked = False
        self.connect("configure-event", self._on_configure)
        self._visible = False
        self._iconified = False
        self._map_publish_source = 0
        self._map_generation = 0
        self._last_map_signature = ""
        self._map_dirty = False
        self._map_force_pending = False
        self._updating_devices = False
        self._mic_cache = {}
        self._local_cache = {}

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        _hc(outer, "hc-scene")
        self.scene = outer

        # ---- header: brand · view switch · status chips · lifecycle
        # groups wrap one by one on a narrow window (one row at 1920 px); the
        # minimum width is the widest group, never the sum
        hdr = _WrapBox(column_spacing=8, row_spacing=6)
        _hc(hdr, "hc-header")
        brand = Gtk.Box(spacing=6)
        title = Gtk.Label(label="HologramChat")
        _hc(title, "hc-brand")
        brand.pack_start(title, False, False, 0)
        badge = Gtk.Label(label="Station")
        _hc(badge, "hc-badge")
        badge.set_valign(Gtk.Align.CENTER)
        brand.pack_start(badge, False, False, 0)
        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_transition_duration(120)
        switch = Gtk.StackSwitcher()
        switch.set_stack(self.stack)
        _hc(switch, "hc-tabs")
        switch.set_valign(Gtk.Align.CENTER)
        self.switch = switch
        brand.pack_start(switch, False, False, 1)
        # which heads the Station shows: one (either) or both — operator
        # 2026-10-23 "option to select 1 head or 2 head on top"
        heads = Gtk.Box(spacing=0)
        _hc(heads, "hc-tabs", "hc-heads-switch")
        heads.set_valign(Gtk.Align.CENTER)
        hl = Gtk.Label(label="Heads")
        _hc(hl, "hc-heads-label")
        heads.pack_start(hl, False, False, 0)
        self.head_mode_btns = {}
        self._syncing_head_mode = False
        group = None
        for key, label in (("cli", "Coding agent"), ("both", "Both"),
                           ("local_llm", "Local LLM")):
            b = Gtk.RadioButton.new_with_label_from_widget(group, label)
            b.set_mode(False)            # a pill segment, not a radio dot
            group = group or b
            b.set_tooltip_text({"cli": "Show only the coding-agent head",
                                "both": "Show both heads side by side",
                                "local_llm": "Show only the local-LLM head"}[key])
            b.connect("toggled", self._on_head_mode, key)
            heads.pack_start(b, False, False, 0)
            self.head_mode_btns[key] = b
        brand.pack_start(heads, False, False, 1)
        hdr.insert(brand, -1)
        # chat template + scene background: its own header group, so it wraps
        # by itself on a narrow window (mirrored in Settings → Appearance)
        self._syncing_appearance = False
        ap_bar = Gtk.Box(spacing=2)
        _hc(ap_bar, "hc-tabs", "hc-appearance-bar")
        ap_bar.set_valign(Gtk.Align.CENTER)
        tl = Gtk.Label(label="Template")
        _hc(tl, "hc-heads-label")
        ap_bar.pack_start(tl, False, False, 0)
        self.hdr_theme_combo = self._appearance_combo(
            "theme", themes.THEMES, "label", themes.theme_key(config))
        self.hdr_theme_combo.set_tooltip_text("Chat template: re-colours both lanes' chats")
        _shrink_combo(self.hdr_theme_combo, 9)
        self.hdr_theme_combo.set_hexpand(False)
        ap_bar.pack_start(self.hdr_theme_combo, False, False, 0)
        bl = Gtk.Label(label="BG")
        _hc(bl, "hc-heads-label")
        ap_bar.pack_start(bl, False, False, 0)
        self.hdr_bg_combo = self._appearance_combo(
            "background", themes.BACKGROUNDS, "label", themes.background_key(config))
        self.hdr_bg_combo.set_tooltip_text("Scene background behind the heads and chats")
        _shrink_combo(self.hdr_bg_combo, 9)
        self.hdr_bg_combo.set_hexpand(False)
        ap_bar.pack_start(self.hdr_bg_combo, False, False, 0)
        self.hdr_bg_upload_btn = _btn(
            "📥 Image", tooltip="Choose a custom background image (saved in "
                               "~/.config/desktop_head/backgrounds/)",
            cb=self.on_pick_custom_background)
        ap_bar.pack_start(self.hdr_bg_upload_btn, False, False, 0)
        hdr.insert(ap_bar, -1)

        chips = Gtk.Box(spacing=4)
        self.chip_obs = Gtk.Label(label="Observatory …")
        self.chip_voice = Gtk.Label(label="Voice …")
        self.chip_mic = Gtk.Label(label="Mic …")
        self.chip_out = Gtk.Label(label="Speaker …")
        for c in (self.chip_obs, self.chip_voice, self.chip_mic, self.chip_out):
            _hc(c, "hc-chip")
            c.set_valign(Gtk.Align.CENTER)
            chips.pack_start(c, False, False, 0)
        # chips + lifecycle share one header group (it wraps as a unit)
        right = Gtk.Box(spacing=6)
        right.pack_start(chips, False, False, 0)
        # kept for callers that write one-line service/lifecycle feedback
        self.svc_lbl = Gtk.Label(xalign=0)
        _hc(self.svc_lbl, "hc-card-note")

        life = Gtk.Box(spacing=4)
        # spawning lives in ONE compact header menu (operator 2026-10-23: free the
        # vertical space the separate spawn row took for the chats)
        self.spawn_menu_btn = self._build_spawn_menu()
        life.pack_start(self.spawn_menu_btn, False, False, 0)
        self.mute_chk = Gtk.ToggleButton(label="🔇 Mute voice")
        _hc(self.mute_chk, "hc-btn")
        self.mute_chk.set_tooltip_text("Silence every head's speech (no capture "
                                       "or playback while muted)")
        self.mute_chk.set_active(bool(config["audio"].get("mute_all")))
        self.mute_chk.connect("toggled", lambda b: controller.set_mute_all(b.get_active()))
        life.pack_start(self.mute_chk, False, False, 0)
        self.back_btn = _btn("⤺ Back to heads", "gold",
                             tooltip="Close the Station and bring the floating heads "
                                     "back at their saved desktop places",
                             cb=lambda: controller.enter_heads("back"))
        life.pack_start(self.back_btn, False, False, 0)
        self.quit_btn = _btn("Quit", "danger",
                             tooltip="Quit HologramChat: stops capture, playback, "
                                     "timers and hotkey grabs cleanly",
                             cb=controller.quit)
        life.pack_start(self.quit_btn, False, False, 0)
        right.pack_start(life, False, False, 0)
        hdr.insert(right, -1)
        outer.pack_start(hdr, False, False, 0)

        self._lab = {"ready": False}
        self._lab_busy = False

        # ---- microphone banner (card §2) — only shown when there is an issue
        self.mic_bar = Gtk.Label(xalign=0)
        self.mic_bar.set_line_wrap(True)
        self.mic_bar.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.mic_bar.set_selectable(True)
        self.mic_bar.set_max_width_chars(90)
        self.mic_bar.set_width_chars(1)     # min = one character, wraps to fit
        self.mic_bar.set_lines(-1)
        _hc(self.mic_bar, "hc-banner")
        self.mic_bar.set_no_show_all(True)
        outer.pack_start(self.mic_bar, False, False, 0)

        # ---- speaker banner (card A4): a missing/muted output is said, with
        # an explicit recovery choice — a pinned output is never redirected
        self.out_bar = Gtk.Box(spacing=10)
        _hc(self.out_bar, "hc-banner", "warn")
        self.out_lbl = Gtk.Label(xalign=0)
        self.out_lbl.set_line_wrap(True)
        self.out_lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.out_lbl.set_width_chars(1)
        self.out_lbl.set_max_width_chars(90)
        self.out_lbl.set_selectable(True)
        self.out_bar.pack_start(self.out_lbl, True, True, 0)
        self.out_auto_btn = _btn("Use automatic speaker", "primary",
                                 tooltip="Play on whatever the system default output is "
                                         "(you can pin a speaker again in Settings)",
                                 cb=self._use_auto_output)
        self.out_bar.pack_start(self.out_auto_btn, False, False, 0)
        self.out_settings_btn = _btn("Speaker settings", cb=self.show_settings)
        self.out_bar.pack_start(self.out_settings_btn, False, False, 0)
        self.out_bar.set_no_show_all(True)
        outer.pack_start(self.out_bar, False, False, 0)

        outer.pack_start(self.stack, True, True, 0)

        # ======================================================= Conversation
        body = Gtk.ScrolledWindow()
        body.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        body.set_propagate_natural_width(False)
        body.set_min_content_width(0)
        body.set_kinetic_scrolling(False)
        self.body = body          # read by the fit proof (scroll range)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                          margin=14)
        self.content = content
        content.set_hexpand(True)
        body.add(content)
        # one head off: the remaining lane is centred (the header's Heads
        # switch brings the other one back)
        self._off_lane = ""
        self.cols = _ReflowBox(spacing=22)
        self.panels = {}
        for lid, name in LANES:
            panel = LanePanel(self, lid, name)
            self.panels[lid] = panel
            self.cols.pack_start(panel.widget, True, True, 0)
        content.pack_start(self.cols, True, True, 0)
        self.stack.add_titled(body, "conversation", "Conversation")

        # =========================================================== Settings
        sbody = Gtk.ScrolledWindow()
        sbody.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sbody.set_propagate_natural_width(False)
        sbody.set_kinetic_scrolling(False)
        self.settings_body = sbody
        grid = _CardColumns(spacing=14)
        grid.set_valign(Gtk.Align.START)
        grid.set_margin_start(14)
        grid.set_margin_end(14)
        grid.set_margin_top(14)
        grid.set_margin_bottom(18)
        sbody.add(grid)
        self.settings_grid = grid
        self.stack.add_titled(sbody, "settings", "Settings")

        # ---- Microphone & speaker
        mic = _card("Microphone & speaker", MIC_NOTE)
        self.in_combo = Gtk.ComboBoxText()
        _shrink_combo(self.in_combo, 22)
        self.in_combo.connect("changed", self._dev_changed_in)
        mic.pack_start(_field("Microphone", self.in_combo), False, False, 0)
        self.out_combo = Gtk.ComboBoxText()
        _shrink_combo(self.out_combo, 22)
        self.out_combo.connect("changed", self._dev_changed_out)
        mic.pack_start(_field("Speaker / headset", self.out_combo), False, False, 0)
        lv = Gtk.Box(spacing=8)
        self.level = Gtk.LevelBar()
        self.level.set_hexpand(True)
        self.level.set_valign(Gtk.Align.CENTER)
        lv.pack_start(self.level, True, True, 0)
        lv.pack_start(_btn("Mic test", tooltip="1.2 s level reading on the selected "
                           "input; never keeps the mic open", cb=self.on_mic_test),
                      False, False, 0)
        self.speak_test_btn = _btn("Speak test", tooltip="Synthesizes and plays a line "
                                   "through the speaker selected right now, and says which "
                                   "one the sound server used", cb=self.on_playback_test)
        lv.pack_start(self.speak_test_btn, False, False, 0)
        mic.pack_start(_field("Input level", lv), False, False, 0)
        self.mic_lbl = Gtk.Label(label="", xalign=0)
        self.mic_lbl.set_line_wrap(True)
        self.mic_lbl.set_width_chars(1)
        self.mic_lbl.set_max_width_chars(56)
        _hc(self.mic_lbl, "hc-card-note")
        mic.pack_start(self.mic_lbl, False, False, 0)
        mrow = Gtk.FlowBox()
        mrow.set_selection_mode(Gtk.SelectionMode.NONE)
        mrow.set_column_spacing(8)
        mrow.set_row_spacing(4)
        self.auto_mic_btn = _btn("Automatic microphone",
                                 tooltip="Use whichever real microphone is plugged in "
                                         "(the system default when it is one); never a "
                                         "speaker monitor",
                                 cb=self._reset_input_default)
        mrow.insert(self.auto_mic_btn, -1)
        mrow.insert(_btn("Re-scan devices",
                         tooltip="Re-reads device metadata after a plug/unplug or a "
                                 "default change — the app never changes the system "
                                 "default",
                         cb=lambda: (self._fill_devices(force=True),
                                     self._update_mic_bar())), -1)
        mic.pack_start(mrow, False, False, 0)
        self.test_input_chk = Gtk.CheckButton(
            label="Allow advanced test input (records computer playback)")
        self.test_input_chk.set_tooltip_text(
            "QA/diagnostic only: records computer playback instead of your voice. The "
            "Station keeps saying TEST INPUT while it is in use; the normal setup never "
            "selects a monitor by itself.")
        self.test_input_chk.set_active(bool(config["audio"].get("allow_test_input")))
        self.test_input_chk.connect("toggled", self.on_test_input_toggled)
        mic.pack_start(self.test_input_chk, False, False, 0)
        grid.insert(mic, -1)

        # ---- Voice
        voice = _card("Voice", "Speech-to-text and voices for both heads. The engines and "
                      "the pause are saved by the Observatory: its web Settings page shows "
                      "and changes the same values. Each head's voice and face are "
                      "assigned on the HGC Gallery page.")
        self.tts_combo = Gtk.ComboBoxText()
        for e in TTS_ENGINES:
            self.tts_combo.append(e, e.capitalize())
        self.tts_combo.connect("changed", self.on_tts_changed)
        voice.pack_start(_field("Voice out (text-to-speech)", self.tts_combo),
                         False, False, 0)
        # speaking-engine readiness + the one operation that fits it (shared with web Settings)
        self.engine_lbl = Gtk.Label(xalign=0)
        self.engine_lbl.set_line_wrap(True)
        self.engine_lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.engine_lbl.set_width_chars(1)
        self.engine_lbl.set_max_width_chars(56)
        self.engine_lbl.set_selectable(True)
        _hc(self.engine_lbl, "hc-card-note")
        self.engine_lbl.set_text("checking the speaking engines…")
        voice.pack_start(self.engine_lbl, False, False, 0)
        self.engine_actions = Gtk.Box(spacing=6)
        voice.pack_start(self.engine_actions, False, False, 0)
        self.credits_btn = _btn("Credits & third-party licenses",
                                tooltip="The voice engines' and models' licenses and "
                                        "attributions (opens the Observatory page)",
                                cb=self._open_credits)
        voice.pack_start(self.credits_btn, False, False, 0)
        self.stt_combo = Gtk.ComboBoxText()
        self.stt_combo.append("", "Server default")
        for e in STT_ENGINES:
            self.stt_combo.append(e, e.capitalize())
        self.stt_combo.connect("changed", self.on_stt_changed)
        voice.pack_start(_field("Voice in (speech-to-text)", self.stt_combo),
                         False, False, 0)
        # which transcription engines can REALLY run, and what the next recording gets
        self.stt_lbl = Gtk.Label(xalign=0)
        self.stt_lbl.set_line_wrap(True)
        self.stt_lbl.set_width_chars(1)
        self.stt_lbl.set_max_width_chars(56)
        _hc(self.stt_lbl, "hc-card-note")
        voice.pack_start(self.stt_lbl, False, False, 0)
        self.vad_combo = Gtk.ComboBoxText()
        for val, lab in VAD_CHOICES:
            self.vad_combo.append(val, lab)
        cur = str(int(self.ctrl.speech_pref("silence_ms")))
        self.vad_combo.set_active_id(cur if cur in dict(VAD_CHOICES) else "3000")
        self.vad_combo.connect("changed", self.on_vad_changed)
        voice.pack_start(_field("Pause that ends a hands-free turn", self.vad_combo,
                                "How long you must stay quiet before your words are "
                                "sent. Shorter answers faster; too short can cut a "
                                "sentence at a natural pause. Hold-to-talk is "
                                "unaffected."), False, False, 0)
        self.utt_combo = Gtk.ComboBoxText()
        for val, lab in UTTERANCE_CHOICES:
            self.utt_combo.append(val, lab)
        cur = str(int(config["audio"].get("max_utterance_s", 300)))
        self.utt_combo.set_active_id(cur if cur in dict(UTTERANCE_CHOICES) else "300")
        self.utt_combo.connect("changed", self.on_utterance_changed)
        voice.pack_start(_field("Longest single message", self.utt_combo,
                                "How long one hands-free message may run. Past it, the "
                                "words so far are sent and the channel keeps listening. "
                                "A long message takes longer to transcribe (5 min of "
                                "speech: about 25 s)."), False, False, 0)
        self.early_chk = Gtk.CheckButton(
            label="Send as soon as I finish a sentence")
        self.early_chk.set_tooltip_text(
            "After a short quiet moment the app checks what you said: a finished "
            "sentence is sent right away; if you paused mid-sentence it keeps waiting "
            "for the pause above. Turn off to always wait the full pause.")
        self.early_chk.set_active(bool(config["audio"].get("early_end", True)))
        self.early_chk.connect("toggled", self._on_early_toggled)
        voice.pack_start(self.early_chk, False, False, 0)
        self.follow_chk = Gtk.CheckButton(
            label="Speak replies to messages I type in the terminal")
        self.follow_chk.set_tooltip_text(
            "For the selected coding-agent session: a message you type straight into "
            "its terminal gets its reply spoken, like one sent from here. Machine and "
            "crew prompts are never spoken; a line mixed from two writers is not "
            "treated as yours.")
        self.follow_chk.set_active(bool(config["audio"].get("follow_terminal", True)))
        self.follow_chk.connect("toggled", self._on_follow_toggled)
        voice.pack_start(self.follow_chk, False, False, 0)
        self.outcome_lbl = Gtk.Label(xalign=0)
        self.outcome_lbl.set_line_wrap(True)
        self.outcome_lbl.set_width_chars(1)
        self.outcome_lbl.set_max_width_chars(56)
        self.outcome_lbl.set_selectable(True)
        _hc(self.outcome_lbl, "hc-card-note")
        voice.pack_start(_field("Last spoken reply", self.outcome_lbl), False, False, 0)
        grid.insert(voice, -1)

        # ---- Local model (card §3)
        lf = _card("Local model (second head)",
                   "The second head answers from the local router or Lab only — "
                   "nothing is downloaded, started or switched by this app.")
        self.backend_combo = Gtk.ComboBoxText()
        for k in backends.BACKENDS:
            self.backend_combo.append(k, backends.BACKEND_LABELS[k])
        self.backend_combo.set_active_id(config["local"].get("backend") or "auto")
        self.backend_combo.connect("changed", self.on_backend_changed)
        lf.pack_start(_field("Backend", self.backend_combo), False, False, 0)
        self.model_combo = Gtk.ComboBoxText()
        _shrink_combo(self.model_combo, 20)
        self.model_combo.connect("changed", self.on_model_changed)
        lf.pack_start(_field("Model", self.model_combo), False, False, 0)
        self.local_status = Gtk.Label(xalign=0)
        self.local_status.set_line_wrap(True)
        self.local_status.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.local_status.set_selectable(True)
        self.local_status.set_max_width_chars(56)
        self.local_status.set_width_chars(1)
        self.local_status.set_lines(-1)
        lf.pack_start(self.local_status, False, False, 0)
        lf.pack_start(_btn("Check services",
                           tooltip="Re-reads the local router (/v1/models) and the Lab "
                                   "(/api/heads/lab)",
                           cb=lambda: (self._fill_local_models(),
                                       self._update_local_label())), False, False, 0)
        grid.insert(lf, -1)

        # ---- Keyboard shortcuts
        hk_box = _card("Keyboard shortcuts",
                       "Global: they work while other apps are focused. Click a box, "
                       "press the shortcut, then Apply.")
        self.hk_rows = {}
        for name, label in (("ptt", "Push to talk"), ("channel", "Voice channel")):
            hc = config["hotkeys"][name]
            line = Gtk.Box(spacing=8)
            en = Gtk.CheckButton(label=label)
            en.set_active(bool(hc.get("enabled", True)))
            line.pack_start(en, False, False, 0)
            acc = Gtk.Entry()
            acc.set_width_chars(12)
            acc.set_text(hc.get("accel") or "")
            acc.set_tooltip_text("Click this box and press the shortcut (e.g. Ctrl+Alt+P, "
                                 "Super+P), then Apply — every modifier the editor accepts "
                                 "is tracked on release too")
            acc.connect("key-press-event", self._grab_accel(name))
            line.pack_start(acc, True, True, 0)
            tgt = Gtk.ComboBoxText()
            for k, lab in (("active", "active head"), ("cli", "coding-agent head"),
                           ("local_llm", "local-LLM head")):
                tgt.append(k, lab)
            tgt.set_active_id(hc.get("target", "active"))
            _shrink_combo(tgt, 12)
            tgt.set_hexpand(False)
            line.pack_start(tgt, False, False, 0)
            reg = _btn("Apply", "primary", cb=lambda n=name: self.apply_hotkey(n))
            line.pack_start(reg, False, False, 0)
            status = Gtk.Label(label="", xalign=0)
            status.set_line_wrap(True)
            status.set_max_width_chars(56)
            status.set_width_chars(1)
            _hc(status, "hc-card-note")
            hk_box.pack_start(line, False, False, 0)
            hk_box.pack_start(status, False, False, 0)
            self.hk_rows[name] = {"enabled": en, "accel": acc, "target": tgt,
                                  "status": status, "apply": reg}
            if self.ctrl.hotkeys:
                self._show_hk_status(name)
        hint = Gtk.Label(label="Modifiers tracked on release: Ctrl, Shift, Alt, Super, "
                               "Meta, Hyper. Anything else (NumLock, Mod2…) is refused "
                               "with a reason.", xalign=0)
        hint.set_line_wrap(True)
        hint.set_width_chars(1)
        hint.set_max_width_chars(56)
        _hc(hint, "hc-card-note")
        hk_box.pack_start(hint, False, False, 0)
        grid.insert(hk_box, -1)

        # ---- Appearance (operator 2026-10-23 / 10-28: chat templates, scene
        # backgrounds + a custom image; the header's Template / BG mirror these)
        ap = _card("Appearance", "Applies at once to both lanes; the floating heads "
                                 "are unaffected. The header's Template and BG "
                                 "combos are the same settings.")
        self.theme_combo = self._appearance_combo(
            "theme", themes.THEMES, "full_label", themes.theme_key(config))
        ap.pack_start(_field("Chat template", self.theme_combo,
                             "Colours both the coding-agent and the local-LLM chat"),
                      False, False, 0)
        self.bg_combo = self._appearance_combo(
            "background", themes.BACKGROUNDS, "full_label", themes.background_key(config))
        bg_row = Gtk.Box(spacing=8)
        bg_row.pack_start(self.bg_combo, True, True, 0)
        self.settings_bg_upload_btn = _btn(
            "Choose custom image…", tooltip="Pick a PNG, JPG or WEBP; it is copied to "
                                            "~/.config/desktop_head/backgrounds/",
            cb=self.on_pick_custom_background)
        bg_row.pack_start(self.settings_bg_upload_btn, False, False, 0)
        ap.pack_start(_field("Background", bg_row), False, False, 0)
        self.bg_note = Gtk.Label(xalign=0)
        self.bg_note.set_line_wrap(True)
        self.bg_note.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.bg_note.set_width_chars(1)
        self.bg_note.set_max_width_chars(56)
        _hc(self.bg_note, "hc-card-note")
        ap.pack_start(self.bg_note, False, False, 0)
        self._show_bg_note()
        grid.insert(ap, -1)

        # ---- Heads & startup
        hs = _card("Heads & startup",
                   "Head mode shows only the transparent floating heads; this Station "
                   "is the other mode. Exactly one is on screen at a time.")
        self.first_chk = Gtk.CheckButton(label="Coding-agent head")
        self.first_chk.set_active(bool(config.lane("cli").get("visible")))
        self.first_chk.connect("toggled", self.on_first_toggled)
        hs.pack_start(self.first_chk, False, False, 0)
        self.second_chk = Gtk.CheckButton(label="Second head (local LLM)")
        self.second_chk.set_active(bool(config.lane("local_llm").get("visible")))
        self.second_chk.connect("toggled", self.on_second_toggled)
        hs.pack_start(self.second_chk, False, False, 0)
        self.autostart_chk = Gtk.CheckButton(label="Start HologramChat at login")
        try:
            from . import autostart as _as
            self.autostart_chk.set_active(_as.is_autostart())
        except Exception:
            self.autostart_chk.set_active(False)
        self.autostart_chk.set_tooltip_text(
            "Opt-in only: writes ~/.config/autostart/holo-head-station.desktop "
            "(running this checkout's agent_observatory/bin/heads) when enabled")
        self.autostart_chk.connect("toggled", self.on_autostart_toggled)
        hs.pack_start(self.autostart_chk, False, False, 0)
        hs.pack_start(_btn("Restart heads",
                           tooltip="Stop and start the heads again from the repo, in this "
                                   "presentation — picks up a code change "
                                   "(agent_observatory/bin/heads restart)",
                           cb=self.on_restart_heads), False, False, 0)
        self.head_scale_combo = Gtk.ComboBoxText()
        for val, label in (("0.5", "Smaller — 50 %"), ("1.0", "Default"),
                           ("1.5", "Larger — 150 %")):
            self.head_scale_combo.append(val, label)
        from .overlay import head_scale as _head_scale
        self.head_scale_combo.set_active_id(f"{_head_scale(config):.1f}")
        self.head_scale_combo.set_tooltip_text(
            "Size of the floating heads on the desktop (applies at once)")
        self.head_scale_combo.connect(
            "changed", lambda c: c.get_active_id() and
            controller.set_head_scale(float(c.get_active_id())))
        hs.pack_start(_field("Floating head size", self.head_scale_combo,
                             "Smaller, default or larger floating heads"), False, False, 0)
        self.pos_spins = {}
        for lid, lname in LANES:
            lane_cfg = config.lane(lid)
            x = Gtk.SpinButton.new_with_range(-16384, 16384, 10)
            y = Gtk.SpinButton.new_with_range(-16384, 16384, 10)
            h = Gtk.SpinButton.new_with_range(360, 1200, 10)
            x.set_value(int(lane_cfg.get("x") or 0))
            y.set_value(int(lane_cfg.get("y") or 0))
            h.set_value(int(lane_cfg.get("h") or 560))
            prow = Gtk.FlowBox()
            prow.set_selection_mode(Gtk.SelectionMode.NONE)
            prow.set_column_spacing(6)
            prow.set_row_spacing(4)
            prow.set_max_children_per_line(4)
            for wdg in (x, y, h):
                wdg.set_width_chars(5)
                prow.insert(wdg, -1)
            prow.insert(_btn("Place", cb=lambda l=lid: self.apply_placement(l)), -1)
            hs.pack_start(_field(f"{lname} placement (x · y · height)", prow),
                          False, False, 0)
            self.pos_spins[lid] = (x, y, h)
        self.refresh_btn = _btn("Refresh sessions",
                                cb=lambda: self.panels["cli"].apply_settings())
        hs.pack_start(self.refresh_btn, False, False, 0)
        hs.pack_start(self.svc_lbl, False, False, 0)
        grid.insert(hs, -1)
        grid.set_columns(2)

        self.add(outer)
        _no_wheel_all(outer)
        self.apply_voice_settings()
        # Maps are refreshed after window moves/resizes, GTK reflow, and scroll
        # changes. The publisher debounces these signals and emits only when the
        # real root-coordinate map changes.
        self.connect("size-allocate", self._schedule_control_map)
        self.body.connect("size-allocate", self._schedule_control_map)
        self.content.connect("size-allocate", self._schedule_control_map)
        self.cols.connect("size-allocate", self._schedule_control_map)
        self.stack.connect("notify::visible-child", self._schedule_control_map)
        for sw in (self.body, self.settings_body):
            for adjustment in (sw.get_hadjustment(), sw.get_vadjustment()):
                adjustment.connect("value-changed", self._schedule_control_map)
                adjustment.connect("changed", self._schedule_control_map)
        self.connect("delete-event", self._on_close)
        self.connect("destroy", self._on_destroy)
        self.connect("window-state-event", self._on_window_state)
        GLib.timeout_add(1500, self._refresh)
        GLib.timeout_add(4000, self._poll_lab)
        self._engines = {}
        GLib.timeout_add(3000, self._poll_engines)
        GLib.timeout_add(120, self._tick_level)

    # ------------------------------------------------------------------ hooks
    def _on_close(self, *a):
        """The window's close button returns to head mode (Quit is explicit)."""
        GLib.idle_add(lambda: (self.ctrl.enter_heads("station-close"), False)[1])
        return True

    def _on_destroy(self, *a):
        self._visible = False

    def hide_station(self):
        """Head mode took over: unmap the Station and its locked heads."""
        self._visible = False
        self._iconified = False
        self.hide()

    def show_settings(self):
        self.stack.set_visible_child_name("settings")

    def sync_heads(self):
        """One locked StationHead per VISIBLE lane, mounted in its panel; a
        hidden lane gets the "head is off" card. Called on Station open and
        whenever a lane's visibility changes."""
        from .station_head import StationHead
        for lid, panel in self.panels.items():
            want = self.ctrl._lane_visible(lid)
            have = self.ctrl.station_heads.get(lid)
            if want and have is None:
                head = StationHead(lid, self.ctrl, self.cfg, on_gear=self.show_settings)
                self.ctrl.station_heads[lid] = head
                panel.set_head(head)
                head._load_avatar()
            elif not want and have is not None:
                self.ctrl.station_heads.pop(lid, None)
                have.shutdown()
                panel.set_head(None)
                have.destroy()
            elif not want and panel.head is not None:
                panel.set_head(None)
        self._sync_head_mode()
        for chk, lid, cb in ((self.first_chk, "cli", self.on_first_toggled),
                             (self.second_chk, "local_llm", self.on_second_toggled)):
            if chk.get_active() != self.ctrl._lane_visible(lid):
                chk.handler_block_by_func(cb)
                chk.set_active(self.ctrl._lane_visible(lid))
                chk.handler_unblock_by_func(cb)
        self._size_heads(getattr(self, "_decided_w", 0) or self.get_allocated_width())

    def _size_heads(self, width: int, height: int = 0):
        """Lay the conversation page out for the window size: lanes side by side
        or stacked, a lone lane's head beside its chat, and heads sized so the
        composer stays reachable without hunting (everything still scrolls)."""
        width = int(width or 1120)
        if not height:
            height = int(getattr(self, "_decided_h", 0) or 0)
        if not height:
            try:
                height = int(self.get_allocated_height() or 760)
            except Exception:
                height = 760
        if height < 300:
            height = 760
        self.settings_grid.set_columns(3 if width >= 1500 else 2 if width >= 900 else 1)
        vis = {l: self.ctrl._lane_visible(l) for l, _ in LANES}
        both = all(vis.values())
        self.cols.set_homogeneous(both and not self._stacked)
        for lid, panel in self.panels.items():
            # symmetric: two equal columns, or the one visible lane centred at a
            # readable width; a lane whose head is off is not drawn
            was = panel.widget.get_visible()
            panel.widget.set_no_show_all(not vis[lid])
            if vis[lid] and not was:
                # a lane that was never drawn has never-shown children: show the
                # whole column (set_visible alone left its head part hidden)
                panel.widget.show_all()
                if panel.head is None:
                    for part in (panel.chat_col, panel.state_box):
                        part.hide()
            elif not vis[lid] and was:
                panel.widget.hide()
            # a single head's chat uses the full width (operator 2026-10-23);
            # the head itself stays centred above it
            panel.widget.set_halign(Gtk.Align.FILL)
            panel.widget.set_size_request(-1, -1)
            self.cols.child_set(panel.widget, expand=vis[lid], fill=True, padding=0)
        off = [l for l in vis if not vis[l]]
        self._off_lane = off[0] if off else ""
        # heads stand in a row on the scene with their chats below (the page
        # scrolls), so they are sized from the width, bounded by the height
        if both and not self._stacked:
            w = min(420, max(220, width // 2 - 90))
        elif not both:
            w = min(420, max(220, width // 2 - 90))
        else:
            w = min(420, max(220, width - 140))
        h = int(w * 0.92)
        # leave room for header, spawn row, state chip, target bar, a readable
        # chat and the composer on one screen (the page still scrolls below that)
        h = max(180, min(h, height - 650))
        w = min(w, int(h / 0.92))
        for head in self.ctrl.station_heads.values():
            head.set_head_size(w, h)

    def present_or_open(self):
        self.sync_heads()
        self.show_all()
        self._fit_to_workarea()
        self.deiconify()
        self.present()
        self._visible = True
        self._iconified = False
        self._fill_devices(force=True)
        self._fill_local_models()
        for p in self.panels.values():
            p.apply_settings()
            # replay the MODEL: whatever arrived while hidden (or before the
            # window ever existed) is on screen the moment it opens (card §1)
            p.render(force=True)
        self._update_mic_bar()
        self._update_local_label()
        self.on_lane_state()
        self._refresh()
        self._poll_lab()
        # Publish after the WM has placed and sized us. Later position, scroll,
        # and allocation changes schedule a coalesced fresh map as well.
        self._schedule_control_map(delay_ms=700, force=True)

    def apply_voice_settings(self):
        """Show the CANONICAL speech settings (Observatory operator settings). Never reads
        the sidecar's implicit default engine as the choice."""
        self._syncing_voice = True
        try:
            self.tts_combo.set_active_id(self.ctrl.selected_tts_engine())
            stt = self.ctrl.speech_pref("stt_engine") or ""
            self.stt_combo.set_active_id(stt if stt in STT_ENGINES else "")
            cur = str(int(self.ctrl.speech_pref("silence_ms")))
            self.vad_combo.set_active_id(cur if cur in dict(VAD_CHOICES) else "3000")
            self._voice_rev_shown = (self.ctrl.voice_settings or {}).get("revision")
        finally:
            self._syncing_voice = False

    def _save_speech(self, updates: dict, then=None):
        """Write through the Observatory; a refused/failed write puts the controls back to
        the saved values and says why (no local-only setting is ever kept)."""
        def done(ok, err):
            if not ok:
                self.apply_voice_settings()
                _set_text(self.engine_lbl, f"⚠ not saved: {err}")
            elif then:
                then()
            return False
        self.ctrl.save_speech_settings(updates, on_done=done)

    def on_tts_changed(self, combo):
        if getattr(self, "_syncing_voice", False):
            return
        e = combo.get_active_id()
        if e:
            # choosing an INSTALLED but stopped engine starts that backend (explicit
            # choice); a missing one only shows what Install needs — never auto-install
            self._save_speech({"tts_engine": e},
                              then=lambda: self._after_engine_selected(e))

    def _after_engine_selected(self, engine: str):
        st = ((self._engines or {}).get("engines") or {}).get(engine) or {}
        if st.get("state") == "stopped" and "start" in (st.get("actions") or []):
            self._engine_action(engine, "start")
        else:
            self._poll_engines(force=True)

    def on_stt_changed(self, combo):
        if getattr(self, "_syncing_voice", False):
            return
        e = combo.get_active_id() or ""
        self._save_speech({"stt_engine": e}, then=(lambda: self.warm_stt(e)) if e else None)

    # ---------------------------------------------------- speaking engines
    _ACTION_LABELS = {"install": "Install", "repair": "Repair", "start": "Start",
                      "restart": "Restart", "stop": "Stop", "cancel": "Cancel",
                      "validate-legacy": "Validate old Chatterbox env"}
    _STATE_WORDS = {"ready": "running, ready", "stopped": "installed, stopped",
                    "starting": "starting…", "stopping": "stopping…", "installing": "installing…",
                    "repairing": "repairing…", "not-installed": "not installed",
                    "assets-missing": "model files missing",
                    "assets-corrupt": "model files changed/corrupt",
                    "unsupported": "unsupported here", "failed": "failed",
                    "cancelling": "cancelling…", "recovering": "recovering…"}
    _STT_WORDS = {"available": "available", "service-down": "service not running",
                  "not-installed": "not installed", "failed": "cannot run here",
                  "checking": "checking…"}

    def _poll_engines(self, force: bool = False):
        if (not self._visible and not force) or getattr(self, "_engines_busy", False) \
                or not self.client:
            return True
        self._engines_busy = True

        def work():
            try:
                d = self.client.voice_engines()
            except Exception as e:
                d = {"ok": False, "error": str(e)}
            GLib.idle_add(self._show_engines, d)
        threading.Thread(target=work, daemon=True, name="station-voice-engines").start()
        return True

    def _show_engines(self, d: dict):
        self._engines_busy = False
        self._engines = d or {}
        if not d.get("ok"):
            _set_text(self.engine_lbl, "speaking engines: " + str(d.get("error") or "unknown"))
            self._set_engine_actions("", [])
            return False
        sel = d.get("selected") or self.ctrl.selected_tts_engine()
        lines = []
        for name in ("kokoro", "chatterbox"):
            st = (d.get("engines") or {}).get(name) or {}
            word = self._STATE_WORDS.get(st.get("state"), st.get("state") or "?")
            mark = "▶ " if name == sel else "   "
            line = f"{mark}{st.get('label') or name}: {word}"
            if st.get("device"):
                line += f" · {st['device']}"
            lines.append(line)
            if name == sel:
                for det in (st.get("detail") or [])[:3]:
                    lines.append(f"      {det}")
                if st.get("state") == "not-installed":
                    lines.append(f"      needs {st.get('needs')}")
                if st.get("shared_role") and st.get("state") in ("ready", "failed"):
                    lines.append(f"      {st['shared_role']}")
                job = st.get("job") or {}
                if job.get("phase") == "recovery" and job.get("state") in ("running",
                                                                           "cancelling"):
                    rec = job.get("recovery_steps") or [""]
                    k = int(job.get("recovery_step") or 1)
                    lines.append(f"      {job.get('action')} recovery {k}/{len(rec)}: "
                                 f"{rec[max(0, min(k, len(rec)) - 1)]}")
                elif job.get("state") == "cancelling":
                    lines.append(f"      {job.get('action')}: cancel requested at step "
                                 f"{job.get('step') or 0}/{len(job.get('steps') or [])}")
                elif job.get("state") in ("queued", "running"):
                    lines.append(f"      {job.get('action')} step {job.get('step')}/"
                                 f"{len(job.get('steps') or [])}: "
                                 f"{(job.get('steps') or [''])[max(0, int(job.get('step') or 1) - 1)]}")
                elif job.get("state") in ("failed", "cancelled"):
                    lines.append(f"      last {job.get('action')}: {job.get('error')}")
        stt = d.get("stt") or {}
        if stt.get("engines"):
            eff = stt.get("effective") or ""
            _set_text(self.stt_lbl, "  ".join(
                f"{e.get('label')}: "
                f"{self._STT_WORDS.get(e.get('status'), e.get('status') or 'not available')}"
                for e in (stt.get("engines") or {}).values())
                + ("\nnext recording: " + ((stt["engines"].get(eff) or {}).get("label") or eff)
                   if eff else "") + (f" — {stt['note']}" if stt.get("note") else ""))
        legacy = (((d.get("engines") or {}).get("chatterbox") or {}).get("legacy") or {})
        if legacy.get("present") and not legacy.get("in_use"):
            lines.append(f"older Chatterbox environment found at {legacy.get('path')} — "
                         "not used; validate it before any reuse")
        conflicts = (self.ctrl.voice_settings or {}).get("conflicts") or []
        for c in conflicts[:2]:
            lines.append(f"kept {c.get('field')}={c.get('kept')} ({c.get('kept_from')}); "
                         f"older {c.get('source')} value {c.get('legacy')} was not applied")
        _set_text(self.engine_lbl, "\n".join(lines))
        st = (d.get("engines") or {}).get(sel) or {}
        self._set_engine_actions(sel, list(st.get("actions") or []))
        return False

    def _set_engine_actions(self, engine: str, actions: list):
        key = (engine, tuple(actions))
        if getattr(self, "_engine_actions_key", None) == key:
            return
        self._engine_actions_key = key
        for child in self.engine_actions.get_children():
            self.engine_actions.remove(child)
        for act in actions:
            label = self._ACTION_LABELS.get(act, act)
            b = _btn(f"{label} {engine.capitalize()}" if act != "cancel" else "Cancel",
                     cb=lambda a=act, e=engine: self._engine_action(e, a))
            self.engine_actions.pack_start(b, False, False, 0)
        self.engine_actions.show_all()

    def _engine_action(self, engine: str, action: str):
        _set_text(self.engine_lbl, f"{self._ACTION_LABELS.get(action, action)} "
                                   f"{engine.capitalize()}: asking the Observatory…")
        self._set_engine_actions(engine, [])

        def work():
            ok, d = self.client.voice_engine_action(engine, action)
            GLib.idle_add(self._after_engine_action, ok, d)
        threading.Thread(target=work, daemon=True, name="station-voice-action").start()

    def _after_engine_action(self, ok: bool, d: dict):
        if not ok:
            self._engine_actions_key = None
            _set_text(self.engine_lbl, f"⚠ {d.get('error') or 'refused'}")
        GLib.timeout_add(800, lambda: (self._poll_engines(force=True), False)[1])
        return False

    def _open_credits(self):
        url = self.cfg["observatory_base"].rstrip("/") + "/credits/voice"
        try:
            Gtk.show_uri_on_window(self, url, Gdk.CURRENT_TIME)
        except Exception as e:
            _set_text(self.engine_lbl, f"open {url} in a browser ({e})")

    def _schedule_control_map(self, *_signal_args, delay_ms: int = 150,
                              force: bool = False):
        if not self._visible:
            return False
        # Invalidate the previously published coordinates immediately. The
        # new map is debounced until GTK has finished moving/reflowing, so a QA
        # reader must be able to see that the old positions are unsafe during
        # that interval.
        self._mark_control_map_dirty()
        if force:
            self._map_force_pending = True
        if self._map_publish_source:
            try:
                GLib.source_remove(self._map_publish_source)
            except Exception:
                pass
        self._map_publish_source = GLib.timeout_add(
            max(1, int(delay_ms)), self._log_control_map)
        return False

    def _mark_control_map_dirty(self):
        if self._map_dirty:
            return
        self._map_dirty = True
        self._map_generation += 1
        try:
            dirty = {
                "wall_time": time.time(),
                "monotonic_time": time.monotonic(),
                "pid": os.getpid(),
                "window_xid": self._station_window_xid(),
                "generation": self._map_generation,
            }
            log.info("[station-map-dirty] %s", json.dumps(dirty, sort_keys=True))
        except Exception:
            # Even if logging fails, the app's own map publisher remains
            # scheduled; do not allow a diagnostics failure to break GTK.
            pass

    def _station_window_xid(self):
        try:
            import gi
            gi.require_version("GdkX11", "3.0")
            from gi.repository import GdkX11
            win = self.get_window()
            return int(GdkX11.X11Window.get_xid(win)) if win is not None else 0
        except Exception:
            return 0

    def _client_root_origin(self):
        """The Station's client-area origin in ROOT coordinates.

        `Gdk.Window.get_origin()` is 63 px off on this desktop (Cinnamon
        reparents with a title bar, so the client area sits lower than the value
        GTK reports) — the published map pointed at the typed-entry field and an
        auditor's click missed the Voice-channel toggle (AU round #3). The X11
        client window's own translate_coords is what XTEST clicks are actually
        delivered against, so that is the authority; GTK remains the fallback.
        """
        win = self.get_window()
        if win is None:
            return None
        try:
            import gi
            gi.require_version("GdkX11", "3.0")
            from gi.repository import GdkX11
            from Xlib import display as xdisplay
            xid = int(GdkX11.X11Window.get_xid(win))
            d = xdisplay.Display()
            w = d.create_resource_object("window", xid)
            t = w.translate_coords(d.screen().root, 0, 0)   # NEGATED origin
            gx, gy = w.get_geometry().x, w.get_geometry().y
            ox, oy = (-t.x, -t.y)
            if (ox, oy) == (0, 0):
                raise RuntimeError("x11 translate gave nothing")
            # sanity: never trust a wild jump away from GTK's own idea
            o = win.get_origin()
            if abs(ox - int(o.x)) > 400 or abs(oy - int(o.y)) > 400:
                raise RuntimeError(f"x11 origin {(ox, oy)} far from gtk {(o.x, o.y)}")
            self._origin_report = {"gtk": [int(o.x), int(o.y)],
                                   "x11": [ox, oy],
                                   "x11_geometry": [gx, gy]}
            return ox, oy
        except Exception as exc:
            log.debug("x11 client origin failed (%s); using GTK", exc)
            o = win.get_origin()
            self._origin_report = {"gtk": [int(o.x), int(o.y)], "x11": None}
            return int(o.x), int(o.y)

    def control_map(self) -> dict:
        """Root coordinates of every reachable Station control (widget centres),
        calibrated through X11 so the numbers match where clicks land."""
        out = {}
        try:
            win = self.get_window()
            if win is None:
                return out
            base = self._client_root_origin()
            if base is None:
                return out
            ox, oy = base

            def centre(w):
                if not w.get_mapped():
                    return None
                w = control_map_anchor(w, Gtk.CheckButton)
                # translate_coordinates walks EVERY intermediate GdkWindow
                # (header row height, the scrolled viewport, Gtk.Fixed offsets).
                # Adding get_allocation() to the toplevel origin instead ignores
                # them — which is how the published map ended up 63 px above the
                # real Voice-channel toggle (AU round #3).
                try:
                    rel = w.translate_coordinates(self, 0, 0)
                except Exception:
                    rel = None
                if rel is None:
                    a = w.get_allocation()
                    return [int(ox + a.x + a.width / 2),
                            int(oy + a.y + a.height / 2)]
                a = w.get_allocation()
                return [int(ox + rel[0] + a.width / 2),
                        int(oy + rel[1] + a.height / 2)]
            page = self.stack.get_visible_child_name() or "conversation"
            if page == "conversation":
                for lid, panel in self.panels.items():
                    head = self.ctrl.station_heads.get(lid)
                    if head is not None and head.get_mapped():
                        # round controls attached to the locked head; the
                        # legacy key keeps the QA readers working
                        out[f"{lid}.channel"] = centre(head.btn_channel)
                        out[f"{lid}.chan_btn"] = out[f"{lid}.channel"]
                        out[f"{lid}.ptt"] = centre(head.btn_ptt)
                        out[f"{lid}.gear"] = centre(head.btn_gear)
                    both_btn = self.head_mode_btns["both"]
                    if self._off_lane == lid and both_btn.get_mapped():
                        out[f"{lid}.show_second"] = centre(both_btn)
                    out[f"{lid}.entry"] = centre(panel.entry)
                    out[f"{lid}.send"] = centre(panel.send_btn)
                    if panel.anyway_btn.get_mapped():
                        out[f"{lid}.send_anyway"] = centre(panel.anyway_btn)
                    out[f"{lid}.transcript"] = centre(panel.transcript)
                    out[f"{lid}.status"] = centre(panel.status_lbl)
                    if panel.pane_combo.get_mapped():
                        out[f"{lid}.pane_combo"] = centre(panel.pane_combo)
                    out[f"{lid}.all_sessions_chk"] = centre(panel.all_sessions_chk)
            else:
                out.update({
                    "second_chk": centre(self.second_chk),
                    "in_combo": centre(self.in_combo), "out_combo": centre(self.out_combo),
                    "auto_mic_btn": centre(self.auto_mic_btn),
                    "mic_test_btn": centre(self.mic_lbl),
                    "test_input_chk": centre(self.test_input_chk),
                    "backend_combo": centre(self.backend_combo),
                    "model_combo": centre(self.model_combo),
                    "local_status": centre(self.local_status),
                    "hk_ptt_accel": centre(self.hk_rows["ptt"]["accel"]),
                    "hk_ptt_apply": centre(self.hk_rows["ptt"]["apply"]),
                    "speak_test_btn": centre(self.speak_test_btn),
                    "follow_chk": centre(self.follow_chk),
                    "early_chk": centre(self.early_chk),
                    "vad_combo": centre(self.vad_combo),
                    "outcome_lbl": centre(self.outcome_lbl),
                    "theme_combo": centre(self.theme_combo),
                    "bg_combo": centre(self.bg_combo),
                    "settings_bg_upload": centre(self.settings_bg_upload_btn),
                })
            out = {k: v for k, v in out.items() if v is not None}
            if self.mic_bar.get_mapped():
                out["mic_bar"] = centre(self.mic_bar)
            if self.out_bar.get_mapped():
                out["out_bar"] = centre(self.out_bar)
                if self.out_auto_btn.get_mapped():
                    out["out_auto_btn"] = centre(self.out_auto_btn)
            # publish only what a click can actually reach: mapped and inside the
            # window's client area (a widget scrolled below the fold is omitted)
            ww, wh = self.get_allocated_width(), self.get_allocated_height()
            for key in [k for k, v in out.items() if isinstance(v, list)]:
                x, y = out[key]
                if not (ox <= x < ox + ww and oy <= y < oy + wh):
                    out.pop(key)
            for b in self.switch.get_children():
                lab = b.get_label() or ""
                if not lab and isinstance(b.get_child(), Gtk.Label):
                    lab = b.get_child().get_text()
                lab = lab.lower()
                if lab:
                    out[f"tab_{lab}"] = centre(b)
            for key, w in (("header_theme_combo", "hdr_theme_combo"),
                           ("header_bg_combo", "hdr_bg_combo"),
                           ("header_bg_upload", "hdr_bg_upload_btn")):
                w = getattr(self, w, None)
                if w is not None and w.get_mapped():
                    out[key] = centre(w)
            out.update({
                "mute_chk": centre(self.mute_chk),
                "back_btn": centre(self.back_btn),
                "quit_btn": centre(self.quit_btn),
                "_page": page,
                "_window": [ox, oy, self.get_allocated_width(),
                            self.get_allocated_height()],
                "_origin": getattr(self, "_origin_report", {}),
            })
        except Exception:
            log.debug("control map failed", exc_info=True)
        return out

    def _log_control_map(self):
        self._map_publish_source = 0
        if self._visible:
            try:
                m = self.control_map()
                if not m:
                    return False
                signature = station_map_signature(m)
                force = self._map_force_pending
                self._map_force_pending = False
                dirty = self._map_dirty
                if signature == self._last_map_signature and not force and not dirty:
                    return False
                m["__map"] = {
                    "wall_time": time.time(),
                    "monotonic_time": time.monotonic(),
                    "pid": os.getpid(),
                    "window_xid": self._station_window_xid(),
                    "generation": self._map_generation,
                }
                self._last_map_signature = signature
                log.info("[station-map] %s", json.dumps(m, sort_keys=True))
                self._map_dirty = False
            except Exception:
                pass
        return False

    def audit_minimum_width(self) -> dict:
        """Log loudly if the content outgrows the window it promises to fit.
        Cheap enough to run after device refreshes: it is the tripwire for the
        round-#5 defect (a 1385 px minimum on a 1280 px desktop)."""
        min_w = 0
        try:
            min_w = int(self.get_preferred_width()[0])
        except Exception:
            return {"min_width": min_w, "checked": False}
        limit = 1180
        if min_w > limit:
            log.warning("[station-fit] minimum content width %d px exceeds the "
                        "%d px the Station promises to fit - layout regression",
                        min_w, limit)
        else:
            log.info("[station-fit] minimum content width %d px (limit %d)",
                     min_w, limit)
        return {"min_width": min_w, "limit": limit, "ok": min_w <= limit,
                "checked": True}

    def _on_configure(self, _w, event):
        """Reflow while keeping the window's on-screen width stable.
        Gtk.Box.set_orientation() makes the container ask for a different size,
        and until the new allocation lands GTK reports the TRANSITIONAL width
        (707 px in SU's reproduction while the window sat at 1120), so the
        decision has to be taken from the X configure event and be sticky for a
        beat - otherwise it flips back on its own transition and oscillates."""
        try:
            wide = int(getattr(event, "width", 0) or 0)
            if wide > 0:
                self._last_conf_w = wide
            elif getattr(self, "_last_conf_w", 0):
                wide = self._last_conf_w
        except Exception:
            return False
        if wide:
            self.relayout_for_width(wide)
        tall = int(getattr(event, "height", 0) or 0)
        if tall and abs(tall - getattr(self, "_decided_h", -1)) > 40:
            self._decided_h = tall
            self._size_heads(wide or self.get_allocated_width(), tall)
        self._schedule_control_map(delay_ms=150)
        return False

    def relayout_for_width(self, width: int) -> bool:
        """Pick the layout for a TARGET width and return whether it changed.
        Called both from configure-event (the user dragged the window) and
        directly after a programmatic resize: a window whose content cannot
        shrink reports its OLD width in the configure event, so waiting for the
        event would deadlock the reflow - exactly the round-#5 failure mode."""
        try:
            width = int(width)
        except Exception:
            return False
        if width <= 0:
            return False
        if abs(width - getattr(self, "_decided_w", -1)) <= 40:
            return False
        self._decided_w = width
        want_stacked = width < _ReflowBox.BREAK_PX
        if want_stacked == self._stacked:
            self._size_heads(width)
            return False
        self._stacked = want_stacked
        self._size_heads(width)
        try:
            self.cols.set_stacked(want_stacked)
            self.queue_resize()
        except Exception:
            log.debug("reflow failed", exc_info=True)
        log.info("[station-reflow] width %d px -> %s",
                 width, "stacked" if want_stacked else "side-by-side")
        self._schedule_control_map(delay_ms=150)
        return True

    def layout_state(self) -> dict:
        """What the layout actually did - read by the QA fit proof so the claim
        is measured, never asserted."""
        return {"stacked": bool(self._stacked),
                "break_px": _ReflowBox.BREAK_PX,
                "cols_orientation": int(self.cols.get_orientation()),
                "min_content_width": int(self.get_preferred_width()[0]),
                "allocated_width": int(self.get_allocated_width()),
                "allocated_height": int(self.get_allocated_height())}

    def _fit_to_workarea(self):
        """The window must be fully reachable on an ordinary desktop (card §5):
        size it to the monitor work area and move it inside, so no bottom
        section (hotkeys/placement) ever falls off the screen edge."""
        try:
            win = self.get_window()
            disp = self.get_display()
            mon = (disp.get_monitor_at_window(win) if win is not None and
                   disp.get_n_monitors() else None) or (
                disp.get_monitor(0) if disp.get_n_monitors() else None)
            if mon is None:
                return
            wa = mon.get_workarea()
            # never ask for more than the work area holds, and let the floor
            # follow the screen so a 1280x800 desktop can host the window whole
            floor_w = min(self._min_w, max(360, int(wa.width) - 40))
            floor_h = min(self._min_h, max(320, int(wa.height) - 60))
            self.set_size_request(floor_w, floor_h)
            want_w = min(1120, max(floor_w, min(int(wa.width * 0.80), int(wa.width) - 20)))
            want_h = min(760, max(floor_h, min(int(wa.height * 0.90), int(wa.height) - 40)))
            self.resize(want_w, want_h)
            self._decided_h = want_h
            self.relayout_for_width(want_w)
            self._size_heads(want_w, want_h)
            self.move(int(wa.x + max(0, (wa.width - want_w) / 2 - wa.width * 0.06)),
                      int(wa.y + max(0, (wa.height - want_h) / 2)))
        except Exception:
            log.debug("station fit-to-workarea failed", exc_info=True)

    def _on_window_state(self, _w, event):
        """Minimize keeps Station mode (taskbar-recoverable); it never maps the
        floaters, so no second presentation appears behind the operator's back."""
        try:
            self._iconified = bool(event.new_window_state & Gdk.WindowState.ICONIFIED)
        except Exception:
            self._iconified = False
        self.ctrl.publish_presentation()
        return False

    def on_transcript_changed(self, lane_id=None):
        """Called on the GTK thread whenever the shared model moved."""
        if not self._visible:
            return
        if lane_id and lane_id in self.panels:
            self.panels[lane_id].render()
        else:
            for p in self.panels.values():
                p.render()

    def on_lane_state(self, lane_id=None):
        for lid, panel in self.panels.items():
            lane = self.ctrl.lanes[lid]
            panel.set_status(lane.status)
            # the feed may select/discover the session after the Station opened
            if (self._visible and lid == "cli" and lane.pane_id
                    and panel.pane_combo.get_active_id() != lane.pane_id):
                panel.apply_settings()
        if self.mute_chk.get_active() != bool(self.cfg["audio"].get("mute_all")):
            self.mute_chk.set_active(bool(self.cfg["audio"].get("mute_all")))

    def note_you_said(self, lane_id, text):
        # record through the shared model so a hidden Station keeps it too
        self.ctrl.note_you_said(lane_id, text)

    def note_reply_from(self, lane_id, d):
        self.ctrl.note_reply_from(lane_id, d)

    def note_reply(self, lane_id, text):
        """Spoken echo. If the final answer is already on screen as this turn's
        reply entry, the model marks it spoken instead of duplicating the line
        (once shown + once spoken)."""
        self.ctrl.note_spoken(lane_id, text)

    # ------------------------------------------------------------------ ops
    def on_autostart_toggled(self, btn):
        try:
            from . import autostart as _as
            msg = _as.set_autostart(bool(btn.get_active()))
            self.cfg["ui"]["autostart"] = bool(btn.get_active())
            self.cfg.save()
            self.svc_lbl.set_text(msg)
        except Exception as e:
            self.svc_lbl.set_text(f"autostart toggle failed: {e}")

    def on_restart_heads(self):
        """`bin/heads restart` in its own session: it SIGTERMs this process (the staged clean
        quit), waits for the instance lock, then starts the repo's code in the same mode."""
        try:
            from . import autostart as _as
            subprocess.Popen([_as.LAUNCHER, "restart"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, close_fds=True)
            log.info("restart requested from the Station (%s restart)", _as.LAUNCHER)
            self.svc_lbl.set_text("restarting the heads…")
        except Exception as e:
            self.svc_lbl.set_text(f"restart failed: {e}")

    # ------------------------------------------------------------ appearance
    def _appearance_combo(self, key: str, table: dict, label_field: str, active: str):
        """A Template / BG combo; header and Settings each own one per key and
        apply_appearance keeps them showing the same choice."""
        combo = Gtk.ComboBoxText()
        for k, item in table.items():
            combo.append(k, item[label_field])
        combo.set_active_id(active)
        combo.connect("changed", self._on_appearance_combo, key)
        return combo

    def _on_appearance_combo(self, combo, key: str):
        if self._syncing_appearance:
            return
        value = combo.get_active_id()
        if (key == "background" and value == "custom"
                and not themes.background_path("custom", "",
                                               self.cfg["ui"].get("custom_background", ""))):
            # nothing uploaded yet: ask for the image instead of showing an
            # empty veil; the combos stay on the current scene until one is chosen
            self._sync_appearance_combos()
            self.on_pick_custom_background()
            return
        self._set_appearance(key, value)

    def _set_appearance(self, key: str, value: str):
        if not value or self.cfg["ui"].get(key) == value:
            return
        self.cfg["ui"][key] = value
        self.cfg.save()
        self.apply_appearance()

    def _sync_appearance_combos(self):
        """Header and Settings combos show the saved choice (no feedback loop)."""
        theme, bg = themes.theme_key(self.cfg), themes.background_key(self.cfg)
        self._syncing_appearance = True
        try:
            for name, value in (("hdr_theme_combo", theme), ("theme_combo", theme),
                                ("hdr_bg_combo", bg), ("bg_combo", bg)):
                combo = getattr(self, name, None)
                if combo is not None and combo.get_active_id() != value:
                    combo.set_active_id(value)
        finally:
            self._syncing_appearance = False

    def _show_bg_note(self, error: str = ""):
        note = getattr(self, "bg_note", None)
        if note is None:
            return
        custom = self.cfg["ui"].get("custom_background", "")
        if error:
            note.set_text(f"⚠ {error}")
        elif custom and os.path.isfile(custom):
            note.set_text(f"Custom image: {custom}")
        else:
            note.set_text("No custom image yet: “Choose custom image…” (or 📥 Image in "
                          "the header) copies one into ~/.config/desktop_head/backgrounds/.")

    def apply_appearance(self):
        """Re-skin the open Station from Appearance (no restart): GTK CSS,
        both lanes' chat pages, and every Template / BG combo."""
        from .station_head import install_station_css
        theme = themes.theme_key(self.cfg)
        install_station_css(theme, themes.background_key(self.cfg),
                            self.cfg["ui"].get("custom_background", ""))
        for panel in self.panels.values():
            if panel.chat is not None:
                panel.chat.set_theme(theme)
        self._sync_appearance_combos()
        self._show_bg_note()

    def install_custom_background(self, src_path: str) -> str:
        """Store an operator-picked image (config.store_custom_background) and
        show it as the "custom" background. Returns the stored path."""
        from .config import store_custom_background
        dst = store_custom_background(src_path)
        self.cfg["ui"]["custom_background"] = dst
        self.cfg["ui"]["background"] = "custom"
        self.cfg.save()
        log.info("custom background installed: %s -> %s", src_path, dst)
        self.apply_appearance()
        return dst

    def on_pick_custom_background(self, *_args):
        """📥 Image / Choose custom image…: a native file chooser (non-blocking)."""
        chooser = Gtk.FileChooserNative.new("Select Background Image", self,
                                            Gtk.FileChooserAction.OPEN, "Select", "Cancel")
        flt = Gtk.FileFilter()
        flt.set_name("Images (PNG, JPG, WEBP)")
        for ext in ("png", "jpg", "jpeg", "webp"):
            flt.add_pattern(f"*.{ext}")
            flt.add_pattern(f"*.{ext.upper()}")
        chooser.add_filter(flt)
        chooser.set_modal(True)
        chooser.connect("response", self._on_custom_background_response)
        self._bg_chooser = chooser      # a native dialog must outlive this call
        chooser.show()

    def _on_custom_background_response(self, chooser, response):
        filename = chooser.get_filename() if response == Gtk.ResponseType.ACCEPT else None
        chooser.destroy()
        self._bg_chooser = None
        if not filename:
            return
        try:
            self.install_custom_background(filename)
        except (OSError, ValueError) as e:
            log.warning("custom background refused: %s", e)
            self._show_bg_note(str(e))

    def on_first_toggled(self, btn):
        self._toggle_lane("cli", btn)

    def on_second_toggled(self, btn):
        self._toggle_lane("local_llm", btn)

    def _toggle_lane(self, lane_id: str, btn):
        other = "local_llm" if lane_id == "cli" else "cli"
        if not btn.get_active() and not self.ctrl._lane_visible(other):
            # the last head is never switched off from here (closing the last
            # floating head is what quits); keep the box ticked
            btn.handler_block_by_func(self.on_first_toggled if lane_id == "cli"
                                      else self.on_second_toggled)
            btn.set_active(True)
            btn.handler_unblock_by_func(self.on_first_toggled if lane_id == "cli"
                                        else self.on_second_toggled)
            return
        self.ctrl.set_lane_visible(lane_id, btn.get_active())

    def _on_head_mode(self, btn, key: str):
        if self._syncing_head_mode or not btn.get_active():
            return
        want = {"cli": {"cli": True, "local_llm": False},
                "both": {"cli": True, "local_llm": True},
                "local_llm": {"cli": False, "local_llm": True}}[key]
        # show before hide, so there is never a moment with no head at all
        for lid in ("cli", "local_llm"):
            if want[lid]:
                self.ctrl.set_lane_visible(lid, True)
        for lid in ("cli", "local_llm"):
            if not want[lid]:
                self.ctrl.set_lane_visible(lid, False)

    def _sync_head_mode(self):
        cli, llm = self.ctrl._lane_visible("cli"), self.ctrl._lane_visible("local_llm")
        key = "both" if (cli and llm) else ("cli" if cli else "local_llm")
        b = self.head_mode_btns.get(key)
        if b is not None and not b.get_active():
            self._syncing_head_mode = True
            try:
                b.set_active(True)
            finally:
                self._syncing_head_mode = False

    def on_playback_test(self, *_):
        if not self.ctrl.audio:
            return
        lane = self.ctrl.last_lane_touched or "cli"
        out = self.ctrl.audio.test_playback(lane) or {}
        self.mic_lbl.set_text(
            f"speaker test → {out.get('label') or out.get('device') or 'no output'}"
            + ("" if out.get("playable") else f" — {out.get('reason')}"))
        since, polls = time.time(), {"n": 0}

        def show_outcome():
            polls["n"] += 1
            rec = (getattr(self.ctrl.audio, "last_outcome", {}) or {}).get(lane) or {}
            if rec.get("source") != "test" or float(rec.get("at") or 0) < since - 0.5:
                return polls["n"] < 40          # keep waiting (up to 20 s)
            where = rec.get("output_effective") or rec.get("output_requested") or "?"
            self.mic_lbl.set_text(
                (f"speaker test played on {rec.get('output_label') or where} "
                 f"(sound server: {where}) — did you hear it?")
                if rec.get("outcome") == "played" else
                f"speaker test: {rec.get('outcome')} — {rec.get('reason')}")
            return False
        GLib.timeout_add(500, show_outcome)

    def on_mic_test(self, *_):
        if not self.ctrl.audio:
            return
        blocked = self.ctrl.audio.input_block_reason()
        if blocked:
            self.mic_lbl.set_text("mic test refused — " + blocked[:150])
            self._update_mic_bar()
            return
        self.mic_lbl.set_text("recording 1.2 s — speak now…")

        def run():
            res = self.ctrl.audio.test_mic_level(
                self.ctrl.last_lane_touched or "cli")
            GLib.idle_add(self._mic_result, res)
            return False
        import threading
        threading.Thread(target=run, daemon=True).start()

    def _mic_result(self, res):
        if res.get("err"):
            self.mic_lbl.set_text(f"mic error: {res['err'][:70]}")
        else:
            peak = res.get("peak", 0.0)
            truth = self.mic_truth()
            who = truth.get("label") or "the selected input"
            if res.get("no_signal") and peak <= float(
                    self.cfg["audio"].get("vad_on_rms", 0.02)):
                self.mic_lbl.set_text(
                    f"peak {peak:.3f} — NO SIGNAL from {who}: nothing will be heard. "
                    "Pick another input or plug a microphone in")
            elif peak > 0.01:
                self.mic_lbl.set_text(f"peak {peak:.3f} on {who} — OK, it is live")
            else:
                self.mic_lbl.set_text(f"peak {peak:.3f} — TOO QUIET (check device/mute)")
        self._update_mic_bar()
        return False

    def _tick_level(self):
        if self._visible and self.ctrl.audio:
            self.level.set_value(min(1.0, self.ctrl.audio.levels["input"] * 6))
        return True

    def _on_early_toggled(self, btn):
        self.cfg["audio"]["early_end"] = bool(btn.get_active())
        self.cfg.save()

    def _on_follow_toggled(self, btn):
        self.cfg["audio"]["follow_terminal"] = bool(btn.get_active())
        self.cfg.save()

    def _update_outcome_label(self):
        """Settings → Voice: what happened to the latest speech attempt, with
        its turn, output and cause (card A1 diagnostics in plain words)."""
        recs = (getattr(self.ctrl.audio, "last_outcome", None) or {}) if self.ctrl.audio else {}
        rec = recs.get(self.ctrl.last_lane_touched or "cli") or recs.get("cli") or {}
        if not rec:
            text = "nothing spoken yet"
        else:
            when = time.strftime("%H:%M:%S", time.localtime(float(rec.get("at") or 0)))
            where = rec.get("output_label") or rec.get("output_requested") or "?"
            eff = rec.get("output_effective")
            text = (f"{when} · {rec.get('outcome')}"
                    + (f" · turn {rec.get('turn')}" if rec.get("turn") else "")
                    + f" · {rec.get('engine') or '?'} / {rec.get('voice') or '?'}"
                    + f" · speaker {where}"
                    + (f" (sound server: {eff})" if eff and eff != rec.get("output_requested")
                       else "")
                    + (f" — {rec.get('reason')}" if rec.get("reason") else ""))
        if self.outcome_lbl.get_text() != text:
            self.outcome_lbl.set_text(text)

    def on_vad_changed(self, combo):
        if getattr(self, "_syncing_voice", False):
            return
        v = combo.get_active_id()
        if v:
            self._save_speech({"silence_ms": int(v)})

    def on_utterance_changed(self, combo):
        v = combo.get_active_id()
        if v:
            self.cfg["audio"]["max_utterance_s"] = int(v)
            self.cfg.save()

    def on_test_input_toggled(self, btn):
        self.cfg["audio"]["allow_test_input"] = bool(btn.get_active())
        self.cfg.save()
        if self.ctrl.audio:
            self.ctrl.audio.refresh_devices()
            self.ctrl.audio.input_selection_changed()
        self._fill_devices(force=True)
        self._update_mic_bar()

    # --------------------------------------------------------------- devices
    def mic_truth(self) -> dict:
        if not self.ctrl.audio:
            return {"state": "", "usable": False, "label": "", "reason":
                    "audio engine not running"}
        try:
            t = self.ctrl.audio.input_truth()
        except Exception as e:
            return {"state": "error", "usable": False, "label": "", "reason": str(e)}
        self._mic_cache = t
        return t

    def _update_mic_bar(self):
        """Microphone truth banner: hidden while a real microphone is fine,
        otherwise one readable sentence saying what is wrong and where to fix it."""
        t = self.mic_truth()
        state = t.get("state") or ""
        label = GLib.markup_escape_text(t.get("label") or "(no device)")
        reason = GLib.markup_escape_text(t.get("reason") or "")
        ctx = self.mic_bar.get_style_context()
        for c in ("warn", "info"):
            ctx.remove_class(c)
        bad, warn = "#ff6b6b", "#ffb454"
        show = True
        sig = t.get("signal") or {}
        if state == "ok":
            problem = mic_problem(t)
            if problem:
                ctx.add_class("warn")
                self._mic_markup(
                    f"<span foreground='{warn}'><b>{GLib.markup_escape_text(problem[0])}"
                    f"</b></span> — {GLib.markup_escape_text(problem[1])}")
            else:
                # quiet PCM is healthy listening (card B): no banner
                show = False
                self._mic_markup(f"🎤 {label}")
        elif state == "test_input":
            self._mic_markup(
                f"🧪 <span foreground='{bad}'><b>TEST INPUT in use:</b></span> "
                f"<b>{label}</b> records <b>computer playback, not your voice</b>. "
                "Turn off “Allow advanced test input” in Settings and pick a "
                "microphone for normal use.")
        elif state == "unavailable":
            self._mic_markup(
                f"<span foreground='{bad}'><b>🎤 Microphone unavailable:</b></span> "
                + reason + " — pick another input in Settings (nothing is being recorded).")
        elif state == "no_input":
            self._mic_markup(
                f"<span foreground='{bad}'><b>🎤 No audio input found.</b></span> "
                "HologramChat will not guess a device: plug in a microphone, then "
                "press Re-scan devices in Settings.")
        else:
            ctx.add_class("warn")
            self._mic_markup(
                f"<span foreground='{warn}'><b>🎤 Choose a microphone:</b></span> "
                + (reason or "no usable input is selected")
                + " — open Settings → Microphone. This app never changes the system "
                  "default or PipeWire settings to hide it.")
        if self.mic_bar.get_visible() != show:
            self.mic_bar.set_visible(show)

    def _update_out_bar(self, out: dict):
        """Speaker truth banner: hidden while the output plays; otherwise what
        is wrong, and the explicit choices (never a silent redirect)."""
        show = bool(out) and not out.get("playable")
        if show:
            text = (f"🔈 Speaker {str(out.get('state') or '').replace('_', ' ')}: "
                    f"{out.get('reason') or ''}")
            if self.out_lbl.get_text() != text:
                self.out_lbl.set_text(text)
            pinned = out.get("mode") == "pinned"
            if self.out_auto_btn.get_visible() != pinned:
                self.out_auto_btn.set_visible(pinned)
            self.out_settings_btn.set_visible(True)
            self.out_lbl.set_visible(True)
        if self.out_bar.get_visible() != show:
            self.out_bar.set_visible(show)

    def _use_auto_output(self, *_):
        """The recovery choice for a missing pinned speaker — explicit, by the
        operator: switch to Automatic (follows the system default)."""
        self.cfg["audio"]["output_device"] = ""
        self.cfg["audio"]["output_label"] = ""
        self.cfg.save()
        if self.ctrl.audio:
            self.ctrl.audio.player.device = self.ctrl.audio._output_device()
            self.ctrl.audio.resume_held_speech()
        self._fill_devices()
        self._update_mic_bar()
        self._refresh()

    def _mic_markup(self, markup: str):
        if getattr(self, "_mic_markup_last", None) != markup:
            self._mic_markup_last = markup
            self.mic_bar.set_markup(markup)

    def _fill_devices(self, force: bool = False):
        audio = self.ctrl.audio
        if not audio:
            return
        if force:
            try:
                audio.refresh_devices()
            except Exception:
                log.debug("device refresh failed", exc_info=True)
        t = self.mic_truth()
        self._updating_devices = True
        try:
            self.in_combo.remove_all()
            dflt = self.cfg["audio"].get("input_device") or ""
            def friendly_default(rows, raw):
                for r in rows or []:
                    if r.get("is_default") or r.get("name") == raw:
                        return r.get("friendly") or raw
                return raw or "none"
            auto_now = (t.get("label") if (not dflt and t.get("usable")) else "")
            self.in_combo.append("", "Automatic — plugged-in mic, else Bluetooth headset mic, else virtual"
                                     + (f" (now: {auto_now})" if auto_now else
                                        " (none plugged in)" if not dflt else ""))
            for r in t.get("rows") or []:
                tag = {"microphone": "🎙 mic", "line-in": "🎚 line",
                       "speaker-monitor": "🔊 monitor", "loopback": "🔁 loopback",
                       "virtual": "◌ virtual"}.get(r["kind"], "◌ " + r["kind"])
                note = "" if r["connected"] else " (nothing connected)"
                star = " ★" if r["is_default"] else ""
                self.in_combo.append(r["name"], f"{tag} · {r['friendly']}{note}{star}")
            # "" = Automatic stays selected as Automatic; a pinned choice shows itself
            self.in_combo.set_active_id(dflt if dflt else "")

            self.out_combo.remove_all()
            osel = self.cfg["audio"].get("output_device") or ""
            dflt_row = next((r for r in t.get("out_rows") or []
                             if r.get("name") == t.get("default_sink")), None)
            self.out_combo.append("", "Automatic — follows the system default (now: "
                                      + ((dflt_row or {}).get("label")
                                         or t.get("default_sink") or "none") + ")")
            names = set()
            for r in t.get("out_rows") or []:
                names.add(r["name"])
                bits = [r.get("label") or r["friendly"]]
                if r.get("is_default"):
                    bits.append("· system default now")
                if r.get("muted"):
                    bits.append("· MUTED")
                elif r.get("volume_pct") == 0:
                    bits.append("· volume 0 %")
                self.out_combo.append(r["name"], " ".join(bits))
            out = t.get("output") or {}
            if osel and osel not in names:
                # the pinned speaker is gone: show it AS gone, never as default
                self.out_combo.append(osel, f"✗ {out.get('label') or osel} · not connected")
            self.out_combo.set_active_id(osel if osel else "")
        finally:
            self._updating_devices = False

    def _dev_changed_in(self, combo):
        if self._updating_devices:
            return
        dev = combo.get_active_id() or ""
        self.cfg["audio"]["input_device"] = dev
        rows = {r["name"]: r for r in (self.mic_truth().get("rows") or [])}
        self.cfg["audio"]["input_label"] = (rows.get(dev) or {}).get("friendly", "")
        self.cfg.save()
        if self.ctrl.audio:
            self.ctrl.audio.refresh_devices()
            self.ctrl.audio.input_selection_changed()
        self._fill_devices()
        self._update_mic_bar()
        t = self.mic_truth()
        self.panels[self.ctrl.last_lane_touched or "cli"].set_status(
            self.ctrl.lanes[self.ctrl.last_lane_touched or "cli"].status)
        if not t.get("usable"):
            self.ctrl.note_error_line(self.ctrl.last_lane_touched or "cli",
                                      "microphone-setup", t.get("reason") or "")

    def _dev_changed_out(self, combo):
        if self._updating_devices:
            return
        dev = combo.get_active_id() or ""
        rows = {r["name"]: r for r in (self.mic_truth().get("out_rows") or [])}
        if dev and dev not in rows and dev == (self.cfg["audio"].get("output_device") or ""):
            return          # re-selecting the missing pin is not a new choice
        self.cfg["audio"]["output_device"] = dev
        # the label is the DEVICE name only — "· system default" was true only
        # at the moment of saving and later claimed default truth it never had
        from .devices import strip_default_suffix
        row = rows.get(dev) or {}
        self.cfg["audio"]["output_label"] = strip_default_suffix(
            row.get("label") or row.get("friendly", ""))
        self.cfg.save()
        if self.ctrl.audio:
            self.ctrl.audio.player.device = self.ctrl.audio._output_device()
            self.ctrl.audio.resume_held_speech()
        self._update_mic_bar()
        self._refresh()

    def _reset_input_default(self):
        self.cfg["audio"]["input_device"] = ""
        self.cfg.save()
        if self.ctrl.audio:
            self.ctrl.audio.refresh_devices()
            self.ctrl.audio.input_selection_changed()
        self._fill_devices()
        self._update_mic_bar()

    # --------------------------------------------------- local model (card §3)
    def local_info(self, refresh: bool = False) -> dict:
        if refresh or not self._local_cache:
            try:
                self._local_cache = backends.resolve(
                    router_base=self.cfg.get("router_base"),
                    observatory_base=self.cfg.get("observatory_base"),
                    local=self.cfg["local"])
            except Exception as e:
                self._local_cache = {"ready": False, "reason": str(e),
                                     "display": f"local model check failed: {e}",
                                     "router": {}, "lab": {}}
        return self._local_cache

    def _fill_local_models(self):
        info = self.local_info(refresh=True)
        r = info.get("router") or {}
        self._updating_devices = True
        try:
            self.model_combo.remove_all()
            self.model_combo.append("", "— active route (whatever is running) —")
            for m in r.get("models") or []:
                if m["id"] == "default":
                    continue
                state = m["state"]
                if state not in ("running", "stopped", "model_missing", "route",
                                 "active-alias"):
                    state = "route" if not m.get("title") else state
                mark = {"running": "● running", "stopped": "○ stopped",
                        "model_missing": "✗ not installed"}.get(state, "· " + state)
                self.model_combo.append(m["id"],
                                        f"{mark} · {m['id']}"
                                        + (f" · {m['title']}" if m["title"] else ""))
            want = self.cfg["local"].get("model") or ""
            self.model_combo.set_active_id(want if want else "")
        finally:
            self._updating_devices = False

    def _update_local_label(self):
        info = self.local_info()
        r = dict(info.get("router") or {})
        l = dict(info.get("lab") or {})
        if not l.get("ok"):
            # resolve() only pings the Lab for the backends it will consider;
            # the STATUS line must still tell the truth about both services
            l = backends.lab_ping(self.cfg.get("observatory_base") or "")
        running = r.get("running") or []
        # One sentence per fact, no juxtaposition: the AU flagged that
        # "Lab not running (status 200)" printed beside an active route read as
        # a contradiction. Say what the head WILL use, then what is unavailable.
        if info.get("ready"):
            head = (f"<b>Second head answers from:</b> "
                    + GLib.markup_escape_text(info.get("display") or ""))
        else:
            head = ("<span foreground='#ff2d2d'><b>Second head has no model:</b></span> "
                    + GLib.markup_escape_text(info.get("reason")
                                              or "no local backend ready")
                    + " — it stays silent and says so; no cloud model is ever "
                      "substituted")
        svc = []
        if r.get("ok"):
            svc.append("local router reachable · "
                       + (f"running: {', '.join(running)}" if running
                          else "no model running right now")
                       + (f" · active: {r.get('active')}" if r.get("active") else ""))
        else:
            svc.append("local router unreachable ("
                       + str(r.get("error") or "no answer") + ")")
        svc.append("Lab bake " + ("ready" if l.get("ready") else
                                  "not started (pick Lab only after starting a "
                                  "model on the Lab page)"))
        self.local_status.set_markup(head + "\n<span size='small' foreground='#9fb0c8'>"
                                     + GLib.markup_escape_text(" · ".join(svc))
                                     + "</span>")
        self.panels["local_llm"].set_status(self.ctrl.lanes["local_llm"].status)
        _set_text(self.panels["local_llm"].local_lbl,
                  info.get("display") if info.get("ready")
                  else "no local model ready — " + (info.get("reason") or "see Settings"))

    def on_backend_changed(self, combo):
        if self._updating_devices:
            return
        self.cfg["local"]["backend"] = combo.get_active_id() or "auto"
        self.cfg.save()
        self._fill_local_models()
        self._update_local_label()

    def on_model_changed(self, combo):
        if self._updating_devices:
            return
        self.cfg["local"]["model"] = combo.get_active_id() or ""
        self.cfg.save()
        self._update_local_label()
        lane = self.ctrl.lanes.get("local_llm")
        if lane is not None:
            info = self.local_info()
            lane.engine = info.get("display") or ""

    def spawn_agent(self, kind: str, lane_id: str):
        if not self.client:
            return
        ok, pane = self.client.spawn_pane(kind)
        if ok and pane.get("pane_id"):
            self._attach_spawned(lane_id, pane["pane_id"], kind)
        else:
            self.ctrl.note_station_line(lane_id, f"spawn {kind} failed")

    # ------------------------------------------------------------ spawn menu
    def _build_spawn_menu(self):
        """"＋ Spawn ▾" — the browser HologramChat's whole spawn row (every agent
        in its order and tint, the Lab-gated local model and the shared Thinking
        toggle) in a popover. A spawned pane is talked to in the coding-agent lane."""
        mb = Gtk.MenuButton()
        mb_lbl = Gtk.Label(label="＋ Spawn ▾")
        mb.add(mb_lbl)
        _hc(mb, "hc-btn", "primary", "hc-spawn-menu")
        mb.set_tooltip_text("Start a new agent session (Claude, Codex, …) or the local model")
        pop = Gtk.Popover.new(mb)
        _hc(pop, "hc-spawn-pop")
        mb.set_popover(pop)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=12)
        head = Gtk.Label(label="Spawn — the new session opens in the coding-agent lane",
                         xalign=0)
        _hc(head, "hc-spawn-label")
        box.pack_start(head, False, False, 0)
        grid = Gtk.Grid(column_spacing=6, row_spacing=6, column_homogeneous=True)
        self.spawn_btns = {}
        for i, (kind, text) in enumerate(SPAWN_AGENTS):
            b = Gtk.Button()
            lab = Gtk.Label()
            lab.set_markup(text)
            b.add(lab)
            _hc(b, "hc-spawn", f"agent-{kind}")
            b.set_tooltip_text(SPAWN_TIPS.get(kind, f"open a new {kind} pane and talk to it here"))
            b.connect("clicked", lambda _b, k=kind: (pop.popdown(), self.spawn_agent(k, "cli")))
            grid.attach(b, i % 4, i // 4, 1, 1)
            self.spawn_btns[kind] = b
        box.pack_start(grid, False, False, 0)
        box.pack_start(Gtk.Separator(), False, False, 2)
        row = Gtk.Box(spacing=6)
        self.local_spawn_btn = Gtk.Button()
        self.local_spawn_lbl = Gtk.Label()
        self.local_spawn_lbl.set_markup("🧠 + Local <span size='small'>…</span>")
        self.local_spawn_btn.add(self.local_spawn_lbl)
        _hc(self.local_spawn_btn, "hc-spawn", "agent-local")
        self.local_spawn_btn.set_sensitive(False)
        self.local_spawn_btn.set_tooltip_text("start a model on the LAB page first")
        self.local_spawn_btn.connect("clicked", lambda *_: (pop.popdown(), self.spawn_local()))
        row.pack_start(self.local_spawn_btn, True, True, 0)
        self.think_btn = Gtk.Button()
        self.think_lbl = Gtk.Label()
        self.think_lbl.set_markup("🧠 Thinking <b>…</b>")
        self.think_btn.add(self.think_lbl)
        _hc(self.think_btn, "hc-spawn", "hc-think")
        self.think_btn.set_sensitive(False)
        self.think_btn.set_tooltip_text("model reasoning — relaunches the loaded model (~1s) "
                                        "so replies come with/without thinking")
        self.think_btn.connect("clicked", lambda *_: self.toggle_thinking())
        row.pack_start(self.think_btn, False, False, 0)
        box.pack_start(row, False, False, 0)
        box.show_all()
        pop.add(box)
        # opening the menu refreshes the Lab state right away
        pop.connect("show", lambda *_: self._poll_lab())
        self.spawn_strip = box
        return mb

    # ------------------------------------------------- local model (LLM Lab)
    def _combo_open(self) -> bool:
        for c in (self.tts_combo, self.stt_combo, self.vad_combo):
            try:
                if c.get_property("popup-shown"):
                    return True
            except Exception:
                pass
        return False

    def _poll_lab(self):
        """Lab readiness for the "+ Local" and Thinking buttons, off the GTK
        thread (a slow Observatory must never stall the Station)."""
        if not self._visible or self._lab_busy or not self.client:
            return True
        self._lab_busy = True

        def work():
            try:
                d = self.client.lab_ping()
            except Exception:
                d = {"ready": False}
            GLib.idle_add(self._show_lab, d)
        threading.Thread(target=work, daemon=True, name="station-lab-ping").start()
        return True

    def _show_lab(self, d: dict):
        self._lab_busy = False
        self._lab = d or {"ready": False}
        ready = bool(self._lab.get("ready"))
        model = str(self._lab.get("model") or "")
        if model.endswith(".gguf"):
            model = model[:-5]
        short = (model[:22] + "…") if len(model) > 23 else model
        self.local_spawn_lbl.set_markup(
            "🧠 + Local <span size='small'>" + GLib.markup_escape_text(short or "—")
            + "</span> <span size='x-small' foreground='#7f8aa3'>LOCAL</span>")
        if not getattr(self, "_local_spawning", False):
            self.local_spawn_btn.set_sensitive(ready)
        self.local_spawn_btn.set_tooltip_text(
            f"spawn an agent on the loaded model ({model}) and talk to it here"
            if ready else "start a model on the LAB page first")
        if not getattr(self, "_think_switching", False):
            on = bool(self._lab.get("thinking"))
            self.think_btn.set_sensitive(ready)
            self.think_lbl.set_markup("🧠 Thinking <b>" + ("—" if not ready else
                                                          ("ON" if on else "off")) + "</b>")
            ctx = self.think_btn.get_style_context()
            (ctx.remove_class if (on or not ready) else ctx.add_class)("off")
        return False

    def spawn_local(self):
        if not self._lab.get("ready") or getattr(self, "_local_spawning", False):
            return
        self._local_spawning = True
        self.local_spawn_btn.set_sensitive(False)
        self.ctrl.note_station_line("cli", "spawning the local model agent…")

        def work():
            ok, d = self.client.spawn_local_lab()
            GLib.idle_add(self._local_spawned, ok, d)
        threading.Thread(target=work, daemon=True, name="station-spawn-local").start()

    def _local_spawned(self, ok: bool, d: dict):
        self._local_spawning = False
        if ok and d.get("pane_id"):
            self._attach_spawned("cli", d["pane_id"], d.get("label") or "local model")
        else:
            self.ctrl.note_station_line("cli", "local spawn failed: "
                                        + str(d.get("error") or "no pane"))
        self._poll_lab()
        return False

    def toggle_thinking(self):
        if not self._lab.get("ready") or getattr(self, "_think_switching", False):
            return
        want = not bool(self._lab.get("thinking"))
        self._think_switching = True
        self.think_btn.set_sensitive(False)
        self.think_lbl.set_markup("🧠 Thinking <b>…</b>")

        def work():
            ok, d = self.client.set_thinking(want)
            GLib.idle_add(self._thinking_done, ok, want, d)
        threading.Thread(target=work, daemon=True, name="station-thinking").start()

    def _thinking_done(self, ok: bool, want: bool, d: dict):
        self._think_switching = False
        if ok:
            self._lab["thinking"] = want
        else:
            self.ctrl.note_station_line("cli", "thinking toggle failed: "
                                        + str(d.get("error") or "no answer"))
        self._show_lab(self._lab)
        return False

    def _attach_spawned(self, lane_id: str, pid: str, what: str):
        """Wait for a freshly spawned pane to appear, then talk to it here."""
        self.ctrl.note_station_line(lane_id, f"spawned {what} pane {pid}")

        def wait(_tries=[0]):
            _tries[0] += 1
            if self.client.pane_state(pid):
                self.ctrl.set_lane_pane(lane_id, pid)
                if self.ctrl.flow:
                    self.ctrl.flow.note_selection_changed(lane_id)
                self.panels[lane_id].apply_settings()
                self.panels[lane_id].render(force=True)
                return False
            return _tries[0] <= 12
        GLib.timeout_add(1500, wait)

    def stop_lane(self, lane_id, hard: bool):
        reason = "Station abort" if hard else "Station stop"
        if self.ctrl.flow:
            self.ctrl.flow.cancel_native_lane(lane_id, reason)
        elif self.ctrl.audio:
            self.ctrl.invalidate_lane(lane_id, reason)
            self.ctrl.audio.cancel_lane_capture(lane_id, reason)
            self.ctrl.audio.cancel_speak(lane_id, reason)
        if lane_id == "local_llm":
            self.ctrl.set_status(lane_id, "local generation and speech cancelled")
            self.ctrl.note_station_line(lane_id, "Stop cancelled native voice work; no provider key was sent")
            return
        pid = self.ctrl.lanes[lane_id].pane_id
        if not pid:
            self.ctrl.set_status(lane_id, "native speech cancelled; no session selected — no key sent")
            return
        if not self.client:
            self.ctrl.set_status(lane_id, "native speech cancelled; provider is unavailable — no key sent")
            return
        r = self.client.stop_pane(pid, hard=hard)
        self.ctrl.note_station_line(
            lane_id,
            ("abort sent" if hard else "interrupt sent") if r.delivered
            else f"not PROCESSING ({r.error or 'idle'}) — nothing sent")

    def send_typed(self, lane_id: str, text: str, composer_ack: str | None = None,
                   attachment_ids: list | None = None):
        # VoiceFlow.transcribe_to owns the single "you said" record — noting it
        # here too duplicated every typed line in the transcript
        if self.ctrl.flow:
            kw = {}
            if composer_ack is not None:
                kw["composer_ack"] = composer_ack
            if attachment_ids:
                kw["attachment_ids"] = list(attachment_ids)
            self.ctrl.flow.typed_send(lane_id, text, **kw)
        else:
            self.ctrl.note_you_said(lane_id, text)

    def warm_stt(self, engine: str):
        base = self.cfg["sidecar_base"].rstrip("/")
        try:
            req = urllib.request.Request(base + "/warm_stt",
                                         data=json.dumps({"engine": engine}).encode(),
                                         headers={"Content-Type": "application/json"},
                                         method="POST")
            urllib.request.urlopen(req, timeout=2)
        except Exception:
            pass   # fail-soft; the next /transcribe pays the cold load itself

    # ---------------------------------------------------------------- editor
    def _grab_accel(self, name: str):
        def cb(entry, event):
            keyval = event.keyval
            if keyval in _MOD_KEYSYMS:
                return False   # modifiers alone are not a binding
            if keyval in (Gtk.KEY_Return, Gtk.KEY_KP_Enter, Gtk.KEY_ISO_Enter):
                self.apply_hotkey(name)
                return True
            MT = Gdk.ModifierType
            mods = (event.state & (MT.SHIFT_MASK | MT.CONTROL_MASK | MT.MOD1_MASK
                                   | MT.META_MASK | MT.SUPER_MASK | MT.HYPER_MASK))
            try:
                accel = Gtk.accelerator_name(keyval, mods)
                if isinstance(accel, bytes):
                    accel = accel.decode()
                if accel:
                    entry.set_text(accel)
            except Exception:
                pass
            return True
        return cb

    def _show_hk_status(self, name: str):
        hm = self.ctrl.hotkeys
        stt = (hm.status.get(name) if hm else None) or {}
        w = self.hk_rows[name]
        if stt.get("registered"):
            w["status"].set_text(f"✓ {stt['accel']} registered (works while other apps "
                                 f"are focused; release tracked via {stt.get('tracked', 'mods')})")
        elif stt.get("error"):
            w["status"].set_text(f"✗ {stt['error']}")
        elif not self.cfg["hotkeys"][name].get("enabled"):
            w["status"].set_text("disabled")
        else:
            w["status"].set_text("not applied yet")

    def apply_hotkey(self, name: str):
        w = self.hk_rows[name]
        hc = self.cfg["hotkeys"][name]
        hc["enabled"] = bool(w["enabled"].get_active())
        hc["accel"] = w["accel"].get_text().strip()
        hc["target"] = w["target"].get_active_id() or "active"
        self.cfg.save()
        if self.ctrl.hotkeys:
            self.ctrl.hotkeys.rebind(name, accel=hc["accel"], enabled=hc["enabled"])
            # rebind may ROLL BACK a conflicting accel to the still-live old
            # binding — reflect the surviving value in the editor
            w["accel"].set_text(self.cfg["hotkeys"][name].get("accel") or "")
            self.cfg.save()
            self._show_hk_status(name)

    # --------------------------------------------------------------- placement
    def apply_placement(self, lane_id: str):
        x, y, h = self.pos_spins[lane_id]
        ov = self.ctrl.overlays.get(lane_id)
        lane_cfg = self.cfg.lane(lane_id)
        lane_cfg["x"] = int(x.get_value())
        lane_cfg["y"] = int(y.get_value())
        lane_cfg["h"] = int(h.get_value())
        self.cfg.save()
        if ov is not None:
            ov.move(lane_cfg["x"], lane_cfg["y"])

    # ---------------------------------------------------------------- refresh
    def _chip(self, label, name: str, ok, tip: str = "", word: str = ""):
        key = (name, ok, tip, word)
        if getattr(label, "_hc_key", None) == key:
            return          # unchanged: no restyle, no relayout, no map churn
        label._hc_key = key
        ctx = label.get_style_context()
        for c in ("ok", "bad", "warn"):
            ctx.remove_class(c)
        if ok is None:
            ctx.add_class("warn")
            label.set_text(f"● {name} {word or 'check'}")
        else:
            ctx.add_class("ok" if ok else "bad")
            label.set_text(f"● {name} {word}" if word else
                           f"● {name} {'up' if ok else 'down'}" if name != "Mic"
                           else f"● Mic {'ready' if ok else 'setup'}")
        label.set_tooltip_text(tip or ("retrying automatically" if ok is False else ""))

    def _refresh(self):
        if self._visible:
            ok_o = self.ctrl.services_ok.get("observatory")
            ok_s = self.ctrl.services_ok.get("sidecar")
            self._chip(self.chip_obs, "Observatory", ok_o)
            self._chip(self.chip_voice, "Voice", ok_s)
            t = self._mic_cache or {}
            st = t.get("state") or ""
            word = mic_word(t) if st == "ok" else ""
            self._chip(self.chip_mic, "Mic", (True if word not in ("check",) else None)
                       if st == "ok" else (None if st in ("", "test_input") else False),
                       t.get("label") or t.get("reason") or "", word=word)
            out = (t.get("output") or {})
            self._chip(self.chip_out, "Speaker", True if out.get("playable") else
                       (None if not out else False),
                       out.get("label") or out.get("reason") or "",
                       word=("ready" if out.get("playable") else
                             str(out.get("state") or "check").replace("_", " ")))
            self._update_out_bar(out)
            for lid, panel in self.panels.items():
                _set_text(panel.head_name_lbl, self.ctrl.lanes[lid].head_name or "—")
            lane = self.ctrl.lanes["local_llm"]
            if lane.engine:
                _set_text(self.panels["local_llm"].local_lbl,
                          f"answers from {lane.engine}")
            self._update_mic_bar()
            self._update_outcome_label()
            # another surface (web Settings) changed the speech settings: show them
            rev = (self.ctrl.voice_settings or {}).get("revision")
            if rev is not None and rev != getattr(self, "_voice_rev_shown", None) \
                    and not self._combo_open():
                self.apply_voice_settings()
                self._poll_engines(force=True)
        else:
            for lid, panel in self.panels.items():
                panel.set_status(self.ctrl.lanes[lid].status)
        return True
