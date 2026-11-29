#!/usr/bin/env python3
"""Live battery for the Floating Head Station (card §1/§4/§5 acceptance evidence).

Drives the REAL desktop app the way an operator does — XTEST pointer on the
head's own round buttons, real global hotkeys, real audio — and reads truth back
from the app's timing journal (each round trip carries its own endpoints AND the
conditions that produced it). Nothing is mocked: STT, the guarded send, the
agent's committed turn, TTS synthesis, playback and the mouth envelope all run.

  audio in   = sidecar /speak of a short question, played through the output
               device; capture uses that device's monitor, which the app labels
               TEST INPUT (explicit opt-in, isolated QA config). This proves the
               full pipeline; it is NOT proof of a human microphone (see the
               disclosure in the report).
  truth out  = <heads state dir>/timing/round_trips.jsonl

Usage (system python, live $DISPLAY, app already running on --config):
  /usr/bin/python3 heads/qa/live_battery.py --config <cfg> --lane cli --samples 5
  /usr/bin/python3 heads/qa/live_battery.py --config <cfg> --mode hotkey
  /usr/bin/python3 heads/qa/live_battery.py --config <cfg> --mode cross-lane
  /usr/bin/python3 heads/qa/live_battery.py --config <cfg> --mode borrow
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

from Xlib import XK, X, display            # noqa: E402
from Xlib.ext import xtest                  # noqa: E402
from heads.config import Config, state_dir  # noqa: E402
from heads import devices as device_policy  # noqa: E402

SIDECAR = os.environ.get("STT_SIDECAR", "http://127.0.0.1:8178")
JOURNAL = os.path.join(state_dir(), "timing", "round_trips.jsonl")
PROC_ROOT = "/proc"
_APP_OWNER_IDENTITY = None

QUESTIONS = [
    "What is twelve plus thirty? Answer in one short spoken sentence.",
    "Name the planet fourth from the sun in one short sentence.",
    "How many sides does a triangle have? One short sentence.",
    "Say the capital of France in one short sentence.",
    "What is seven times eleven? One short spoken sentence.",
    "Name one primary colour in a single short sentence.",
    "How many minutes are in an hour? One short sentence.",
]


def drive(*args, lane="", timeout=30):
    cmd = ["/usr/bin/python3", os.path.join(HERE, "drive_overlay.py")] + list(args)
    if lane:
        cmd = cmd + ["--lane=" + lane]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                       env={**os.environ, "DISPLAY": os.environ.get("DISPLAY", ":0")})
    return r.stdout.strip() or r.stderr.strip()


def speak_to_file(text: str, path: str, timeout: float = 90.0) -> bool:
    import urllib.request as u
    data = json.dumps({"text": text}).encode()
    rq = u.Request(SIDECAR + "/speak", data=data,
                   headers={"Content-Type": "application/json"}, method="POST")
    try:
        with u.urlopen(rq, timeout=timeout) as r:
            blob = r.read()
    except Exception as e:
        print(f"  ! /speak failed: {e}")
        return False
    if not blob:
        print("  ! /speak returned no audio")
        return False
    open(path, "wb").write(blob)
    return True


def play(wav: str, out_device: str, seconds_hint: float):
    """Play a wav into the SAME device the QA input monitors (a real recording
    path through the output device, not an internal shortcut)."""
    args = ["/usr/bin/python3", "-c",
            f"""
