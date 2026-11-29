"""Private stdio bridge: reuse shared HologramChat controller/guard/reply logic.

Changed 2026-11-10, reworked 2026-11-11. AppKit owns windows/audio; this child owns the
existing StationController and VoiceFlow, so macOS does not fork their safety contracts
(guarded sends, epochs, reply polling, draft preservation). No HTTP server or public IPC
is introduced: requests arrive as JSON lines on stdin from the app that started us, and
the single-instance activation socket is 0600 and same-UID only.

Protocol hygiene: stdout carries ONLY protocol lines. At start-up the real stdout is
moved to a private descriptor and fd 1 / ``sys.stdout`` are pointed at stderr (the app
writes stderr to heads.log), so a stray print() in shared code cannot corrupt the stream.
"""
from __future__ import annotations

import ctypes
import dataclasses
import fcntl
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from heads import autostart, backends, themes
from heads.config import Config, state_dir, store_custom_background
from heads.controller import StationController
from heads.ipc import ControlServer, MAX_LINE
from heads.ipc import parse_activation_url
from heads.session import TalkClient
from heads.voice_loop import VoiceFlow
from .dispatch import dispatcher
from .control import activation_socket_path

log = logging.getLogger("heads.mac.bridge")
_write_lock = threading.Lock()
_protocol = None  # set by main(): the private copy of the original stdout

_ATTACHMENT_ID = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif")
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_ATTACHMENTS_PER_TURN = 8
SPAWNABLE = ("claude", "codex", "opencode", "qwen", "hermes", "grok", "kimi", "antigravity")
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def emit(data):
    line = json.dumps(data, ensure_ascii=False) + "\n"
    with _write_lock:
        stream = _protocol or sys.stdout
        stream.write(line)
        stream.flush()


class NativeAudio:
    """The controller's audio engine, implemented as messages to the Swift app."""

    def __init__(self, ctrl):
        self.ctrl = ctrl
        self.on_transcript = None
        self._speaking = {}
        self._owner = None
        self._segment = False
        self._echo = {}
        self.devices = {"input_label": "macOS system input", "output_label": "macOS system output"}

    def capture_owner(self):
        return (self._owner, "native") if self._owner else None

    def segment_active(self, lane):
        return self._owner == lane and self._segment

    def _set_state(self, lane, state):
        self.ctrl.set_voice_state(lane, state)

    def _err(self, lane, code, message):
        self.ctrl.note_error_line(lane, code, message)
        self.ctrl.set_status(lane, message)
        self._set_state(lane, "error")

    def ptt_down(self, lane, origin="button"):
        if self._owner == lane and self._segment:
            return  # autorepeat / re-entry while held: exactly one hold (Linux parity)
        if self._owner and self._owner != lane and self.ctrl.lanes[self._owner].channel_on:
            self._err(lane, "channel-busy",
                      f"voice channel is open on the other head ({self._owner}) — close it "
                      "before push-to-talk here (no lane switch mid-utterance)")
            return
        self.ctrl.invalidate_lane(lane, "new push-to-talk utterance")
        self._begin(lane, False)

    def _begin(self, lane, channel):
        if self.ctrl.is_muted():
            self._err(lane, "muted", "Unmute voice before recording")
            return
        if self._owner and self._owner != lane:
            self._err(lane, "capture-busy", "The other head owns the microphone")
            return
        self.cancel_speak(lane, "microphone opened")
        self._owner, self._segment = lane, not channel
        self._set_state(lane, "listening" if channel else "recording")
        emit({"event": "audio", "action": "capture", "lane": lane, "channel": channel,
              # PTT inside an open channel borrows it; the channel resumes afterwards.
              "resume_channel": bool(not channel and self.ctrl.lanes[lane].channel_on),
              "tag": {**self.ctrl.capture_clip_tag(lane), "epoch": self.ctrl.epoch(lane)},
              "silence_ms": self.ctrl.speech_pref("silence_ms"),
              "max_seconds": self.ctrl.cfg["audio"].get("max_utterance_s", 300),
              # the voice-activity threshold the Linux recorder reads (config audio.vad_on_rms)
              "vad_on_rms": self.ctrl.cfg["audio"].get("vad_on_rms", 0.02)})

    def ptt_up(self, lane):
        if self._owner == lane:
            emit({"event": "audio", "action": "finish_capture", "lane": lane})

    def toggle_channel(self, lane):
        item = self.ctrl.lanes[lane]
        if item.channel_on:
            item.channel_on = False
            self.cancel_lane_capture(lane, "voice channel closed")
        else:
            item.channel_on = True
            self._begin(lane, True)
        self.ctrl.refresh_views()

    def cancel_lane_capture(self, lane, reason="cancelled"):
        if self._owner == lane:
            self._owner, self._segment = None, False
            emit({"event": "audio", "action": "cancel_capture", "lane": lane, "reason": reason})
        self._set_state(lane, "idle")

    def lane_hidden(self, lane):
        self.ctrl.lanes[lane].channel_on = False
        self.cancel_lane_capture(lane, "head hidden")
        self.cancel_speak(lane, "head hidden")

    def cancel_speak(self, lane, reason="cancelled"):
        held = self._speaking.pop(lane, None)
        if held:
            held["cancel"].set()
        emit({"event": "audio", "action": "cancel_speech", "lane": lane, "reason": reason})

    def drop_held_speech(self, lane, reason="cancelled"):
        self.cancel_speak(lane, reason)

    def set_mute_all(self, on, **kwargs):
        if on:
            for lane in self.ctrl.lanes:
                self.ctrl.lanes[lane].channel_on = False
                self.cancel_lane_capture(lane, "muted")
                self.cancel_speak(lane, "muted")

    def spoken_echo_context(self, lane):
        return self._echo.get(lane, {})

    def speak(self, lane, text, meta=None):
        identity = self.ctrl.speech_identity(lane)
        if identity.get("problem"):
            self._err(lane, "voice-unavailable", identity["problem"])
            return
        self.cancel_speak(lane, "new speech")
        token = uuid.uuid4().hex
        self._speaking[lane] = {"cancel": threading.Event(), "token": token, "text": text}
        self._echo[lane] = {"text": text, "end": time.time()}
        self._set_state(lane, "thinking")
        emit({"event": "audio", "action": "speak", "lane": lane, "text": text,
              "token": token, "epoch": self.ctrl.epoch(lane), "identity": identity,
              "meta": meta or {}})

    def shutdown(self):
        self.set_mute_all(True)


