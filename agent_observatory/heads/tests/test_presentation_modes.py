"""Exclusive presentation modes, the floater close X, and single-instance activation.

Operator ruling 2026-10-22: exactly ONE presentation (floating heads OR the
HologramChat Station) is on screen; gear -> Station, Back to heads / window
close -> heads; the X closes one head, the last X quits cleanly; the
Observatory HologramChat tab activates the SAME instance via hologramchat://.
"""
from __future__ import annotations

import json
import os
import socket
import threading

import pytest

from heads import ipc


# ----------------------------------------------------------------- URL parsing
@pytest.mark.parametrize("url,cmd,nonce", [
    ("hologramchat://station", "station", None),
    ("hologramchat://station/", "station", None),
    ("hologramchat:station", "station", None),
    ("HOLOGRAMCHAT://Station", "station", None),
    ("hologramchat://heads", "heads", None),
    ("hologramchat://station?nonce=abc123", "station", "abc123"),
    ("hologramchat://station/?nonce=A-b_9xyz", "station", "A-b_9xyz"),
])
def test_activation_url_accepts_only_the_two_targets(url, cmd, nonce):
    got = ipc.parse_activation_url(url)
    assert got["cmd"] == cmd
    assert got.get("nonce") == nonce


@pytest.mark.parametrize("url", [
    "", "station", "http://station", "file:///etc/passwd",
    "hologramchat://quit", "hologramchat://status", "hologramchat://present",
    "hologramchat://station/../../x", "hologramchat://station/extra",
    "hologramchat://user@station", "hologramchat://station:80",
    "hologramchat://station#frag", "hologramchat://station?cmd=quit",
    "hologramchat://station?nonce=abc123&nonce=def456",
    "hologramchat://station?nonce=a b", "hologramchat://station?nonce=ab",
    "hologramchat://station?nonce=" + "x" * 65,
    "hologramchat://station?nonce=$(touch%20x)", "hologramchat://station;rm",
    "hologramchat://stätion", "hologramchat://station\n",
    "hologramchat://" + "a" * 300,
])
def test_activation_url_refuses_everything_else(url):
    with pytest.raises(ipc.ActivationError):
        ipc.parse_activation_url(url)


def test_ipc_requests_are_a_closed_set():
    assert ipc.validate_request({"cmd": "station"})["cmd"] == "station"
    assert ipc.validate_request({"cmd": "heads", "nonce": "abc123",
                                 "source": "url"})["source"] == "url"
    for bad in ({"cmd": "quit"}, {"cmd": "station", "argv": ["x"]},
                {"cmd": "station", "nonce": "../x"}, {"cmd": "station", "source": "web"},
                ["station"], "station", {"cmd": None}):
        with pytest.raises(ipc.ActivationError):
            ipc.validate_request(bad)


def test_control_server_dispatch_validates_before_the_handler():
    seen = []
    srv = ipc.ControlServer("/nonexistent", lambda req: seen.append(req) or {"ok": True})
    assert srv.dispatch(b'{"cmd":"station","nonce":"abc123"}') == {"ok": True}
    assert seen == [{"cmd": "station", "nonce": "abc123", "source": "ipc"}]
    for raw in (b"not json", b'{"cmd":"rm -rf"}', b'{"cmd":"station","x":1}',
                b"x" * 5000):
        assert srv.dispatch(raw)["ok"] is False
    assert len(seen) == 1, "an invalid request reached the controller"


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"),
                    reason="the control server identifies its caller with SO_PEERCRED (Linux-only)")
def test_client_and_server_round_trip_over_a_real_unix_socket():
    """send_request <-> ControlServer._on_accept with the real socket code
    (accept is driven by hand instead of a GLib loop)."""
    import tempfile
    # A SHORT directory, not tmp_path: an AF_UNIX path is capped near 104 bytes on macOS, and
    # pytest's per-test temp dir under /private/var/folders/… is longer than that.
    short = tempfile.mkdtemp(prefix="hc", dir="/tmp" if os.path.isdir("/tmp") else None)
    path = os.path.join(short, "control.sock")
    srv = ipc.ControlServer(path, lambda req: {"ok": True, "mode": req["cmd"]})
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(path)
    os.chmod(path, 0o600)
    s.listen(1)
    srv._sock = s
    t = threading.Thread(target=lambda: srv._on_accept(None, None))
    t.start()
    reply = ipc.send_request(path, {"cmd": "station", "source": "url"})
    t.join(timeout=3)
    assert reply == {"ok": True, "mode": "station"}
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    s.close()
    os.unlink(path)
    os.rmdir(short)


# --------------------------------------------------------- controller modes
class FakeView:
    def __init__(self, lane):
        self.lane_id = lane
        self.visible = True
        self.events = []
        self._ptt_held = False

    # Gtk.Window-ish surface used by the controller
    def get_visible(self):
        return self.visible

    def get_mapped(self):
        return self.visible

    def hide_head(self):
        self.visible = False
        self.events.append("hide")

    def present_head(self):
        self.visible = True
        self.events.append("present")

    def show_all(self):
        self.visible = True

    def clear_ptt_hold(self):
        self.events.append("clear-hold")

    def set_phase(self, *_a, **_k):
        pass

    def update_state(self):
        pass

    def sync_avatar(self):
        pass

    def shutdown(self):
        self.events.append("shutdown")

    def destroy(self):
        self.events.append("destroy")