import gi; gi.require_version('Gst','1.0')
from gi.repository import Gst, GLib
Gst.init(None)
sink = 'pulsesink device="{out_device}" sync=true' if "{out_device}" else 'pulsesink'
p = Gst.parse_launch('filesrc location="{wav}" ! wavparse ! audioconvert ! audioresample ! ' + sink)
p.set_state(Gst.State.PLAYING)
loop = GLib.MainLoop()
GLib.timeout_add(int({seconds_hint} * 1000 + 350), loop.quit)
loop.run()
p.set_state(Gst.State.NULL)
"""]
    subprocess.run(args, timeout=max(15.0, seconds_hint + 8.0), check=True)


def wav_seconds(wav: str) -> float:
    try:
        import wave
        with wave.open(wav, "rb") as w:
            return max(0.6, w.getnframes() / float(w.getframerate()))
    except Exception:
        return 1.5


def journal_lines_from(offset: int) -> list[dict]:
    out = []
    try:
        with open(JOURNAL, "r", encoding="utf-8") as fh:
            fh.seek(offset)
            for ln in fh:
                try:
                    out.append(json.loads(ln))
                except Exception:
                    pass
    except FileNotFoundError:
        pass
    return out


def wait_for_round_trip(offset: int, lane: str, mode: str,
                        timeout: float = 120.0) -> dict:
    """Wait for one fresh, lane-matched round trip through speech completion.

    PTT must have its own ptt_down marker; hands-free must have a VAD start and
    may not be driven by a PTT click. A generic old journal row can never make
    this call pass because only bytes appended after `offset` are considered.
    """
    deadline = time.monotonic() + timeout
    seen = offset
    rt_id = ""
    events: dict[str, dict] = {}
    while time.monotonic() < deadline:
        try:
            size = os.path.getsize(JOURNAL)
        except OSError:
            size = 0
        if size < seen:       # log was rotated/truncated; fail closed
            return {"error": "timing journal was truncated during the sample"}
        rows = journal_lines_from(seen)
        if rows:
            try:
                with open(JOURNAL, "rb") as fh:
                    fh.seek(seen)
                    for line in fh:
                        seen += len(line)
            except OSError:
                return {"error": "timing journal became unavailable"}
        for row in rows:
            rid = str(row.get("rt_id") or "")
            if not rid.startswith(lane + "-"):
                continue
            name = str(row.get("name") or "")
            if not rt_id:
                wanted = "ptt_down" if mode in ("ptt", "hotkey") else "vad_speech_start"
                if name != wanted:
                    continue
                if mode == "hotkey" and row.get("origin") != "key":
                    continue
                if mode == "ptt" and row.get("origin") != "button":
                    continue
                rt_id = rid
            if rid != rt_id:
                continue
            events.setdefault(name, row)
        if rt_id and "speech_done" in events:
            needed = {"speech_end", "clip_captured", "stt_done", "final_ready",
                      "tts_request", "first_audio_pushed", "mouth_onset", "speech_done"}
            if mode in ("ptt", "hotkey"):
                needed.add("ptt_release")
                needed.add("ptt_down")
            else:
                needed.add("vad_speech_start")
                needed.add("vad_deadline")
            if lane == "cli":
                needed.add("sent")
            elif lane == "local_llm":
                needed.update(("request_sent", "response_complete"))
            missing = sorted(needed - events.keys())
            if missing:
                return {"rt_id": rt_id, "error": "round trip missing required events",
                        "missing_events": missing,
                        "event_names": sorted(events)}
            stt = events["stt_done"]
            if not stt.get("ok") or int(stt.get("chars") or 0) <= 0:
                return {"rt_id": rt_id, "error": "STT did not produce text",
                        "stt_done": stt}
            final = events["final_ready"]
            if not final.get("final_flag", final.get("final", True)):
                return {"rt_id": rt_id, "error": "reply was not marked final",
                        "final_ready": final}
            if lane == "cli" and not events["sent"].get("ok"):
                return {"rt_id": rt_id,
                        "error": "agent turn was not committed successfully",
                        "sent": events["sent"]}
            if lane == "local_llm" and (
                    not events["request_sent"].get("ok")
                    or not events["response_complete"].get("ok")):
                return {"rt_id": rt_id,
                        "error": "local request or final response did not complete",
                        "request_sent": events["request_sent"],
                        "response_complete": events["response_complete"]}
            if not events["mouth_onset"].get("rms"):
                return {"rt_id": rt_id, "error": "mouth onset lacks measured envelope",
                        "mouth_onset": events["mouth_onset"]}
            context = next((r for r in rows if r.get("rt_id") == rt_id
                            and r.get("name") == "_context"), {})
            if not context:
                # Context may have preceded the candidate marker by a few bytes;
                # reconstruct it only from this fresh rt, never an older one.
                context = next((r for r in journal_lines_from(offset)
                                if r.get("rt_id") == rt_id
                                and r.get("name") == "_context"), {})
            return {"rt_id": rt_id, "lane": lane, "mode": mode,
                    "events": events, "context": context,
                    "metrics": _metrics_from_events(events),
                    "speech_done": events["speech_done"]}
        time.sleep(0.2)
    return {"error": f"no complete fresh {mode} round trip within {timeout:.0f}s",
            "rt_id": rt_id, "event_names": sorted(events)}


def _metrics_from_events(events: dict) -> dict:
    def delta(first: str, last: str):
        a = events.get(first, {}).get("mono")
        b = events.get(last, {}).get("mono")
        return round(float(b) - float(a), 4) if a is not None and b is not None else None
    return {
        "final_ready_to_first_audio_pushed_s": delta("final_ready", "first_audio_pushed"),
        "final_ready_to_mouth_onset_s": delta("final_ready", "mouth_onset"),
        "speech_end_to_speech_done_s": delta("speech_end", "speech_done"),
        "played_s": events.get("speech_done", {}).get("played_s"),
    }


def file_offset() -> int:
    try:
        return os.path.getsize(JOURNAL)
    except OSError:
        return 0


def app_instance_identity() -> dict | None:
    """Return the verified app owner from this XDG state's single-instance lock.

    The app can be launched through ``python -m heads`` or the
    documented ``native_inspector.py`` observer, so Pulse's application name is
    not a reliable identity. The locked PID plus its live /proc command line is.
    """
    lock_path = os.path.join(state_dir(), "instance.lock")
    try:
        with open(lock_path, encoding="ascii") as fh:
            raw_pid = fh.read().strip()
        pid = int(raw_pid)
        if pid <= 0:
            return None
        proc_dir = os.path.join(PROC_ROOT, str(pid))
        with open(os.path.join(proc_dir, "cmdline"), "rb") as fh:
            raw_cmdline = fh.read()
        cmdline = [part.decode("utf-8", "replace") for part in raw_cmdline.split(b"\0")
                   if part]
        if not cmdline:
            return None
        try:
            with open(os.path.join(proc_dir, "stat"), encoding="utf-8") as fh:
                stat = fh.read()
            close = stat.rfind(")")
            if close >= 0 and stat[close + 2:close + 3] == "Z":
                return None
        except OSError:
            return None
    except (OSError, ValueError):
        return None

    joined = " ".join(cmdline).lower()
    is_app = ("-m heads" in joined or "bin/heads" in joined
              or "native_inspector.py" in joined)
    if not is_app:
        return None
    return {"pid": pid, "cmdline": cmdline, "lock_path": lock_path}


def held_capture_count() -> int:
    """Count only source-outputs owned by the verified app instance PID.

    An uninspectable lock, /proc identity, or Pulse listing returns -1 so a
    caller refuses to toggle controls under uncertain capture ownership.
    """
    owner = _APP_OWNER_IDENTITY or app_instance_identity()
    if not owner:
        return -1
    try:
        res = subprocess.run(["pactl", "-f", "json", "list", "source-outputs"],
                             capture_output=True, text=True, timeout=4,
                             check=True)
        streams = json.loads(res.stdout or "[]")
        if isinstance(streams, dict):
            streams = (streams.get("source-outputs")
                       or streams.get("source_outputs")
                       or streams.get("data"))
        if not isinstance(streams, list):
            return -1
    except Exception:
        return -1
    owner_pid = int(owner["pid"])
    n = 0
    for stream in streams:
        if not isinstance(stream, dict):
            return -1
        props = stream.get("properties") or {}
        if not isinstance(props, dict):
            return -1
        raw_pid = props.get("application.process.id")
        if raw_pid in (None, ""):
            # A stream without owner metadata makes a zero count unprovable.
            return -1
        try:
            stream_pid = int(raw_pid)
        except (TypeError, ValueError, OverflowError):
            return -1
        if stream_pid == owner_pid:
            n += 1
    return n


def wait_capture_count(want: int, timeout: float = 2.5) -> int:
    end = time.monotonic() + timeout
    last = -1
    while time.monotonic() < end:
        last = held_capture_count()
        if last == want:
            return last
        if last > want:
            return last
        time.sleep(0.1)
    return last


def input_decision(cfg: dict) -> dict:
    audio = cfg.get("audio") or {}
    devices = device_policy.input_devices()
    try:
        default = subprocess.run(["pactl", "get-default-source"],
                                 capture_output=True, text=True, timeout=3,
                                 check=True).stdout.strip()
    except Exception as e:
        return {"state": "device-query-failed", "reason": str(e)}
    return device_policy.choose_input(
        audio.get("input_device") or "", devices, default,
        bool(audio.get("allow_test_input")))


def default_output(configured: str) -> str:
    if configured:
        return configured
    try:
        return subprocess.run(["pactl", "get-default-sink"],
                              capture_output=True, text=True, timeout=3,
                              check=True).stdout.strip()
    except Exception:
        return ""


def write_result(path: str, obj: dict):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, sort_keys=True) + "\n")


def channel_toggle(lane: str):
    return drive("click", "channel", lane=lane, timeout=5)


def ensure_channel_off(lane: str = "cli", tries: int = 2):
    """PTT samples need a quiet device: if ANY capture is open (a channel left
    on by a previous run), toggle this lane's channel control and re-check, so
    the sample measures a real press->release utterance instead of inheriting
    someone else's stream."""
    seen = []
    for _ in range(tries):
        n = held_capture_count()
        seen.append(n)
        if n < 0:
            return {"channel_clear": False, "captures_seen": seen,
                    "cleanup_lane": lane,
                    "error": "cannot inspect capture ownership; refusing channel toggle"}
        if n == 0:
            return {"channel_clear": True, "captures_seen": seen}
        # Route the cleanup click to the explicitly requested lane. If that
        # lane does not own the existing source, stop and report ambiguity;
        # never keep toggling the other floating head by accident.
        res = drive("click", "channel", lane=lane)
        time.sleep(0.5)
        if held_capture_count() > 0:
            return {"channel_clear": False, "captures_seen": seen,
                    "cleanup_lane": lane,
                    "error": "capture remained after the selected lane toggle",
                    "drive": res}
    return {"channel_clear": held_capture_count() == 0,
            "captures_seen": seen,
            "note": "could not clear the capture; sample may borrow a channel"}