class NativeController(StationController):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.terminals = []
        self.tts_status = {}
        self.native_mapped = False
        self.native_pid = int(os.environ.get("HOLO_NATIVE_PID", "0") or 0)
        # Linux Station parity (2026-11-24): the lane's "earlier" box (show every session this
        # lane recorded, not only the selected one) and the Lab / local-model truth behind
        # "＋ Spawn ▾ → Local", "Thinking" and the local lane's SESSION line.
        self.earlier = {}
        self.lab = {}
        self.local = {}

    def start_lab_poll(self, interval=5.0):
        """Poll the Lab and resolve the local model off the main thread (both can take seconds
        when a service is down), and publish only when the answer changes."""
        def loop():
            while not self._stop.is_set():
                try:
                    lab = dict(self.client.lab_ping() or {})
                except Exception as exc:
                    lab = {"ready": False, "error": str(exc)}
                try:
                    info = backends.resolve(router_base=self.cfg.get("router_base"),
                                            observatory_base=self.cfg.get("observatory_base"),
                                            local=self.cfg["local"])
                except Exception as exc:
                    info = {"ready": False, "reason": str(exc)}
                local = {"ready": bool(info.get("ready")), "display": str(info.get("display") or ""),
                         "reason": str(info.get("reason") or "")}

                def apply(lab=lab, local=local):
                    if (lab, local) != (self.lab, self.local):
                        self.lab, self.local = lab, local
                        self.refresh_views()
                    return False
                dispatcher.idle_add(apply)
                self._stop.wait(interval)
        threading.Thread(target=loop, daemon=True, name="mac-lab-poll").start()

    def _apply_feed(self, heads, terms, tts):
        self.terminals = list((terms or {}).get("terminals") or [])
        self.tts_status = dict(tts) if isinstance(tts, dict) else {}
        return super()._apply_feed(heads, terms, tts)

    def _refresh_views_now(self):
        emit({"event": "state", "data": self.snapshot()})
        return False

    def _apply_composer_result(self, lane_id, text, sent, why, ack=None):
        # ``ack`` (MAC-039) is the terminal input-box text the server saw when it refused an
        # "unconfirmed" send; the app offers Send anyway with exactly it. None: nothing to offer.
        emit({"event": "composer", "lane": lane_id, "text": text, "sent": sent, "why": why,
              "ack": None if sent else ack})
        return False

    def set_lane_visible(self, lane_id, visible):
        self.cfg.lane(lane_id)["visible"] = bool(visible)
        self.cfg.save()
        if not visible:
            self.invalidate_lane(lane_id, "head hidden")
            self.audio.lane_hidden(lane_id)
        self.refresh_views()

    def snapshot(self):
        lanes = []
        for lid, lane in self.lanes.items():
            session = self.session_for(lid)
            earlier = bool(self.earlier.get(lid))
            # "earlier" off: only the selected session (no cross-session leak, Linux parity)
            entries = [dataclasses.asdict(e) for e in self.transcript(lid).entries
                       if earlier or e.session_id == session][-120:]
            lanes.append({"id": lid, "name": lane.head_name or ("Agent" if lid == "cli" else "Local model"),
                          "slug": lane.head_slug, "pane": lane.pane_id, "title": lane.pane_title,
                          "visible": bool(self.cfg.lane(lid).get("visible")),
                          "status": lane.status, "phase": lane.phase(), "voice_state": lane.voice_state,
                          "channel": lane.channel_on, "epoch": self.epoch(lid), "messages": entries,
                          "earlier": earlier})
        return {"lanes": lanes, "terminals": self.terminals, "mode": self.mode,
                "muted": self.is_muted(), "services": self.services_ok,
                "voice_settings": self.voice_settings,
                "speech": {"tts_engine": self.selected_tts_engine(),
                           "stt_engine": str(self.speech_pref("stt_engine") or ""),
                           "silence_ms": self.speech_pref("silence_ms"),
                           "tts_status": self.tts_status},
                "obs": self.cfg["observatory_base"],
                "sidecar": self.cfg["sidecar_base"], "audio": self.cfg["audio"],
                "appearance": self.cfg["ui"], "backdrop": backdrop(self.cfg), "look": look(self.cfg),
                "lab": {"ready": bool(self.lab.get("ready")), "model": str(self.lab.get("model") or ""),
                        "thinking": bool(self.lab.get("thinking"))},
                "local": dict(self.local)}

    def _native_mode(self, mode, source, nonce):
        old = self.mode
        self.mode, self.native_mapped = mode, False
        if mode == "station" and not any(self.cfg.lane(lid).get("visible") for lid in ("cli", "local_llm")):
            # Closing every floating head saves both lanes hidden; the Station then showed the
            # agent lane but refused its voice ("head is hidden") and dropped Test voice /
            # Listen. Opening the Station shows the coding-agent head (2026-11-24).
            self.cfg.lane("cli")["visible"] = True
            self.cfg.save()
        self._record_activation(mode, source, nonce, old)
        emit({"event": "mode", "mode": mode})
        return {"ok": True, "mode": mode}

    def enter_station(self, source="gear", nonce=""):
        return self._native_mode("station", source, nonce)

    def enter_heads(self, source="back", nonce=""):
        return self._native_mode("heads", source, nonce)

    def present_current(self, source="launcher", nonce=""):
        return self._native_mode(self.mode, source, nonce)

    def presentation_state(self):
        return {"pid": os.getpid(), "native_pid": self.native_pid, "mode": self.mode,
                "station_mapped": self.native_mapped and self.mode == "station",
                "floaters_mapped": self.visible_lanes() if self.native_mapped and self.mode == "heads" else [],
                "station_heads": self.visible_lanes() if self.mode == "station" else [],
                "visible_lanes": self.visible_lanes(),
                "capture_owner": list(self.audio.capture_owner() or []) if self.audio else [],
                "activation": dict(self.last_activation),
                "package": str(Path(__file__).resolve().parents[2]), "updated_at": time.time()}

    def quit(self):
        if self._quitting:
            return
        self._quitting = True
        self.stop_feed()
        if self.flow:
            self.flow.shutdown()
        if self.audio:
            self.audio.shutdown()
        emit({"event": "quit"})


