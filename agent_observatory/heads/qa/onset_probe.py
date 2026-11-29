#!/usr/bin/env python3
"""Calibrated measurement of when audio reaches an output device monitor.

Why this exists (supervisor review, round #5, item 2): the app's journal can
prove when PCM was HANDED TO the output pipeline (``first_audio_pushed``) and -
after this round - when the first NON-SILENT chunk was handed over
(``first_nonzero_pcm_pushed``). Neither is the sound. A leading run of near-zero
frames made the enqueue stamp land up to 1.207 s BEFORE the first real sample at
the speakers, so every "first audible" claim built on it was optimistic.

The instrument here is the sink's own monitor: ``pactl record`` on the monitor
source of the playing device. Its ONE weak point is that a raw WAV carries no
wall clock, so the capture's t=0 must be MEASURED, not assumed. It is:

  1. start the capture,
  2. play a short loud calibration burst on the same device while measuring a
     request-to-drain wall/monotonic bracket,
  3. the first over-threshold window in the recording IS that burst, at sample
     index ``i``, so the stream's own origin is ``T_click - i/rate``.

The calibration onset is only known to lie inside that measured bracket. The
origin estimate carries half the bracket width, threshold-window quantization,
clock-pair drift and output slack as an explicit interval. A monitor measures
digital sink output; it does not measure acoustic delay through a headset.
"""
from __future__ import annotations

import json
import math
import atexit
import os
import signal
import struct
import subprocess
import tempfile
import threading
import shutil as _shutil
import time
import wave


def _which(x):
    try:
        return _shutil.which(x)
    except Exception:
        return None

# 16 kHz mono is plenty for an onset decision and keeps the analysis cheap:
# a 10-minute capture is ~19 MB, and every scan below is windowed, never a
# Python loop over millions of samples (a full-rate pure-Python RMS made the
# first desktop run look hung for minutes).
RATE = 16_000
CHANNELS = 1
WINDOW_MS = 30
THRESHOLD = 0.03
MAX_SCAN_S = 600.0
CALIBRATION_OUTPUT_SLACK_S = 0.03


def origin_from_request_drain(request_wall: float, request_mono: float,
                              drain_wall: float, drain_mono: float,
                              tone_sample_index: int, rate: int,
                              tone_ms: int, window_ms: int = WINDOW_MS,
                              output_slack_s: float = CALIBRATION_OUTPUT_SLACK_S):
    """Return an origin estimate and conservative interval from a measured
    playback request/drain bracket and a detected tone sample.

    The burst center's actual wall time is somewhere between invocation and
    completed drain. Map the bracket through both wall/monotonic clock pairs;
    reject a realtime clock step rather than silently changing the origin.
    """
    if rate <= 0 or drain_mono < request_mono or drain_wall < request_wall:
        raise ValueError("invalid request/drain clock bracket")
    off0 = request_wall - request_mono
    off1 = drain_wall - drain_mono
    drift = abs(off1 - off0)
    if drift > 0.01:
        raise ValueError(f"wall/monotonic clock discontinuity {drift:.4f}s")
    offset = (off0 + off1) / 2.0
    duration = tone_ms / 1000.0
    onset_low_mono = request_mono
    onset_high_mono = drain_mono - duration
    if onset_high_mono < onset_low_mono:
        raise ValueError("paplay returned before the known tone duration elapsed")
    center_tone_wall = (((onset_low_mono + onset_high_mono) / 2.0)
                        + duration / 2.0 + offset)
    tone_center_sample = (int(tone_sample_index)
                          + int(rate * tone_ms / 2000.0))
    origin = center_tone_wall - tone_center_sample / float(rate)
    onset_bracket_s = onset_high_mono - onset_low_mono
    half_bracket = onset_bracket_s / 2.0
    uncertainty = (half_bracket + window_ms / 1000.0
                   + drift / 2.0 + output_slack_s)
    return {
        "origin_wall": origin,
        "origin_low_wall": origin - uncertainty,
        "origin_high_wall": origin + uncertainty,
        "uncertainty_s": uncertainty,
        "request_drain_s": drain_mono - request_mono,
        "tone_onset_bracket_low_wall": request_wall,
        "tone_onset_bracket_high_wall": drain_wall - duration,
        "tone_onset_bracket_s": onset_bracket_s,
        "tone_center_wall_estimate": center_tone_wall,
        "wall_mono_offset_start_s": off0,
        "wall_mono_offset_end_s": off1,
        "wall_mono_drift_s": drift,
        "threshold_window_s": window_ms / 1000.0,
        "tone_duration_s": duration,
        "output_slack_s": output_slack_s,
    }