def hold_ptt_via_pointer(lane_xy: tuple, hold: float):
    """Press AND release the head's PTT control in one process, at the head's
    CURRENT position both times (see drive_overlay hold-ptt): the head dodges
    the cursor, and a release aimed at stale coordinates strands the hold."""
    return drive("hold-ptt", str(hold))


_D = None


def dpy():
    global _D
    if _D is None:
        _D = display.Display()
    return _D


def tap(keyname: str, press: bool):
    code = dpy().keysym_to_keycode(XK.string_to_keysym(keyname))
    if code:
        xtest.fake_input(dpy(), X.KeyPress if press else X.KeyRelease, code)
        dpy().flush()


def key_combo(keysyms, press=True):
    seq = keysyms if press else list(reversed(keysyms))
    for k in seq:
        tap(k, press)
        time.sleep(0.02)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--lane", default="cli", choices=["cli", "local_llm"])
    ap.add_argument("--samples", type=int, default=0)
    ap.add_argument("--mode", default="ptt",
                    choices=["ptt", "hotkey", "channel", "cross-lane", "borrow",
                             "cold", "cancel"])
    ap.add_argument("--timeout", type=float, default=120.0,
                    help="maximum time after capture release/channel VAD for one final speech completion")
    ap.add_argument("--out", default="/tmp/desktop-head-live-battery.jsonl")
    a = ap.parse_args()
    with open(a.config, encoding="utf-8") as fh:
        cfg = json.load(fh)
    cfg = Config(a.config).data
    audio = cfg.get("audio") or {}
    out_device = default_output(audio.get("output_device") or "")
    in_state = input_decision(cfg)
    result_path = os.path.abspath(a.out)
    out = {"schema": "desktop-head-live-battery/v2", "lane": a.lane,
           "mode": a.mode, "config": os.path.abspath(a.config),
           "journal": JOURNAL, "input": in_state, "output_device": out_device,
           "attempts": [], "ok": False}

    # These modes prove the live device pipeline. Require an explicit TEST
    # monitor input routed to the same sink the generated speech will play on;
    # a physical mic cannot hear this scripted stimulus and must not be claimed
    # as tested by this instrument.
    if a.mode not in ("cross-lane", "borrow", "cold", "cancel"):
        if in_state.get("state") != "test_input" or not in_state.get("usable"):
            out["error"] = "live battery requires an explicitly selected usable TEST INPUT"
            out["preflight"] = {"input": in_state}
            write_result(result_path, out)
            print(json.dumps(out, sort_keys=True))
            return 2
        selected = str(in_state.get("device") or "")
        if not out_device or selected != out_device + ".monitor":
            out["error"] = "TEST INPUT must monitor the exact output sink used for stimulus"
            out["preflight"] = {"selected_input": selected,
                                "expected_input": out_device + ".monitor"}
            write_result(result_path, out)
            print(json.dumps(out, sort_keys=True))
            return 2
    if a.mode in ("ptt", "channel") and not cfg["lanes"][a.lane].get("visible"):
        out["error"] = f"{a.lane} head must be visible for a pointer-driven {a.mode} test"
        write_result(result_path, out)
        print(json.dumps(out, sort_keys=True))
        return 2
    if a.mode == "hotkey":
        hk = (cfg.get("hotkeys") or {}).get("ptt") or {}
        if not hk.get("enabled") or hk.get("target") != a.lane:
            out["error"] = "hotkey PTT must be enabled and explicitly target this lane in isolated QA config"
            out["preflight"] = {"ptt_hotkey": hk}
            write_result(result_path, out)
            print(json.dumps(out, sort_keys=True))
            return 2
        if hk.get("accel") != "<Ctrl><Alt>p":
            out["error"] = "live battery currently drives the configured Ctrl+Alt+P binding only"
            out["preflight"] = {"ptt_hotkey": hk}
            write_result(result_path, out)
            print(json.dumps(out, sort_keys=True))
            return 2
    if not out_device:
        out["error"] = "no usable output sink is configured or available"
        write_result(result_path, out)
        print(json.dumps(out, sort_keys=True))
        return 2

    global _APP_OWNER_IDENTITY
    _APP_OWNER_IDENTITY = app_instance_identity()
    if not _APP_OWNER_IDENTITY:
        out["error"] = ("cannot verify the active desktop-head instance from "
                         "its XDG instance.lock and /proc command line")
        out["preflight"] = {"state_dir": state_dir()}
        write_result(result_path, out)
        print(json.dumps(out, sort_keys=True))
        return 2
    out["app_instance"] = {"pid": _APP_OWNER_IDENTITY["pid"],
                           "cmdline": _APP_OWNER_IDENTITY["cmdline"],
                           "lock_path": _APP_OWNER_IDENTITY["lock_path"]}
    active = held_capture_count()
    if active < 0:
        out["error"] = "cannot inspect app capture ownership; refusing to press a control"
        out["preflight"] = {"captures_before": active}
        write_result(result_path, out)
        print(json.dumps(out, sort_keys=True))
        return 2
    if active != 0:
        cleared = ensure_channel_off(a.lane)
        if not cleared.get("channel_clear"):
            out["error"] = "existing app capture could not be cleared on the requested lane"
            out["preflight"] = {"captures_before": active, "cleanup": cleared}
            write_result(result_path, out)
            print(json.dumps(out, sort_keys=True))
            return 2
    if a.mode in ("cross-lane", "borrow", "cold", "cancel"):
        out["error"] = ("this strict driver only accepts PTT, channel, and hotkey full round trips; "
                         "use focused lifecycle proofs for this mode")
        write_result(result_path, out)
        print(json.dumps(out, sort_keys=True))
        return 2

    def one(label: str, question: str):
        sample = {"label": label, "lane": a.lane, "mode": a.mode,
                  "started_wall": time.time(), "ok": False}
        offset = file_offset()
        wav = f"/tmp/heads_{os.getpid()}_{time.time_ns()}.wav"
        channel_open = False
        ptt_attempted = False
        hotkey_attempted = False

        def release_ptt():
            nonlocal ptt_attempted
            if not ptt_attempted:
                return
            sample["ptt_release"] = drive("click", "ptt-up",
                                           lane=a.lane, timeout=5)
            ptt_attempted = False

        def release_hotkey():
            nonlocal hotkey_attempted
            if not hotkey_attempted:
                return
            tap("p", press=False)
            key_combo(["Control_L", "Alt_L"], press=False)
            hotkey_attempted = False

        try:
            if not speak_to_file(question, wav):
                sample["error"] = "sidecar speech synthesis failed before capture"
                return sample
            duration = wav_seconds(wav)
            before = held_capture_count()
            if before != 0:
                sample["error"] = f"capture precondition expected zero streams, got {before}"
                return sample

            if a.mode == "channel":
                toggle = channel_toggle(a.lane)
                channel_open = wait_capture_count(1) == 1
                sample["channel_toggle"] = toggle
                if not channel_open:
                    sample["error"] = "channel did not acquire exactly one capture stream"
                    sample["captures_after_open"] = held_capture_count()
                    return sample
            elif a.mode == "hotkey":
                key_combo(["Control_L", "Alt_L", "p"])
                hotkey_attempted = True
                if wait_capture_count(1) != 1:
                    sample["error"] = "global hotkey did not acquire exactly one capture stream"
                    sample["captures_after_hotkey"] = held_capture_count()
                    return sample
            else:
                click = drive("click", "ptt-down", lane=a.lane, timeout=5)
                ptt_attempted = True
                sample["ptt_down"] = click
                if wait_capture_count(1) != 1:
                    sample["error"] = "PTT did not acquire exactly one capture stream"
                    sample["captures_after_press"] = held_capture_count()
                    return sample

            sample["capture_confirmed"] = True
            sample["stimulus_duration_s"] = duration
            play(wav, out_device, duration)
            if a.mode in ("ptt", "hotkey"):
                sample["capture_count_before_release"] = held_capture_count()
                # The stimulus has drained from the real output pipeline. End
                # the actual utterance now so STT/VAD can finalize before the
                # bounded completion wait below.
                if a.mode == "ptt":
                    release_ptt()
                else:
                    release_hotkey()
            sample["stimulus_played"] = True
            sample["timing"] = wait_for_round_trip(offset, a.lane, a.mode,
                                                   timeout=a.timeout)
            if sample["timing"].get("error"):
                sample["error"] = sample["timing"]["error"]
                return sample
            context = sample["timing"].get("context") or {}
            if not context.get("voice_out") or not context.get("voice_id"):
                sample["error"] = "round-trip context lacks selected voice/engine identity"
                return sample
            done = sample["timing"]["speech_done"]
            if done.get("voice_effective") != context.get("voice_id"):
                sample["error"] = "spoken voice did not match the selected voice identity"
                sample["voice_expected"] = context.get("voice_id")
                sample["voice_effective"] = done.get("voice_effective")
                return sample
            if done.get("engine_effective") != context.get("voice_out"):
                sample["error"] = "spoken TTS engine did not match the selected engine"
                sample["engine_expected"] = context.get("voice_out")
                sample["engine_effective"] = done.get("engine_effective")
                return sample
            if not context.get("input_device") or not context.get("output_device"):
                sample["error"] = "round-trip context lacks exact input/output device identity"
                return sample
            if context.get("input_device") != in_state.get("device"):
                sample["error"] = "round trip used an input other than the selected test monitor"
                sample["input_expected"] = in_state.get("device")
                sample["input_actual"] = context.get("input_device")
                return sample
            if context.get("output_device") != out_device:
                sample["error"] = "round trip used an output other than the configured sink"
                sample["output_expected"] = out_device
                sample["output_actual"] = context.get("output_device")
                return sample
            sample["ok"] = True
            return sample
        except Exception as e:
            sample["error"] = f"{type(e).__name__}: {e}"
            return sample
        finally:
            # Always release the real control, including subprocess/timeouts.
            if ptt_attempted:
                try:
                    release_ptt()
                except Exception as e:
                    sample.setdefault("cleanup_errors", []).append(str(e))
            if hotkey_attempted:
                try:
                    release_hotkey()
                except Exception as e:
                    sample.setdefault("cleanup_errors", []).append(str(e))
            if channel_open:
                try:
                    # The lane was positively observed owning a stream, so this
                    # click is the corresponding OFF action, never an open retry.
                    sample["channel_off"] = channel_toggle(a.lane)
                except Exception as e:
                    sample.setdefault("cleanup_errors", []).append(str(e))
            try:
                sample["captures_after_cleanup"] = held_capture_count()
                if sample["captures_after_cleanup"] != 0:
                    sample["ok"] = False
                    sample["cleanup_error"] = "capture stream remained after release/cancel"
            except Exception as e:
                sample["ok"] = False
                sample.setdefault("cleanup_errors", []).append(str(e))
            try:
                os.unlink(wav)
            except OSError:
                pass
            sample["finished_wall"] = time.time()
            sample["wall_s"] = round(sample["finished_wall"] - sample["started_wall"], 2)
            write_result(result_path, sample)
            print(json.dumps(sample, sort_keys=True), flush=True)

    count = max(1, min(int(a.samples or 1), 7))
    for i in range(count):
        row = one(f"{a.mode}-{i + 1}", QUESTIONS[i % len(QUESTIONS)])
        out["attempts"].append(row)
        if not row.get("ok"):
            break
        if i + 1 < count:
            time.sleep(0.5)
    out["ok"] = bool(out["attempts"]) and all(x.get("ok") for x in out["attempts"])
    out["attempted"] = len(out["attempts"])
    out["passed"] = sum(bool(x.get("ok")) for x in out["attempts"])
    out["finished_wall"] = time.time()
    write_result(result_path, out)
    print(json.dumps(out, sort_keys=True))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