class MacControlServer(ControlServer):
    """Same validation/dispatch as Linux; a thread instead of a GLib watch."""

    def start(self):
        try:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            Path(self.path).unlink(missing_ok=True)  # we hold the instance lock: stale
            self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            old = os.umask(0o177)
            try:
                self._sock.bind(self.path)
            finally:
                os.umask(old)
            os.chmod(self.path, 0o600)
            self._sock.listen(4)
            self._sock.settimeout(0.5)
            self.stopped = threading.Event()
            threading.Thread(target=self._serve, daemon=True, name="mac-activation").start()
            return True
        except OSError:
            log.exception("Mac activation socket failed")
            return False

    def _peer_ok(self, conn):
        uid, gid = ctypes.c_uint32(), ctypes.c_uint32()
        getpeereid = ctypes.CDLL(None).getpeereid
        getpeereid.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32)]
        return getpeereid(conn.fileno(), ctypes.byref(uid), ctypes.byref(gid)) == 0 and uid.value == os.getuid()

    def _serve(self):
        while not self.stopped.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(1)
                try:
                    if not self._peer_ok(conn):
                        conn.sendall(b'{"ok": false, "error": "peer refused"}\n')
                        continue
                    raw = b""
                    while b"\n" not in raw and len(raw) <= MAX_LINE:
                        part = conn.recv(512)
                        if not part:
                            break
                        raw += part
                    conn.sendall((json.dumps(self.dispatch(raw.split(b"\n", 1)[0])) + "\n").encode())
                except (OSError, AttributeError):
                    log.exception("Mac activation refused")

    def stop(self):
        stopped = getattr(self, "stopped", None)
        if stopped is not None:
            stopped.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        Path(self.path).unlink(missing_ok=True)