try:
    import numpy as _np
except Exception:                                  # pragma: no cover
    _np = None


def ensure_wav(path: str) -> str:
    """parec on stdout produces HEADERLESS raw s16le stereo; pactl record
    produces a real WAV. Normalize so every reader below can use wave.open."""
    try:
        with open(path, "rb") as fh:
            if fh.read(4) == b"RIFF":
                return path
    except OSError:
        return path
    fixed = path + ".riff.wav"
    try:
        import os as _os
        size = _os.path.getsize(path)
        size -= size % 2                      # whole int16 samples only
        with open(path, "rb") as src, wave.open(fixed, "wb") as out:
            out.setnchannels(CHANNELS)
            out.setsampwidth(2)
            out.setframerate(RATE)
            left = size
            while left > 0:
                chunk = src.read(min(1 << 20, left))
                if not chunk:
                    break
                out.writeframes(chunk)
                left -= len(chunk)
        return fixed
    except Exception:
        return path


def _window_rms(int16_array, win: int):
    n = (len(int16_array) // win) * win
    if n == 0:
        return []
    if _np is not None:
        a = int16_array[:n].astype(_np.float32) / 32768.0
        a.shape = (n // win, win)
        return (a * a).mean(axis=1) ** 0.5
    out = []
    for i in range(0, n, win):
        seg = int16_array[i:i + win]
        tot = 0.0
        for v in seg:
            tot += (v / 32768.0) ** 2
        out.append((tot / len(seg)) ** 0.5)
    return out


def rms_windows(wpath: str, from_s: float = 0.0, rate: int | None = None):
    """(windows array, rate, first_window_offset_s) - RMS per WINDOW_MS,
    seeking straight to ``from_s`` so the cost is proportional to what is
    actually scanned."""
    wpath = ensure_wav(wpath)
    rate = rate or RATE
    win = max(1, int(rate * WINDOW_MS / 1000.0))
    with wave.open(wpath, "rb") as w:
        rate = w.getframerate()
        nch = w.getnchannels()
        win = max(1, int(rate * WINDOW_MS / 1000.0))
        start_frame = max(0, int(from_s * rate))
        if start_frame:
            try:
                w.setpos(start_frame)
            except Exception:
                pass
        cap = int(MAX_SCAN_S * rate)
        frames = min(w.getnframes() - start_frame, cap)
        if frames <= 0:
            frames = w.getnframes()
        data = w.readframes(frames)
    count = len(data) // 2
    if _np is not None:
        arr = _np.frombuffer(data[:count * 2], dtype=_np.int16)
        if nch > 1:
            arr = arr.reshape(-1, nch)[:, 0]
    else:                                          # pragma: no cover
        import struct
        arr = struct.unpack("<%dh" % (count // 1), data[:count * 2])
        if nch > 1:
            arr = arr[::nch]
    return _window_rms(arr, win), rate, (start_frame / float(rate))


def wav_rms(wpath: str) -> list:
    w, rate, _off = rms_windows(wpath)
    return list(w)


def tone_windows(wpath: str, hz: float = 1500.0, thresh: float = 0.12,
                 tol: float = 0.2, frm_s: float = 0.0, require_run: int = 2,
                 rate=None):
    """Windows whose dominant spectral peak sits at ``hz`` and which are loud.

    A per-window FFT peak (not a zero-crossing count) is used because it is
    accurate at the low sample rate this probe records at, and because the
    earlier zero-crossing version silently matched the *wake-up* burst instead of
    the calibration tone - a ~1 s error in the capture origin that only a
    ground-truth test catches. Returns (window_indices, rate)."""
    wpath = ensure_wav(wpath)
    with wave.open(wpath, "rb") as w:
        rate = w.getframerate()
        nch = w.getnchannels()
        start = max(0, int(frm_s * rate))
        if start:
            try:
                w.setpos(start)
            except Exception:
                start = 0
        avail = w.getnframes() - start
        data = w.readframes(min(int(MAX_SCAN_S * rate), avail))
    count = len(data) // 2
    if _np is None or count == 0:
        return [], rate
    arr = _np.frombuffer(data[:count * 2], dtype=_np.int16).astype(_np.float32) / 32768.0
    if nch > 1:
        arr = arr.reshape(-1, nch)[:, 0]
    win = max(1, int(rate * WINDOW_MS / 1000.0))
    n = (len(arr) // win) * win
    if n == 0:
        return [], rate
    a = arr[:n].reshape(-1, win)
    rms = (a * a).mean(axis=1) ** 0.5
    spec = _np.abs(_np.fft.rfft(a * _np.hanning(win), axis=1))
    freqs = _np.fft.rfftfreq(win, d=1.0 / rate)
    peak = freqs[spec.argmax(axis=1)]
    hits = [i for i in range(len(rms))
            if rms[i] >= thresh and abs(peak[i] - hz) <= tol * hz]
    if require_run and len(hits) > 1:
        good, run = [], []
        for i in hits:
            if run and i != run[-1] + 1:
                if len(run) >= require_run:
                    good.extend(run)
                run = []
            run.append(i)
        if len(run) >= require_run:
            good.extend(run)
        if good:
            hits = good
    return hits, rate


burst_windows = tone_windows          # back-compatible name


def first_over(wpath: str, thresh=THRESHOLD, frm_s: float = 0.0, rate=None):
    """(window_index, sample_index, window_seconds, rate) of the first loud
    window at/after ``frm_s``, or (None, None, None, rate)."""
    wins, rate, offset = rms_windows(wpath, from_s=frm_s, rate=rate)
    if not len(wins):
        return None, None, None, rate
    win = max(1, int(rate * WINDOW_MS / 1000.0))
    idx0 = int(offset * rate)
    if _np is not None:
        hits = _np.nonzero(_np.asarray(wins) >= thresh)[0]
        if not len(hits):
            return None, None, None, rate
        j = int(hits[0])
    else:                                          # pragma: no cover
        for j, v in enumerate(wins):
            if v >= thresh:
                break
        else:
            return None, None, None, rate
    return j, idx0 + j * win, win / float(rate), rate


class CalibratedMonitor:
    """Records a device monitor with a MEASURED wall-clock origin."""

    def __init__(self, device: str, out_dir: str | None = None,
                 burst_hz: int = 400, burst_ms: int = 60,
                 calib_hz: int = 1500):
        self.device = device
        self.burst_hz, self.burst_ms = burst_hz, burst_ms
        self.calib_hz = calib_hz
        self.dir = tempfile.mkdtemp(prefix="onset-monitor-", dir=out_dir)
        self.wav = os.path.join(self.dir, "capture.wav")
        self.proc = None
        self.stop_flag = None
        self.thread = None
        self.stream_start_wall = None
        self.calibration = {}
        self._out_fh = None
        self._ka_proc = None
        self._ka_lock = threading.Lock()
        self._ka_stop = None
        self._ka = None
        self.engine = "parec" if _which("parec") else "pactl"

    def _kill_proc(self):
        """Terminate the recorder AND ITS SESSION GROUP.

        These captures start with start_new_session=True, so killing the python
        parent used to leave parec holding a monitor source open - seven orphan
        source-outputs on this host, i.e. the device looked busy to everything
        else. Kill the group, then the process, then verify."""
        pr = getattr(self, "proc", None)
        if pr is None:
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if pr.poll() is not None:
                break
            try:
                os.killpg(os.getpgid(pr.pid), sig)
            except Exception:
                try:
                    pr.terminate() if sig == signal.SIGTERM else pr.kill()
                except Exception:
                    pass
            try:
                pr.wait(timeout=4)
            except Exception:
                pass
        if pr.poll() is None:
            try:
                pr.kill()
            except Exception:
                pass

    # -- keep-alive -------------------------------------------------------
    # On THIS host the sink suspends within a second of going idle, and a
    # suspended monitor stops delivering samples entirely: the capture file
    # stalled at 64000 bytes while later tones were never recorded (measured,
    # 2026-10-22). A silent stream pinned to the device keeps the monitor
    # running so onsets anywhere in the window are captured, and contributes no
    # signal because every sample is zero.
    def keepalive_start(self, seconds: int = 900):
        path = os.path.join(self.dir, "silent.wav")
        if not os.path.exists(path):
            n = int(RATE * 30)
            with wave.open(path, "wb") as w:
                w.setnchannels(CHANNELS)
                w.setsampwidth(2)
                w.setframerate(RATE)
                w.writeframes(b"\x00\x00" * n)
        self.keepalive_stop()
        self._ka_stop = threading.Event()

        def _loop():
            while not self._ka_stop.is_set():
                cmd = (["paplay", "--device=%s" % self.device, path]
                       if self.device else ["paplay", path])
                # Popen (not subprocess.run) so stop() can KILL the child: a
                # daemon thread dies with the interpreter but its paplay would
                # otherwise keep holding a silent stream on the device.
                try:
                    proc = subprocess.Popen(
                        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        start_new_session=True)
                    with self._ka_lock:
                        self._ka_proc = proc
                    while (proc.poll() is None
                           and not self._ka_stop.is_set()):
                        self._ka_stop.wait(0.2)
                except Exception:
                    break
                finally:
                    self._kill_ka_proc(proc)
        self._ka = threading.Thread(target=_loop, daemon=True)
        self._ka.start()

    def _kill_ka_proc(self, proc=None):
        with self._ka_lock:
            pr = proc or self._ka_proc
            if pr is self._ka_proc:
                self._ka_proc = None
        if pr is None or pr.poll() is not None:
            return
        try:
            os.killpg(pr.pid, signal.SIGTERM)
            pr.wait(timeout=3)
        except Exception:
            try:
                os.killpg(pr.pid, signal.SIGKILL)
            except Exception:
                try:
                    pr.kill()
                except Exception:
                    pass
            try:
                pr.wait(timeout=2)
            except Exception:
                pass

    def keepalive_stop(self):
        stop = getattr(self, "_ka_stop", None)
        if stop is not None:
            stop.set()
        self._kill_ka_proc()
        thread = getattr(self, "_ka", None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        if thread is None or not thread.is_alive():
            self._ka = None

    # -- capture lifecycle ------------------------------------------------
    def _cmd(self, engine: str) -> list:
        if engine == "parec":
            # parec writes the raw stream to stdout; no --write-raw option
            return ["parec", "--device=%s.monitor" % self.device,
                    "--format=s16le", "--rate=%d" % RATE,
                    "--channels=%d" % CHANNELS]
        return ["pactl", "record", "--device=%s.monitor" % self.device,
                "--rate=%d" % RATE, "--channels=%d" % CHANNELS,
                "--format=s16le", self.wav]

    def _await_data(self, seconds: float = 6.0) -> bool:
        """pactl record creates the file only once the source is actually
        running, so a capture started on an idle sink looks like an empty
        directory for a moment. Nudge the sink with a burst and wait."""
        end = time.time() + seconds
        while time.time() < end:
            try:
                if os.path.exists(self.wav) and os.path.getsize(self.wav) > 4096:
                    if self._first_data_wall is None:
                        self._first_data_wall = time.time()
                    return True
            except OSError:
                pass
            time.sleep(0.15)
        return False

    def start(self, max_s: int = 240):
        self.stop()
        self._max_s = int(max_s)
        atexit.register(self.stop)      # never leak a recorder past this process
        self.keepalive_start()
        time.sleep(0.4)
        # THIS host has no `pactl record` (PipeWire's pactl answers "No valid
        # command specified"), so parec is primary and pactl the fallback. The
        # first version assumed the opposite and waited forever on a capture
        # file that would never have been written.
        self.engine = "parec" if _which("parec") else "pactl"
        self._out_fh = open(self.wav, "wb") if self.engine == "parec" else subprocess.DEVNULL
        self._popen_wall = time.time()
        self._first_data_wall = None
        self.proc = subprocess.Popen(self._cmd(self.engine),
                                     stdout=self._out_fh,
                                     stderr=subprocess.DEVNULL,
                                     start_new_session=True)
        self.stop_flag = threading.Event()
        deadline = time.time() + int(max_s)

        def _kill():
            while not self.stop_flag.wait(0.2) and time.time() < deadline:
                pass
            try:
                self.proc.terminate()
            except Exception:
                pass
        self.thread = threading.Thread(target=_kill, daemon=True)
        self.thread.start()

    def stop(self):
        if self.stop_flag:
            self.stop_flag.set()
        self._kill_proc()
        self.proc = None
        self.keepalive_stop()
        fh = getattr(self, "_out_fh", None)
        if fh not in (None, subprocess.DEVNULL):
            try:
                fh.close()
            except Exception:
                pass
            self._out_fh = None
        time.sleep(0.2)          # let the writer finish flushing to disk

    def _killer(self, max_s: int):
        deadline = time.time() + int(max_s)
        while not self.stop_flag.wait(0.2) and time.time() < deadline:
            pass
        try:
            self.proc.terminate()
        except Exception:
            pass

    def _restart_for_origin(self, sink_for_playback=None):
        """Re-open the capture and mark the wall time right after it is
        confirmed streaming. This is only an UPPER bound on the true origin -
        the burst below is what pins it - and the difference is bounded by the
        calibration residual reported alongside every number."""
        self._raw_start_guess = time.time()
        self.stop()
        try:
            os.remove(self.wav)
        except OSError:
            pass
        eng = getattr(self, "engine", "parec")
        self._out_fh = open(self.wav, "wb") if eng == "parec" else subprocess.DEVNULL
        self.proc = subprocess.Popen(self._cmd(eng), stdout=self._out_fh,
                                     stderr=subprocess.DEVNULL,
                                     start_new_session=True)
        self.stop_flag = threading.Event()
        threading.Thread(target=self._killer, args=(600,), daemon=True).start()
        self._await_data(8.0)

    # -- calibration ------------------------------------------------------
    _tone_wall = 0.0

    def _burst(self, device: str | None = None, hz: int | None = None):
        """Play the calibration tone and retain the full request-to-drain
        bracket. ``paplay`` start time is not the audio sample onset.
        """
        path = os.path.join(self.dir, "calib.wav")
        hz = int(hz or self.burst_hz)
        n = int(RATE * self.burst_ms / 1000.0)
        with wave.open(path, "wb") as w:
            w.setnchannels(CHANNELS)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(b"".join(
                struct.pack("<h", int(0.75 * 32767 * math.sin(2 * math.pi *
                          hz * i / RATE))) for i in range(n)))
        cmd = ["paplay", "--device=%s" % device, path] if device else ["paplay", path]
        request_wall = time.time()
        request_mono = time.monotonic()
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=20)
        drain_mono = time.monotonic()
        drain_wall = time.time()
        self._tone_bracket = {
            "request_wall": request_wall, "request_mono": request_mono,
            "drain_wall": drain_wall, "drain_mono": drain_mono,
        }
        self._tone_wall = (request_wall + drain_wall) / 2.0
        return self._tone_wall

    def calibrate(self, sink_for_playback: str | None = None, retries: int = 2):
        """Pin the capture's wall-clock origin with a MEASURED tone.

        SU round #5 item 2c: sample zero used to be assumed to be the moment
        Popen returned, which flatters every latency because the recorder needs
        real time to spin up. Here a pure tone of known frequency is played at a
        known wall time and found in the same recording by loudness AND pitch,
        so the origin is computed, not guessed. The wake-up burst is a different
        pitch and cannot be mistaken for it; no capture restart is attempted,
        because on this PipeWire build a re-opened monitor delivered digital
        silence (observed), which is what broke the first version of this."""
        assert self.proc is not None, "call start() first"
        time.sleep(0.3)
        # ONE tone does both jobs: it wakes the device and it is the calibration
        # reference (pitch 1500 Hz, distinct from speech), so nothing plays
        # before the origin is pinned.
        self._burst(device=sink_for_playback, hz=self.calib_hz)
        if not self._await_data(8.0):
            self._switch_engine(sink_for_playback)
            self._burst(device=sink_for_playback)
            if not self._await_data(8.0):
                return {"calibrated": False, "engine": self.engine,
                        "reason": "no monitor data from %s.monitor with either "
                                  "parec or pactl record (device idle/missing, "
                                  "or the recorder unsupported on this host)"
                                  % self.device}
        time.sleep(0.6)
        time.sleep(0.3)
        hits, rate = tone_windows(self.wav, hz=self.calib_hz, thresh=0.12,
                                  tol=0.15, require_run=1)
        if not hits:
            return {"calibrated": False, "engine": self.engine,
                    "reason": "calibration tone (%d Hz) not found in the monitor "
                              "capture of %s" % (self.calib_hz, self.device)}
        win = max(1, int(rate * WINDOW_MS / 1000.0))
        idx = hits[0] * win
        try:
            origin_truth = origin_from_request_drain(
                **self._tone_bracket, tone_sample_index=idx, rate=rate,
                tone_ms=self.burst_ms, window_ms=WINDOW_MS)
        except (AttributeError, ValueError) as e:
            return {"calibrated": False, "engine": self.engine,
                    "reason": f"calibration clock bracket invalid: {e}"}
        origin = origin_truth["origin_wall"]
        self.stream_start_wall = origin
        self.calibration = {
            "calibrated": True,
            "method": "request-to-drain playback bracket mapped through paired "
                      "wall/monotonic clocks; tone detected by loudness+pitch",
            "engine": self.engine,
            "wake_burst_hz": self.burst_hz,
            "calibration_tone_hz": self.calib_hz,
            "calibration_tone_ms": self.burst_ms,
            "tone_wall_bracket_low": round(self._tone_bracket["request_wall"], 6),
            "tone_wall_bracket_high": round(self._tone_bracket["drain_wall"], 6),
            "tone_wall_centre_estimate": round(
                (self._tone_bracket["request_wall"]
                 + self._tone_bracket["drain_wall"]) / 2.0, 6),
            "tone_detected_index": idx, "rate": rate,
            **{k: round(v, 6) for k, v in origin_truth.items()
               if k != "origin_wall"},
            "stream_start_wall": round(origin, 4),
            "stream_start_wall_low": round(origin_truth["origin_low_wall"], 4),
            "stream_start_wall_high": round(origin_truth["origin_high_wall"], 4),
            # How wrong the OLD assumption (sample 0 == the instant Popen
            # returned) actually was on this host. Measured, not asserted: the
            # origin is the capture's real t=0, so popen_to_origin_s is the bias
            # that used to flatter every latency, and popen_to_first_data_s is
            # the recorder's own spin-up.
            "popen_to_origin_s": (round(origin - self._popen_wall, 4)
                                  if getattr(self, "_popen_wall", None) else None),
            "popen_to_first_data_s": (round(self._first_data_wall - self._popen_wall, 4)
                                      if getattr(self, "_first_data_wall", None)
                                      and getattr(self, "_popen_wall", None) else None),
            "old_assumption_would_have_been_wrong_by_s": (
                round(origin - self._popen_wall, 4)
                if getattr(self, "_popen_wall", None) else None),
            "uncertainty_s": round(origin_truth["uncertainty_s"], 4),
            "absolute_time_claim": "bounded estimate; sink monitor only, not acoustic",
        }
        return dict(self.calibration)

    def _switch_engine(self, sink_for_playback=None):
        """parec <-> pactl record, e.g. when pactl has no `record` subcommand."""
        self.stop()
        try:
            os.remove(self.wav)
        except OSError:
            pass
        self.engine = "pactl" if self.engine == "parec" else "parec"
        self._out_fh = open(self.wav, "wb") if self.engine == "parec" else None
        self.proc = subprocess.Popen(self._cmd(self.engine),
                                     stdout=self._out_fh or subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL,
                                     start_new_session=True)
        self.stop_flag = threading.Event()
        threading.Thread(target=self._killer, args=(self._max_s,),
                         daemon=True).start()

    # -- measurement ------------------------------------------------------
    def onset_after(self, t_wall: float):
        """(center_estimate_wall, raw_index) for sound after ``t_wall``."""
        detail = self.onset_after_interval(t_wall)
        if detail is None:
            return None, None
        return detail["center_wall"], detail["sample_index"]

    def onset_after_interval(self, t_wall: float):
        """Return the onset estimate and conservative absolute-time interval."""
        if not self.stream_start_wall:
            return None
        frm = max(0.0, t_wall - self.stream_start_wall - self.calibration.get("lead_trim", 0.0))
        _j, idx, win_s, rate = first_over(self.wav, frm_s=frm)
        if idx is None:
            return None
        center = self.stream_start_wall + (idx / float(rate)) + win_s / 2.0
        uncertainty = float(self.calibration.get("uncertainty_s") or 0.0) + win_s / 2.0
        return {"center_wall": center,
                "low_wall": center - uncertainty,
                "high_wall": center + uncertainty,
                "uncertainty_s": uncertainty,
                "sample_index": idx,
                "threshold_window_s": win_s}


def measure_desktop_roundtrips(final_ready: list, device: str, out_json: str,
                               max_wait_s: float = 120.0):
    """Capture the device monitor across a batch of round trips, then map every
    final-ready wall time to its first audible sample. ``final_ready`` is a list
    of dicts: {"reply": str, "final_ready_wall": float}. Returns rows."""
    evidence_dir = os.path.splitext(os.path.abspath(out_json))[0] + "_monitor"
    os.makedirs(evidence_dir, exist_ok=True)
    mon = CalibratedMonitor(device, out_dir=evidence_dir)
    mon.start(max_s=int(max_wait_s) + 120)
    try:
        cal = mon.calibrate(sink_for_playback=device)
        if not cal.get("calibrated"):
            return {"calibration": cal, "rows": []}
        deadline = time.time() + max_wait_s
        while time.time() < deadline:
            if all(mon.onset_after_interval(fr["final_ready_wall"]) is not None
                   for fr in final_ready
                   if time.time() - fr["final_ready_wall"] > 12):
                break
            time.sleep(2.0)
    finally:
        mon.stop()
    rows = []
    for fr in final_ready:
        detail = mon.onset_after_interval(fr["final_ready_wall"])
        onset = detail["center_wall"] if detail else None
        low = detail["low_wall"] if detail else None
        high = detail["high_wall"] if detail else None
        rows.append({
            "reply": fr.get("reply"),
            "final_ready_wall": round(fr["final_ready_wall"], 4),
            "device_onset_wall": round(onset, 4) if onset else None,
            "device_onset_wall_low": round(low, 4) if low else None,
            "device_onset_wall_high": round(high, 4) if high else None,
            "onset_uncertainty_s": (round(detail["uncertainty_s"], 4)
                                    if detail else None),
            "final_ready_to_first_audible_device_s":
                round(onset - fr["final_ready_wall"], 4) if onset else None,
            "final_ready_to_first_audible_device_low_s":
                round(low - fr["final_ready_wall"], 4) if low else None,
            "final_ready_to_first_audible_device_high_s":
                round(high - fr["final_ready_wall"], 4) if high else None,
            "enqueue_to_device_s": (round(onset - fr["first_pushed_wall"], 4)
                                    if onset and fr.get("first_pushed_wall") else None),
            "nonzero_pcm_to_device_s": (round(onset - fr["nonzero_pcm_wall"], 4)
                                        if onset and fr.get("nonzero_pcm_wall") else None),
        })
    return {"calibration": mon.calibration, "rows": rows,
            "raw_monitor_wav": mon.wav,
            "uncertainty_policy": "keep per-onset bounds; judge by upper bound"}