class FakeStation:
    def __init__(self, ctrl):
        self.ctrl = ctrl
        self.mapped = False
        self.calls = []

    def present_or_open(self):
        self.mapped = True
        self.calls.append("present")
        self.sync_heads()

    def hide_station(self):
        self.mapped = False
        self.calls.append("hide")

    def sync_heads(self):
        for lid in list(self.ctrl.station_heads):
            if not self.ctrl._lane_visible(lid):
                self.ctrl.station_heads.pop(lid)
        for lid in self.ctrl.visible_lanes():
            self.ctrl.station_heads.setdefault(lid, FakeView(lid))
        self.calls.append("sync")

    def get_mapped(self):
        return self.mapped

    def on_lane_state(self):
        pass

    def on_transcript_changed(self, *_):
        pass


class FakeAudio:
    def __init__(self):
        self.hidden = []
        self.owner = None

    def capture_owner(self):
        return self.owner

    def lane_hidden(self, lane_id, already_invalidated=False):
        self.hidden.append(lane_id)

    def shutdown(self):
        pass

    def set_mute_all(self, *a, **k):
        pass


@pytest.fixture
def ctrl(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    from heads.config import APP_ID, Config
    os.makedirs(tmp_path / "state" / APP_ID, exist_ok=True)
    from heads import controller as cm
    cfg = Config(str(tmp_path / "cfg.json"))
    c = cm.StationController(cfg)
    c.dispatch_ui = lambda key, cb, *a, **k: cb(*a, **k)
    c.audio = FakeAudio()
    c.station = FakeStation(c)
    quits = []
    c.quit = lambda: quits.append(True)
    c._quits = quits
    # floaters exist for the visible lanes, as app.main creates them
    for lid in c.visible_lanes():
        c.overlays[lid] = FakeView(lid)
    import heads.overlay as ov_mod
    monkeypatch.setattr(ov_mod, "HeadOverlay", lambda lid, *_: FakeView(lid))
    return c


def on_screen(c):
    floaters = [lid for lid, v in c.overlays.items() if v.get_mapped()]
    return (1 if floaters else 0) + (1 if c.station.get_mapped() else 0), floaters


def test_gear_back_cycles_keep_exactly_one_presentation(ctrl):
    epochs = dict(ctrl._epoch)
    for _ in range(4):
        ctrl.open_station()                       # head gear
        n, floaters = on_screen(ctrl)
        assert ctrl.mode == "station" and n == 1 and floaters == []
        assert set(ctrl.station_heads) == set(ctrl.visible_lanes())
        ctrl.enter_heads("back")                  # Back to heads
        n, floaters = on_screen(ctrl)
        assert ctrl.mode == "heads" and n == 1 and floaters == ["cli"]
        assert not ctrl.station.get_mapped()
    ctrl.open_station()
    ctrl.open_station()                           # repeated gear = raise, not a second Station
    assert ctrl.station.calls.count("present") == 6 and on_screen(ctrl)[0] == 1
    assert ctrl._epoch == epochs, "a view switch must not invalidate pending voice work"
    assert ctrl.audio.hidden == [], "a view switch must not release a lane's audio"


def test_second_head_follows_the_active_presentation(ctrl):
    ctrl.open_station()
    ctrl.set_lane_visible("local_llm", True)       # Station checkbox
    assert "local_llm" in ctrl.station_heads
    assert "local_llm" not in ctrl.overlays, "no floater may appear over the Station"
    ctrl.enter_heads("back")
    assert ctrl.overlays["local_llm"].get_mapped() and ctrl.overlays["cli"].get_mapped()
    ctrl.set_lane_visible("local_llm", False)
    assert "local_llm" not in ctrl.overlays and ctrl.audio.hidden == ["local_llm"]


def test_close_one_of_two_heads_keeps_the_other(ctrl):
    ctrl.set_lane_visible("local_llm", True)
    other = ctrl.overlays["cli"]
    ctrl.close_head("local_llm")
    assert ctrl._quits == []
    assert ctrl.audio.hidden == ["local_llm"], "only the closed lane is cancelled"
    assert "local_llm" not in ctrl.overlays and other.get_mapped()
    assert ctrl.cfg.lane("local_llm")["visible"] is False
    assert ctrl.cfg.lane("cli")["visible"] is True


def test_closing_the_last_head_quits_and_keeps_a_primary_head_configured(ctrl):
    ctrl.close_head("cli")
    assert ctrl._quits == [True]
    assert ctrl.cfg.lane("cli")["visible"] is True, \
        "the relaunch must come back with a usable head"


def test_mode_switch_clears_the_vanishing_views_hold_latch(ctrl):
    ctrl.audio.owner = ("ptt", "cli")
    fl = ctrl.overlays["cli"]
    ctrl.open_station()
    assert "clear-hold" in fl.events and "hide" in fl.events
    # the single capture owner is untouched; its physical-release watch ends it
    assert ctrl.audio.capture_owner() == ("ptt", "cli")
    head = ctrl.station_heads["cli"]
    ctrl.enter_heads("back")
    assert "clear-hold" in head.events


def test_ipc_handler_switches_the_same_instance_and_records_the_nonce(ctrl, tmp_path):
    r = ctrl.handle_ipc({"cmd": "station", "nonce": "tab12345", "source": "url"})
    assert r["ok"] and r["mode"] == "station" and r["pid"] == os.getpid()
    from heads.config import state_dir
    with open(os.path.join(state_dir(), "presentation.json"), encoding="utf-8") as fh:
        pres = json.load(fh)
    assert pres["mode"] == "station" and pres["activation"]["nonce"] == "tab12345"
    assert pres["floaters_mapped"] == [] and pres["station_mapped"] is True
    r = ctrl.handle_ipc({"cmd": "present", "source": "launcher"})
    assert r["mode"] == "station", "a plain relaunch raises, it does not switch modes"
    r = ctrl.handle_ipc({"cmd": "heads", "source": "cli"})
    assert r["mode"] == "heads" and on_screen(ctrl) == (1, ["cli"])
    st = ctrl.handle_ipc({"cmd": "status", "source": "cli"})
    assert st["mode"] == "heads" and st["floaters_mapped"] == ["cli"]


def test_back_to_heads_never_leaves_zero_controls(ctrl):
    ctrl.open_station()
    ctrl.cfg.lane("cli")["visible"] = False
    ctrl.cfg.lane("local_llm")["visible"] = False
    ctrl.enter_heads("back")
    assert ctrl.cfg.lane("cli")["visible"] is True and on_screen(ctrl)[0] == 1


def test_hand_off_exits_zero_only_on_confirmation(tmp_path, monkeypatch):
    import logging
    from heads import app
    monkeypatch.setattr(app.time, "sleep", lambda s: None)
    calls = []

    def fake_send(path, req, timeout=4.0):
        calls.append(req)
        return {"ok": True, "pid": 4242, "mode": req["cmd"]}
    monkeypatch.setattr(ipc, "send_request", fake_send)
    assert app._hand_off({"cmd": "station", "source": "url", "nonce": "abc123"},
                         str(tmp_path), "locked", logging.getLogger("t")) == 0
    assert calls[-1]["nonce"] == "abc123"
    monkeypatch.setattr(ipc, "send_request",
                        lambda *a, **k: {"ok": False, "error": "quitting"})
    assert app._hand_off({"cmd": "station"}, str(tmp_path), "locked",
                         logging.getLogger("t")) == 5

    def dead(*a, **k):
        raise ConnectionRefusedError("nobody")
    monkeypatch.setattr(ipc, "send_request", dead)
    assert app._hand_off({"cmd": "station"}, str(tmp_path), "locked",
                         logging.getLogger("t")) == 3


def test_bad_activation_url_is_refused_before_any_startup(monkeypatch, capsys):
    from heads import app
    assert app.main(["--activate-url", "hologramchat://quit"]) == 2
    assert "refused activation URL" in capsys.readouterr().err


def test_floater_close_button_is_small_labelled_and_dodge_safe():
    import inspect
    from heads import overlay as ov
    init = inspect.getsource(ov.HeadOverlay.__init__)
    assert "btn_close" in init and "close_head" in init
    assert "set_size_request(26, 26)" in init and "set_name(" in init
    rects = inspect.getsource(ov.HeadOverlay._control_rects_root)
    local = inspect.getsource(ov.HeadOverlay._control_rects_local)
    assert "btn_close" in rects and "btn_close" in local, \
        "the X must be in the dodge-suppressing control region"


def test_url_handler_entry_passes_one_validated_argument():
    from heads import autostart
    entry = autostart.url_handler_text()
    assert "MimeType=x-scheme-handler/hologramchat;" in entry
    assert "--activate-url %u" in entry and "NoDisplay=true" in entry
    assert "sh -c" not in entry and "bash" not in entry


def test_entries_run_the_repo_launcher_never_an_installed_copy(tmp_path, monkeypatch):
    """One copy: the menu entry, the link handler and the opt-in autostart all run THIS
    checkout's agent_observatory/bin/heads, and nothing points at ~/holo-head-station."""
    from heads import autostart
    obs = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert autostart.LAUNCHER == os.path.join(obs, "bin", "heads")
    assert os.access(autostart.LAUNCHER, os.X_OK)
    for text in (autostart.desktop_entry_text(), autostart.url_handler_text()):
        assert f"Exec={autostart.LAUNCHER}" in text and f"TryExec={autostart.LAUNCHER}" in text
        assert "holo-head-station/bin" not in text and "desktop-head --" not in text
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    path = autostart.install_desktop_entry()
    assert autostart.entry_launcher(path) == autostart.LAUNCHER
    autostart.set_autostart(True)
    auto = os.path.join(autostart.autostart_dir(), autostart.DESKTOP_ID + ".desktop")
    assert autostart.entry_launcher(auto) == autostart.LAUNCHER
    assert autostart.is_autostart()
    autostart.set_autostart(False)
    assert not autostart.is_autostart()


def test_hiding_a_floater_does_not_persist_wander_drift():
    import inspect
    from heads import overlay as ov
    src = inspect.getsource(ov.HeadOverlay.hide_head)
    body = src.split('"""', 2)[2]
    assert "_save_position" not in body, "only deliberate placement may be saved"
    assert "_restore_position" in inspect.getsource(ov.HeadOverlay.present_head)
    quit_src = inspect.getsource(ov.HeadOverlay.shutdown)
    assert "self._save_position()" not in quit_src.replace("no _save_position()", "")
    assert "self._save_position()" in inspect.getsource(ov.HeadOverlay._on_handle_release)


# ------------------------------------------------- automatic microphone policy
def _dev(name, kind, **kw):
    from heads.devices import InputDevice, KIND_MONITOR
    return InputDevice(name=name, description=name, kind=kind,
                       is_monitor=(kind == KIND_MONITOR), **kw)


def test_automatic_mic_uses_any_plugged_in_microphone_never_a_monitor():
    """Operator ruling 2026-10-23: "it should use any mic that is plugged in"."""
    from heads import devices as dv
    mon = _dev("speakers.monitor", dv.KIND_MONITOR)
    jabra = _dev("jabra.mono", dv.KIND_MICROPHONE)
    # default is a real connected mic -> that one
    r = dv.choose_input("", [mon, jabra], default_source="jabra.mono")
    assert r["state"] == dv.STATE_OK and r["device"] == "jabra.mono"
    # default is a playback monitor -> the plugged-in mic, not the monitor
    r = dv.choose_input("", [mon, jabra], default_source="speakers.monitor")
    assert r["state"] == dv.STATE_OK and r["device"] == "jabra.mono"
    assert "monitor" in r["reason"]
    # no default at all -> still the plugged-in mic
    assert dv.choose_input("", [mon, jabra])["device"] == "jabra.mono"
    # nothing plugged in -> refused with a plug-in hint, the monitor is never used
    unplugged = _dev("jack.mic", dv.KIND_MICROPHONE, connected=False)
    r = dv.choose_input("", [mon, unplugged], default_source="speakers.monitor")
    assert r["state"] == dv.STATE_SETUP and not r["usable"]
    assert r["device"] != "speakers.monitor" or not r["usable"]
    r = dv.choose_input("", [mon], default_source="speakers.monitor")
    assert not r["usable"]
    # QA opt-in still labels a monitor as TEST input explicitly
    r = dv.choose_input("", [mon], default_source="speakers.monitor",
                        allow_test_input=True)
    assert r["state"] == dv.STATE_TEST
    # an explicit pin still wins and a vanished pin never falls back
    r = dv.choose_input("gone.mic", [mon, jabra], default_source="jabra.mono")
    assert r["state"] == dv.STATE_UNAVAILABLE


@pytest.mark.parametrize("kind_name", ["KIND_VIRTUAL", "KIND_LOOPBACK", "KIND_UNKNOWN"])
def test_automatic_mic_skips_a_virtual_or_unknown_default_for_a_real_mic(kind_name):
    """AU rework #1: a connected virtual/loopback/unknown default is not a
    plugged-in microphone; Automatic must pick the real one."""
    from heads import devices as dv
    kind = getattr(dv, kind_name)
    virt = _dev("virtual.src", kind)
    mic = _dev("usb.mic", dv.KIND_MICROPHONE)
    r = dv.choose_input("", [virt, mic], default_source="virtual.src")
    assert r["state"] == dv.STATE_OK and r["device"] == "usb.mic", r
    # with no real input at all: a virtual/unknown source is the last resort
    # (operator 2026-10-23 "virtual must work still"); a loopback never is
    r = dv.choose_input("", [virt], default_source="virtual.src")
    if kind == dv.KIND_LOOPBACK:
        assert not r["usable"] and r["state"] == dv.STATE_SETUP, r
    else:
        assert r["state"] == dv.STATE_OK and r["device"] == "virtual.src", r
        assert "not a physical microphone" in r["reason"]
    # a connected line-in default is still accepted as-is
    line = _dev("line.in", dv.KIND_LINE)
    assert dv.choose_input("", [virt, mic, line],
                           default_source="line.in")["device"] == "line.in"


def test_automatic_virtual_fallback_never_beats_a_plugged_in_mic_or_uses_a_monitor():
    """Operator 2026-10-23: "virtual must work still in case" — so coding
    agents can test voice through an owned virtual mic when none is plugged in."""
    from heads import devices as dv
    mon = _dev("speakers.monitor", dv.KIND_MONITOR)
    unplugged = _dev("jack.mic", dv.KIND_MICROPHONE, connected=False)
    vmic = _dev("qa.vmic", dv.KIND_VIRTUAL)
    # today's live shape: default = Bluetooth playback monitor, jack mics empty
    r = dv.choose_input("", [unplugged, mon, vmic], default_source="speakers.monitor")
    assert r["state"] == dv.STATE_OK and r["device"] == "qa.vmic", r
    assert "virtual" in r["label"]
    # a virtual default is preferred among virtual inputs
    v2 = _dev("other.vmic", dv.KIND_VIRTUAL)
    assert dv.choose_input("", [vmic, v2], default_source="other.vmic")["device"] \
        == "other.vmic"
    # the moment a real mic is plugged in it wins again
    jabra = _dev("jabra.mono", dv.KIND_MICROPHONE)
    assert dv.choose_input("", [mon, vmic, jabra],
                           default_source="qa.vmic")["device"] == "jabra.mono"
    # an explicitly chosen virtual input is honoured as-is
    r = dv.choose_input("qa.vmic", [mon, vmic, jabra], default_source="jabra.mono")
    assert r["state"] == dv.STATE_OK and r["device"] == "qa.vmic"
    # without a virtual input the monitor is still never used
    assert not dv.choose_input("", [unplugged, mon],
                               default_source="speakers.monitor")["usable"]


def test_a_virtual_node_named_mic_is_classified_virtual_not_microphone():
    """Live: a PipeWire remap source described "HC-QA-Virtual-Mic" matched the
    "mic" word and posed as a plugged-in microphone."""
    from heads import devices as dv
    rec = {"props": {"Name": "hcqa_vmic", "Description": "HC-QA-Virtual-Mic",
                     "media.class": "Audio/Source", "device.class": "filter",
                     "node.virtual": "true"}, "ports": [], "active_port": ""}
    d = dv.classify_source(rec)
    assert d.kind == dv.KIND_VIRTUAL and not d.is_monitor
    assert "not a physical microphone" in d.friendly
    real = {"props": {"Name": "alsa_input.usb-jabra.mono-fallback",
                      "Description": "Jabra Link 370 Mono", "media.class": "Audio/Source",
                      "device.class": "sound", "device.api": "alsa"},
            "ports": [], "active_port": ""}
    assert dv.classify_source(real).kind == dv.KIND_MICROPHONE


def test_first_local_binding_keeps_question_with_reply_and_cancels_nothing(ctrl):
    """Rework #1 live finding: the first local turn minted its session after the
    question was recorded, so the question vanished from the session view, and
    that first binding was treated as a 'switch' (cancelling speech/capture)."""
    cancelled = []

    class A(FakeAudio):
        def cancel_speak(self, lane, reason=""):
            cancelled.append(("speak", reason))

        def cancel_lane_capture(self, lane, reason=""):
            cancelled.append(("capture", reason))
    ctrl.audio = A()
    epoch0 = ctrl.epoch("local_llm")
    ctrl.set_lane_session("local_llm", "local:first")
    assert cancelled == [] and ctrl.epoch("local_llm") == epoch0
    ctrl.note_you_said("local_llm", "five words about the sea")
    ctrl.note_reply_from("local_llm", {"text": "Waves whisper ancient salty secrets.",
                                       "hash": "h1", "turn": "local:first#1",
                                       "complete": True})
    view = [e.line() for e in ctrl.transcript("local_llm").visible_entries("current")]
    assert any("five words about the sea" in l for l in view), view
    assert any("Waves whisper" in l for l in view), view
    # a REAL switch afterwards still supersedes pending work
    ctrl.set_lane_session("local_llm", "local:second")
    assert ("speak", "local session switched") in cancelled
    assert ctrl.epoch("local_llm") > epoch0


def test_local_question_is_recorded_after_the_session_is_bound():
    import inspect
    from heads import voice_loop
    src = inspect.getsource(voice_loop.VoiceFlow.transcribe_to)
    assert src.index("set_lane_session") < src.index("note_you_said")


# ------------------------------------------------------------ head size setting
def test_head_size_scales_from_the_lane_base_and_snaps_to_offered_sizes():
    """Operator 2026-10-23: floating head size default, 50 % smaller, 50 % larger."""
    from heads.overlay import HEAD_SCALES, head_scale, head_size
    lane = {"w": 460, "h": 560}
    cfg = {"ui": {}}
    assert head_scale(cfg) == 1.0 and head_size(lane, cfg) == (460, 560)
    cfg["ui"]["head_scale"] = 0.5
    assert head_size(lane, cfg) == (230, 280)
    cfg["ui"]["head_scale"] = 1.5
    assert head_size(lane, cfg) == (690, 840)
    cfg["ui"]["head_scale"] = 7          # junk snaps to the nearest offered size
    assert head_scale(cfg) == 1.5 and HEAD_SCALES == (0.5, 1.0, 1.5)
    cfg["ui"]["head_scale"] = "nope"
    assert head_scale(cfg) == 1.0


def test_set_head_scale_saves_and_resizes_every_floater(ctrl):
    from types import SimpleNamespace
    applied, rebuilt = [], []
    ctrl.overlays = {"cli": SimpleNamespace(apply_scale=lambda: applied.append("cli"),
                                            get_visible=lambda: True),
                     "local_llm": SimpleNamespace(apply_scale=lambda: applied.append("llm"),
                                                  get_visible=lambda: False)}
    ctrl._rebuild_overlay = lambda lid: rebuilt.append(lid)
    assert ctrl.set_head_scale(0.5) == 0.5
    assert ctrl.cfg["ui"]["head_scale"] == 0.5
    # a showing floater re-sizes in place; a hidden one (Station mode) is rebuilt
    assert applied == ["cli"] and rebuilt == ["local_llm"]
    assert ctrl.set_head_scale(1.4) == 1.5


# ------------------------------------------------ Bluetooth headset microphone
_BT_CARDS = """Card #644056
	Name: bluez_card.00_11_22_33_44_55
	Driver: module-bluez5-device.c
	Properties:
		device.description = "Jabra Elite 85h"
	Profiles:
		off: Off (sinks: 0, sources: 0, priority: 0, available: yes)
		headset-head-unit: Headset Head Unit (HSP/HFP) (sinks: 1, sources: 1, priority: 1, available: yes)
		a2dp-sink: High Fidelity Playback (A2DP Sink, codec SBC) (sinks: 1, sources: 0, priority: 18, available: yes)
		headset-head-unit-msbc: Headset Head Unit (HSP/HFP, codec mSBC) (sinks: 1, sources: 1, priority: 3, available: yes)
	Active Profile: a2dp-sink
"""


def test_bt_headset_in_playback_mode_is_found_with_its_best_headset_profile():
    from heads import devices as dv
    hs = dv.bt_headsets(_BT_CARDS)
    assert hs == [{"card": "bluez_card.00_11_22_33_44_55", "addr": "00_11_22_33_44_55",
                   "description": "Jabra Elite 85h", "active_profile": "a2dp-sink",
                   "playback_only": True, "headset_profile": "headset-head-unit-msbc"}]
    hfp = dv.bt_headsets(_BT_CARDS.replace("Active Profile: a2dp-sink",
                                           "Active Profile: headset-head-unit"))
    assert hfp[0]["playback_only"] is False


def test_automatic_wakes_a_playback_mode_bt_headset_like_a_browser_call():
    """Operator 2026-10-23: 'detect what mic you have in similar way how browser
    does it' — Elite 85h on A2DP has no mic until headset mode."""
    from heads import devices as dv
    hs = dv.bt_headsets(_BT_CARDS)
    sink = "bluez_output.00_11_22_33_44_55.1"
    mon = _dev(sink + ".monitor", dv.KIND_MONITOR)
    unplugged = _dev("jack.mic", dv.KIND_MICROPHONE, connected=False)
    r = dv.choose_input("", [unplugged, mon], default_source=mon.name, bt=hs,
                        default_sink=sink)
    assert r["state"] == dv.STATE_OK and r["usable"] and r["device"] == ""
    assert r["kind"] == "bluetooth-headset" and r["bt_wake"]["addr"] == "00_11_22_33_44_55"
    assert "Jabra Elite 85h" in r["label"]
    # a plugged-in microphone still wins
    usb = _dev("usb.mic", dv.KIND_MICROPHONE)
    assert dv.choose_input("", [usb, mon], mon.name, bt=hs, default_sink=sink)["device"] \
        == "usb.mic"
    # WirePlumber only switches the headset that is the default sink
    r = dv.choose_input("", [unplugged, mon], mon.name, bt=hs, default_sink="alsa.speakers")
    assert not r.get("bt_wake") and not r["usable"]
    # the headset wakes before a virtual input is used
    vmic = _dev("qa.vmic", dv.KIND_VIRTUAL)
    assert dv.choose_input("", [vmic, mon], mon.name, bt=hs,
                           default_sink=sink).get("bt_wake")
    # an explicit pin is never overridden by the headset
    assert dv.choose_input("qa.vmic", [vmic, mon], mon.name, bt=hs,
                           default_sink=sink)["device"] == "qa.vmic"


def test_bt_wake_never_records_the_wake_stream():
    """The throw-away Communication stream goes to a fakesink; samples only
    come from the real pipeline opened on the headset's bluez_input source."""
    import inspect

    from heads import audio
    src = inspect.getsource(audio.AudioEngine._wake_bt_headset)
    assert "fakesink" in src and 'f"bluez_input.{h[\'addr\']}"' in src


def test_heads_switch_shows_before_it_hides_and_never_leaves_zero_heads():
    """Operator 2026-10-23: 'option to select 1 head or 2 head on top'."""
    from types import SimpleNamespace

    from heads.station import StationWindow
    calls, vis = [], {"cli": True, "local_llm": False}

    def set_vis(lid, on):
        calls.append((lid, on))
        vis[lid] = on
        assert any(vis.values()), "a moment with no head at all"
    fake = SimpleNamespace(_syncing_head_mode=False,
                           ctrl=SimpleNamespace(set_lane_visible=set_vis))
    on = SimpleNamespace(get_active=lambda: True)
    StationWindow._on_head_mode(fake, on, "local_llm")
    assert calls == [("local_llm", True), ("cli", False)]
    calls.clear()
    StationWindow._on_head_mode(fake, on, "both")
    assert calls == [("cli", True), ("local_llm", True)] and all(vis.values())
    calls.clear()
    StationWindow._on_head_mode(fake, SimpleNamespace(get_active=lambda: False), "cli")
    assert calls == []          # the button being switched OFF does nothing


def test_spawn_menu_local_and_thinking_follow_the_lab_state():
    """Rework #5: spawning moved into the header menu; '+ Local' and Thinking
    must enable from the Lab ping and call the same endpoints as the browser."""
    from types import SimpleNamespace

    from heads.station import StationWindow

    class W:
        def __init__(self):
            self.sensitive, self.markup, self.tip, self.classes = None, "", "", set()

        def set_sensitive(self, v): self.sensitive = v
        def set_markup(self, v): self.markup = v
        def set_tooltip_text(self, v): self.tip = v
        def get_style_context(self):
            w = self
            return SimpleNamespace(add_class=w.classes.add,
                                   remove_class=w.classes.discard)
    calls = []
    fake = SimpleNamespace(local_spawn_btn=W(), local_spawn_lbl=W(), think_btn=W(),
                           think_lbl=W(), _lab_busy=True, _lab={})
    StationWindow._show_lab(fake, {"ready": False})
    assert fake.local_spawn_btn.sensitive is False and fake.think_btn.sensitive is False
    assert "LAB page" in fake.local_spawn_btn.tip
    StationWindow._show_lab(fake, {"ready": True, "model": "qwen3-8b.gguf", "thinking": False})
    assert fake.local_spawn_btn.sensitive is True and "qwen3-8b" in fake.local_spawn_lbl.markup
    assert ".gguf" not in fake.local_spawn_lbl.markup
    assert fake.think_btn.sensitive is True and "off" in fake.think_lbl.markup
    assert "off" in fake.think_btn.classes
    # the client calls the heads API, whose routes delegate to the browser's own endpoints
    from heads import session as sess
    c = sess.TalkClient.__new__(sess.TalkClient)
    c._req = lambda m, p, payload=None, timeout=0: (calls.append((m, p, payload))
                                                    or (200, {"ok": True}))
    assert c.spawn_local_lab()[0] and c.set_thinking(True)[0]
    assert calls == [("POST", "/api/heads/lab/session", {}),
                     ("POST", "/api/heads/lab/thinking", {"on": True})]


# ------------------------------------------------------------ themes/backgrounds
TEMPLATES = {"bridge", "solar", "glacier", "orchid", "citadel", "sanctum"}


def test_template_and_background_catalog_and_legacy_keys():
    """Operator 2026-10-28: six chat templates, five scenes + a custom image;
    the first release's keys migrate to the closest new look."""
    from heads import themes
    assert set(themes.THEMES) == TEMPLATES
    assert set(themes.BACKGROUNDS) == {"bridge", "sanctum", "glacier", "orchid",
                                       "citadel", "custom"}
    assert themes.DEFAULT_THEME == "bridge" and themes.DEFAULT_BACKGROUND == "bridge"
    for table in (themes.THEMES, themes.BACKGROUNDS):
        for item in table.values():         # one-word header labels
            assert item["label"].isalpha() and item["full_label"].startswith(item["label"])
    assert themes.theme_key({"ui": {}}) == "bridge"
    assert themes.theme_key({"ui": {"theme": "solar"}}) == "solar"
    assert themes.theme_key({"ui": {"theme": "nope"}}) == "bridge"
    assert themes.theme_key({"ui": {"theme": "quantum"}}) == "bridge"
    assert themes.theme_key({"ui": {"theme": "console"}}) == "citadel"
    assert themes.theme_key({"ui": {"theme": "aether"}}) == "glacier"
    assert themes.background_key({}) == "bridge"
    assert themes.background_key({"ui": {"background": "command_center"}}) == "bridge"
    assert themes.background_key({"ui": {"background": "deep_space"}}) == "glacier"
    assert themes.background_key({"ui": {"background": "plain"}}) == "citadel"
    assert themes.background_key({"ui": {"background": "orchid"}}) == "orchid"
    assert themes.chat_body_class("console") == "theme-citadel"
    from heads import config
    assert config.DEFAULTS["ui"]["theme"] == "bridge"
    assert config.DEFAULTS["ui"]["background"] == "bridge"
    assert config.DEFAULTS["ui"]["custom_background"] == ""


def test_builtin_backgrounds_ship_and_resolve():
    import os

    from heads import themes
    from heads.station_head import ASSET_DIR
    for key, bg in themes.BACKGROUNDS.items():
        if key == "custom":
            continue
        css = themes.scene_css(key, ASSET_DIR)
        assert bg["veil"] in css
        if key == "orchid":
            assert "url(" not in css
        else:
            path = os.path.join(ASSET_DIR, bg["image"])
            assert os.path.isfile(path), path
            assert 'url("file://%s")' % path in css
    css = themes.scene_css("bridge", "/no/such/dir")
    assert "url(" not in css and "#0c0f14" in css    # a missing photo is never referenced


def test_custom_background_resolves_or_falls_back(tmp_path):
    from heads import themes
    from heads.station_head import ASSET_DIR
    img = tmp_path / 'my "bg".png'
    img.write_bytes(b"\x89PNG fake")
    css = themes.scene_css("custom", ASSET_DIR, str(img))
    assert 'url("file://%s")' % str(img).replace('"', "%22") in css
    assert themes.BACKGROUNDS["custom"]["veil"] in css
    for missing in ("", str(tmp_path / "gone.png")):
        css = themes.scene_css("custom", ASSET_DIR, missing)
        assert "url(" not in css and themes.BACKGROUNDS["custom"]["veil"] in css
    # the custom path never leaks into a built-in background
    assert str(img) not in themes.scene_css("glacier", ASSET_DIR, str(img))


def test_store_custom_background_writes_only_under_xdg_config(tmp_path, monkeypatch):
    import os

    import pytest

    from heads import config
    from heads.station_head import ASSET_DIR
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    before = sorted(os.listdir(ASSET_DIR))
    src = tmp_path / "Holiday.JPG"
    src.write_bytes(b"jpeg-bytes")
    dst = config.store_custom_background(str(src))
    assert dst == str(tmp_path / "cfg" / "desktop_head" / "backgrounds" / "custom_bg.jpg")
    assert open(dst, "rb").read() == b"jpeg-bytes"
    # a newer upload with another extension replaces it (one custom image kept)
    png = tmp_path / "next.png"
    png.write_bytes(b"png-bytes")
    dst2 = config.store_custom_background(str(png))
    assert os.path.basename(dst2) == "custom_bg.png"
    assert sorted(os.listdir(os.path.dirname(dst2))) == ["custom_bg.png"]   # no tmp left
    assert sorted(os.listdir(ASSET_DIR)) == before                         # repo untouched
    with pytest.raises(ValueError):
        config.store_custom_background(str(tmp_path / "missing.png"))
    bad = tmp_path / "notes.txt"
    bad.write_text("x")
    with pytest.raises(ValueError):
        config.store_custom_background(str(bad))


def test_every_template_styles_both_lanes():
    """No lane stays on a hard-coded accent once a template is chosen."""
    import re

    from heads import themes
    from heads.station_chat import page_html
    page = page_html("cli", "x")
    for key in themes.THEMES:
        css = themes.theme_css(key)
        for sel in (".hc-chat-card", ".hc-pick-bar", ".hc-lane-label",
                    ".hc-head-chip .hc-head-name", "button.hc-send"):
            assert ".hc-scene " + sel in css, (key, sel)
            assert ".hc-scene .hc-lane-local " + sel in css, (key, sel)
        assert ".hc-header" in css and ".hc-dock" in css
        assert "#ffb84d" not in css
        assert re.search(r"body\.theme-%s, body\.lane-local\.theme-%s \{[^}]*--acc:"
                         % (key, key), page), key
    assert "monospace" in themes.theme_css("citadel")
    assert themes.theme_css("quantum") == themes.theme_css("bridge")


def test_template_css_wins_over_the_amber_local_lane():
    """The template block comes after the base CSS that paints the local lane amber."""
    from heads.station_head import station_css
    css = station_css("solar", "bridge").decode()
    assert css.rindex(".hc-scene .hc-lane-local .hc-chat-card") > \
        css.index(".hc-lane-local .hc-chat-card { background-color: rgba(26,20,14")


def test_chat_page_carries_the_theme_class():
    from heads.station_chat import page_html
    assert 'class="lane-local theme-citadel"' in page_html("local_llm", "x", "citadel")
    assert 'class="lane-local theme-citadel"' in page_html("local_llm", "x", "console")
    assert 'class="lane-agent theme-bridge"' in page_html("cli", "x")


def test_appearance_change_saves_and_reskins_without_restart():
    from types import SimpleNamespace

    from heads.station import StationWindow
    saved, applied = [], []
    class Cfg(dict):
        def save(self):
            saved.append(dict(self["ui"]))
    fake = SimpleNamespace(cfg=Cfg({"ui": {"theme": "bridge"}}),
                           apply_appearance=lambda: applied.append(True))
    StationWindow._set_appearance(fake, "theme", "solar")
    assert fake.cfg["ui"]["theme"] == "solar" and saved and applied == [True]
    StationWindow._set_appearance(fake, "theme", "solar")       # unchanged: no work
    assert applied == [True]


class _Combo:
    def __init__(self, active):
        self.active, self.sets = active, []

    def get_active_id(self):
        return self.active

    def set_active_id(self, v):
        self.sets.append(v)
        self.active = v


def _appearance_fake(ui):
    from types import SimpleNamespace

    from heads.station import StationWindow

    class Cfg(dict):
        saves = 0

        def save(self):
            Cfg.saves += 1
    fake = SimpleNamespace(cfg=Cfg({"ui": dict(ui)}), _syncing_appearance=False,
                           hdr_theme_combo=_Combo("bridge"), theme_combo=_Combo("bridge"),
                           hdr_bg_combo=_Combo("bridge"), bg_combo=_Combo("bridge"),
                           picked=[], applied=[])
    fake._sync_appearance_combos = lambda: StationWindow._sync_appearance_combos(fake)
    fake._set_appearance = lambda k, v: StationWindow._set_appearance(fake, k, v)
    fake.apply_appearance = lambda: (fake.applied.append(True),
                                     fake._sync_appearance_combos())
    fake.on_pick_custom_background = lambda *a: fake.picked.append(True)
    return fake


def test_header_and_settings_combos_stay_in_sync():
    from heads.station import StationWindow
    fake = _appearance_fake({"theme": "bridge", "background": "bridge"})
    fake.hdr_theme_combo.active = "orchid"          # operator picks in the header
    StationWindow._on_appearance_combo(fake, fake.hdr_theme_combo, "theme")
    assert fake.cfg["ui"]["theme"] == "orchid" and fake.theme_combo.active == "orchid"
    fake.bg_combo.active = "citadel"                # … and in Settings
    StationWindow._on_appearance_combo(fake, fake.bg_combo, "background")
    assert fake.cfg["ui"]["background"] == "citadel" and fake.hdr_bg_combo.active == "citadel"
    assert fake.applied == [True, True]
    # a programmatic sync never re-enters the save path
    fake._syncing_appearance = True
    fake.hdr_theme_combo.active = "solar"
    StationWindow._on_appearance_combo(fake, fake.hdr_theme_combo, "theme")
    assert fake.cfg["ui"]["theme"] == "orchid" and fake.applied == [True, True]


def test_custom_without_an_image_opens_the_picker(tmp_path):
    from heads.station import StationWindow
    fake = _appearance_fake({"theme": "bridge", "background": "bridge",
                             "custom_background": ""})
    fake.hdr_bg_combo.active = "custom"
    StationWindow._on_appearance_combo(fake, fake.hdr_bg_combo, "background")
    assert fake.picked == [True] and fake.cfg["ui"]["background"] == "bridge"
    assert fake.hdr_bg_combo.active == "bridge"     # snapped back until one is chosen
    img = tmp_path / "bg.png"
    img.write_bytes(b"x")
    fake.cfg["ui"]["custom_background"] = str(img)
    fake.bg_combo.active = "custom"
    StationWindow._on_appearance_combo(fake, fake.bg_combo, "background")
    assert fake.cfg["ui"]["background"] == "custom" and fake.picked == [True]


def test_install_custom_background_stores_and_selects_it(tmp_path, monkeypatch):
    import os

    from heads.station import StationWindow
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    fake = _appearance_fake({"theme": "solar", "background": "glacier",
                             "custom_background": ""})
    fake._show_bg_note = lambda *a: None
    src = tmp_path / "pic.webp"
    src.write_bytes(b"webp")
    dst = StationWindow.install_custom_background(fake, str(src))
    assert dst.startswith(str(tmp_path / "cfg" / "desktop_head" / "backgrounds"))
    assert os.path.isfile(dst)
    assert fake.cfg["ui"]["custom_background"] == dst
    assert fake.cfg["ui"]["background"] == "custom" and fake.cfg.saves >= 1
    assert fake.hdr_bg_combo.active == "custom" and fake.bg_combo.active == "custom"


def test_user_facing_text_discloses_the_temporary_headset_switch():
    """AU rework #6: the texts must not promise that Bluetooth profiles never
    change while the Automatic PTT/channel path makes WirePlumber switch them."""
    import os

    from heads import station
    here = os.path.dirname(os.path.abspath(station.__file__))
    src = open(os.path.join(here, "station.py"), encoding="utf-8").read()
    readme = open(os.path.join(here, "README.md"), encoding="utf-8").read()
    for text in (src, readme):
        assert "does not change Bluetooth profiles" not in text
        assert "never changes the system default, Bluetooth" not in text
    note = station.MIC_NOTE
    assert "headset mode only while you talk" in note and "playback quality drops" in note
    assert "Nothing is changed permanently" in note
    assert "only while you talk" in readme and "choose the headset/handsfree profile" not in readme