def _loopback_only(cfg):
    for name in ("observatory_base", "sidecar_base", "router_base"):
        u = urlsplit(str(cfg[name] or ""))
        if (u.scheme not in ("http", "https") or u.hostname not in LOOPBACK
                or u.username or u.password):
            raise ValueError(f"{name} must be a local loopback service URL")


def initialize():
    cfg = Config()
    _loopback_only(cfg)
    ctrl = NativeController(cfg)
    ctrl.client = TalkClient(cfg)
    ctrl.audio = NativeAudio(ctrl)
    ctrl.flow = VoiceFlow(ctrl, ctrl.client, ctrl.audio, cfg)
    ctrl.start_feed()
    ctrl.start_lab_poll()
    return ctrl


def _attachment_ids(value):
    if value in (None, ""):
        return []
    if (not isinstance(value, list) or len(value) > MAX_ATTACHMENTS_PER_TURN
            or not all(isinstance(v, str) and _ATTACHMENT_ID.match(v) for v in value)):
        raise ValueError("attachments must be at most 8 attachment ids")
    return list(value)


# The Station scene (2026-11-24): the Linux Station paints themes.BACKGROUNDS behind the heads
# and chats (station_head.install_station_css); the native Mac Station painted a flat colour.
# The bridge resolves the same choice, file and veil, and sends them as plain data.
ASSET_DIR = Path(__file__).resolve().parents[2] / "assets"
_VEIL_STOP = re.compile(r"rgba\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)\s*\)\s*([\d.]+%)?")
_VEIL_AT = re.compile(r"\bat\s+([\d.]+)%\s+([\d.]+)%")


def _veil(css: str) -> dict:
    """A themes.BACKGROUNDS veil (CSS gradient) as data SwiftUI can draw.

    stops: [red, green, blue, opacity, location], all 0–1. A stop without a percentage is
    spread evenly, as CSS does. center: the radial gradient's "at X% Y%" (0–1)."""
    stops = [[float(r) / 255, float(g) / 255, float(b) / 255, float(a),
              float(at[:-1]) / 100 if at else None] for r, g, b, a, at in _VEIL_STOP.findall(css)]
    for i, stop in enumerate(stops):
        if stop[4] is None:
            stop[4] = i / (len(stops) - 1) if len(stops) > 1 else 0.0
    at = _VEIL_AT.search(css)
    return {"kind": "radial" if css.lstrip().startswith("radial") else "linear",
            "center": [float(at.group(1)) / 100, float(at.group(2)) / 100] if at else [0.5, 0.5],
            "stops": stops}


def backdrop(cfg) -> dict:
    """The Station scene for the native app: the chosen background, its image file ("" when
    the file is missing, which leaves the veil over the base colour, Linux parity) and the
    choices for the BG picker."""
    key = themes.background_key(cfg)
    custom = (cfg["ui"] or {}).get("custom_background", "")
    return {"key": key,
            "image": themes.background_path(key, str(ASSET_DIR), custom),
            "veil": _veil(themes.BACKGROUNDS[key]["veil"]),
            "has_custom": bool(themes.background_path("custom", "", custom)),
            "choices": [{"key": k, "label": v["label"], "full_label": v["full_label"]}
                        for k, v in themes.BACKGROUNDS.items()]}


def _css_rgba(value: str) -> list:
    """"#rrggbb" or "rgba(r,g,b,a)" from themes._PALETTES as [red, green, blue, opacity] (0–1)."""
    value = str(value).strip()
    if value.startswith("#") and len(value) == 7:
        return [int(value[i:i + 2], 16) / 255 for i in (1, 3, 5)] + [1.0]
    found = _VEIL_STOP.match(value)
    if not found:
        raise ValueError(f"not a palette colour: {value}")
    r, g, b, a, _ = found.groups()
    return [float(r) / 255, float(g) / 255, float(b) / 255, float(a)]


def look(cfg) -> dict:
    """The chat Template (themes.THEMES): the Linux Station re-colours both lanes with its
    palette (accent, cards, bars, header); the native app gets the same colours as data."""
    key = themes.theme_key(cfg)
    palette = themes._PALETTES[key]
    colours = {name: _css_rgba(palette[name])
               for name in ("acc", "acc2", "card", "line", "bar", "bar_line", "dock", "header",
                            "header_line")}
    return {"key": key, "palette": {**colours, "radius": float(palette.get("radius", 14))},
            "choices": [{"key": k, "label": v["label"], "full_label": v["full_label"]}
                        for k, v in themes.THEMES.items()]}


def _set_theme(ctrl, value):
    if value not in themes.THEMES:
        raise ValueError("unknown template")
    ctrl.cfg["ui"]["theme"] = value
    ctrl.cfg.save()
    ctrl.refresh_views()


def _follow_pane(ctrl, lane, pane):
    """Talk to ``pane`` in ``lane``, exactly as the Linux Station's TALKING TO / spawn do:
    set the pane, then ``flow.note_selection_changed`` so the reply watcher re-baselines on the
    NEW session. Without it (Mac, until 2026-11-24) the watcher kept the previous session's
    last turn and ledger floor, so a reply in the new session was never taken as the answer."""
    was = ctrl.lanes[lane].pane_id
    ctrl.cfg.lane(lane)["pane_id"] = pane
    ctrl.cfg.save()
    ctrl.set_lane_pane(lane, pane)
    if pane != was and ctrl.flow:
        ctrl.flow.note_selection_changed(lane)


def _spawn_local(ctrl):
    """"＋ Spawn ▾ → Local": an agent on the Lab's loaded model, talked to in the agent lane."""
    if not ctrl.lab.get("ready"):
        raise ValueError("start a model on the LAB page first")
    ctrl.note_station_line("cli", "spawning the local model agent…")

    def work():
        ok, result = ctrl.client.spawn_local_lab()

        def apply():
            pid = str(result.get("pane_id") or "")
            if ok and pid:
                _follow_pane(ctrl, "cli", pid)
            else:
                ctrl.note_station_line("cli", "local spawn failed: " + str(result.get("error") or "no pane"))
            return False
        dispatcher.idle_add(apply)
    threading.Thread(target=work, daemon=True, name="mac-spawn-local").start()


def _set_thinking(ctrl, on):
    """The shared Thinking toggle: the server relaunches the Lab's loaded model (~1 s)."""
    if not ctrl.lab.get("ready"):
        raise ValueError("start a model on the LAB page first")

    def work():
        ok, result = ctrl.client.set_thinking(on)

        def apply():
            if ok:
                ctrl.lab = {**ctrl.lab, "thinking": on}
                ctrl.refresh_views()
            else:
                ctrl.note_station_line("cli", "thinking toggle failed: " + str(result.get("error") or "no answer"))
            return False
        dispatcher.idle_add(apply)
    threading.Thread(target=work, daemon=True, name="mac-thinking").start()


def _listen_entry(ctrl, lane, key):
    """Per-message Listen (the Linux chat's 🔊 on a reply): speak that entry, not the latest."""
    session = ctrl.session_for(lane)
    for entry in ctrl.transcript(lane).entries:
        if entry.key == key and (ctrl.earlier.get(lane) or entry.session_id == session):
            ctrl.flow.speak_lane_text(lane, entry.meta.get("raw") or entry.text, {"source": "listen"})
            return
    raise ValueError("that message is no longer in this conversation")


def _restart_heads():
    """Settings → Restart heads: `bin/heads restart` in its own session (it stops this process
    cleanly, waits for the instance lock and starts this checkout again), as on Linux."""
    subprocess.Popen([autostart.LAUNCHER, "restart"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)
    log.info("restart requested from the Station (%s restart)", autostart.LAUNCHER)


# Settings → Voice options that live in this app's own config (Linux station.py keys):
# "Speak replies to messages I type in the terminal",
# "Longest single message" (station.UTTERANCE_CHOICES; station.py imports GTK, so not imported).
# early_end is not offered: the Mac recorder (Audio.swift) has no sentence check yet.
AUDIO_OPTIONS = {"follow_terminal": (True, False),
                 "max_utterance_s": (60, 120, 180, 300, 600)}


def _set_audio_option(ctrl, key, value):
    allowed = AUDIO_OPTIONS.get(key)
    if allowed is None:
        raise ValueError("unknown voice option")
    if isinstance(allowed[0], bool):
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be on or off")
    elif isinstance(value, bool) or value not in allowed:
        raise ValueError(f"{key} must be one of {', '.join(map(str, allowed))}")
    ctrl.cfg["audio"][key] = value
    ctrl.cfg.save()
    ctrl.refresh_views()


def _set_background(ctrl, value):
    if value not in themes.BACKGROUNDS:
        raise ValueError("unknown background")
    if value == "custom" and not themes.background_path(
            "custom", "", ctrl.cfg["ui"].get("custom_background", "")):
        raise ValueError("choose a custom background image first")
    ctrl.cfg["ui"]["background"] = value
    ctrl.cfg.save()
    ctrl.refresh_views()


def _set_custom_background(ctrl, raw):
    # The same store as the Linux "📥 Image": copied into ~/.config/desktop_head/backgrounds/.
    path = _image_file(raw)
    ctrl.cfg["ui"]["custom_background"] = store_custom_background(str(path))
    ctrl.cfg["ui"]["background"] = "custom"
    ctrl.cfg.save()
    ctrl.refresh_views()


def _image_file(raw) -> Path:
    path = Path(str(raw or ""))
    if not path.is_absolute() or path.suffix.lower() not in _IMAGE_SUFFIXES:
        raise ValueError("choose a PNG, JPEG, WebP or GIF image file")
    real = path.resolve()
    if not real.is_file():
        raise ValueError("the image file is not available")
    if real.stat().st_size > MAX_ATTACHMENT_BYTES:
        raise ValueError("images larger than 20 MB are not attached")
    return real


def _attach(ctrl, lane, req):
    pane = ctrl.lanes[lane].pane_id
    if lane != "cli" or not pane:
        raise ValueError("choose a live agent session before attaching an image")
    path = _image_file(req.get("path"))
    gesture = req.get("gesture") if req.get("gesture") in ("paste", "drop", "picker") else "picker"
    local = str(req.get("local_id") or "")[:64]

    def work():
        try:
            ok, info = ctrl.client.upload_attachment(pane, path.read_bytes(), path.name, gesture)
        except OSError as exc:
            ok, info = False, {"error": f"could not read the image: {exc}"}

        def apply():
            if ctrl.lanes[lane].pane_id != pane:
                # Chips belong to the pane they were staged for: never attach to another session.
                if ok and info.get("id"):
                    threading.Thread(target=ctrl.client.discard_attachment,
                                     args=(pane, str(info["id"])), daemon=True).start()
                emit({"event": "attachment", "lane": lane, "pane": pane, "local_id": local,
                      "ok": False, "error": "the selected conversation changed; image not attached"})
                return False
            emit({"event": "attachment", "lane": lane, "pane": pane, "local_id": local, "ok": ok,
                  "attachment": {"id": str(info.get("id") or ""), "name": path.name,
                                 "thumbnail_url": str(info.get("thumbnail_url") or "")} if ok else None,
                  "error": "" if ok else str(info.get("error") or "upload failed")})
            return False
        dispatcher.idle_add(apply)
    threading.Thread(target=work, daemon=True, name="mac-attach").start()


def _stop_lane(ctrl, lane, hard=False):
    """The Station's Stop (soft: Escape) and Abort (hard: Ctrl-C, 2026-11-24), in the order of
    the Linux ``StationWindow.stop_lane``; the server re-checks PROCESSING before either key.

    MAC-038 (2026-11-12): this used to ask only the server to stop the pane. The lane's capture,
    playback and a local model's pending answer went on, so the answer could still appear and
    be spoken after Stop. For the local model, which has no pane, it even requested
    ``/api/heads/sessions//stop``. Now the lane's native work is cancelled first (that also
    bumps its epoch, so a late answer is dropped), and a key is sent only for an agent lane
    with a selected session, by the server-gated stop that refuses an idle pane.
    """
    ctrl.flow.cancel_native_lane(lane, "Station abort" if hard else "Station stop")
    if lane == "local_llm":
        ctrl.set_status(lane, "local generation and speech cancelled")
        ctrl.note_station_line(lane, "Stop cancelled native voice work; no provider key was sent")
        return
    pane = ctrl.lanes[lane].pane_id
    if not pane:
        ctrl.set_status(lane, "native speech cancelled; no session selected — no key sent")
        return
    if not ctrl.client:
        ctrl.set_status(lane, "native speech cancelled; provider is unavailable — no key sent")
        return

    def work():
        result = ctrl.client.stop_pane(pane, hard=True) if hard else ctrl.client.stop_pane(pane)

        def apply():
            # "Stopped" for any 200 claimed a stop that a refused/idle pane never got.
            outcome = (("abort sent" if hard else "interrupt sent") if result.delivered else
                       f"not PROCESSING ({result.error or 'idle'}) — nothing sent")
            ctrl.set_status(lane, outcome)
            ctrl.note_station_line(lane, outcome)
            return False
        dispatcher.idle_add(apply)
    threading.Thread(target=work, daemon=True, name="mac-stop").start()


def command(ctrl, req):
    if not isinstance(req, dict):
        raise ValueError("request must be a JSON object")
    action = req.get("action")
    lane = req.get("lane", "cli")
    if lane not in ctrl.lanes:
        raise ValueError("unknown lane")
    if action == "snapshot":
        return ctrl.snapshot()
    if action == "activate":
        intent = parse_activation_url(str(req.get("url") or ""))
        return ctrl.handle_ipc({**intent, "source": "url"})
    if action == "mode":
        mode = req.get("mode")
        if mode not in ("heads", "station"):
            raise ValueError("unknown presentation")
        return ctrl._native_mode(mode, "native", "")
    if action == "presented":
        ctrl.native_mapped = req.get("mode") == ctrl.mode
        ctrl.publish_presentation()
    elif action == "select":
        pane = str(req.get("pane") or "")
        if pane and not any(str(p.get("pane_id")) == pane for p in ctrl.terminals):
            raise ValueError("session is not in the live session list")
        _follow_pane(ctrl, lane, pane)
    elif action == "send":
        text = str(req.get("text") or "").strip()
        if not text or len(text) > 12000:
            raise ValueError("message must be 1–12000 characters")
        kw = {"attachment_ids": _attachment_ids(req.get("attachments"))}
        ack = req.get("composer_ack")
        if ack is not None:
            # The operator's Send anyway (MAC-039): the server re-reads the terminal's input
            # box and refuses again unless it still shows exactly this text.
            if not isinstance(ack, str) or len(ack) > 12000:
                raise ValueError("composer_ack must be the input-box text that was shown")
            kw["composer_ack"] = ack
        ctrl.flow.typed_send(lane, text, **kw)
    elif action == "attach":
        _attach(ctrl, lane, req)
    elif action == "discard_attachment":
        att = str(req.get("id") or "")
        pane = str(req.get("pane") or "")
        if not _ATTACHMENT_ID.match(att) or not pane:
            raise ValueError("unknown attachment")
        threading.Thread(target=ctrl.client.discard_attachment, args=(pane, att), daemon=True).start()
    elif action == "ptt_down":
        ctrl.ptt_down(lane, origin=str(req.get("origin") or "button"))
    elif action == "ptt_up":
        ctrl.ptt_up(lane)
    elif action == "channel":
        ctrl.channel_clicked(lane)
    elif action == "resume_channel":
        if ctrl.lanes[lane].channel_on and ctrl.cfg.lane(lane).get("visible") and not ctrl.is_muted():
            ctrl.audio._begin(lane, True)
    elif action == "mute":
        ctrl.set_mute_all(bool(req.get("value")))
    elif action == "visible":
        ctrl.set_lane_visible(lane, bool(req.get("value")))
    elif action == "cancel":
        ctrl.invalidate_lane(lane, "native cancellation")
        ctrl.audio.cancel_lane_capture(lane)
        ctrl.audio.cancel_speak(lane)
    elif action == "audio_state":
        state = str(req.get("state") or "idle")
        if state not in ("idle", "listening", "recording", "transcribing", "talking", "error"):
            raise ValueError("unknown audio state")
        if state in ("recording", "listening"):
            ctrl.audio._owner, ctrl.audio._segment = lane, state == "recording"
        elif state == "transcribing":
            # Hold reply speech through ASR, until on_transcript atomically
            # applies the shared stop/echo/send policy. No old-reply gap.
            ctrl.audio._owner, ctrl.audio._segment = lane, True
        elif state in ("idle", "error") and ctrl.audio._owner == lane:
            ctrl.audio._owner, ctrl.audio._segment = None, False
        if state in ("idle", "error"):
            token = req.get("token")
            item = ctrl.audio._speaking.get(lane)
            if item and item.get("token") == token:
                ctrl.audio._speaking.pop(lane)["cancel"].set()
                ctrl.audio._echo.setdefault(lane, {})["end"] = time.time()
            if state == "error":
                ctrl.lanes[lane].channel_on = False
                ctrl.audio._err(lane, "native-audio", str(req.get("error") or "Native audio failed")[:300])
        ctrl.audio._set_state(lane, state)
        ctrl.set_agent_talking(lane, state == "talking")
    elif action == "transcript":
        tag = req.get("tag") or {}
        if tag.get("epoch") != ctrl.epoch(lane) or tag.get("pane_id", "") != ctrl.lanes[lane].pane_id:
            if ctrl.audio._owner == lane:
                ctrl.audio._owner, ctrl.audio._segment = None, False
            ctrl.audio._set_state(lane, "idle")
            return {"ok": False, "error": "capture cancelled because the selected conversation changed"}
        ctrl.audio.on_transcript(lane, str(req.get("text") or ""), req.get("meta") or {}, tag)
        if ctrl.audio._owner == lane:
            ctrl.audio._owner, ctrl.audio._segment = None, False
        if ctrl.lanes[lane].voice_state != "error":
            ctrl.audio._set_state(lane, "idle")
    elif action == "listen":
        entry = ctrl.transcript(lane).latest_reply(ctrl.session_for(lane))
        if entry:
            ctrl.flow.speak_lane_text(lane, entry.meta.get("raw") or entry.text, {"source": "listen"})
    elif action == "test_voice":
        ctrl.audio.speak(lane, "HologramChat is ready on your Mac.", meta={"source": "test"})
    elif action == "stop":
        _stop_lane(ctrl, lane)
    elif action == "spawn":
        agent = str(req.get("agent") or "codex")
        if agent not in SPAWNABLE:
            raise ValueError("unknown agent")

        def work():
            ok, result = ctrl.client.spawn_pane(agent)

            def apply():
                if ok:
                    _follow_pane(ctrl, lane, str(result.get("pane_id") or ""))
                else:
                    ctrl.set_status(lane, str(result.get("error") or "Agent could not start"))
                return False
            dispatcher.idle_add(apply)
        threading.Thread(target=work, daemon=True).start()
    elif action == "speech_settings":
        def saved(ok, error=""):
            # a refused or failed save used to vanish; say so where the operator is looking
            if not ok:
                ctrl.set_status("cli", f"voice settings not saved: {error or 'refused'}")
            ctrl.refresh_views()
        ctrl.save_speech_settings(req.get("settings") or {}, on_done=saved)
    elif action == "background":
        _set_background(ctrl, str(req.get("value") or ""))
    elif action == "custom_background":
        _set_custom_background(ctrl, req.get("path"))
    elif action == "theme":
        _set_theme(ctrl, str(req.get("value") or ""))
    elif action == "earlier":
        ctrl.earlier[lane] = bool(req.get("value"))
        ctrl.refresh_views()
    elif action == "abort":
        _stop_lane(ctrl, lane, hard=True)
    elif action == "spawn_local":
        _spawn_local(ctrl)
    elif action == "thinking":
        _set_thinking(ctrl, bool(req.get("value")))
    elif action == "listen_entry":
        _listen_entry(ctrl, lane, str(req.get("key") or ""))
    elif action == "restart_heads":
        _restart_heads()
    elif action == "audio_option":
        _set_audio_option(ctrl, str(req.get("key") or ""), req.get("value"))
    elif action == "quit":
        ctrl.quit()
    else:
        raise ValueError("unknown action")
    return {"ok": True}


def _take_protocol_stdout():
    """Keep fd 1 for the protocol privately; route print()/fd 1 to stderr."""
    global _protocol
    _protocol = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr


def main():
    os.umask(0o077)
    _take_protocol_stdout()
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = Path(state_dir())
    root.mkdir(parents=True, exist_ok=True)
    lock = (root / "instance.lock").open("a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        emit({"event": "fatal", "error": "HologramChat is already running"})
        return 2
    lock.seek(0)
    lock.truncate()
    lock.write(str(os.getpid()))
    lock.flush()
    try:
        ctrl = dispatcher.call(initialize)
    except Exception as exc:  # noqa: BLE001 - reported to the app, then exit
        log.exception("controller start failed")
        emit({"event": "fatal", "error": f"HologramChat controller could not start: {exc}"})
        return 1
    try:
        server = MacControlServer(activation_socket_path(state_dir(), create=True),
                                  lambda req: dispatcher.call(ctrl.handle_ipc, req))
    except RuntimeError as exc:
        emit({"event": "fatal", "error": str(exc)})
        dispatcher.call(ctrl.quit)
        return 1
    if not server.start():
        emit({"event": "fatal", "error": "Private activation socket could not start"})
        dispatcher.call(ctrl.quit)
        return 1
    ctrl.ipc = server
    signal.signal(signal.SIGTERM, lambda *_: (dispatcher.call(ctrl.quit), sys.exit(0)))
    log.info("bridge ready pid=%s app=%s", os.getpid(), ctrl.native_pid)
    try:
        emit({"event": "ready", "data": dispatcher.call(ctrl.snapshot)})
        for raw in sys.stdin:
            req = None
            try:
                if len(raw) > 2_000_000:
                    raise ValueError("request exceeds bridge limit")
                req = json.loads(raw)
                result = dispatcher.call(command, ctrl, req)
                emit({"id": req.get("id") if isinstance(req, dict) else None, "result": result})
            except Exception as exc:  # noqa: BLE001 - every request gets a reply
                emit({"id": req.get("id") if isinstance(req, dict) else None, "error": str(exc)[:500]})
            if ctrl._quitting:
                break
    finally:
        server.stop()
        dispatcher.call(ctrl.quit)
        (root / "presentation.json").unlink(missing_ok=True)
        lock.close()
        log.info("bridge stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
